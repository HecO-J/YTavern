using System;
using System.IO;
using System.Threading;
using Newtonsoft.Json;
using Newtonsoft.Json.Linq;
using UnityEngine;
using UnityEngine.Profiling;
using YousaStage.Bootstrap;
using YousaStage.Net;
using YousaStage.Rendering;
using YousaStage.Rig;
using YousaStage.Window;

namespace YousaStage
{
    /// <summary>
    /// Root orchestrator MonoBehaviour attached to StageApp in StageMain.unity.
    /// </summary>
    [DefaultExecutionOrder(-50)]
    public sealed class StageApp : MonoBehaviour
    {
        private StageArgs _args;
        private int _viewportFps;
        private string _awakeMode = "embedded";
        private Win32WindowController _windowController;
        private StageRigLighting _rigLighting;
        private StageWsServer _wsServer;
        private FrameStreamer _frameStreamer;

        // All bindings belong to one model. A candidate cannot mutate the
        // current pose, spring simulation, materials or expression state.
        private sealed class OutfitRig : IDisposable
        {
            public readonly VrmRuntimeLoader Vrm = new VrmRuntimeLoader();
            public readonly YousaPackLoader Pack = new YousaPackLoader();
            public readonly SeatedPoseController Pose = new SeatedPoseController();
            public readonly StageMotionLayer Motion = new StageMotionLayer();
            public readonly PmxArmRig Arms = new PmxArmRig();
            public readonly SemanticExpressionDriver Expression = new SemanticExpressionDriver();
            public readonly StagePhysicsController Physics = new StagePhysicsController();
            public readonly StageMaterialHotTuner Materials = new StageMaterialHotTuner();
            public GameObject Root;
            public Animator Animator;
            public string Stance = "seated";
            public JObject Tuning = new JObject();
            public readonly JObject LightingOverrides = new JObject();

            public void Dispose()
            {
                if (Root != null) Root.SetActive(false);
                Physics.Unbind();
                Materials.Unbind();
                Pack.UnloadCurrent();
                Vrm.UnloadCurrent();
            }
        }

        private OutfitRig _rig = new OutfitRig();
        private string _loadingOutfitId;
        private CancellationTokenSource _loadCts;
        private int _loadGeneration;
        private long _session;
        private Action<JObject, float> _dispatch;
        private bool _isLoadingOutfit;
        private JObject _pendingUserTuning;
        private string _activeOutfitId = string.Empty;
        private float _lastStatsSentTime;

        private void Awake()
        {
            _args = StageArgs.Parse();
            _viewportFps = _args.Fps;

            _windowController = GetComponent<Win32WindowController>();
            if (_windowController == null)
            {
                _windowController = gameObject.AddComponent<Win32WindowController>();
            }
            _windowController.SetConfiguredFps(_args.Fps);

            _rigLighting = new StageRigLighting();
            _rigLighting.Initialize();

            _wsServer = new StageWsServer(_args.Port, _args.Token);
            _dispatch = HandleInboundCommand;
            _wsServer.Start();
            _frameStreamer = new FrameStreamer(
                _rigLighting.MainCamera,
                _wsServer,
                _args.Width,
                _args.Height,
                _args.Fps);

            // Start in Sleep Gate mode until backend sends window_mode="embedded".
            _windowController.SetMode("sleep", false, _rigLighting.MainCamera, _frameStreamer);

            _args.StartWatchdog(() => _windowController.RequestQuit());
        }

