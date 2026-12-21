using System;
using System.Collections.Generic;
using Newtonsoft.Json.Linq;
using UnityEngine;

namespace YousaStage.Rig
{
    /// <summary>
    /// Original procedural seated arm-tuck rest pose with dynamic hips drop and gentle 0.25 Hz chest breathing.
    /// </summary>
    public sealed class SeatedPoseController
    {
        private const float TargetSeatedEyeY = 0.974f;
        private const float BreathFrequencyHz = 0.25f;
        private const float BreathAmplitudeDeg = 0.5f;
        public const float DefaultArmOutward = 0.17f;
        public const float DefaultHairFluff = 0.0f;

        private static readonly string[] SkipHairBoneKeywords =
        {
            "目", "eye", "刘海", "前髪", "前发", "呆毛", "帽", "hat", "耳", "ear",
            "リボン", "ribbon", "蝴蝶结", "领", "tie", "头饰", "发夹", "侧发x"
        };

        private static readonly HumanBodyBones[] ControlledBones =
        {
            HumanBodyBones.Hips,
            HumanBodyBones.Spine,
            HumanBodyBones.Chest,
            HumanBodyBones.Neck,
            HumanBodyBones.Head,
            HumanBodyBones.LeftEye,
            HumanBodyBones.RightEye,
            HumanBodyBones.LeftShoulder,
            HumanBodyBones.RightShoulder,
            HumanBodyBones.LeftUpperArm,
            HumanBodyBones.RightUpperArm,
            HumanBodyBones.LeftLowerArm,
            HumanBodyBones.RightLowerArm,
            HumanBodyBones.LeftHand,
            HumanBodyBones.RightHand,
            HumanBodyBones.LeftUpperLeg,
            HumanBodyBones.RightUpperLeg,
            HumanBodyBones.LeftLowerLeg,
            HumanBodyBones.RightLowerLeg,
            HumanBodyBones.LeftFoot,
            HumanBodyBones.RightFoot,
        };

        private static readonly HumanBodyBones[] FingerBones =
        {
            HumanBodyBones.LeftThumbProximal, HumanBodyBones.LeftThumbIntermediate, HumanBodyBones.LeftThumbDistal,
            HumanBodyBones.LeftIndexProximal, HumanBodyBones.LeftIndexIntermediate, HumanBodyBones.LeftIndexDistal,
            HumanBodyBones.LeftMiddleProximal, HumanBodyBones.LeftMiddleIntermediate, HumanBodyBones.LeftMiddleDistal,
            HumanBodyBones.LeftRingProximal, HumanBodyBones.LeftRingIntermediate, HumanBodyBones.LeftRingDistal,
            HumanBodyBones.LeftLittleProximal, HumanBodyBones.LeftLittleIntermediate, HumanBodyBones.LeftLittleDistal,
            HumanBodyBones.RightThumbProximal, HumanBodyBones.RightThumbIntermediate, HumanBodyBones.RightThumbDistal,
            HumanBodyBones.RightIndexProximal, HumanBodyBones.RightIndexIntermediate, HumanBodyBones.RightIndexDistal,
            HumanBodyBones.RightMiddleProximal, HumanBodyBones.RightMiddleIntermediate, HumanBodyBones.RightMiddleDistal,
            HumanBodyBones.RightRingProximal, HumanBodyBones.RightRingIntermediate, HumanBodyBones.RightRingDistal,
            HumanBodyBones.RightLittleProximal, HumanBodyBones.RightLittleIntermediate, HumanBodyBones.RightLittleDistal,
        };

        private struct CachedBone
        {
            public HumanBodyBones BoneId;
            public Transform Transform;
            public Quaternion SeatedLocalRotation;
        }

