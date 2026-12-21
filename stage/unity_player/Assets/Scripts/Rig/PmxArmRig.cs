using System;
using System.Collections.Generic;
using Newtonsoft.Json.Linq;
using UnityEngine;

namespace YousaStage.Rig
{
    /// <summary>Evaluates the authored PMX arm guides on a procedural Humanoid pose.</summary>
    public sealed class PmxArmRig
    {
        private sealed class Guide
        {
            public Transform Bone;
            public Transform Tip;
            public Transform Goal;
        }

        private sealed class AppendRotation
        {
            public Transform Bone;
            public Transform Source;
            public Quaternion SourceRest;
            public float Factor;
        }

        private readonly List<Guide> _guides = new List<Guide>();
        private readonly List<AppendRotation> _append = new List<AppendRotation>();
        private readonly Dictionary<Transform, Quaternion> _rest = new Dictionary<Transform, Quaternion>();
        private readonly Transform[] _forearmTwists = new Transform[2];
        private readonly Transform[] _hands = new Transform[2];
        private readonly float[] _forearmRolls = new float[2];

        public void Bind(Animator animator, JObject data)
        {
            _guides.Clear();
            _append.Clear();
            _rest.Clear();
            Array.Clear(_forearmRolls, 0, _forearmRolls.Length);
            Array.Clear(_forearmTwists, 0, _forearmTwists.Length);
            Array.Clear(_hands, 0, _hands.Length);
            if (!TryResolveGuides(animator, data, _guides, out var bones)) return;

            foreach (Guide guide in _guides)
                _rest[guide.Bone] = guide.Bone.localRotation;

            if (data["helpers"] is JArray helpers)
            {
                foreach (JObject helper in helpers.Children<JObject>())
                {
                    Transform bone = Find(bones, helper["bone"]);
                    if (bone == null) continue;
                    if (helper["append_rotation"] is JObject append)
                    {
                        Transform source = Find(bones, append["source"]);
                        if (source != null && source.parent != null && source != bone
                            && TryReadFactor(append["factor"], out float factor))
                        {
                            _rest[bone] = bone.localRotation;
                            _append.Add(new AppendRotation
                            {
                                Bone = bone, Source = source, SourceRest = source.localRotation, Factor = factor,
                            });
                        }
                    }
                    BindForearmTwist(animator, bone, 0, "左手捩", HumanBodyBones.LeftHand);
                    BindForearmTwist(animator, bone, 1, "右手捩", HumanBodyBones.RightHand);
                }
            }
        }

        public bool IsBound => _guides.Count > 0;

        public Transform GetForearmTwist(bool left) => _forearmTwists[left ? 0 : 1];

        public void SetForearmRoll(bool left, float degrees) => _forearmRolls[left ? 0 : 1] = degrees;

        public void RestoreBindPose()
        {
            foreach (var entry in _rest)
                entry.Key.localRotation = entry.Value;
        }

        public void Apply()
        {
            if (!IsBound) return;
            RestoreBindPose();
            for (int i = 0; i < _forearmTwists.Length; i++)
            {
                Transform bone = _forearmTwists[i];
                if (bone == null) continue;
                Vector3 axis = _hands[i].position - bone.position;
                if (axis.sqrMagnitude > 1e-8f)
                    bone.rotation = Quaternion.AngleAxis(_forearmRolls[i], axis.normalized) * bone.rotation;
            }

            foreach (AppendRotation append in _append)
            {
                // Convert the source's bind-relative motion through its current parent frame.
                Quaternion sourceBind = append.Source.parent.rotation * append.SourceRest;
                Quaternion worldDelta = append.Source.rotation * Quaternion.Inverse(sourceBind);
                append.Bone.rotation = Quaternion.SlerpUnclamped(Quaternion.identity, worldDelta, append.Factor)
                    * append.Bone.rotation;
            }

            // PMX order puts the clavicle guides before the upper-arm guides. Each is a
            // one-link IK chain and rotates the original bind tip to its current goal.
            foreach (Guide guide in _guides)
            {
                Vector3 tip = guide.Tip.position - guide.Bone.position;
                Vector3 goal = guide.Goal.position - guide.Bone.position;
                if (tip.sqrMagnitude > 1e-8f && goal.sqrMagnitude > 1e-8f)
                    guide.Bone.rotation = Quaternion.FromToRotation(tip, goal) * guide.Bone.rotation;
            }
        }