        private void Update()
        {
            if (_wsServer == null) return;

            long session = _wsServer.ActiveGeneration;
            if (_session != session)
            {
                _session = session;
                _frameStreamer.SetHoldOutput(true);
                _loadingOutfitId = null;
                ++_loadGeneration;
                _loadCts?.Cancel();
                _isLoadingOutfit = false;
                _pendingUserTuning = null;
                _rig.Motion.Reset();
                _rig.Expression.ResetAttention();
                _rig.Expression.SetPoseFrame(new JObject());
            }
            float deadline = Time.realtimeSinceStartup + .002f;
            for (int i = 0; i < StageCommandQueue<JObject>.FrameBudget; i++)
            {
                try { if (!_wsServer.DispatchNext(session, _dispatch)) break; }
                catch (Exception ex) { Debug.LogWarning($"[StageApp] Invalid command: {ex.GetType().Name}"); }
                if (Time.realtimeSinceStartup >= deadline) break;
            }

            if (_wsServer.IsAuthenticated && Time.unscaledTime - _lastStatsSentTime >= 1.0f)
            {
                _lastStatsSentTime = Time.unscaledTime;
                EmitStats();
            }
        }

        private void LateUpdate()
        {
            bool hasPose = _rig.Expression != null && _rig.Expression.HasActivePoseFrame;
            bool skipHair = _rig.Physics != null && _rig.Physics.IsHairPhysicsActive;
            _rig.Pose?.ApplyBasePose(Time.time, suppressBreath: hasPose, skipStyledHair: skipHair);
            _rig.Expression?.ApplyCurrentFrame(Time.unscaledDeltaTime);
            _rig.Motion.Apply(Time.unscaledDeltaTime, hasPose);
            _rig.Arms.Apply();
            _rig.Physics?.Step(Mathf.Min(Time.unscaledDeltaTime, 1f / 30f));
        }

        private void OnApplicationQuit()
        {
            Shutdown();
        }

        private void OnDestroy()
        {
            Shutdown();
        }

        private void Shutdown()
        {
            _args?.StopWatchdog();

            if (_loadCts != null)
            {
                try { _loadCts.Cancel(); } catch (Exception) { }
                _loadCts.Dispose();
                _loadCts = null;
            }

            _frameStreamer?.Dispose();
            _frameStreamer = null;

            _wsServer?.Dispose();
            _wsServer = null;

            _rig?.Dispose();
            _rig = null;
        }

        private void HandleInboundCommand(JObject cmd, float coalescedBlinkPeak)
        {
            string type = cmd.Value<string>("type");
            if (string.IsNullOrEmpty(type)) return;

            switch (type)
            {
                case "load_outfit":
                    StartLoadOutfit(cmd);
                    break;
                case "unload_outfit":
                    UnloadOutfit();
                    break;
                case "viewport":
                case "set_viewport":
                    ApplyViewport(cmd);
                    break;
                case "wake":
                    SetWindowMode(_awakeMode, false);
                    break;
                case "window_mode":
                    string mode = cmd.Value<string>("mode") ?? "embedded";
                    bool spoutEnabled = cmd.Value<bool?>("spout_enabled") ?? false;
                    SetWindowMode(mode, spoutEnabled);
                    break;
                case "pose":
                case "set_pose":
                case "pose_frame":
                    _rig.Expression.SetPoseFrame(cmd, coalescedBlinkPeak);
                    _rig.Motion.SetPoseMeta(cmd.Value<bool?>("touch_active") ?? false, cmd["gesture_cue"] as JObject,
                        cmd["singing_cue"] as JObject, cmd.Value<bool?>("reduced_motion") ?? false);
                    break;
                case "stage_action":
                    _rig.Motion.TriggerAction(cmd.Value<string>("action"));
                    break;
                case "set_tuning":
                    string target = _isLoadingOutfit ? _loadingOutfitId : _activeOutfitId;
                    if (cmd["outfit_id"] != null && (cmd["outfit_id"].Type != JTokenType.String ||
                        string.IsNullOrEmpty(target) || cmd.Value<string>("outfit_id") != target)) break;
                    JObject tuning = cmd["tuning"] as JObject ?? cmd;
                    if (_isLoadingOutfit)
                    {
                        if (_pendingUserTuning == null)
                        {
                            _pendingUserTuning = new JObject();
                        }
                        foreach (JProperty prop in tuning.Properties())
                        {
                            _pendingUserTuning[prop.Name] = prop.Value?.DeepClone();
                        }
                    }
                    else
                    {
                        ApplyLiveLighting(_rig, tuning, false);
                        ApplyExpressionTuning(tuning);
                        _rig.Physics?.ApplyTuning(tuning);
                    }
                    break;
                case "pointer_3d":
                    _rig.Expression.SetPointer(cmd);
                    break;
                case "sleep":
                case "hide":
                    _rig.Expression.ResetAttention();
                    _rig.Motion.Reset();
                    _windowController.SetMode("sleep", false, _rigLighting.MainCamera, _frameStreamer);
                    break;
                case "inspect_lookdev":
                    HandleInspectLookDev(cmd["arm_rig_probe"] as JObject);
                    break;
                case "lookdev_tune":
                    HandleLookDevTune(cmd);
                    break;
                case "reset_lookdev":
                    HandleLookDevReset();
                    break;
            }
        }

