using System;
using System.Collections.Generic;
using Newtonsoft.Json.Linq;
using UnityEngine;
using UniVRM10;
using VRM;

namespace YousaStage.Rig
{
    // One filter per face, advanced once per rendered frame (never once per eye).
    internal sealed class EyeDynamics
    {
        public float Blink, Smile, Relax, Squash, Highlight, Large, Small, Narrow, Dip, Lid;
        private float _opening, _time;

        private static float Follow(float from, float to, float dt, float tau)
        {
            return from + (to - from) * (1f - (float)Math.Exp(-dt / tau));
        }

        public float SoftCloseScale(float relaxed)
        {
            float soft = Smile + relaxed;
            return soft > 0f ? Math.Min(1f, (1f - Blink) / soft) : 1f;
        }

        public void Step(float dt, float blink, float smile, float relax, float down, float focus, float gain)
        {
            _time += dt;
            float previous = Blink;
            Blink = Follow(Blink, blink, dt, blink > Blink ? .014f : .031f);
            // Retain even a single 30 Hz sample at full closure.
            if (blink >= .88f) Blink = blink;
            Smile = Follow(Smile, smile, dt, .052f);
            Relax = Follow(Relax, relax, dt, .066f);
            float mid = 4f * Blink * (1f - Blink);
            _opening = Math.Min(1f, _opening * (float)Math.Exp(-dt / .092f) + Math.Max(0f, previous - Blink) * 1.84f);
            Dip = .57f * Blink * gain;
            Lid = .021f * mid * gain;
            Squash = Follow(Squash, (.084f * mid + .028f * Blink) * gain, dt, .021f);
            Highlight = Follow(Highlight, (.039f * Blink + .010f * down) * gain, dt, .057f);
            Large = Follow(Large, .038f * _opening * (1f - Blink) * gain, dt, .033f);
            float breathe = .5f + .5f * (float)Math.Sin(_time * 1.16f + .41f * Math.Sin(_time * .53f));
            Small = Math.Min(.025f, Follow(Small, (.006f * breathe + .019f * focus) *
                (1f - _opening) * (1f - Blink) * gain, dt, .145f));
            Narrow = Follow(Narrow, .011f * focus * gain, dt, .097f);
        }
    }

    /// <summary>
    /// Applies Layer 2 pose_frame bone rotations (Y(-yaw) Z(tilt) X(nod)) and 17-channel semantic blendshapes.
    /// </summary>
    public sealed class SemanticExpressionDriver
    {
        private static readonly (string Name, HumanBodyBones Bone)[] PoseBoneMap =
        {
            ("Spine", HumanBodyBones.Spine),
            ("Chest", HumanBodyBones.Chest),
            ("Neck", HumanBodyBones.Neck),
            ("Head", HumanBodyBones.Head),
            ("LeftEye", HumanBodyBones.LeftEye),
            ("RightEye", HumanBodyBones.RightEye),
            ("LeftShoulder", HumanBodyBones.LeftShoulder),
            ("RightShoulder", HumanBodyBones.RightShoulder),
        };

