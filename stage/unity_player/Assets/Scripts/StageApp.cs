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
        private VrmRuntimeLoader _vrmLoader;
        private YousaPackLoader _packLoader;
        private SeatedPoseController _poseController;
        private readonly StageMotionLayer _motionLayer = new StageMotionLayer();
        private readonly PmxArmRig _pmxArmRig = new PmxArmRig();
        private SemanticExpressionDriver _expressionDriver;
        private StagePhysicsController _physicsController;
        private StageMaterialHotTuner _materialHotTuner;

        private CancellationTokenSource _loadCts;
        private int _loadGeneration;
        private bool _isLoadingOutfit;
        private JObject _pendingUserTuning;
        private string _activeOutfitId = string.Empty;
        private GameObject _activeRootGo;
        private Animator _activeAnimator;
        private string _loadedStance = "seated";
        private JObject _loadedOutfitTuning = new JObject();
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

            _vrmLoader = new VrmRuntimeLoader();
            _packLoader = new YousaPackLoader();
            _poseController = new SeatedPoseController();
            _expressionDriver = new SemanticExpressionDriver();
            _physicsController = new StagePhysicsController();
            _materialHotTuner = new StageMaterialHotTuner();

            _wsServer = new StageWsServer(_args.Port, _args.Token);
            _wsServer.Start();
            _motionLayer.TouchSettled += elapsed => SendJson(new JObject {
                ["type"] = "motion_settled", ["outfit_id"] = _activeOutfitId, ["elapsed_ms"] = elapsed,
            });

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

            while (_wsServer.InboundCommands.TryDequeue(out string rawJson))
            {
                HandleInboundCommand(rawJson);
            }

            if (_wsServer.IsAuthenticated && Time.unscaledTime - _lastStatsSentTime >= 1.0f)
            {
                _lastStatsSentTime = Time.unscaledTime;
                EmitStats();
            }
        }

        private void LateUpdate()
        {
            bool hasPose = _expressionDriver != null && _expressionDriver.HasActivePoseFrame;
            bool skipHair = _physicsController != null && _physicsController.IsHairPhysicsActive;
            _poseController?.ApplyBasePose(Time.time, suppressBreath: hasPose, skipStyledHair: skipHair);
            _expressionDriver?.ApplyCurrentFrame(Time.unscaledDeltaTime);
            _motionLayer.Apply(Time.unscaledDeltaTime, hasPose);
            _pmxArmRig.Apply();
            _physicsController?.Step(Mathf.Min(Time.unscaledDeltaTime, 1f / 30f));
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

            _materialHotTuner?.Unbind();
            _activeRootGo = null;
            _activeAnimator = null;
            _physicsController?.Unbind();
            _vrmLoader?.UnloadCurrent();
            _packLoader?.UnloadCurrent();
        }

        private void HandleInboundCommand(string rawJson)
        {
            JObject cmd;
            try
            {
                cmd = JObject.Parse(rawJson);
            }
            catch (Exception ex)
            {
                SendError($"Invalid JSON command: {ex.Message}");
                return;
            }

            string type = cmd.Value<string>("type");
            if (string.IsNullOrEmpty(type)) return;

            switch (type)
            {
                case "load_outfit":
                    StartLoadOutfit(cmd);
                    break;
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
                case "set_pose":
                case "pose_frame":
                    _expressionDriver.SetPoseFrame(cmd);
                    _motionLayer.SetPoseMeta(cmd.Value<bool?>("touch_active") ?? false, cmd["gesture_cue"] as JObject);
                    break;
                case "stage_action":
                    _motionLayer.TriggerAction(cmd.Value<string>("action"));
                    break;
                case "set_tuning":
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
                        _rigLighting.ApplyTuning(tuning, _frameStreamer, _windowController, isUserOverride: true);
                        ApplyExpressionTuning(tuning);
                        _physicsController?.ApplyTuning(tuning);
                    }
                    break;
                case "pointer_3d":
                    // Accepted cleanly in M1; M2 desktop pet / gaze hooks will consume nx/ny/phase/active.
                    break;
                case "sleep":
                case "hide":
                    _motionLayer.Reset();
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
            if (mode == "sleep") _motionLayer.Reset();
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
                    ["capabilities"] = new JArray("vrm0", "vrm1", "liltoon", "ulipsync", "spout", "lookdev", "set_viewport"),
                });
            }
            catch (Exception ex)
            {
                SendError("Invalid viewport: " + ex.Message);
            }
        }

        private async void StartLoadOutfit(JObject cmd)
        {
            int gen = ++_loadGeneration;
            _isLoadingOutfit = true;
            _pendingUserTuning = null;
            _loadCts?.Cancel();
            _loadCts?.Dispose();
            _loadCts = new CancellationTokenSource();
            CancellationToken ct = _loadCts.Token;

            string outfitId = cmd.Value<string>("outfit_id") ?? string.Empty;
            string format = cmd.Value<string>("format") ?? "vrm";
            string path = cmd.Value<string>("path") ?? string.Empty;
            string bodyType = cmd.Value<string>("body_type") ?? "standard";
            string stance = cmd.Value<string>("default_stance") ?? "seated";
            float armScale = cmd.Value<float?>("arm_scale") ?? 1.0f;
            JObject morphMap = cmd["morph_map"] as JObject;
            JObject outfitTuning = cmd["outfit_tuning"] as JObject;

            bool isPack = string.Equals(format, "yousapack", StringComparison.OrdinalIgnoreCase);
            bool isVrm = string.Equals(format, "vrm", StringComparison.OrdinalIgnoreCase);
            if (!isPack && !isVrm)
            {
                _isLoadingOutfit = false;
                SendError($"Unsupported outfit format '{format}' for outfit '{outfitId}'.", outfitId);
                return;
            }

            if (string.IsNullOrWhiteSpace(path) || !File.Exists(path))
            {
                _isLoadingOutfit = false;
                SendError($"Outfit asset not found: {path}", outfitId);
                return;
            }

            try
            {
                GameObject rootGo = isPack
                    ? await _packLoader.LoadPackAsync(path, ct)
                    : await _vrmLoader.LoadVrmAsync(path, ct);

                if (rootGo == null || ct.IsCancellationRequested || gen != _loadGeneration)
                {
                    if (rootGo != null && gen != _loadGeneration)
                    {
                        Destroy(rootGo);
                    }
                    if (gen == _loadGeneration)
                    {
                        _isLoadingOutfit = false;
                        _pendingUserTuning = null;
                    }
                    return;
                }

                _frameStreamer?.SetHoldOutput(true);
                try
                {
                    if (isPack)
                    {
                        _vrmLoader.UnloadCurrent();
                    }
                    else
                    {
                        _packLoader.UnloadCurrent();
                    }

                    _physicsController.Unbind();
                    _materialHotTuner?.Unbind();
                    _activeOutfitId = outfitId;
                    _activeRootGo = rootGo;
                    _loadedStance = stance;
                    _loadedOutfitTuning = outfitTuning != null ? (JObject)outfitTuning.DeepClone() : new JObject();
                    _materialHotTuner?.Bind(rootGo);
                    _rigLighting.ResetToBaseline();
                    _rigLighting.ResetFrameDefaults(_frameStreamer, _windowController, _viewportFps);
                    _rigLighting.ApplyTuning(outfitTuning, _frameStreamer, _windowController, isUserOverride: false);

                    Animator animator = rootGo.GetComponentInChildren<Animator>();
                    _activeAnimator = animator;
                    float armOutward = ReadTuningFloat(outfitTuning, "arm_outward", SeatedPoseController.DefaultArmOutward);
                    float hairFluff = ReadTuningFloat(outfitTuning, "hair_fluff", SeatedPoseController.DefaultHairFluff);

                    _pmxArmRig.Bind(animator, isPack ? outfitTuning?["pmx_arm_rig"] as JObject : null);
                    _poseController.Bind(animator, stance, armScale, armOutward, hairFluff, bodyType,
                        _pmxArmRig, outfitTuning?["arm_pose"] as JObject);
                    _motionLayer.Bind(animator, stance);
                    _expressionDriver.Bind(rootGo, morphMap);
                    ApplyExpressionTuning(outfitTuning);

                    _poseController.ApplyBasePose(Time.time, suppressBreath: false, skipStyledHair: false);
                    _expressionDriver.ApplyCurrentFrame(0f);
                    _pmxArmRig.Apply();

                    _physicsController.Bind(rootGo, animator, stance, outfitTuning);
                    for (int i = 0; i < 3; i++)
                    {
                        _physicsController.PrewarmStep(1f / 60f);
                    }

                    _rigLighting.ApplyAutoFraming(animator, rootGo, outfitTuning);

                    _isLoadingOutfit = false;
                    if (_pendingUserTuning != null)
                    {
                        _rigLighting.ApplyTuning(_pendingUserTuning, _frameStreamer, _windowController, isUserOverride: true);
                        ApplyExpressionTuning(_pendingUserTuning);
                        _physicsController.ApplyTuning(_pendingUserTuning);
                        _pendingUserTuning = null;
                    }
                }
                finally
                {
                    _frameStreamer?.SetHoldOutput(false);
                }

                SendJson(new JObject
                {
                    ["type"] = "outfit_loaded",
                    ["outfit_id"] = outfitId,
                    ["format"] = format,
                });

                _ = Resources.UnloadUnusedAssets();
            }
            catch (Exception ex)
            {
                if (gen == _loadGeneration)
                {
                    _isLoadingOutfit = false;
                    _pendingUserTuning = null;
                    Debug.LogError($"[StageApp] Failed to load outfit '{outfitId}': {ex}");
                    SendError($"Failed to load outfit '{outfitId}': {ex.Message}", outfitId);
                }
            }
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

        private void ApplyExpressionTuning(JObject tuning)
        {
            if (tuning == null || _expressionDriver == null) return;
            if (tuning["idle_smile"] != null)
            {
                try { _expressionDriver.SetIdleSmile(tuning["idle_smile"].Value<float>()); } catch (Exception) { }
            }
            if (tuning["idle_brow_up"] != null)
            {
                try { _expressionDriver.SetIdleBrowUp(tuning["idle_brow_up"].Value<float>()); } catch (Exception) { }
            }
            if (tuning["idle_eye_open"] != null)
            {
                try { _expressionDriver.SetIdleEyeOpen(tuning["idle_eye_open"].Value<float>()); } catch (Exception) { }
            }
            if (tuning["idle_eye_relax"] != null)
            {
                _expressionDriver.SetIdleEyeRelax(ReadTuningFloat(tuning, "idle_eye_relax", 0f));
            }
            if (tuning["head_pitch_bias"] != null)
            {
                try { _expressionDriver.SetHeadPitchBias(tuning["head_pitch_bias"].Value<float>()); } catch (Exception) { }
            }
            if (tuning["motion_scale"] != null)
            {
                try { _expressionDriver.SetMotionScale(tuning["motion_scale"].Value<float>()); } catch (Exception) { }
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
                ["materials"] = _materialHotTuner != null ? _materialHotTuner.BuildMaterialsArray() : new JArray(),
                ["scene"] = _rigLighting != null ? _rigLighting.BuildInspectPayload(_frameStreamer) : new JObject(),
            };
            JObject armMetrics = PmxArmRig.Measure(_activeAnimator,
                armRigProbe ?? _loadedOutfitTuning?["pmx_arm_rig"] as JObject);
            if (armMetrics != null) info["arm_metrics"] = armMetrics;
            info["motion"] = _motionLayer.Inspect();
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
                _materialHotTuner?.ResetAll();
            }

            if (cmd.Value<bool?>("reset_lighting") == true)
            {
                _rigLighting.ResetToBaseline();
                _rigLighting.ResetFrameDefaults(_frameStreamer, _windowController, _viewportFps);
                _rigLighting.ApplyTuning(_loadedOutfitTuning, _frameStreamer, _windowController, isUserOverride: false);
                if (_activeAnimator != null || _activeRootGo != null)
                {
                    _rigLighting.ApplyAutoFraming(_activeAnimator, _activeRootGo, _loadedOutfitTuning);
                }
            }

            if (cmd["tuning"] is JObject lookTuning)
            {
                _rigLighting.ApplyTuning(lookTuning, _frameStreamer, _windowController, isUserOverride: true, allowFramingOverride: true);
                ApplyExpressionTuning(lookTuning);
                bool poseChanged = _poseController != null && _poseController.ApplyPoseTuning(lookTuning);
                if (lookTuning["stance"] != null && lookTuning["stance"].Type == JTokenType.String)
                {
                    _physicsController?.SetStance(lookTuning["stance"].Value<string>());
                }
                _physicsController?.ApplyTuning(lookTuning);

                if (poseChanged)
                {
                    bool hasPose = _expressionDriver != null && _expressionDriver.HasActivePoseFrame;
                    bool skipHair = _physicsController != null && _physicsController.IsHairPhysicsActive;
                    _poseController?.ApplyBasePose(Time.time, suppressBreath: hasPose, skipStyledHair: skipHair);

                    bool hasExplicitCamPos = lookTuning["cam_pos"] != null && lookTuning["cam_pos"].Type != JTokenType.Null;
                    if (!hasExplicitCamPos && (_activeAnimator != null || _activeRootGo != null))
                    {
                        _rigLighting.ApplyAutoFraming(_activeAnimator, _activeRootGo, lookTuning);
                    }
                }
            }

            JObject matResult = new JObject
            {
                ["matched_materials"] = 0,
                ["applied_props"] = 0,
                ["warnings"] = new JArray(),
            };
            if (cmd["materials"] != null && cmd["materials"].Type != JTokenType.Null && _materialHotTuner != null)
            {
                matResult = _materialHotTuner.ApplyMaterialPatches(cmd["materials"]);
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

            _materialHotTuner?.ResetAll();
            _rigLighting.ResetToBaseline();
            _rigLighting.ResetFrameDefaults(_frameStreamer, _windowController, _viewportFps);
            _rigLighting.ApplyTuning(_loadedOutfitTuning, _frameStreamer, _windowController, isUserOverride: false);

            if (_expressionDriver != null)
            {
                _expressionDriver.SetIdleSmile(0f);
                _expressionDriver.SetIdleBrowUp(0f);
                _expressionDriver.SetIdleEyeOpen(0f);
                _expressionDriver.SetIdleEyeRelax(0f);
                _expressionDriver.SetHeadPitchBias(0f);
                _expressionDriver.SetMotionScale(1.0f);
            }
            ApplyExpressionTuning(_loadedOutfitTuning);

            _poseController?.ResetToLoadedPose();
            _physicsController?.SetStance(_loadedStance);

            var physicsReset = new JObject
            {
                ["physics_mode"] = _loadedOutfitTuning["physics_mode"]?.DeepClone() ?? "full",
                ["physics_stiffness"] = _loadedOutfitTuning["physics_stiffness"]?.DeepClone() ?? 1.0f,
            };
            _physicsController?.ApplyTuning(physicsReset);

            _poseController?.ApplyBasePose(Time.time, suppressBreath: false, skipStyledHair: false);
            _expressionDriver?.ApplyCurrentFrame(0f);
            _pmxArmRig.Apply();
            if (_activeAnimator != null || _activeRootGo != null)
            {
                _rigLighting.ApplyAutoFraming(_activeAnimator, _activeRootGo, _loadedOutfitTuning);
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