        private readonly List<CachedBone> _cachedBones = new List<CachedBone>(64);
        private readonly List<(Transform Transform, Quaternion RestLocalRotation)> _styledHairBones =
            new List<(Transform Transform, Quaternion RestLocalRotation)>(48);
        private readonly Dictionary<Transform, Quaternion> _initialBoneRotations = new Dictionary<Transform, Quaternion>(128);
        private Vector3 _initialHipsLocalPos;
        private Animator _boundAnimator;
        private string _boundStance = "seated";
        private string _initialBoundStance = "seated";
        private float _boundArmScale = 1.0f;
        private float _boundArmOutward = DefaultArmOutward;
        private float _initialBoundArmOutward = DefaultArmOutward;
        private float _boundHairFluff = DefaultHairFluff;
        private float _initialBoundHairFluff = DefaultHairFluff;
        private string _boundBodyType = "standard";
        private PmxArmRig _armRig;
        private Vector3? _seatedForearm;
        private Vector3? _standingForearm;
        private Transform _hips;
        private Transform _chest;
        private Vector3 _seatedHipsLocalPos;
        private Vector3 _chestBreathLocalAxis = Vector3.right;
        private bool _isBound;

        public void Bind(
            Animator animator,
            string stance = "seated",
            float armScale = 1.0f,
            float armOutward = DefaultArmOutward,
            float hairFluff = DefaultHairFluff,
            string bodyType = "standard",
            PmxArmRig armRig = null,
            JObject armPose = null)
        {
            _cachedBones.Clear();
            _styledHairBones.Clear();
            _initialBoneRotations.Clear();
            _initialHipsLocalPos = Vector3.zero;
            _boundAnimator = animator;
            _boundStance = string.IsNullOrWhiteSpace(stance) ? "seated" : stance;
            _initialBoundStance = _boundStance;
            _boundArmScale = armScale;
            _boundArmOutward = armOutward;
            _initialBoundArmOutward = armOutward;
            _boundHairFluff = hairFluff;
            _initialBoundHairFluff = hairFluff;
            _boundBodyType = string.IsNullOrWhiteSpace(bodyType) ? "standard" : bodyType;
            _armRig = armRig != null && armRig.IsBound ? armRig : null;
            _seatedForearm = ReadForearm(armPose?["seated_forearm"]);
            _standingForearm = ReadForearm(armPose?["standing_forearm"]);
            _hips = null;
            _chest = null;
            _isBound = false;

            if (animator == null || !animator.isHuman || animator.avatar == null)
            {
                Debug.LogWarning("[SeatedPoseController] Animator missing or not Humanoid; skipping seated pose bind.");
                return;
            }

            _hips = animator.GetBoneTransform(HumanBodyBones.Hips);
            _chest = animator.GetBoneTransform(HumanBodyBones.Chest);
            if (_hips != null)
            {
                _initialHipsLocalPos = _hips.localPosition;
            }

            SnapshotInitialPoseTransforms(animator);
            ComputeAndCachePose();
        }

        public bool ApplyPoseTuning(JObject tuning)
        {
            if (!_isBound || _boundAnimator == null || tuning == null) return false;

            bool changed = false;
            if (TryReadFloatToken(tuning["arm_outward"], out float newArmOutward))
            {
                _boundArmOutward = newArmOutward;
                changed = true;
            }
            if (TryReadFloatToken(tuning["hair_fluff"], out float newHairFluff))
            {
                _boundHairFluff = newHairFluff;
                changed = true;
            }
            if (tuning["stance"] != null && tuning["stance"].Type == JTokenType.String)
            {
                string reqStance = tuning["stance"].Value<string>();
                if (!string.IsNullOrWhiteSpace(reqStance))
                {
                    _boundStance = reqStance;
                    changed = true;
                }
            }

            if (!changed) return false;

            RestoreInitialPoseTransforms();
            ComputeAndCachePose();
            return true;
        }

        public void ResetToLoadedPose()
        {
            if (!_isBound || _boundAnimator == null) return;
            _boundStance = _initialBoundStance;
            _boundArmOutward = _initialBoundArmOutward;
            _boundHairFluff = _initialBoundHairFluff;
            RestoreInitialPoseTransforms();
            ComputeAndCachePose();
        }

        private void SnapshotInitialPoseTransforms(Animator animator)
        {
            SnapshotBoneSet(animator, ControlledBones);
            SnapshotBoneSet(animator, FingerBones);

            Transform head = animator.GetBoneTransform(HumanBodyBones.Head);
            if (head != null)
            {
                for (int i = 0; i < head.childCount; i++)
                {
                    SnapshotSubtree(head.GetChild(i));
                }
            }
        }