        private static readonly (string Channel, string[][] Options)[] Tier3MorphFallbacks =
        {
            ("a", new[] { new[] { "あ" }, new[] { "Fcl_MTH_A" }, new[] { "vrc.v_aa" }, new[] { "jawOpen" }, new[] { "A" }, new[] { "aa" }, new[] { "Mouth_A" } }),
            ("i", new[] { new[] { "い" }, new[] { "Fcl_MTH_I" }, new[] { "vrc.v_ih" }, new[] { "mouthStretchLeft", "mouthStretchRight" }, new[] { "I" }, new[] { "ih" }, new[] { "Mouth_I" } }),
            ("u", new[] { new[] { "う" }, new[] { "Fcl_MTH_U" }, new[] { "vrc.v_ou" }, new[] { "mouthFunnel" }, new[] { "mouthPucker" }, new[] { "U" }, new[] { "ou" }, new[] { "Mouth_U" } }),
            ("e", new[] { new[] { "え" }, new[] { "Fcl_MTH_E" }, new[] { "vrc.v_ee" }, new[] { "E" }, new[] { "ee" }, new[] { "Mouth_E" } }),
            ("o", new[] { new[] { "お" }, new[] { "Fcl_MTH_O" }, new[] { "vrc.v_oh" }, new[] { "O" }, new[] { "oh" }, new[] { "Mouth_O" } }),
            ("iris_squash", new[] { new[] { "瞳縦潰れ" } }),
            ("highlight_down", new[] { new[] { "高光下移" } }),
            ("pupil_large", new[] { new[] { "瞳大" } }),
            ("pupil_small", new[] { new[] { "瞳小" } }),
            ("iris_narrow", new[] { new[] { "瞳細" } }),
            ("lid_left", new[] { new[] { "ウィンク２" } }),
            ("lid_right", new[] { new[] { "ｳｨﾝｸ２右" } }),
            ("blink", new[] { new[] { "まばたき" }, new[] { "Fcl_EYE_Close" }, new[] { "eyeBlinkLeft", "eyeBlinkRight" }, new[] { "vrc.blink_left", "vrc.blink_right" }, new[] { "Blink" }, new[] { "blink" } }),
            ("joy_eyes", new[] { new[] { "笑い" }, new[] { "Fcl_EYE_Joy" }, new[] { "Fcl_ALL_Joy" }, new[] { "eyeSquintLeft", "eyeSquintRight" } }),
            ("nagomi", new[] { new[] { "なごみ" }, new[] { "Fcl_EYE_Fun" }, new[] { "Fcl_ALL_Fun" }, new[] { "Relaxed" } }),
            ("brow_up", new[] { new[] { "上" }, new[] { "Fcl_BRW_Surprised" }, new[] { "Fcl_BRW_Fun" }, new[] { "browInnerUp" } }),
            ("brow_down", new[] { new[] { "下" }, new[] { "Fcl_BRW_Angry" }, new[] { "browDownLeft", "browDownRight" } }),
            ("nikori", new[] { new[] { "にこり" }, new[] { "Fcl_ALL_Fun" }, new[] { "Fcl_EYE_Fun" } }),
            ("komaru", new[] { new[] { "困る" }, new[] { "Fcl_BRW_Sorrow" }, new[] { "Fcl_ALL_Sorrow" }, new[] { "browOuterUpLeft", "browOuterUpRight" } }),
            ("angry", new[] { new[] { "怒り" }, new[] { "Fcl_ALL_Angry" }, new[] { "Fcl_BRW_Angry" } }),
            ("brow_pinch", new[] { new[] { "眉頭" }, new[] { "Fcl_BRW_Angry" }, new[] { "browDownLeft", "browDownRight" } }),
            ("corner_up", new[] { new[] { "口角上げ" }, new[] { "Fcl_MTH_Fun" }, new[] { "mouthSmileLeft", "mouthSmileRight" }, new[] { "mouthSmile" }, new[] { "Fcl_MTH_Joy" } }),
            ("corner_down", new[] { new[] { "口角下げ" }, new[] { "Fcl_MTH_Sorrow" }, new[] { "mouthFrownLeft", "mouthFrownRight" }, new[] { "mouthFrown" }, new[] { "Fcl_MTH_Angry" } }),
            ("mouth_closed", new[] { new[] { "ん" }, new[] { "Fcl_MTH_Close" }, new[] { "vrc.v_sil" }, new[] { "mouthClose" }, new[] { "N" } }),
            ("eye_open", new[] { new[] { "びっくり" }, new[] { "Fcl_EYE_Surprised" }, new[] { "Fcl_ALL_Surprised" }, new[] { "eyeWideLeft", "eyeWideRight" }, new[] { "Surprised" } }),
            ("mouth_wide", new[] { new[] { "口横" }, new[] { "mouthStretchLeft", "mouthStretchRight" }, new[] { "い" } }),
            ("mouth_wa", new[] { new[] { "ワ" }, new[] { "あ1" }, new[] { "Fcl_MTH_Fun" }, new[] { "Fcl_MTH_A" }, new[] { "あ" } }),
        };

        private struct MorphTarget
        {
            public SkinnedMeshRenderer Renderer;
            public int BlendShapeIndex;
            public float Scale;
        }

        private struct TargetKey : IEquatable<TargetKey>
        {
            public SkinnedMeshRenderer Renderer;
            public int BlendShapeIndex;

            public bool Equals(TargetKey other) => ReferenceEquals(Renderer, other.Renderer) && BlendShapeIndex == other.BlendShapeIndex;
            public override bool Equals(object obj) => obj is TargetKey other && Equals(other);
            public override int GetHashCode() => ((Renderer != null ? Renderer.GetHashCode() : 0) * 397) ^ BlendShapeIndex;
        }

        private readonly Dictionary<string, Transform> _bones = new Dictionary<string, Transform>(StringComparer.Ordinal);
        private readonly Dictionary<string, Vector3> _currentBoneAngles = new Dictionary<string, Vector3>(StringComparer.Ordinal);
        private readonly Dictionary<string, Vector3> _smoothedBoneAngles = new Dictionary<string, Vector3>(StringComparer.Ordinal);
        private readonly Dictionary<string, List<MorphTarget>> _morphTargets = new Dictionary<string, List<MorphTarget>>(StringComparer.Ordinal);
        private readonly Dictionary<string, float> _currentWeights = new Dictionary<string, float>(StringComparer.Ordinal);
        private readonly Dictionary<TargetKey, float> _accumulatedWeights = new Dictionary<TargetKey, float>(32);
        private readonly Dictionary<TargetKey, float> _eyeLimits = new Dictionary<TargetKey, float>();
        private readonly HashSet<TargetKey> _lidTargets = new HashSet<TargetKey>();
        private readonly List<TargetKey> _accumulatedKeys = new List<TargetKey>(64);
        private Quaternion _modelBasis = Quaternion.identity;
        private Quaternion _invModelBasis = Quaternion.identity;
        private bool _hasPoseFrame;
        private float _headPitchBiasDeg;
        private float _motionScale = 1.0f;
        private float _idleSmile;
        private float _idleBrowUp;
        private float _idleEyeOpen;
        private float _idleEyeRelax;

        private EyeDynamics _eyes = new EyeDynamics();
        private float _pendingBlinkPeak;
        private bool _yieldPointer, _touch, _reduced;
        private Vector3 _pointer, _pointerEyes, _pointerHead, _headLag, _saccade, _dart;
        private float _pointerUntil, _nextDart, _dartUntil;
        private int _fixation;

