using System;
using System.Collections.Generic;
using Newtonsoft.Json.Linq;
using UniGLTF.SpringBoneJobs.Blittables;
using UnityEngine;
using UniVRM10;
using VRM;

namespace YousaStage.Rig
{
    /// <summary>
    /// Unified runtime physics controller managing Manual VRMSpringBone (.yousapack + VRM 0.x) and UniVRM10 FastSpringBone.
    /// </summary>
    public sealed class StagePhysicsController
    {
        private struct Vrm0SpringEntry
        {
            public VRMSpringBone Component;
            public string Group;
            public float BaseStiffness;
            public float BaseDrag;
            public float BaseGravity;
        }

        private struct Vrm10JointEntry
        {
            public VRM10SpringBoneJoint Joint;
            public float BaseStiffness;
            public float BaseDrag;
            public float BaseGravity;
        }

        private struct LegColliderEntry
        {
            public VRMSpringBoneColliderGroup Group;
            public float[] BaseRadii;
        }

        private struct SkirtLiftEntry
        {
            public Transform Bone;
            public Quaternion OriginalLocalRotation;
            public Quaternion SeatedLocalRotation;
        }

        private readonly List<Vrm0SpringEntry> _vrm0Entries = new List<Vrm0SpringEntry>(8);
        private readonly List<Vrm10JointEntry> _vrm10Joints = new List<Vrm10JointEntry>(64);
        private readonly List<LegColliderEntry> _seatedLegColliders = new List<LegColliderEntry>(4);
        private readonly List<SkirtLiftEntry> _skirtPreLiftEntries = new List<SkirtLiftEntry>(16);

        private Vrm10Instance _vrm10;
        private string _mode = "full";
        private float _stiffnessScale = 1.0f;
        private bool _isSeated = true;
        private bool _hasHairGroup;
        private bool _settleHairOnNextStep;

        public bool IsHairPhysicsActive { get; private set; }