        private void SnapshotBoneSet(Animator animator, HumanBodyBones[] bones)
        {
            for (int i = 0; i < bones.Length; i++)
            {
                Transform t = animator.GetBoneTransform(bones[i]);
                if (t != null && !_initialBoneRotations.ContainsKey(t))
                {
                    _initialBoneRotations[t] = t.localRotation;
                }
            }
        }

        private void SnapshotSubtree(Transform root)
        {
            if (root == null) return;
            if (!_initialBoneRotations.ContainsKey(root))
            {
                _initialBoneRotations[root] = root.localRotation;
            }
            for (int i = 0; i < root.childCount; i++)
            {
                SnapshotSubtree(root.GetChild(i));
            }
        }

        private void RestoreInitialPoseTransforms()
        {
            _armRig?.RestoreBindPose();
            if (_hips != null)
            {
                _hips.localPosition = _initialHipsLocalPos;
            }
            foreach (KeyValuePair<Transform, Quaternion> kv in _initialBoneRotations)
            {
                if (kv.Key != null)
                {
                    kv.Key.localRotation = kv.Value;
                }
            }
        }

        private void ComputeAndCachePose()
        {
            _cachedBones.Clear();
            _styledHairBones.Clear();

            Animator animator = _boundAnimator;
            Transform root = animator.transform;
            Vector3 modelForward = ComputeModelForward(animator, root);
            Vector3 modelRight = Vector3.Cross(Vector3.up, modelForward).normalized;
            if (modelRight.sqrMagnitude < 1e-4f) modelRight = Vector3.right;

            bool isSeated = !string.Equals(_boundStance, "standing", StringComparison.OrdinalIgnoreCase);
            bool isChibi = string.Equals(_boundBodyType, "chibi", StringComparison.OrdinalIgnoreCase);
            float effectiveOutward = Mathf.Clamp(_boundArmOutward, 0.05f, 0.70f);
            if (isChibi)
            {
                effectiveOutward = Mathf.Max(effectiveOutward, 0.44f);
            }

            // Apply initial procedural pose onto the T-pose hierarchy so we can snapshot clean localRotations.
            if (isSeated)
            {
                ApplySeatedTorso(animator, modelRight);
                ApplySeatedLegs(animator, modelForward);
            }
            ApplyRelaxedArms(animator, modelForward, effectiveOutward, isSeated, isChibi,
                isSeated ? _seatedForearm : _standingForearm);
            _armRig?.SetForearmRoll(true, 0f);
            _armRig?.SetForearmRoll(false, 0f);
            if (isSeated)
            {
                RestHandOnLap(animator, true, modelForward, modelRight, _armRig);
                RestHandOnLap(animator, false, modelForward, modelRight, _armRig);
            }
            ApplyGentleFingerCurl(animator);
            ApplyHairRestStyling(animator, modelForward, modelRight, Mathf.Clamp(_boundHairFluff, 0.0f, 2.0f));

            if (_hips != null)
            {
                if (isSeated)
                {
                    float eyeY = EstimateEyeWorldY(animator);
                    float drop = Mathf.Clamp(eyeY - TargetSeatedEyeY, 0.0f, 0.75f);
                    _hips.position -= Vector3.up * drop;
                    _hips.position -= modelForward * 0.095f;
                }
                _seatedHipsLocalPos = _hips.localPosition;
            }

            if (_chest != null)
            {
                _chestBreathLocalAxis = _chest.InverseTransformDirection(modelRight).normalized;
                if (_chestBreathLocalAxis.sqrMagnitude < 1e-4f) _chestBreathLocalAxis = Vector3.right;
            }

            CacheBoneSet(animator, ControlledBones);
            CacheBoneSet(animator, FingerBones);
            _isBound = true;
        }

        private static bool TryReadFloatToken(JToken token, out float value)
        {
            value = 0f;
            if (token == null || token.Type == JTokenType.Null) return false;
            try
            {
                value = token.Value<float>();
                return !float.IsNaN(value) && !float.IsInfinity(value);
            }
            catch
            {
                return false;
            }
        }