        public void ResetAttention()
        {
            _eyes = new EyeDynamics();
            _pendingBlinkPeak = 0f;
            _pointer = _pointerEyes = _pointerHead = _headLag = _saccade = _dart = Vector3.zero;
            _pointerUntil = _nextDart = _dartUntil = 0f;
            _yieldPointer = _touch = _reduced = false;
            _smoothedBoneAngles.Clear();
        }

        public void SetPointer(JObject cmd)
        {
            _pointerUntil = 0f;
            if (_yieldPointer || cmd.Value<bool?>("active") != true || cmd.Value<string>("phase") != "hover") return;
            Vector3 point = new Vector3(SafeFloat(cmd["nx"], 0f), 0f, -SafeFloat(cmd["ny"], 0f));
            float distance = point.magnitude;
            if (distance <= .075f || float.IsInfinity(distance)) return;
            _pointer = point.normalized * Mathf.Clamp01((distance - .075f) / .925f);
            _pointerUntil = Time.unscaledTime + .82f;
        }

        private Vector3 AdvanceEyes(float dt)
        {
            float now = Time.unscaledTime;
            float gain = _reduced ? .35f : 1f;
            Vector3 target = !_yieldPointer && now < _pointerUntil ? _pointer * gain : Vector3.zero;
            _pointerEyes = Vector3.Lerp(_pointerEyes, target, 1f - Mathf.Exp(-dt / (_yieldPointer ? .026f : .085f)));
            _pointerHead = Vector3.Lerp(_pointerHead, _pointerEyes, 1f - Mathf.Exp(-dt / (_yieldPointer ? .036f : .18f)));
            if (now >= _nextDart && _eyes.Blink < .08f)
            {
                float angle = ++_fixation * 2.39996f;
                float size = .35f + .14f * Mathf.Sin(angle * 1.7f);
                _dart = size * new Vector3(Mathf.Cos(angle), 0f, Mathf.Sin(angle));
                _dartUntil = now + .24f + .10f * Mathf.Cos(angle);
                _nextDart = now + 1.38f + .62f * Mathf.Sin(angle * .73f);
            }
            _saccade = Vector3.Lerp(_saccade, now < _dartUntil ? _dart : Vector3.zero,
                1f - Mathf.Exp(-dt / (now < _dartUntil ? .024f : .086f)));
            _currentBoneAngles.TryGetValue("LeftEye", out Vector3 gaze);
            _smoothedBoneAngles.TryGetValue("Head", out Vector3 head);
            _headLag = Vector3.Lerp(_headLag, head, 1f - Mathf.Exp(-dt / .12f));
            Vector3 counter = Vector3.ClampMagnitude(new Vector3(_headLag.x - head.x, 0, _headLag.z - head.z) * .32f, .52f);
            float focus = Mathf.Clamp01(.16f * gaze.magnitude + _pointerEyes.magnitude + GetCurrentWeight("brow_up"));
            float blink = Mathf.Max(_pendingBlinkPeak, GetCurrentWeight("blink"));
            _pendingBlinkPeak = 0f;
            _eyes.Step(dt, Mathf.Clamp01(blink), Mathf.Clamp01(GetCurrentWeight("joy_eyes")),
                Mathf.Clamp01(GetCurrentWeight("nagomi")), Mathf.Clamp01(gaze.z * .25f + _pointerEyes.z), focus, gain);
            if (!_hasPoseFrame || _touch) return Vector3.zero;
            Vector3 offset = (_saccade * (1f - _eyes.Blink) + counter) * gain;
            offset.x += 2.65f * _pointerEyes.x;
            offset.z += 1.8f * _pointerEyes.z + _eyes.Dip;
            return offset;
        }

        public bool HasActivePoseFrame => _hasPoseFrame;

        public void SetIdleSmile(float weight)
        {
            _idleSmile = Mathf.Clamp(weight, 0f, 0.85f);
        }

        public void SetIdleBrowUp(float weight)
        {
            _idleBrowUp = Mathf.Clamp(weight, 0f, 0.5f);
        }

        public void SetIdleEyeOpen(float weight)
        {
            _idleEyeOpen = Mathf.Clamp(weight, 0f, 0.75f);
        }

        public void SetIdleEyeRelax(float weight)
        {
            _idleEyeRelax = Mathf.Clamp(weight, 0f, 0.30f);
        }

        public void SetHeadPitchBias(float deg)
        {
            _headPitchBiasDeg = Mathf.Clamp(deg, -12f, 12f);
        }

        public void SetMotionScale(float scale)
        {
            _motionScale = Mathf.Clamp(scale, 0.2f, 1.5f);
        }