        public void Bind(GameObject rootGo, Animator animator, string stance, JObject outfitTuning)
        {
            Unbind();
            if (rootGo == null) return;

            _isSeated = !string.Equals(stance, "standing", StringComparison.OrdinalIgnoreCase);

            Dictionary<Transform, HumanBodyBones> humanLookup = BuildHumanoidLookup(animator);
            ComputeModelAxes(animator, rootGo.transform, out Vector3 modelForward, out Vector3 modelRight);

            VRMSpringBone[] vrm0Springs = rootGo.GetComponentsInChildren<VRMSpringBone>(true);
            for (int i = 0; i < vrm0Springs.Length; i++)
            {
                VRMSpringBone sb = vrm0Springs[i];
                if (sb == null) continue;

                sb.m_updateType = VRMSpringBone.SpringBoneUpdateType.Manual;
                sb.UseRuntimeScalingSupport = true;

                string group = ClassifySpringGroup(sb, humanLookup);
                if (string.Equals(group, "hair", StringComparison.Ordinal))
                {
                    _hasHairGroup = true;
                }

                _vrm0Entries.Add(new Vrm0SpringEntry
                {
                    Component = sb,
                    Group = group,
                    BaseStiffness = sb.m_stiffnessForce,
                    BaseDrag = sb.m_dragForce,
                    BaseGravity = sb.m_gravityPower,
                });
            }

            VRMSpringBoneColliderGroup[] colliderGroups = rootGo.GetComponentsInChildren<VRMSpringBoneColliderGroup>(true);
            for (int i = 0; i < colliderGroups.Length; i++)
            {
                VRMSpringBoneColliderGroup cg = colliderGroups[i];
                if (cg == null || cg.Colliders == null) continue;
                if (cg.name.IndexOf("SeatedLegCollider", StringComparison.OrdinalIgnoreCase) < 0) continue;

                float[] radii = new float[cg.Colliders.Length];
                for (int c = 0; c < cg.Colliders.Length; c++)
                {
                    radii[c] = cg.Colliders[c] != null ? cg.Colliders[c].Radius : 0f;
                }
                _seatedLegColliders.Add(new LegColliderEntry
                {
                    Group = cg,
                    BaseRadii = radii,
                });
            }

            Transform hips = animator != null && animator.isHuman ? animator.GetBoneTransform(HumanBodyBones.Hips) : null;
            if (hips != null)
            {
                Transform leftThigh = animator.GetBoneTransform(HumanBodyBones.LeftUpperLeg);
                Transform rightThigh = animator.GetBoneTransform(HumanBodyBones.RightUpperLeg);
                Transform knee = animator.GetBoneTransform(HumanBodyBones.LeftLowerLeg);
                bool hasLap = leftThigh != null && rightThigh != null && knee != null;
                Vector3 lapOrigin = hasLap ? (leftThigh.position + rightThigh.position) * 0.5f : hips.position;
                float thighLength = hasLap ? Vector3.Distance(leftThigh.position, knee.position) : 0f;
                var seenSkirtRoots = new HashSet<Transform>();
                for (int i = 0; i < _vrm0Entries.Count; i++)
                {
                    if (!string.Equals(_vrm0Entries[i].Group, "skirt", StringComparison.Ordinal)) continue;
                    List<Transform> roots = _vrm0Entries[i].Component.RootBones;
                    if (roots == null) continue;

                    for (int r = 0; r < roots.Count; r++)
                    {
                        Transform rootBone = roots[r];
                        if (rootBone == null || !seenSkirtRoots.Add(rootBone)) continue;
                        if (_vrm0Entries[i].Component.m_comment == "skirt" && thighLength > 0.02f)
                        {
                            FitFrontPanel(rootBone, lapOrigin, modelForward, modelRight, thighLength);
                        }
                        else TryCacheAndApplyFrontSkirtLift(rootBone, hips, modelForward, modelRight, _isSeated);
                    }
                }
                // Some VRM0 exports retain their weighted skirt bones but omit secondaryAnimation.
                // Only chains attached to the pelvis are clothing. The same names occur on hair and collars.
                // UniVRM creates an empty spring component even when the file lists zero groups.
                bool hasSpringRoots = _vrm0Entries.Exists(entry => entry.Component.RootBones != null
                    && entry.Component.RootBones.Exists(bone => bone != null));
                if (!hasSpringRoots && thighLength > 0.02f && rootGo.GetComponentInChildren<VRMMeta>(true) != null)
                {
                    foreach (Transform bone in hips.GetComponentsInChildren<Transform>(true))
                    {
                        if (!IsSkirtBone(bone) || IsSkirtBone(bone.parent)) continue;
                        Transform anchor = bone.parent;
                        while (anchor != null && !humanLookup.ContainsKey(anchor)) anchor = anchor.parent;
                        if (anchor == hips) FitFrontPanel(bone, lapOrigin, modelForward, modelRight, thighLength, false);
                    }
                }
                if (!_isSeated)
                    foreach (SkirtLiftEntry entry in _skirtPreLiftEntries) entry.Bone.localRotation = entry.OriginalLocalRotation;
            }

            // Snapshot the Option 3A hair C-arc and seated skirt pose into VRMSpringBone's initial rotation map.
            // Use Setup(force: true) rather than ReinitializeRotation(), which in UniVRM 0.129 appends duplicate child joints.
            for (int i = 0; i < _vrm0Entries.Count; i++)
            {
                _vrm0Entries[i].Component.Setup(force: true);
            }

            _vrm10 = rootGo.GetComponentInChildren<Vrm10Instance>(true);
            if (_vrm10 != null)
            {
                _vrm10.UpdateType = Vrm10Instance.UpdateTypes.None;

                VRM10SpringBoneJoint[] joints = _vrm10.GetComponentsInChildren<VRM10SpringBoneJoint>(true);
                for (int i = 0; i < joints.Length; i++)
                {
                    VRM10SpringBoneJoint joint = joints[i];
                    if (joint == null) continue;
                    _vrm10Joints.Add(new Vrm10JointEntry
                    {
                        Joint = joint,
                        BaseStiffness = joint.m_stiffnessForce,
                        BaseDrag = joint.m_dragForce,
                        BaseGravity = joint.m_gravityPower,
                    });
                }

                Vrm10Runtime runtime = _vrm10.Runtime;
                if (runtime?.SpringBone != null)
                {
                    // Ensure FastSpringBoneCombinedBuffer is constructed before SetJointLevel / RestoreInitialTransform.
                    runtime.SpringBone.Process(0f);
                    runtime.SpringBone.SetModelLevel(_vrm10.transform, new BlittableModelLevel(supportsScalingAtRuntime: true));
                    runtime.SpringBone.RestoreInitialTransform();
                }
            }

            ApplyLegColliderRadii(_isSeated);
            _mode = "full";
            _stiffnessScale = 1.0f;
            ApplyTuning(outfitTuning);
        }