        private static Vector3? ReadForearm(JToken token)
        {
            // Direction weights in model space. Negative inward points away from the skirt.
            if (!(token is JArray values) || values.Count != 3
                || !TryReadFloatToken(values[0], out float inward)
                || !TryReadFloatToken(values[1], out float down)
                || !TryReadFloatToken(values[2], out float forward)
                || Mathf.Abs(inward) > 1f || down <= 0f || down > 1f || forward < 0f || forward > 1f)
                return null;

            return new Vector3(inward, down, forward);
        }

        public void ApplyBasePose(float time, bool suppressBreath = false, bool skipStyledHair = false)
        {
            if (!_isBound) return;

            if (_hips != null)
            {
                _hips.localPosition = _seatedHipsLocalPos;
            }

            for (int i = 0; i < _cachedBones.Count; i++)
            {
                CachedBone entry = _cachedBones[i];
                if (entry.Transform != null)
                {
                    entry.Transform.localRotation = entry.SeatedLocalRotation;
                }
            }

            if (!skipStyledHair)
            {
                for (int i = 0; i < _styledHairBones.Count; i++)
                {
                    var entry = _styledHairBones[i];
                    if (entry.Transform != null)
                    {
                        entry.Transform.localRotation = entry.RestLocalRotation;
                    }
                }
            }

            if (_chest != null && !suppressBreath)
            {
                float breathDeg = Mathf.Sin(time * Mathf.PI * 2.0f * BreathFrequencyHz) * BreathAmplitudeDeg;
                _chest.localRotation = _chest.localRotation * Quaternion.AngleAxis(breathDeg, _chestBreathLocalAxis);
            }
        }

        private void ApplyHairRestStyling(Animator animator, Vector3 modelForward, Vector3 modelRight, float hairFluff)
        {
            if (hairFluff <= 0.001f) return;

            Transform head = animator.GetBoneTransform(HumanBodyBones.Head);
            if (head == null) return;

            var humanTransforms = new HashSet<Transform>();
            for (int i = 0; i < HumanTrait.BoneCount; i++)
            {
                Transform ht = animator.GetBoneTransform((HumanBodyBones)i);
                if (ht != null) humanTransforms.Add(ht);
            }

            for (int i = 0; i < head.childCount; i++)
            {
                Transform bone = head.GetChild(i);
                if (bone == null || humanTransforms.Contains(bone) || bone.childCount == 0) continue;
                if (ShouldSkipHairBone(bone.name)) continue;

                Transform child = FindFirstDownwardChild(bone);
                if (child == null) continue;

                Vector3 rel = bone.position - head.position;
                Vector3 horiz = new Vector3(rel.x, 0f, rel.z);
                float horizLen = horiz.magnitude;
                if (horizLen < 0.035f) continue;

                Vector3 radialOut = horiz / horizLen;
                float fwdDot = Vector3.Dot(radialOut, modelForward);
                float lateralWeight = Mathf.Abs(Vector3.Dot(radialOut, modelRight));

                Vector3 curDir = (child.position - bone.position).normalized;
                if (curDir.sqrMagnitude < 1e-5f) continue;

                if (fwdDot > 0.10f && fwdDot < 0.78f && lateralWeight > 0.45f)
                {
                    float outSin = Mathf.Sin(0.5f * hairFluff * Mathf.Deg2Rad);
                    float backSin = Mathf.Sin(1.0f * hairFluff * Mathf.Deg2Rad);
                    Vector3 targetDir = (curDir + radialOut * outSin - modelForward * backSin).normalized;
                    bone.rotation = Quaternion.FromToRotation(curDir, targetDir) * bone.rotation;
                    _styledHairBones.Add((bone, bone.localRotation));

                    Transform grandChild = FindFirstDownwardChild(child);
                    Vector3 childRefDir = grandChild != null
                        ? (grandChild.position - child.position).normalized
                        : (child.position - bone.position).normalized;
                    if (RotateBoneTowardInward(child, childRefDir, -radialOut, 6.5f * hairFluff))
                    {
                        _styledHairBones.Add((child, child.localRotation));
                    }

                    if (grandChild != null)
                    {
                        Transform greatGrandChild = FindFirstDownwardChild(grandChild);
                        Vector3 gcRefDir = greatGrandChild != null
                            ? (greatGrandChild.position - grandChild.position).normalized
                            : (grandChild.position - child.position).normalized;
                        if (RotateBoneTowardInward(grandChild, gcRefDir, -radialOut, 5.5f * hairFluff))
                        {
                            _styledHairBones.Add((grandChild, grandChild.localRotation));
                        }
                    }
                }
                else if (fwdDot <= 0.25f)
                {
                    float fwdWrapDeg = (lateralWeight > 0.70f && fwdDot > -0.45f) ? 3.5f * hairFluff : 0f;
                    if (fwdWrapDeg > 0.01f)
                    {
                        Vector3 targetDir = (curDir + modelForward * Mathf.Sin(fwdWrapDeg * Mathf.Deg2Rad)).normalized;
                        bone.rotation = Quaternion.FromToRotation(curDir, targetDir) * bone.rotation;
                        _styledHairBones.Add((bone, bone.localRotation));
                    }

                    Transform grandChild = FindFirstDownwardChild(child);
                    Vector3 childRefDir = grandChild != null
                        ? (grandChild.position - child.position).normalized
                        : (child.position - bone.position).normalized;
                    float tuckDeg = (7.5f + 4.5f * lateralWeight) * hairFluff;
                    if (RotateBoneTowardInward(child, childRefDir, -radialOut, tuckDeg))
                    {
                        _styledHairBones.Add((child, child.localRotation));
                    }

                    if (grandChild != null)
                    {
                        Transform greatGrandChild = FindFirstDownwardChild(grandChild);
                        Vector3 gcRefDir = greatGrandChild != null
                            ? (greatGrandChild.position - grandChild.position).normalized
                            : (grandChild.position - child.position).normalized;
                        float tipTuckDeg = (5.5f + 3.0f * lateralWeight) * hairFluff;
                        if (RotateBoneTowardInward(grandChild, gcRefDir, -radialOut, tipTuckDeg))
                        {
                            _styledHairBones.Add((grandChild, grandChild.localRotation));
                        }
                    }
                }
            }
        }