        public void Bind(GameObject vrmRoot, JObject morphMap)
        {
            _bones.Clear();
            _currentBoneAngles.Clear();
            ResetAttention();
            _morphTargets.Clear();
            _currentWeights.Clear();
            _accumulatedWeights.Clear();
            _eyeLimits.Clear();
            _lidTargets.Clear();
            _accumulatedKeys.Clear();
            _modelBasis = Quaternion.identity;
            _invModelBasis = Quaternion.identity;
            _hasPoseFrame = false;
            _headPitchBiasDeg = 0f;
            _motionScale = 1.0f;
            _idleSmile = 0f;
            _idleBrowUp = 0f;
            _idleEyeOpen = 0f;
            _idleEyeRelax = 0f;

            if (vrmRoot == null) return;

            Animator animator = vrmRoot.GetComponentInChildren<Animator>();
            if (animator != null && animator.isHuman)
            {
                for (int i = 0; i < PoseBoneMap.Length; i++)
                {
                    Transform t = animator.GetBoneTransform(PoseBoneMap[i].Bone);
                    if (t != null)
                    {
                        _bones[PoseBoneMap[i].Name] = t;
                    }
                }
            }

            Vector3 modelForward = ComputeModelForward(animator, vrmRoot.transform);
            _modelBasis = Quaternion.LookRotation(modelForward, Vector3.up);
            _invModelBasis = Quaternion.Inverse(_modelBasis);

            var shapeLookup = new Dictionary<string, List<(SkinnedMeshRenderer, int)>>(StringComparer.Ordinal);
            var shapeLookupIgnoreCase = new Dictionary<string, List<(SkinnedMeshRenderer, int)>>(StringComparer.OrdinalIgnoreCase);
            SkinnedMeshRenderer[] renderers = vrmRoot.GetComponentsInChildren<SkinnedMeshRenderer>(true);
            for (int r = 0; r < renderers.Length; r++)
            {
                SkinnedMeshRenderer smr = renderers[r];
                if (smr == null || smr.sharedMesh == null) continue;
                Mesh mesh = smr.sharedMesh;
                int count = mesh.blendShapeCount;
                for (int i = 0; i < count; i++)
                {
                    string shapeName = mesh.GetBlendShapeName(i);
                    if (string.IsNullOrEmpty(shapeName)) continue;

                    if (!shapeLookup.TryGetValue(shapeName, out var exactList))
                    {
                        exactList = new List<(SkinnedMeshRenderer, int)>(2);
                        shapeLookup[shapeName] = exactList;
                    }
                    exactList.Add((smr, i));

                    if (!shapeLookupIgnoreCase.TryGetValue(shapeName, out var ciList))
                    {
                        ciList = new List<(SkinnedMeshRenderer, int)>(2);
                        shapeLookupIgnoreCase[shapeName] = ciList;
                    }
                    ciList.Add((smr, i));
                }
            }

            if (morphMap != null && morphMap.Count > 0)
            {
                foreach (JProperty prop in morphMap.Properties())
                {
                    if (!(prop.Value is JArray entries)) continue;
                    var targets = new List<MorphTarget>(entries.Count);
                    for (int i = 0; i < entries.Count; i++)
                    {
                        if (!(entries[i] is JArray pair) || pair.Count < 1 || pair[0]?.Type != JTokenType.String)
                            continue;
                        if (pair.Count >= 2 && pair[1]?.Type != JTokenType.Float && pair[1]?.Type != JTokenType.Integer)
                            continue;
                        string shapeName = pair[0].Value<string>();
                        float scale = pair.Count >= 2 ? SafeFloat(pair[1], float.NaN) : 1.0f;
                        if (float.IsNaN(scale)) continue;
                        if (string.IsNullOrEmpty(shapeName) || !shapeLookup.TryGetValue(shapeName, out var hits))
                        {
                            continue;
                        }
                        for (int h = 0; h < hits.Count; h++)
                        {
                            targets.Add(new MorphTarget
                            {
                                Renderer = hits[h].Item1,
                                BlendShapeIndex = hits[h].Item2,
                                Scale = scale,
                            });
                        }
                    }
                    RegisterChannelTargets(prop.Name, targets);
                }
            }

            // Tier 1: VRM 0.x BlendShapeAvatar preset bindings.
            BindVrm0PresetsIfMissing(vrmRoot);

            // Tier 2: VRM 1.0 VRM10ObjectExpression preset bindings.
            BindVrm10PresetsIfMissing(vrmRoot);

            // Tier 3: MMD / VRoid / VRChat / ARKit case-insensitive shape fallbacks.
            BindTier3FallbacksIfMissing(shapeLookupIgnoreCase);

            // VRM side presets can also form the main blink. Never cap their
            // accumulated weight by the additive lid travel (zero at closure).
            if (_morphTargets.TryGetValue("blink", out var blinkTargets))
            {
                foreach (var target in blinkTargets)
                {
                    var key = new TargetKey { Renderer = target.Renderer, BlendShapeIndex = target.BlendShapeIndex };
                    _lidTargets.Remove(key);
                }
            }

            foreach (TargetKey key in _accumulatedWeights.Keys)
            {
                _accumulatedKeys.Add(key);
            }
        }

        private static float EyeLimit(string channel, float lid)
        {
            switch (channel)
            {
                case "pupil_small": return .025f;
                case "pupil_large": return .04f;
                case "iris_squash": return .12f;
                case "iris_narrow": return .011f;
                case "highlight_down": return .05f;
                case "lid_left": case "lid_right": return lid;
                default: return 1f;
            }
        }

        private void RegisterChannelTargets(string channel, List<MorphTarget> targets)
        {
            if (string.IsNullOrEmpty(channel) || targets == null || targets.Count == 0) return;

            var deduped = new List<MorphTarget>(targets.Count);
            var seen = new HashSet<TargetKey>();
            for (int i = 0; i < targets.Count; i++)
            {
                MorphTarget t = targets[i];
                if (t.Renderer == null) continue;
                var key = new TargetKey { Renderer = t.Renderer, BlendShapeIndex = t.BlendShapeIndex };
                if (!seen.Add(key)) continue;
                deduped.Add(t);
                _accumulatedWeights[key] = 0f;
                // Bind the strictest limit even when the eye channel is currently silent.
                if (channel == "lid_left" || channel == "lid_right") _lidTargets.Add(key);
                float limit = EyeLimit(channel, 1f);
                if (limit < 1f && (!_eyeLimits.TryGetValue(key, out float old) || limit < old))
                    _eyeLimits[key] = limit;
            }

            if (deduped.Count > 0)
            {
                _morphTargets[channel] = deduped;
            }
        }