        private void SetWindowMode(string mode, bool spoutEnabled)
        {
            if (mode == "sleep") { _rig.Expression.ResetAttention(); _rig.Motion.Reset(); }
            _windowController.SetMode(mode, spoutEnabled, _rigLighting.MainCamera, _frameStreamer);
            if (!_windowController.IsSleeping)
            {
                _awakeMode = _windowController.CurrentMode;
                ApplyViewportPause();
            }
        }

        private void ApplyViewportPause()
        {
            bool paused = _windowController.IsSleeping || _viewportFps == 0;
            _rigLighting.MainCamera.enabled = !paused;
            _frameStreamer.SetPaused(paused);
        }

        private static int ReadViewportInt(JToken token)
        {
            if (token?.Type != JTokenType.Integer || !int.TryParse(token.ToString(), out int number))
                throw new ArgumentException("Expected integer viewport fields");
            return number;
        }

        private void ApplyViewport(JObject cmd)
        {
            try
            {
                int width = ReadViewportInt(cmd["width"]);
                int height = ReadViewportInt(cmd["height"]);
                int fps = Mathf.Clamp(ReadViewportInt(cmd["fps"]), 0, 120);
                JToken msaa = cmd["msaa"] ?? cmd["msaa_samples"];
                int samples = msaa == null ? (height > 720 ? 4 : 8) : ReadViewportInt(msaa);
                _frameStreamer.Resize(width, height, fps, samples);
                _viewportFps = fps;
                _windowController.SetConfiguredFps(fps == 0 ? 60 : fps);
                ApplyViewportPause();
                // The transport authenticates first. Confirm viewport support to the supervisor
                // before the camera can publish pixels at the negotiated dimensions.
                SendJson(new JObject
                {
                    ["type"] = "ready", ["version"] = "0.1.0",
                    ["capabilities"] = new JArray("vrm0", "vrm1", "liltoon", "ulipsync", "spout", "lookdev", "outfit_ack", "set_viewport"),
                });
            }
            catch (Exception ex)
            {
                Debug.LogWarning($"[StageApp] Viewport failed: {ex.GetType().Name}");
                SendJson(new JObject
                {
                    ["type"] = "viewport_error",
                    ["code"] = "viewport_error",
                    ["message"] = "Unable to apply viewport.",
                    ["width"] = cmd["width"], ["height"] = cmd["height"], ["fps"] = cmd["fps"],
                    ["msaa"] = cmd["msaa"] ?? cmd["msaa_samples"],
                    ["retained"] = new JObject
                    {
                        ["width"] = _frameStreamer.Width, ["height"] = _frameStreamer.Height,
                        ["msaa"] = _frameStreamer.RequestedMsaa,
                    },
                });
            }
        }