        public void ApplyTuning(JObject tuning)
        {
            string previousMode = _mode;
            float previousStiffness = _stiffnessScale;
            if (tuning != null)
            {
                JToken modeToken = tuning["physics_mode"];
                if (modeToken != null && modeToken.Type != JTokenType.Null)
                {
                    string candidate = (modeToken.Value<string>() ?? string.Empty).Trim().ToLowerInvariant();
                    if (candidate == "full" || candidate == "lite" || candidate == "off")
                    {
                        _mode = candidate;
                    }
                }

                if (TryReadFloat(tuning["physics_stiffness"], out float stiffness))
                {
                    _stiffnessScale = Mathf.Clamp(stiffness, 0.20f, 2.00f);
                }
            }

            for (int i = 0; i < _vrm0Entries.Count; i++)
            {
                Vrm0SpringEntry entry = _vrm0Entries[i];
                if (entry.Component == null) continue;

                entry.Component.m_stiffnessForce = entry.BaseStiffness * _stiffnessScale;

                bool lockToRest = _mode == "off" ||
                    (_mode == "lite" && (entry.Group == "sleeve" || entry.Group == "skirt"));
                if (lockToRest && (previousMode != _mode || !Mathf.Approximately(previousStiffness, _stiffnessScale)))
                {
                    entry.Component.Setup(force: false);
                    SettleSeatedSkirt(entry);
                }
            }

            if (_vrm10 != null && _vrm10.Runtime?.SpringBone != null)
            {
                if (_mode == "off")
                {
                    _vrm10.Runtime.SpringBone.RestoreInitialTransform();
                }
                else
                {
                    bool isLite = _mode == "lite";
                    for (int i = 0; i < _vrm10Joints.Count; i++)
                    {
                        Vrm10JointEntry entry = _vrm10Joints[i];
                        if (entry.Joint == null) continue;

                        float effStiffness = isLite
                            ? entry.BaseStiffness * _stiffnessScale * 1.45f
                            : entry.BaseStiffness * _stiffnessScale;
                        float effDrag = isLite
                            ? Mathf.Min(0.95f, entry.BaseDrag + 0.20f)
                            : entry.BaseDrag;
                        float effGravity = isLite
                            ? entry.BaseGravity * 0.5f
                            : entry.BaseGravity;

                        var mutable = new BlittableJointMutable(
                            stiffnessForce: effStiffness,
                            gravityPower: effGravity,
                            gravityDir: entry.Joint.m_gravityDir,
                            dragForce: effDrag,
                            radius: entry.Joint.m_jointRadius,
                            angleLimitType: (float)entry.Joint.m_anglelimitType,
                            angleLimit1: entry.Joint.m_pitch,
                            angleLimit2: entry.Joint.m_yaw,
                            angleLimitOffset: entry.Joint.m_limitSpaceOffset);
                        _vrm10.Runtime.SpringBone.SetJointLevel(entry.Joint.transform, mutable);
                    }
                }
            }

            UpdateHairPhysicsActiveFlag();
        }