        private void BindVrm0PresetsIfMissing(GameObject vrmRoot)
        {
            VRMBlendShapeProxy proxy = vrmRoot.GetComponentInChildren<VRMBlendShapeProxy>(true);
            if (proxy == null || proxy.BlendShapeAvatar == null || proxy.BlendShapeAvatar.Clips == null) return;

            var blinkLeftTargets = new List<MorphTarget>(2);
            var blinkRightTargets = new List<MorphTarget>(2);

            foreach (BlendShapeClip clip in proxy.BlendShapeAvatar.Clips)
            {
                if (clip == null || clip.Values == null || clip.Values.Length == 0) continue;

                if (clip.Preset == BlendShapePreset.Blink_L)
                {
                    CollectVrm0ClipTargets(proxy.transform, clip.Values, blinkLeftTargets);
                    continue;
                }
                if (clip.Preset == BlendShapePreset.Blink_R)
                {
                    CollectVrm0ClipTargets(proxy.transform, clip.Values, blinkRightTargets);
                    continue;
                }

                string channel = MapVrm0PresetToChannel(clip.Preset, clip.BlendShapeName);
                if (string.IsNullOrEmpty(channel) || _morphTargets.ContainsKey(channel)) continue;

                var targets = new List<MorphTarget>(clip.Values.Length);
                CollectVrm0ClipTargets(proxy.transform, clip.Values, targets);
                RegisterChannelTargets(channel, targets);
            }

            if (!_morphTargets.ContainsKey("blink") && (blinkLeftTargets.Count > 0 || blinkRightTargets.Count > 0))
            {
                var combinedBlink = new List<MorphTarget>(blinkLeftTargets.Count + blinkRightTargets.Count);
                combinedBlink.AddRange(blinkLeftTargets);
                combinedBlink.AddRange(blinkRightTargets);
                RegisterChannelTargets("blink", combinedBlink);
            }
        }

        private static void CollectVrm0ClipTargets(Transform root, BlendShapeBinding[] bindings, List<MorphTarget> outTargets)
        {
            for (int i = 0; i < bindings.Length; i++)
            {
                BlendShapeBinding b = bindings[i];
                SkinnedMeshRenderer smr = ResolveRendererByRelativePath(root, b.RelativePath);
                if (smr == null || smr.sharedMesh == null) continue;
                if (b.Index < 0 || b.Index >= smr.sharedMesh.blendShapeCount) continue;

                float scale = Mathf.Clamp01(b.Weight / 100f);
                if (scale <= 1e-4f) continue;

                outTargets.Add(new MorphTarget
                {
                    Renderer = smr,
                    BlendShapeIndex = b.Index,
                    Scale = scale,
                });
            }
        }

        private void BindVrm10PresetsIfMissing(GameObject vrmRoot)
        {
            Vrm10Instance vrm10 = vrmRoot.GetComponentInChildren<Vrm10Instance>(true);
            if (vrm10 == null || vrm10.Vrm == null || vrm10.Vrm.Expression == null) return;

            var blinkLeftTargets = new List<MorphTarget>(2);
            var blinkRightTargets = new List<MorphTarget>(2);

            foreach (var (preset, clip) in vrm10.Vrm.Expression.Clips)
            {
                if (clip == null || clip.MorphTargetBindings == null || clip.MorphTargetBindings.Length == 0) continue;

                if (preset == ExpressionPreset.blinkLeft)
                {
                    CollectVrm10ClipTargets(vrm10.transform, clip.MorphTargetBindings, blinkLeftTargets);
                    continue;
                }
                if (preset == ExpressionPreset.blinkRight)
                {
                    CollectVrm10ClipTargets(vrm10.transform, clip.MorphTargetBindings, blinkRightTargets);
                    continue;
                }

                string channel = MapVrm10PresetToChannel(preset, clip.name);
                if (string.IsNullOrEmpty(channel) || _morphTargets.ContainsKey(channel)) continue;

                var targets = new List<MorphTarget>(clip.MorphTargetBindings.Length);
                CollectVrm10ClipTargets(vrm10.transform, clip.MorphTargetBindings, targets);
                RegisterChannelTargets(channel, targets);
            }

            if (!_morphTargets.ContainsKey("blink") && (blinkLeftTargets.Count > 0 || blinkRightTargets.Count > 0))
            {
                var combinedBlink = new List<MorphTarget>(blinkLeftTargets.Count + blinkRightTargets.Count);
                combinedBlink.AddRange(blinkLeftTargets);
                combinedBlink.AddRange(blinkRightTargets);
                RegisterChannelTargets("blink", combinedBlink);
            }
        }

        private static void CollectVrm10ClipTargets(Transform root, MorphTargetBinding[] bindings, List<MorphTarget> outTargets)
        {
            for (int i = 0; i < bindings.Length; i++)
            {
                MorphTargetBinding b = bindings[i];
                SkinnedMeshRenderer smr = ResolveRendererByRelativePath(root, b.RelativePath);
                if (smr == null || smr.sharedMesh == null) continue;
                if (b.Index < 0 || b.Index >= smr.sharedMesh.blendShapeCount) continue;

                float scale = Mathf.Clamp01(b.Weight);
                if (scale <= 1e-4f) continue;

                outTargets.Add(new MorphTarget
                {
                    Renderer = smr,
                    BlendShapeIndex = b.Index,
                    Scale = scale,
                });
            }
        }