        private static bool RotateBoneTowardInward(Transform boneTransform, Vector3 refDir, Vector3 inwardDir, float degrees)
        {
            if (boneTransform == null || refDir.sqrMagnitude < 1e-5f || inwardDir.sqrMagnitude < 1e-5f || Mathf.Abs(degrees) <= 1e-4f)
            {
                return false;
            }
            Vector3 axis = Vector3.Cross(refDir.normalized, inwardDir.normalized);
            if (axis.sqrMagnitude < 1e-6f)
            {
                return false;
            }
            boneTransform.rotation = Quaternion.AngleAxis(degrees, axis.normalized) * boneTransform.rotation;
            return true;
        }

        private static bool ShouldSkipHairBone(string boneName)
        {
            if (string.IsNullOrEmpty(boneName)) return true;
            string low = boneName.ToLowerInvariant();
            for (int i = 0; i < SkipHairBoneKeywords.Length; i++)
            {
                if (low.Contains(SkipHairBoneKeywords[i])) return true;
            }
            return false;
        }

        private static Transform FindFirstDownwardChild(Transform bone)
        {
            for (int i = 0; i < bone.childCount; i++)
            {
                Transform c = bone.GetChild(i);
                if (c != null && c.position.y < bone.position.y - 0.012f)
                {
                    return c;
                }
            }
            return null;
        }

        private void CacheBoneSet(Animator animator, HumanBodyBones[] bones)
        {
            for (int i = 0; i < bones.Length; i++)
            {
                Transform t = animator.GetBoneTransform(bones[i]);
                if (t == null) continue;
                _cachedBones.Add(new CachedBone
                {
                    BoneId = bones[i],
                    Transform = t,
                    SeatedLocalRotation = t.localRotation,
                });
            }
        }

        private static Vector3 ComputeModelForward(Animator animator, Transform root)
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

            Vector3 rootFwd = root.forward;
            rootFwd.y = 0f;
            return rootFwd.sqrMagnitude > 1e-5f ? rootFwd.normalized : Vector3.forward;
        }