        private void UnloadOutfit()
        {
            ++_loadGeneration;
            _loadCts?.Cancel();
            _loadCts?.Dispose();
            _loadCts = null;
            _frameStreamer.SetHoldOutput(true);
            _isLoadingOutfit = false;
            _loadingOutfitId = null;
            _pendingUserTuning = null;
            _activeOutfitId = string.Empty;
            var previous = _rig;
            _rig = new OutfitRig();
            previous.Dispose();
            _rigLighting.ResetFrameDefaults(_frameStreamer, _windowController, _viewportFps);
            SendJson(new JObject { ["type"] = "outfit_unloaded" });
            _ = Resources.UnloadUnusedAssets();
        }

        private async void StartLoadOutfit(JObject cmd)
        {
            long session = _session;
            int gen = ++_loadGeneration;
            string outfitId = cmd["outfit_id"]?.ToString() ?? string.Empty;
            string format = cmd["format"]?.ToString() ?? "vrm";
            string path = cmd["path"]?.ToString() ?? string.Empty;
            bool isPack = string.Equals(format, "yousapack", StringComparison.OrdinalIgnoreCase);

            _frameStreamer.SetHoldOutput(true);
            _isLoadingOutfit = true;
            _loadingOutfitId = outfitId;
            _pendingUserTuning = null;
            _loadCts?.Cancel();
            _loadCts?.Dispose();
            _loadCts = new CancellationTokenSource();
            CancellationToken ct = _loadCts.Token;

            var candidate = new OutfitRig();
            try
            {
                if (string.IsNullOrWhiteSpace(outfitId) || string.IsNullOrWhiteSpace(path) || !File.Exists(path))
                    throw new ArgumentException("Missing outfit or asset");
                if (!isPack && !string.Equals(format, "vrm", StringComparison.OrdinalIgnoreCase))
                    throw new ArgumentException("Unsupported outfit format");

                candidate.Root = isPack ? await candidate.Pack.LoadPackAsync(path, ct) :
                                          await candidate.Vrm.LoadVrmAsync(path, ct);
                if (ct.IsCancellationRequested || gen != _loadGeneration || _wsServer == null) return;
                if (candidate.Root == null) throw new InvalidOperationException("Outfit loader returned no model");

                _wsServer.IfCurrent(session, () =>
                {
                    BindCandidate(candidate, cmd, isPack);
                    var previous = _rig;
                    _rig = candidate;
                    _activeOutfitId = outfitId;
                    candidate = null; // Ownership has transferred to StageApp.
                    SendJson(new JObject
                    {
                        ["type"] = "outfit_loaded", ["outfit_id"] = outfitId, ["format"] = format,
                    });
                    previous.Dispose();
                    _ = Resources.UnloadUnusedAssets();
                });
            }
            catch (Exception ex)
            {
                if (gen != _loadGeneration || ct.IsCancellationRequested) return;
                Debug.LogError($"[StageApp] Outfit load failed: {ex}");
                if (candidate != null)
                    _wsServer?.IfCurrent(session, () => SendError("Failed to load outfit.", outfitId));
            }
            finally
            {
                candidate?.Dispose();
                if (gen == _loadGeneration)
                {
                    _isLoadingOutfit = false;
                    _loadingOutfitId = null;
                    _pendingUserTuning = null;
                    if (_rig?.Root != null)
                        _wsServer?.IfCurrent(session, () => _frameStreamer.SetHoldOutput(false, session));
                }
            }
        }