        public void SetStance(string stance)
        {
            bool nextSeated = !string.Equals(stance, "standing", StringComparison.OrdinalIgnoreCase);
            bool stanceChanged = nextSeated != _isSeated;
            _isSeated = nextSeated;
            if (stanceChanged && _hasHairGroup && _mode != "off") _settleHairOnNextStep = true;
            ApplyLegColliderRadii(nextSeated);

            for (int i = 0; i < _vrm0Entries.Count; i++)
            {
                Vrm0SpringEntry entry = _vrm0Entries[i];
                if (entry.Component != null && (stanceChanged || entry.Group == "skirt"))
                {
                    // Head and shoulder colliders get their final transforms in LateUpdate.
                    if (_settleHairOnNextStep && entry.Group == "hair") continue;
                    entry.Component.Setup(force: false);
                }
            }

            for (int i = 0; i < _skirtPreLiftEntries.Count; i++)
            {
                SkirtLiftEntry entry = _skirtPreLiftEntries[i];
                if (entry.Bone != null)
                {
                    entry.Bone.localRotation = nextSeated ? entry.SeatedLocalRotation : entry.OriginalLocalRotation;
                }
            }

            for (int i = 0; i < _vrm0Entries.Count; i++)
            {
                if (string.Equals(_vrm0Entries[i].Group, "skirt", StringComparison.Ordinal) && _vrm0Entries[i].Component != null)
                {
                    _vrm0Entries[i].Component.Setup(force: true);
                    if (_mode != "full") SettleSeatedSkirt(_vrm0Entries[i]);
                }
            }
        }

        public void PrewarmStep(float dt)
        {
            Step(dt);
        }

        private void SettleSeatedSkirt(Vrm0SpringEntry entry)
        {
            // Freeze cloth after it has settled over the seated leg colliders.
            if (!_isSeated || entry.Component.m_comment != "skirt") return;
            for (int i = 0; i < 15; i++) entry.Component.ManualUpdate(1f / 60f);
        }

        public void Step(float dt)
        {
            bool settleHair = _settleHairOnNextStep;
            _settleHairOnNextStep = false;
            if (_mode == "off") return;

            float clamped = Mathf.Clamp(dt, 1f / 240f, 1f / 30f);

            for (int i = 0; i < _vrm0Entries.Count; i++)
            {
                Vrm0SpringEntry entry = _vrm0Entries[i];
                if (entry.Component == null) continue;
                if (_mode == "lite" && entry.Group != "hair" && entry.Group != "ribbon")
                {
                    continue;
                }

                if (entry.Component.m_updateType != VRMSpringBone.SpringBoneUpdateType.Manual)
                {
                    entry.Component.m_updateType = VRMSpringBone.SpringBoneUpdateType.Manual;
                }
                if (settleHair && entry.Group == "hair")
                {
                    // Rebase verlet history after facial pose and arm rig evaluation, then
                    // settle long strands against the new colliders before presenting them.
                    entry.Component.Setup(force: false);
                    for (int n = 0; n < 24; n++) entry.Component.ManualUpdate(1f / 30f);
                }
                entry.Component.ManualUpdate(clamped);
            }

            if (_vrm10 != null)
            {
                _vrm10.Runtime?.SpringBone?.Process(clamped);
            }
        }

        public void Unbind()
        {
            _vrm0Entries.Clear();
            _vrm10Joints.Clear();
            _seatedLegColliders.Clear();
            _skirtPreLiftEntries.Clear();
            _vrm10 = null;
            _mode = "full";
            _stiffnessScale = 1.0f;
            _isSeated = true;
            _hasHairGroup = false;
            _settleHairOnNextStep = false;
            IsHairPhysicsActive = false;
        }