        private static float EstimateEyeWorldY(Animator animator)
        {
            Transform leftEye = animator.GetBoneTransform(HumanBodyBones.LeftEye);
            Transform rightEye = animator.GetBoneTransform(HumanBodyBones.RightEye);
            if (leftEye != null && rightEye != null)
            {
                return 0.5f * (leftEye.position.y + rightEye.position.y);
            }
            Transform head = animator.GetBoneTransform(HumanBodyBones.Head);
            if (head != null)
            {
                return head.position.y + 0.054f;
            }
            return 1.34f;
        }

        private static void ApplySeatedTorso(Animator animator, Vector3 modelRight)
        {
            Transform hips = animator.GetBoneTransform(HumanBodyBones.Hips);
            Transform spine = animator.GetBoneTransform(HumanBodyBones.Spine);
            Transform chest = animator.GetBoneTransform(HumanBodyBones.Chest);

            if (hips != null)
            {
                hips.rotation = Quaternion.AngleAxis(-2.0f, modelRight) * hips.rotation;
            }
            if (spine != null)
            {
                spine.rotation = Quaternion.AngleAxis(1.5f, modelRight) * spine.rotation;
            }
            if (chest != null)
            {
                chest.rotation = Quaternion.AngleAxis(1.0f, modelRight) * chest.rotation;
            }
        }

        private static void ApplySeatedLegs(Animator animator, Vector3 modelForward)
        {
            AimLegChain(
                animator.GetBoneTransform(HumanBodyBones.LeftUpperLeg),
                animator.GetBoneTransform(HumanBodyBones.LeftLowerLeg),
                animator.GetBoneTransform(HumanBodyBones.LeftFoot),
                modelForward);
            AimLegChain(
                animator.GetBoneTransform(HumanBodyBones.RightUpperLeg),
                animator.GetBoneTransform(HumanBodyBones.RightLowerLeg),
                animator.GetBoneTransform(HumanBodyBones.RightFoot),
                modelForward);
        }

        private static void AimLegChain(Transform upperLeg, Transform lowerLeg, Transform foot, Vector3 modelForward)
        {
            if (upperLeg == null || lowerLeg == null) return;

            Vector3 legOut = Vector3.zero;
            Transform hips = upperLeg.parent;
            if (hips != null)
            {
                Vector3 fromHips = upperLeg.position - hips.position;
                fromHips.y = 0f;
                if (fromHips.sqrMagnitude > 1e-5f) legOut = fromHips.normalized;
            }

            Vector3 currentThighDir = (lowerLeg.position - upperLeg.position).normalized;
            if (currentThighDir.sqrMagnitude > 1e-5f)
            {
                Vector3 targetThighDir = (modelForward * 0.94f + Vector3.down * 0.36f + legOut * 0.06f).normalized;
                upperLeg.rotation = Quaternion.FromToRotation(currentThighDir, targetThighDir) * upperLeg.rotation;
            }

            if (foot != null)
            {
                Vector3 currentShinDir = (foot.position - lowerLeg.position).normalized;
                if (currentShinDir.sqrMagnitude > 1e-5f)
                {
                    Vector3 targetShinDir = (Vector3.down * 0.98f - modelForward * 0.14f).normalized;
                    lowerLeg.rotation = Quaternion.FromToRotation(currentShinDir, targetShinDir) * lowerLeg.rotation;
                }
            }
        }

        private static void ApplyRelaxedArms(Animator animator, Vector3 modelForward, float armOutward, bool isSeated,
            bool isChibi, Vector3? forearm)
        {
            AimArmChain(
                animator.GetBoneTransform(HumanBodyBones.LeftShoulder),
                animator.GetBoneTransform(HumanBodyBones.LeftUpperArm),
                animator.GetBoneTransform(HumanBodyBones.LeftLowerArm),
                animator.GetBoneTransform(HumanBodyBones.LeftHand),
                modelForward,
                armOutward,
                isSeated,
                isChibi,
                forearm);
            AimArmChain(
                animator.GetBoneTransform(HumanBodyBones.RightShoulder),
                animator.GetBoneTransform(HumanBodyBones.RightUpperArm),
                animator.GetBoneTransform(HumanBodyBones.RightLowerArm),
                animator.GetBoneTransform(HumanBodyBones.RightHand),
                modelForward,
                armOutward,
                isSeated,
                isChibi,
                forearm);
        }