        private void BindTier3FallbacksIfMissing(Dictionary<string, List<(SkinnedMeshRenderer, int)>> shapeLookupIgnoreCase)
        {
            for (int i = 0; i < Tier3MorphFallbacks.Length; i++)
            {
                var (channel, options) = Tier3MorphFallbacks[i];
                if (_morphTargets.ContainsKey(channel)) continue;

                for (int o = 0; o < options.Length; o++)
                {
                    string[] shapeNames = options[o];
                    bool allFound = true;
                    for (int s = 0; s < shapeNames.Length; s++)
                    {
                        if (!shapeLookupIgnoreCase.ContainsKey(shapeNames[s]))
                        {
                            allFound = false;
                            break;
                        }
                    }
                    if (!allFound) continue;

                    var targets = new List<MorphTarget>(shapeNames.Length);
                    for (int s = 0; s < shapeNames.Length; s++)
                    {
                        List<(SkinnedMeshRenderer, int)> hits = shapeLookupIgnoreCase[shapeNames[s]];
                        for (int h = 0; h < hits.Count; h++)
                        {
                            targets.Add(new MorphTarget
                            {
                                Renderer = hits[h].Item1,
                                BlendShapeIndex = hits[h].Item2,
                                Scale = 1.0f,
                            });
                        }
                    }

                    RegisterChannelTargets(channel, targets);
                    if (_morphTargets.ContainsKey(channel)) break;
                }
            }
        }

        private static SkinnedMeshRenderer ResolveRendererByRelativePath(Transform root, string relativePath)
        {
            if (root == null) return null;
            Transform tf = string.IsNullOrEmpty(relativePath) ? root : root.Find(relativePath);
            return tf != null ? tf.GetComponent<SkinnedMeshRenderer>() : null;
        }

        private static string MapVrm0PresetToChannel(BlendShapePreset preset, string clipName)
        {
            switch (preset)
            {
                case BlendShapePreset.A: return "a";
                case BlendShapePreset.I: return "i";
                case BlendShapePreset.U: return "u";
                case BlendShapePreset.E: return "e";
                case BlendShapePreset.O: return "o";
                case BlendShapePreset.Blink: return "blink";
                case BlendShapePreset.Joy: return "joy_eyes";
                case BlendShapePreset.Angry: return "angry";
                case BlendShapePreset.Sorrow: return "komaru";
                case BlendShapePreset.Fun: return "nagomi";
                case BlendShapePreset.Unknown:
                    return MapCustomClipNameToChannel(clipName);
                default:
                    return null;
            }
        }

        private static string MapVrm10PresetToChannel(ExpressionPreset preset, string clipName)
        {
            switch (preset)
            {
                case ExpressionPreset.aa: return "a";
                case ExpressionPreset.ih: return "i";
                case ExpressionPreset.ou: return "u";
                case ExpressionPreset.ee: return "e";
                case ExpressionPreset.oh: return "o";
                case ExpressionPreset.blink: return "blink";
                case ExpressionPreset.happy: return "joy_eyes";
                case ExpressionPreset.angry: return "angry";
                case ExpressionPreset.sad: return "komaru";
                case ExpressionPreset.relaxed: return "nagomi";
                case ExpressionPreset.surprised: return "eye_open";
                case ExpressionPreset.custom:
                    return MapCustomClipNameToChannel(clipName);
                default:
                    return null;
            }
        }

        private static string MapCustomClipNameToChannel(string clipName)
        {
            if (string.IsNullOrWhiteSpace(clipName)) return null;
            string low = clipName.Trim().ToLowerInvariant();
            if (low == "surprised" || low == "びっくり") return "eye_open";
            if (low == "relaxed" || low == "fun") return "nagomi";
            if (low == "happy" || low == "joy") return "joy_eyes";
            if (low == "angry") return "angry";
            if (low == "sad" || low == "sorrow") return "komaru";
            return null;
        }

        public void SetPoseFrame(JObject frame, float coalescedBlinkPeak = 0f)
        {
            if (frame == null) return;

            _pendingBlinkPeak = Mathf.Max(_pendingBlinkPeak, coalescedBlinkPeak);
            _touch = frame.Value<bool?>("touch_active") ?? false;
            _reduced = frame.Value<bool?>("reduced_motion") ?? false;
            _yieldPointer = _touch || frame.Value<string>("state") == "thinking" ||
                frame.Value<string>("attention") == "typing" || frame["singing_cue"] is JObject;
            if (_yieldPointer) _pointerUntil = 0f;
            _currentBoneAngles.Clear();
            if (frame["bones"] is JObject bonesObj)
            {
                _hasPoseFrame = bonesObj.HasValues;
                foreach (JProperty prop in bonesObj.Properties())
                {
                    if (!(prop.Value is JArray arr) || arr.Count < 3) continue;
                    float yaw = SafeFloat(arr[0], 0f);
                    float tilt = SafeFloat(arr[1], 0f);
                    float nod = SafeFloat(arr[2], 0f);
                    _currentBoneAngles[prop.Name] = new Vector3(yaw, tilt, nod);
                }
            }
            else
            {
                _hasPoseFrame = false;
            }

            _currentWeights.Clear();
            if (frame["semantic_weights"] is JObject weightsObj)
            {
                foreach (JProperty prop in weightsObj.Properties())
                {
                    _currentWeights[prop.Name] = SafeFloat(prop.Value, 0f);
                }
            }
        }