        private void UpdateHairPhysicsActiveFlag()
        {
            bool activeMode = _mode == "full" || _mode == "lite";
            bool hasVrm10Springs = _vrm10 != null && _vrm10Joints.Count > 0;
            IsHairPhysicsActive = activeMode && (_hasHairGroup || hasVrm10Springs);
        }

        private void ApplyLegColliderRadii(bool isSeated)
        {
            for (int i = 0; i < _seatedLegColliders.Count; i++)
            {
                LegColliderEntry entry = _seatedLegColliders[i];
                if (entry.Group == null || entry.Group.Colliders == null) continue;
                int count = Mathf.Min(entry.Group.Colliders.Length, entry.BaseRadii.Length);
                for (int c = 0; c < count; c++)
                {
                    if (entry.Group.Colliders[c] != null)
                    {
                        entry.Group.Colliders[c].Radius = isSeated ? entry.BaseRadii[c] : 0f;
                    }
                }
            }
        }

        private static bool IsSkirtBone(Transform bone)
        {
            return bone != null && (bone.name.IndexOf("skirt", StringComparison.OrdinalIgnoreCase) >= 0
                || bone.name.Contains("スカート") || bone.name.Contains("裙"));
        }

        private void FitFrontPanel(Transform root, Vector3 origin, Vector3 forward, Vector3 right, float thigh, bool simulated = true)
        {
            Vector3 offset = root.position - origin;
            if (Mathf.Abs(offset.y) > 0.95f * thigh) return;
            Vector3 radial = Vector3.ProjectOnPlane(offset, Vector3.up);
            float front = Vector3.Dot(radial.normalized, forward);
            float coverage = Mathf.SmoothStep(0f, 1f, simulated ? Mathf.InverseLerp(-0.17f, 0.52f, front)
                : Mathf.InverseLerp(-0.34f, 0.46f, front));
            if (coverage > 0f) FitSkirtToLap(root, origin, forward, right, thigh, coverage, simulated);
        }

        private void FitSkirtToLap(Transform bone, Vector3 origin, Vector3 forward, Vector3 right,
            float thigh, float coverage, bool simulated)
        {
            // PMX skirt panels are vertical chains. Bend at the lap, not at the
            // waistband, then let long hems hang naturally beyond the knee.
            if (bone.childCount != 1) return;
            Transform next = bone.GetChild(0);
            Vector3 segment = next.position - bone.position;
            float length = segment.magnitude;
            if (length < 0.0001f) return;
            Vector3 offset = bone.position - origin;
            float depth = Vector3.Dot(offset, forward) / thigh;
            float maxFlare = simulated ? 0.85f : 0.34f;
            float lateral = Mathf.Clamp(Vector3.Dot(segment / length, right), -maxFlare, maxFlare);
            float sagittalLength = length * Mathf.Sqrt(1f - lateral * lateral);
            float progress = Mathf.Clamp01(depth + sagittalLength / thigh);
            // Springs settle from above. With no simulation the rest pose itself must follow the descending thigh.
            float height = (simulated ? 0.27f - 0.25f * progress : 0.24f - 0.43f * progress) * thigh;
            float down = Mathf.Clamp((height - offset.y) / sagittalLength, -1f, 0.30f);
            if (!simulated)
            {
                float side = Mathf.Abs(Vector3.Dot(offset, right)) / thigh;
                down = Mathf.Lerp(down, -0.94f, Mathf.SmoothStep(0f, 1f, Mathf.InverseLerp(0.43f, 0.76f, side)));
            }
            float beyondKnee = Mathf.SmoothStep(0f, 1f, simulated ? Mathf.InverseLerp(0.86f, 1.13f, depth)
                : Mathf.InverseLerp(0.71f, 1.02f, depth));
            down = Mathf.Lerp(down, -0.97f, beyondKnee);
            float actualUp = segment.y / sagittalLength;
            if (!simulated || actualUp < down || beyondKnee > 0f)
            {
                Vector3 target = (Vector3.up * down + forward * Mathf.Sqrt(1f - down * down)) * sagittalLength
                    + right * (lateral * length);
                Quaternion original = bone.localRotation;
                Quaternion delta = Quaternion.FromToRotation(segment, target);
                bone.rotation = Quaternion.Slerp(Quaternion.identity, delta, coverage) * bone.rotation;
                _skirtPreLiftEntries.Add(new SkirtLiftEntry
                {
                    Bone = bone, OriginalLocalRotation = original, SeatedLocalRotation = bone.localRotation,
                });
            }
            FitSkirtToLap(next, origin, forward, right, thigh, coverage, simulated);
        }

