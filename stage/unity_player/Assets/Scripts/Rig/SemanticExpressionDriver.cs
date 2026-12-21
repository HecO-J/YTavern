using System;
using System.Collections.Generic;
using Newtonsoft.Json.Linq;
using UnityEngine;
using UniVRM10;
using VRM;

namespace YousaStage.Rig
{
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
            _smoothedBoneAngles.Clear();
            _morphTargets.Clear();
            _currentWeights.Clear();
            _accumulatedWeights.Clear();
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
                        if (!(entries[i] is JArray pair) || pair.Count < 1) continue;
                        string shapeName = pair[0]?.Value<string>();
                        float scale = pair.Count >= 2 ? SafeFloat(pair[1], 1.0f) : 1.0f;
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

            foreach (TargetKey key in _accumulatedWeights.Keys)
            {
                _accumulatedKeys.Add(key);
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

        public void SetPoseFrame(JObject frame)
        {
            if (frame == null) return;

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
            for (int i = 0; i < PoseBoneMap.Length; i++)
            {
                string name = PoseBoneMap[i].Name;
                if (!_bones.TryGetValue(name, out Transform bone) || bone == null) continue;

                Vector3 target = _currentBoneAngles.TryGetValue(name, out Vector3 raw) ? raw : Vector3.zero;
                if (name == "Head")
                {
                    if (_hasPoseFrame)
                    {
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

                bool isEye = name == "LeftEye" || name == "RightEye";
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
                    GetCurrentWeight("blink"),
                    Mathf.Max(GetCurrentWeight("joy_eyes"), GetCurrentWeight("nagomi")));
                effIdleEyeOpen = _idleEyeOpen * Mathf.Clamp01(1f - eyeClose * 1.6f);
            }

            // Each eyelid morph covers the same travel from open to closed. A blink
            // over a smile must use just the travel left by the other channels.
            float blink = Mathf.Clamp01(GetCurrentWeight("blink"));
            float smileEyes = GetCurrentWeight("joy_eyes");
            float suppressRelax = Mathf.Max(smileEyes, Mathf.Max(GetCurrentWeight("eye_open"), GetCurrentWeight("angry")));
            float relaxed = Mathf.Max(GetCurrentWeight("nagomi"), _idleEyeRelax * (1f - Mathf.Clamp01(suppressRelax)));
            float softClose = smileEyes + relaxed;
            float softCloseScale = softClose > 0f ? Mathf.Min(1f, (1f - blink) / softClose) : 1f;
            foreach (var kv in _morphTargets)
            {
                float explicitWeight = _currentWeights.TryGetValue(kv.Key, out float w) ? w : 0f;
                float weight = explicitWeight;
                if (kv.Key == "corner_up") weight = Mathf.Clamp01(effIdle + explicitWeight * (1f - effIdle * 0.65f));
                else if (kv.Key == "brow_up") weight = Mathf.Max(explicitWeight, effIdleBrowUp);
                else if (kv.Key == "eye_open") weight = Mathf.Max(explicitWeight * (1f - blink), effIdleEyeOpen);
                else if (kv.Key == "joy_eyes") weight *= softCloseScale;
                else if (kv.Key == "nagomi") weight = relaxed * softCloseScale;
                if (Mathf.Abs(weight) <= 1e-6f)
                {
                    continue;
                }

                List<MorphTarget> targets = kv.Value;
                for (int i = 0; i < targets.Count; i++)
                {
                    MorphTarget t = targets[i];
                    var key = new TargetKey { Renderer = t.Renderer, BlendShapeIndex = t.BlendShapeIndex };
                    float prev = _accumulatedWeights.TryGetValue(key, out float existing) ? existing : 0f;
                    _accumulatedWeights[key] = prev + (weight * t.Scale * 100f);
                }
            }

            foreach (var kv in _accumulatedWeights)
            {
                if (kv.Key.Renderer != null)
                {
                    kv.Key.Renderer.SetBlendShapeWeight(kv.Key.BlendShapeIndex, Mathf.Clamp(kv.Value, 0f, 100f));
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