        /// <summary>
        /// Must be called AFTER SeatedPoseController.ApplyBasePose(time) in LateUpdate().
        /// Applies rotations in model-world space so VRM0 and 90-deg rolled PMX-FBX skeletons move identically.
        /// </summary>
        public void ApplyCurrentFrame(float deltaTime = 0f)
        {
            Vector3 eyeOffset = AdvanceEyes(Mathf.Clamp(deltaTime, 0f, .1f));
            for (int i = 0; i < PoseBoneMap.Length; i++)
            {
                string name = PoseBoneMap[i].Name;
                if (!_bones.TryGetValue(name, out Transform bone) || bone == null) continue;

                Vector3 target = _currentBoneAngles.TryGetValue(name, out Vector3 raw) ? raw : Vector3.zero;
                bool isEye = name == "LeftEye" || name == "RightEye";
                if (isEye)
                {
                    if (_currentBoneAngles.TryGetValue("LeftEye", out Vector3 shared)) target = shared;
                    target += eyeOffset;
                    target.x = Mathf.Clamp(target.x, -8.5f, 8.5f);
                    target.z = Mathf.Clamp(target.z, -7f, 7f);
                }
                if (name == "Head")
                {
                    if (_hasPoseFrame)
                    {
                        if (!_touch) target += _pointerHead * 1.1f;
                        const float baseChin = -2.3f;
                        target = new Vector3(
                            target.x * _motionScale,
                            target.y * _motionScale,
                            baseChin + (target.z - baseChin) * _motionScale + _headPitchBiasDeg);
                    }
                    else if (Mathf.Abs(_headPitchBiasDeg) > 1e-4f)
                    {
                        target = new Vector3(0f, 0f, -2.3f + _headPitchBiasDeg);
                    }
                }
                else if (name == "Neck" || name == "Spine" || name == "Chest")
                {
                    target *= _motionScale;
                }

                if (deltaTime > 1e-4f && _smoothedBoneAngles.TryGetValue(name, out Vector3 prev))
                {
                    float tau = isEye ? 0.030f : 0.055f;
                    float alpha = 1f - Mathf.Exp(-Mathf.Min(deltaTime, 0.1f) / tau);
                    target = Vector3.Lerp(prev, target, alpha);
                }
                _smoothedBoneAngles[name] = target;

                if (target.sqrMagnitude > 1e-8f)
                {
                    Quaternion worldDelta = _modelBasis * YawTiltNod(target.x, target.y, target.z) * _invModelBasis;
                    bone.rotation = worldDelta * bone.rotation;
                }
            }

            if (_accumulatedWeights.Count == 0) return;

            // Reset all mapped blendshapes to 0 before accumulating active semantic channels.
            for (int i = 0; i < _accumulatedKeys.Count; i++)
            {
                _accumulatedWeights[_accumulatedKeys[i]] = 0f;
            }

            float effIdle = 0f;
            if (_idleSmile > 1e-4f)
            {
                float mouthOpen = Mathf.Max(
                    GetCurrentWeight("a"),
                    Mathf.Max(GetCurrentWeight("o"), Mathf.Max(GetCurrentWeight("e"), GetCurrentWeight("u"))));
                float frown = Mathf.Max(
                    GetCurrentWeight("corner_down"),
                    Mathf.Max(GetCurrentWeight("angry"), GetCurrentWeight("komaru")));
                effIdle = _idleSmile * Mathf.Clamp01(1f - mouthOpen * 0.25f) * Mathf.Clamp01(1f - frown * 1.2f);
            }

            float effIdleBrowUp = 0f;
            if (_idleBrowUp > 1e-4f)
            {
                float browSuppress = Mathf.Max(
                    Mathf.Max(GetCurrentWeight("brow_down"), GetCurrentWeight("angry")),
                    Mathf.Max(GetCurrentWeight("komaru"), GetCurrentWeight("brow_pinch")));
                effIdleBrowUp = _idleBrowUp * Mathf.Clamp01(1f - browSuppress * 1.25f);
            }

            float effIdleEyeOpen = 0f;
            if (_idleEyeOpen > 1e-4f)
            {
                float eyeClose = Mathf.Max(
                    _eyes.Blink, Mathf.Max(_eyes.Smile, _eyes.Relax));
                effIdleEyeOpen = _idleEyeOpen * Mathf.Clamp01(1f - eyeClose * 1.6f);
            }

            // Each eyelid morph covers the same travel from open to closed. A blink
            // over a smile must use just the travel left by the other channels.
            float blink = _eyes.Blink;
            float smileEyes = _eyes.Smile;
            float suppressRelax = Mathf.Max(smileEyes, Mathf.Max(GetCurrentWeight("eye_open"), GetCurrentWeight("angry")));
            float relaxed = Mathf.Max(_eyes.Relax, _idleEyeRelax * (1f - Mathf.Clamp01(suppressRelax)));
            float softCloseScale = _eyes.SoftCloseScale(relaxed);
            float lid = _morphTargets.ContainsKey("lid_left") && _morphTargets.ContainsKey("lid_right")
                ? Mathf.Min(_eyes.Lid, blink) : 0f;
            foreach (var kv in _morphTargets)
            {
                float explicitWeight = _currentWeights.TryGetValue(kv.Key, out float w) ? w : 0f;
                float weight = explicitWeight;
                if (kv.Key == "corner_up") weight = Mathf.Clamp01(effIdle + explicitWeight * (1f - effIdle * 0.65f));
                else if (kv.Key == "brow_up") weight = Mathf.Max(explicitWeight, effIdleBrowUp);
                else if (kv.Key == "eye_open") weight = Mathf.Max(explicitWeight * (1f - blink), effIdleEyeOpen);
                else if (kv.Key == "blink") weight = blink - lid;
                else if (kv.Key == "lid_left") weight = lid * (_fixation % 2 == 0 ? 1f : .42f);
                else if (kv.Key == "lid_right") weight = lid * (_fixation % 2 == 0 ? .42f : 1f);
                else if (kv.Key == "iris_squash") weight = _eyes.Squash;
                else if (kv.Key == "highlight_down") weight = _eyes.Highlight;
                else if (kv.Key == "pupil_large") weight = _eyes.Large;
                else if (kv.Key == "pupil_small") weight = _eyes.Small;
                else if (kv.Key == "iris_narrow") weight = _eyes.Narrow;
                else if (kv.Key == "joy_eyes") weight = smileEyes * softCloseScale;
                else if (kv.Key == "nagomi") weight = relaxed * softCloseScale;
                if (Mathf.Abs(weight) <= 1e-6f)
                {
                    continue;
                }

                float limit = EyeLimit(kv.Key, lid);
                List<MorphTarget> targets = kv.Value;
                for (int i = 0; i < targets.Count; i++)
                {
                    MorphTarget t = targets[i];
                    var key = new TargetKey { Renderer = t.Renderer, BlendShapeIndex = t.BlendShapeIndex };
                    float prev = _accumulatedWeights.TryGetValue(key, out float existing) ? existing : 0f;
                    float contribution = weight * t.Scale;
                    if (limit < 1f) contribution = Mathf.Clamp(contribution, 0f, limit);
                    _accumulatedWeights[key] = prev + contribution * 100f;
                }
            }

            foreach (var kv in _accumulatedWeights)
            {
                if (kv.Key.Renderer != null)
                {
                    float limit = _eyeLimits.TryGetValue(kv.Key, out float cap) ? cap : 1f;
                    if (_lidTargets.Contains(kv.Key)) limit = Mathf.Min(limit, lid);
                    kv.Key.Renderer.SetBlendShapeWeight(kv.Key.BlendShapeIndex, Mathf.Clamp(kv.Value, 0f, limit * 100f));
                }
            }
        }