        private void TryCacheAndApplyFrontSkirtLift(
            Transform rootBone,
            Transform hips,
            Vector3 modelForward,
            Vector3 modelRight,
            bool applyNow)
        {
            Vector3 boneOffset = rootBone.position - hips.position;
            Vector3 horiz = new Vector3(boneOffset.x, 0f, boneOffset.z);
            if (horiz.sqrMagnitude <= 1e-6f) return;

            float fwdDot = Vector3.Dot(horiz.normalized, modelForward);
            if (fwdDot <= 0.15f) return;

            float liftDeg = fwdDot > 0.70f ? 20f : 16f;
            Quaternion origLocal = rootBone.localRotation;
            Vector3 segDir = ComputeBoneSegmentDirection(rootBone);

            Quaternion rotPos = Quaternion.AngleAxis(liftDeg, modelRight);
            Quaternion rotNeg = Quaternion.AngleAxis(-liftDeg, modelRight);
            Quaternion chosenDelta = Vector3.Dot(rotPos * segDir, modelForward) >= Vector3.Dot(rotNeg * segDir, modelForward)
                ? rotPos
                : rotNeg;

            rootBone.rotation = chosenDelta * rootBone.rotation;
            Quaternion seatedLocal = rootBone.localRotation;
            if (!applyNow)
            {
                rootBone.localRotation = origLocal;
            }

            _skirtPreLiftEntries.Add(new SkirtLiftEntry
            {
                Bone = rootBone,
                OriginalLocalRotation = origLocal,
                SeatedLocalRotation = seatedLocal,
            });
        }

        private static Vector3 ComputeBoneSegmentDirection(Transform bone)
        {
            for (int i = 0; i < bone.childCount; i++)
            {
                Transform child = bone.GetChild(i);
                if (child == null) continue;
                Vector3 delta = child.position - bone.position;
                if (delta.sqrMagnitude > 1e-6f)
                {
                    return delta.normalized;
                }
            }
            return Vector3.down;
        }

        private static Dictionary<Transform, HumanBodyBones> BuildHumanoidLookup(Animator animator)
        {
            var lookup = new Dictionary<Transform, HumanBodyBones>(64);
            if (animator == null || !animator.isHuman || animator.avatar == null)
            {
                return lookup;
            }

            for (int i = 0; i < (int)HumanBodyBones.LastBone; i++)
            {
                HumanBodyBones boneId = (HumanBodyBones)i;
                Transform tf = animator.GetBoneTransform(boneId);
                if (tf != null && !lookup.ContainsKey(tf))
                {
                    lookup[tf] = boneId;
                }
            }
            return lookup;
        }