        private static void AimArmChain(
            Transform shoulder,
            Transform upperArm,
            Transform lowerArm,
            Transform hand,
            Vector3 modelForward,
            float armOutward,
            bool isSeated,
            bool isChibi,
            Vector3? forearm)
        {
            if (upperArm == null || lowerArm == null) return;

            Vector3 armOut = (lowerArm.position - upperArm.position);
            armOut.y = 0f;
            armOut = armOut.sqrMagnitude > 1e-5f ? armOut.normalized : Vector3.right;

            if (shoulder != null)
            {
                Vector3 shAxis = Vector3.Cross(armOut, Vector3.down).normalized;
                if (shAxis.sqrMagnitude > 1e-5f)
                {
                    shoulder.rotation = Quaternion.AngleAxis(3.0f, shAxis) * shoulder.rotation;
                }
            }

            float spreadT = Mathf.InverseLerp(DefaultArmOutward, 0.40f, armOutward);
            Vector3 currentUpperDir = (lowerArm.position - upperArm.position).normalized;
            if (currentUpperDir.sqrMagnitude > 1e-5f)
            {
                float outward = armOutward;
                float downY = Mathf.Lerp(0.94f, 0.88f, spreadT);
                float fwdZ = Mathf.Lerp(0.12f, 0.08f, spreadT);
                Vector3 targetUpperDir = (Vector3.down * downY + armOut * outward + modelForward * fwdZ).normalized;
                upperArm.rotation = Quaternion.FromToRotation(currentUpperDir, targetUpperDir) * upperArm.rotation;
            }

            if (hand != null)
            {
                Vector3 currentLowerDir = (hand.position - lowerArm.position).normalized;
                if (currentLowerDir.sqrMagnitude > 1e-5f)
                {
                    float lowerInward = isChibi ? 0.16f : Mathf.Lerp(0.36f, 0.22f, spreadT);
                    Vector3 targetLowerDir = isSeated
                        ? (Vector3.down * 0.36f + modelForward * 0.80f - armOut * lowerInward).normalized
                        : (Vector3.down * 0.90f + modelForward * 0.35f - armOut * 0.08f).normalized;
                    if (forearm.HasValue)
                    {
                        Vector3 shape = forearm.Value;
                        targetLowerDir = (Vector3.down * shape.y + modelForward * shape.z - armOut * shape.x).normalized;
                    }
                    lowerArm.rotation = Quaternion.FromToRotation(currentLowerDir, targetLowerDir) * lowerArm.rotation;
                }
            }
        }

        private static Vector3 PalmNormal(Animator animator, bool left)
        {
            Transform hand = animator.GetBoneTransform(left ? HumanBodyBones.LeftHand : HumanBodyBones.RightHand);
            Transform index = animator.GetBoneTransform(left ? HumanBodyBones.LeftIndexProximal : HumanBodyBones.RightIndexProximal);
            Transform little = animator.GetBoneTransform(left ? HumanBodyBones.LeftLittleProximal : HumanBodyBones.RightLittleProximal);
            if (hand == null || index == null || little == null) return Vector3.zero;
            Vector3 fingers = (index.position + little.position) * 0.5f - hand.position;
            Vector3 normal = Vector3.Cross(index.position - little.position, fingers);
            return left ? normal.normalized : -normal.normalized;
        }