        // Read-only probes can inspect an older bundle with the same authored bone names.
        public static JObject Measure(Animator animator, JObject data)
        {
            var guides = new List<Guide>();
            if (!TryResolveGuides(animator, data, guides, out _)) return null;

            var errors = new JObject();
            foreach (Guide guide in guides)
            {
                Vector3 tip = guide.Tip.position - guide.Bone.position;
                Vector3 goal = guide.Goal.position - guide.Bone.position;
                errors[guide.Bone.name] = new JObject
                {
                    ["cm"] = Vector3.Distance(guide.Tip.position, guide.Goal.position) * 100f,
                    ["degrees"] = Vector3.Angle(tip, goal),
                };
            }

            Transform left = animator.GetBoneTransform(HumanBodyBones.LeftUpperArm);
            Transform right = animator.GetBoneTransform(HumanBodyBones.RightUpperArm);
            Vector3 leftward = Vector3.ProjectOnPlane(left.position - right.position, Vector3.up).normalized;
            return new JObject
            {
                ["guides"] = errors,
                ["left"] = MeasureArm(animator, true, leftward),
                ["right"] = MeasureArm(animator, false, -leftward),
            };
        }

        private static JObject MeasureArm(Animator animator, bool left, Vector3 outward)
        {
            Vector3 upper = animator.GetBoneTransform(left ? HumanBodyBones.LeftUpperArm : HumanBodyBones.RightUpperArm).position;
            Vector3 elbow = animator.GetBoneTransform(left ? HumanBodyBones.LeftLowerArm : HumanBodyBones.RightLowerArm).position;
            Vector3 hand = animator.GetBoneTransform(left ? HumanBodyBones.LeftHand : HumanBodyBones.RightHand).position;
            return new JObject
            {
                ["elbow_outward_cm"] = Vector3.Dot(elbow - upper, outward) * 100f,
                ["elbow_bend_deg"] = Vector3.Angle(elbow - upper, hand - elbow),
            };
        }

        private void BindForearmTwist(Animator animator, Transform bone, int side, string name, HumanBodyBones role)
        {
            if (bone.name != name) return;
            Transform hand = animator.GetBoneTransform(role);
            if (hand == null || hand.parent != bone) return;
            _hands[side] = hand;
            _forearmTwists[side] = bone;
            _rest[bone] = bone.localRotation;
        }

        private static bool TryResolveGuides(Animator animator, JObject data, List<Guide> guides,
            out Dictionary<string, Transform> bones)
        {
            bones = null;
            if (animator == null || !animator.isHuman || data?["version"]?.Type != JTokenType.Integer
                || data.Value<int>("version") != 1 || !(data["guides"] is JArray rows)) return false;

            bones = new Dictionary<string, Transform>(StringComparer.Ordinal);
            foreach (Transform bone in animator.GetComponentsInChildren<Transform>(true))
            {
                if (!bones.ContainsKey(bone.name)) bones.Add(bone.name, bone);
            }
            foreach (JObject row in rows.Children<JObject>())
            {
                Transform bone = Find(bones, row["bone"]);
                Transform tip = Find(bones, row["tip"]);
                Transform goal = Find(bones, row["goal"]);
                if (bone != null && tip != null && goal != null && tip.parent == bone && !goal.IsChildOf(bone))
                    guides.Add(new Guide { Bone = bone, Tip = tip, Goal = goal });
            }
            return guides.Count > 0;
        }

        private static Transform Find(Dictionary<string, Transform> bones, JToken token) =>
            token?.Type == JTokenType.String && bones.TryGetValue(token.Value<string>(), out Transform bone) ? bone : null;

        private static bool TryReadFactor(JToken token, out float factor)
        {
            factor = 0f;
            if (token?.Type != JTokenType.Float && token?.Type != JTokenType.Integer) return false;
            factor = token.Value<float>();
            return Mathf.Abs(factor) <= 1f;
        }
    }
}