        private void BindCandidate(OutfitRig candidate, JObject cmd, bool isPack)
        {
            GameObject root = candidate.Root;
            Animator animator = candidate.Animator = root.GetComponentInChildren<Animator>();
            string stance = candidate.Stance = cmd["default_stance"]?.ToString() ?? "seated";
            string bodyType = cmd["body_type"]?.ToString() ?? "standard";
            float armScale = ReadTuningFloat(cmd, "arm_scale", 1f);
            JObject tuning = candidate.Tuning = cmd["outfit_tuning"] as JObject ?? new JObject();
            float armOutward = ReadTuningFloat(tuning, "arm_outward", SeatedPoseController.DefaultArmOutward);
            float hairFluff = ReadTuningFloat(tuning, "hair_fluff", SeatedPoseController.DefaultHairFluff);

            candidate.Materials.Bind(root);
            candidate.Arms.Bind(animator, isPack ? tuning["pmx_arm_rig"] as JObject : null);
            candidate.Pose.Bind(animator, stance, armScale, armOutward, hairFluff, bodyType,
                candidate.Arms, tuning["arm_pose"] as JObject);
            candidate.Motion.Bind(animator, stance);
            candidate.Motion.TouchSettled += elapsed => _wsServer?.IfCurrent(_session, () => SendJson(new JObject {
                ["type"] = "motion_settled", ["outfit_id"] = _activeOutfitId, ["elapsed_ms"] = elapsed,
            }));
            candidate.Expression.Bind(root, cmd["morph_map"] as JObject);
            ApplyExpressionTuning(tuning, candidate.Expression);
            candidate.Pose.ApplyBasePose(Time.time, suppressBreath: false, skipStyledHair: false);
            candidate.Expression.ApplyCurrentFrame(0f);
            candidate.Arms.Apply();
            candidate.Physics.Bind(root, animator, stance, tuning);
            for (int i = 0; i < 3; i++) candidate.Physics.PrewarmStep(1f / 60f);
            if (_pendingUserTuning != null)
            {
                ApplyExpressionTuning(_pendingUserTuning, candidate.Expression);
                candidate.Physics.ApplyTuning(_pendingUserTuning);
            }

            // Camera, lights and post-FX are shared. Apply them last, rolling
            // back to the still-bound rig if any of these operations fail.
            try
            {
                ApplyScene(candidate);
                if (_pendingUserTuning != null) ApplyLiveLighting(candidate, _pendingUserTuning, false);
            }
            catch
            {
                ApplyScene(_rig);
                throw;
            }
        }

        private void ApplyScene(OutfitRig rig)
        {
            _rigLighting.ResetToBaseline();
            _rigLighting.ResetFrameDefaults(_frameStreamer, _windowController, _viewportFps);
            _rigLighting.ApplyTuning(rig.Tuning, _frameStreamer, _windowController, isUserOverride: false);
            if (rig.Root != null) _rigLighting.ApplyAutoFraming(rig.Animator, rig.Root, rig.Tuning);
            if (rig.LightingOverrides.Count != 0)
                _rigLighting.ApplyTuning(rig.LightingOverrides, _frameStreamer, _windowController, true, true);
        }

        private void ApplyLiveLighting(OutfitRig rig, JObject tuning, bool lookDev)
        {
            _rigLighting.ApplyTuning(tuning, _frameStreamer, _windowController, true, lookDev);
            foreach (var prop in tuning.Properties())
                rig.LightingOverrides[prop.Name] = prop.Value?.DeepClone();
        }

        private static float ReadTuningFloat(JObject tuning, string key, float fallback)
        {
            if (tuning == null || tuning[key] == null || tuning[key].Type == JTokenType.Null)
            {
                return fallback;
            }
            try
            {
                float v = tuning[key].Value<float>();
                return float.IsNaN(v) || float.IsInfinity(v) ? fallback : v;
            }
            catch (Exception)
            {
                return fallback;
            }
        }