        private static void RestHandOnLap(Animator animator, bool left, Vector3 forward, Vector3 right, PmxArmRig armRig)
        {
            Transform hand = animator.GetBoneTransform(left ? HumanBodyBones.LeftHand : HumanBodyBones.RightHand);
            Transform middle = animator.GetBoneTransform(left ? HumanBodyBones.LeftMiddleProximal : HumanBodyBones.RightMiddleProximal);
            Transform elbow = animator.GetBoneTransform(left ? HumanBodyBones.LeftLowerArm : HumanBodyBones.RightLowerArm);
            Vector3 palm = PalmNormal(animator, left);
            if (middle == null || elbow == null || palm.sqrMagnitude < 0.5f) return;
            Vector3 fingers = middle.position - hand.position;
            if (fingers.sqrMagnitude < 1e-6f) return;
            Vector3 inward = left ? right : -right;
            Vector3 aim = ((hand.position - elbow.position).normalized + forward * 0.35f + inward * 0.15f).normalized;
            Quaternion basis = Quaternion.LookRotation(fingers, -palm);
            Quaternion target = Quaternion.LookRotation(aim, Vector3.up - inward * 0.22f);
            // Share forearm roll between the wrist and elbow, without moving the wrist.
            Vector3 forearm = (hand.position - elbow.position).normalized;
            float roll = Vector3.SignedAngle(Vector3.ProjectOnPlane(-palm, forearm),
                Vector3.ProjectOnPlane(target * Vector3.up, forearm), forearm);
            float totalRoll = Mathf.Clamp(roll * 0.55f, -45f, 45f);
            Transform twistBone = armRig?.GetForearmTwist(left);
            float elbowRoll = twistBone != null ? totalRoll * 0.4f : totalRoll;
            Quaternion twist = Quaternion.AngleAxis(elbowRoll, forearm);
            elbow.rotation = twist * elbow.rotation;
            Quaternion pendingTwist = Quaternion.identity;
            if (twistBone != null)
            {
                float remainingRoll = totalRoll - elbowRoll;
                armRig.SetForearmRoll(left, remainingRoll);
                pendingTwist = Quaternion.AngleAxis(remainingRoll, (hand.position - twistBone.position).normalized);
            }
            Quaternion correction = target * Quaternion.Inverse(pendingTwist * twist * basis);
            Quaternion limited = Quaternion.RotateTowards(Quaternion.identity, correction, 48f);
            hand.rotation = Quaternion.Inverse(pendingTwist) * limited * pendingTwist * hand.rotation;
        }

        private static void ApplyGentleFingerCurl(Animator animator)
        {
            HumanBodyBones[] starts =
            {
                HumanBodyBones.LeftIndexProximal, HumanBodyBones.LeftMiddleProximal,
                HumanBodyBones.LeftRingProximal, HumanBodyBones.LeftLittleProximal,
                HumanBodyBones.RightIndexProximal, HumanBodyBones.RightMiddleProximal,
                HumanBodyBones.RightRingProximal, HumanBodyBones.RightLittleProximal,
            };

            HumanBodyBones[] middles =
            {
                HumanBodyBones.LeftIndexIntermediate, HumanBodyBones.LeftMiddleIntermediate,
                HumanBodyBones.LeftRingIntermediate, HumanBodyBones.LeftLittleIntermediate,
                HumanBodyBones.RightIndexIntermediate, HumanBodyBones.RightMiddleIntermediate,
                HumanBodyBones.RightRingIntermediate, HumanBodyBones.RightLittleIntermediate,
            };

            HumanBodyBones[] distals =
            {
                HumanBodyBones.LeftIndexDistal, HumanBodyBones.LeftMiddleDistal,
                HumanBodyBones.LeftRingDistal, HumanBodyBones.LeftLittleDistal,
                HumanBodyBones.RightIndexDistal, HumanBodyBones.RightMiddleDistal,
                HumanBodyBones.RightRingDistal, HumanBodyBones.RightLittleDistal,
            };

            Vector3 leftPalm = PalmNormal(animator, true);
            Vector3 rightPalm = PalmNormal(animator, false);
            for (int i = 0; i < starts.Length; i++)
            {
                Transform prox = animator.GetBoneTransform(starts[i]);
                Transform mid = animator.GetBoneTransform(middles[i]);
                Transform dist = animator.GetBoneTransform(distals[i]);
                if (prox == null || mid == null) continue;

                Vector3 fingerDir = (mid.position - prox.position).normalized;
                Vector3 palmDown = i < 4 ? leftPalm : rightPalm;
                Vector3 curlAxis = Vector3.Cross(fingerDir, palmDown).normalized;
                if (curlAxis.sqrMagnitude < 1e-5f) continue;

                float curl = 7f + 2f * (i % 4);
                prox.rotation = Quaternion.AngleAxis(curl, curlAxis) * prox.rotation;
                mid.rotation = Quaternion.AngleAxis(curl + 2f, curlAxis) * mid.rotation;
                if (dist != null)
                {
                    dist.rotation = Quaternion.AngleAxis(curl * 0.65f, curlAxis) * dist.rotation;
                }
            }
        }
    }
}