        private static string ClassifySpringGroup(VRMSpringBone sb, Dictionary<Transform, HumanBodyBones> humanLookup)
        {
            string comment = (sb.m_comment ?? string.Empty).Trim().ToLowerInvariant();
            if (comment == "hair" || comment == "ribbon" || comment == "sleeve" || comment == "skirt")
            {
                return comment;
            }

            if (!string.IsNullOrEmpty(comment))
            {
                if (comment.Contains("skirt") || comment.Contains("裙")) return "skirt";
                if (comment.Contains("sleeve") || comment.Contains("袖")) return "sleeve";
                if (comment.Contains("ribbon") || comment.Contains("リボン") || comment.Contains("蝴蝶结") || comment.Contains("tie")) return "ribbon";
                if (comment.Contains("hair") || comment.Contains("髪") || comment.Contains("发")) return "hair";
            }

            Transform firstRoot = null;
            if (sb.RootBones != null)
            {
                for (int i = 0; i < sb.RootBones.Count; i++)
                {
                    if (sb.RootBones[i] != null)
                    {
                        firstRoot = sb.RootBones[i];
                        break;
                    }
                }
            }

            if (firstRoot != null && humanLookup.Count > 0)
            {
                string rootLow = firstRoot.name.ToLowerInvariant();
                Transform cur = firstRoot;
                while (cur != null)
                {
                    if (humanLookup.TryGetValue(cur, out HumanBodyBones hb))
                    {
                        switch (hb)
                        {
                            case HumanBodyBones.Head:
                            case HumanBodyBones.Neck:
                                return LooksLikeRibbonName(rootLow) ? "ribbon" : "hair";
                            case HumanBodyBones.UpperChest:
                            case HumanBodyBones.Chest:
                            case HumanBodyBones.Spine:
                                return LooksLikeHairName(rootLow) ? "hair" : "ribbon";
                            case HumanBodyBones.LeftShoulder:
                            case HumanBodyBones.LeftUpperArm:
                            case HumanBodyBones.LeftLowerArm:
                            case HumanBodyBones.LeftHand:
                            case HumanBodyBones.RightShoulder:
                            case HumanBodyBones.RightUpperArm:
                            case HumanBodyBones.RightLowerArm:
                            case HumanBodyBones.RightHand:
                                return "sleeve";
                            case HumanBodyBones.Hips:
                            case HumanBodyBones.LeftUpperLeg:
                            case HumanBodyBones.LeftLowerLeg:
                            case HumanBodyBones.LeftFoot:
                            case HumanBodyBones.LeftToes:
                            case HumanBodyBones.RightUpperLeg:
                            case HumanBodyBones.RightLowerLeg:
                            case HumanBodyBones.RightFoot:
                            case HumanBodyBones.RightToes:
                                return "skirt";
                        }
                    }
                    cur = cur.parent;
                }
            }

            return "hair";
        }

        private static bool LooksLikeRibbonName(string lowerName)
        {
            return lowerName.Contains("ribbon")
                || lowerName.Contains("bow")
                || lowerName.Contains("リボン")
                || lowerName.Contains("蝴蝶结")
                || lowerName.Contains("tie")
                || lowerName.Contains("领")
                || lowerName.Contains("帽")
                || lowerName.Contains("hat");
        }

        private static bool LooksLikeHairName(string lowerName)
        {
            return lowerName.Contains("hair")
                || lowerName.Contains("髪")
                || lowerName.Contains("发")
                || lowerName.Contains("twin")
                || lowerName.Contains("tail")
                || lowerName.Contains("bang");
        }

        private static void ComputeModelAxes(Animator animator, Transform root, out Vector3 modelForward, out Vector3 modelRight)
        {
            modelForward = Vector3.forward;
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
                        modelForward = fwd.normalized;
                        modelRight = ComputeRightFromForward(modelForward);
                        return;
                    }
                }
            }

            if (root != null)
            {
                Vector3 rootFwd = root.forward;
                rootFwd.y = 0f;
                if (rootFwd.sqrMagnitude > 1e-5f)
                {
                    modelForward = rootFwd.normalized;
                    modelRight = ComputeRightFromForward(modelForward);
                    return;
                }
            }

            modelRight = Vector3.right;
        }

        private static Vector3 ComputeRightFromForward(Vector3 modelForward)
        {
            Vector3 right = Vector3.Cross(Vector3.up, modelForward).normalized;
            return right.sqrMagnitude > 1e-4f ? right : Vector3.right;
        }

        private static bool TryReadFloat(JToken token, out float value)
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
    }
}