        private void ApplyExpressionTuning(JObject tuning, SemanticExpressionDriver expression = null)
        {
            expression = expression ?? _rig.Expression;
            if (tuning == null || expression == null) return;
            if (tuning["idle_smile"] != null)
            {
                try { expression.SetIdleSmile(tuning["idle_smile"].Value<float>()); } catch (Exception) { }
            }
            if (tuning["idle_brow_up"] != null)
            {
                try { expression.SetIdleBrowUp(tuning["idle_brow_up"].Value<float>()); } catch (Exception) { }
            }
            if (tuning["idle_eye_open"] != null)
            {
                try { expression.SetIdleEyeOpen(tuning["idle_eye_open"].Value<float>()); } catch (Exception) { }
            }
            if (tuning["idle_eye_relax"] != null)
            {
                expression.SetIdleEyeRelax(ReadTuningFloat(tuning, "idle_eye_relax", 0f));
            }
            if (tuning["head_pitch_bias"] != null)
            {
                try { expression.SetHeadPitchBias(tuning["head_pitch_bias"].Value<float>()); } catch (Exception) { }
            }
            if (tuning["motion_scale"] != null)
            {
                try { expression.SetMotionScale(tuning["motion_scale"].Value<float>()); } catch (Exception) { }
            }
        }

        private void HandleInspectLookDev(JObject armRigProbe)
        {
            if (_isLoadingOutfit)
            {
                SendError("Cannot inspect LookDev while outfit is loading.", _activeOutfitId);
                return;
            }

            var info = new JObject
            {
                ["type"] = "lookdev_info",
                ["outfit_id"] = _activeOutfitId,
                ["materials"] = _rig.Materials != null ? _rig.Materials.BuildMaterialsArray() : new JArray(),
                ["scene"] = _rigLighting != null ? _rigLighting.BuildInspectPayload(_frameStreamer) : new JObject(),
            };
            JObject armMetrics = PmxArmRig.Measure(_rig.Animator,
                armRigProbe ?? _rig.Tuning?["pmx_arm_rig"] as JObject);
            if (armMetrics != null) info["arm_metrics"] = armMetrics;
            info["motion"] = _rig.Motion.Inspect();
            SendJson(info);
        }

        private void HandleLookDevTune(JObject cmd)
        {
            if (_isLoadingOutfit)
            {
                SendError("Cannot apply LookDev tuning while outfit is loading.", _activeOutfitId);
                return;
            }

            if (cmd.Value<bool?>("reset_materials") == true)
            {
                _rig.Materials?.ResetAll();
            }

            if (cmd.Value<bool?>("reset_lighting") == true)
            {
                _rig.LightingOverrides.RemoveAll();
                _rigLighting.ResetToBaseline();
                _rigLighting.ResetFrameDefaults(_frameStreamer, _windowController, _viewportFps);
                _rigLighting.ApplyTuning(_rig.Tuning, _frameStreamer, _windowController, isUserOverride: false);
                if (_rig.Animator != null || _rig.Root != null)
                {
                    _rigLighting.ApplyAutoFraming(_rig.Animator, _rig.Root, _rig.Tuning);
                }
            }

            if (cmd["tuning"] is JObject lookTuning)
            {
                ApplyLiveLighting(_rig, lookTuning, true);
                ApplyExpressionTuning(lookTuning);
                bool poseChanged = _rig.Pose != null && _rig.Pose.ApplyPoseTuning(lookTuning);
                if (lookTuning["stance"] != null && lookTuning["stance"].Type == JTokenType.String)
                {
                    string stance = lookTuning["stance"].Value<string>();
                    if (!string.IsNullOrWhiteSpace(stance))
                    {
                        _rig.Motion.SetSeated(stance != "standing");
                        _rig.Physics?.SetStance(stance);
                    }
                }
                _rig.Physics?.ApplyTuning(lookTuning);

                if (poseChanged)
                {
                    bool hasPose = _rig.Expression != null && _rig.Expression.HasActivePoseFrame;
                    bool skipHair = _rig.Physics != null && _rig.Physics.IsHairPhysicsActive;
                    _rig.Pose?.ApplyBasePose(Time.time, suppressBreath: hasPose, skipStyledHair: skipHair);

                    bool hasExplicitCamPos = lookTuning["cam_pos"] != null && lookTuning["cam_pos"].Type != JTokenType.Null;
                    if (!hasExplicitCamPos && (_rig.Animator != null || _rig.Root != null))
                    {
                        _rigLighting.ApplyAutoFraming(_rig.Animator, _rig.Root, lookTuning);
                    }
                }
            }

            JObject matResult = new JObject
            {
                ["matched_materials"] = 0,
                ["applied_props"] = 0,
                ["warnings"] = new JArray(),
            };
            if (cmd["materials"] != null && cmd["materials"].Type != JTokenType.Null && _rig.Materials != null)
            {
                matResult = _rig.Materials.ApplyMaterialPatches(cmd["materials"]);
            }

            SendJson(new JObject
            {
                ["type"] = "lookdev_applied",
                ["outfit_id"] = _activeOutfitId,
                ["material_result"] = matResult,
            });
        }