        /// <summary>
        /// Exact R05 VMC rotation parity with warudo_motion.py:_rotation: Y(-yaw) Z(tilt) X(nod).
        /// </summary>
        public static Quaternion YawTiltNod(float yawDeg, float tiltDeg, float nodDeg)
        {
            float yaw = yawDeg * Mathf.Deg2Rad * 0.5f;
            float tilt = tiltDeg * Mathf.Deg2Rad * 0.5f;
            float nod = nodDeg * Mathf.Deg2Rad * 0.5f;

            float sy = Mathf.Sin(-yaw);
            float cy = Mathf.Cos(yaw);
            float sz = Mathf.Sin(tilt);
            float cz = Mathf.Cos(tilt);
            float sx = Mathf.Sin(nod);
            float cx = Mathf.Cos(nod);

            return new Quaternion(
                cy * cz * sx + sy * sz * cx,
                sy * cz * cx + cy * sz * sx,
                cy * sz * cx - sy * cz * sx,
                cy * cz * cx - sy * sz * sx);
        }

        private float GetCurrentWeight(string channel)
        {
            return _currentWeights.TryGetValue(channel, out float v) ? Mathf.Max(0f, v) : 0f;
        }

        private static Vector3 ComputeModelForward(Animator animator, Transform root)
        {
            if (animator != null && animator.isHuman)
            {
                Transform head = animator.GetBoneTransform(HumanBodyBones.Head);
                Transform leftEye = animator.GetBoneTransform(HumanBodyBones.LeftEye);
                Transform rightEye = animator.GetBoneTransform(HumanBodyBones.RightEye);
                if (head != null && leftEye != null && rightEye != null)
                {
                    Vector3 eyeMid = 0.5f * (leftEye.position + rightEye.position);
                    Vector3 fwd = eyeMid - head.position;
                    fwd.y = 0f;
                    if (fwd.sqrMagnitude > 1e-5f)
                    {
                        return fwd.normalized;
                    }
                }
            }

            if (root != null)
            {
                Vector3 rootFwd = root.forward;
                rootFwd.y = 0f;
                if (rootFwd.sqrMagnitude > 1e-5f)
                {
                    return rootFwd.normalized;
                }
            }

            return Vector3.forward;
        }

        private static float SafeFloat(JToken token, float fallback)
        {
            if (token == null || token.Type == JTokenType.Null) return fallback;
            try
            {
                float v = token.Value<float>();
                return float.IsNaN(v) || float.IsInfinity(v) ? fallback : v;
            }
            catch
            {
                return fallback;
            }
        }
    }
}