        private void HandleLookDevReset()
        {
            if (_isLoadingOutfit)
            {
                SendError("Cannot reset LookDev while outfit is loading.", _activeOutfitId);
                return;
            }

            _rig.Materials?.ResetAll();
            _rig.LightingOverrides.RemoveAll();
            _rigLighting.ResetToBaseline();
            _rigLighting.ResetFrameDefaults(_frameStreamer, _windowController, _viewportFps);
            _rigLighting.ApplyTuning(_rig.Tuning, _frameStreamer, _windowController, isUserOverride: false);

            if (_rig.Expression != null)
            {
                _rig.Expression.SetIdleSmile(0f);
                _rig.Expression.SetIdleBrowUp(0f);
                _rig.Expression.SetIdleEyeOpen(0f);
                _rig.Expression.SetIdleEyeRelax(0f);
                _rig.Expression.SetHeadPitchBias(0f);
                _rig.Expression.SetMotionScale(1.0f);
            }
            ApplyExpressionTuning(_rig.Tuning);

            _rig.Pose?.ResetToLoadedPose();
            _rig.Motion.SetSeated(_rig.Stance != "standing");
            _rig.Physics?.SetStance(_rig.Stance);

            var physicsReset = new JObject
            {
                ["physics_mode"] = _rig.Tuning["physics_mode"]?.DeepClone() ?? "full",
                ["physics_stiffness"] = _rig.Tuning["physics_stiffness"]?.DeepClone() ?? 1.0f,
            };
            _rig.Physics?.ApplyTuning(physicsReset);

            _rig.Pose?.ApplyBasePose(Time.time, suppressBreath: false, skipStyledHair: false);
            _rig.Expression?.ApplyCurrentFrame(0f);
            _rig.Arms.Apply();
            if (_rig.Animator != null || _rig.Root != null)
            {
                _rigLighting.ApplyAutoFraming(_rig.Animator, _rig.Root, _rig.Tuning);
            }

            SendJson(new JObject
            {
                ["type"] = "lookdev_reset",
                ["outfit_id"] = _activeOutfitId,
            });
        }

        private void EmitStats()
        {
            float vramMb = Profiler.GetAllocatedMemoryForGraphicsDriver() / (1024f * 1024f);
            SendJson(new JObject
            {
                ["type"] = "stats",
                ["fps"] = Math.Round(_frameStreamer != null ? _frameStreamer.MeasuredFps : 0f, 1),
                ["mode"] = _windowController != null ? _windowController.CurrentMode : "sleep",
                ["active_outfit_id"] = _activeOutfitId,
                ["msaa"] = _frameStreamer.MsaaSamples,
                ["vram_est_mb"] = Math.Round(vramMb, 1),
            });
        }

        private void SendError(string message, string outfitId = null)
        {
            var obj = new JObject
            {
                ["type"] = "error",
                ["message"] = message ?? "Unknown YousaStage error",
            };
            if (!string.IsNullOrEmpty(outfitId))
            {
                obj["outfit_id"] = outfitId;
            }
            SendJson(obj);
        }

        private void SendJson(JObject obj)
        {
            _wsServer?.SendText(obj.ToString(Formatting.None));
        }
    }
}
