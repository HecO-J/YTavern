using Newtonsoft.Json.Linq;
using UnityEngine;

namespace YousaStage.Rig
{
    public sealed class StageMotionLayer
    {
        // SeatedPoseController restores these bones, including fingers, on every LateUpdate.
        // Head, eyes, torso and shoulders remain under the semantic pose driver's control.
        private sealed class Arm
        {
            public Transform Upper, Lower, Hand, Index, Middle, Ring;
            public Vector3 Outward;
            public float Lift, Elbow, Wrist, Fingers;
        }

        private Arm _left, _right;
        private bool _seated, _touch, _reduced;
        private float _singIntensity, _singSway, _singAccent, _singPhase, _singSide;
        private float _poseAt, _localAt, _phase, _cueWeight, _blend, _touchAt;
        private string _cue, _localAction;
        private float _lastYieldMs = -1f;
        private bool _notifyYield;
        public event System.Action<float> TouchSettled;

        public void SetSeated(bool seated) => _seated = seated;

        public void Bind(Animator animator, string stance)
        {
            _left = _right = null;
            SetSeated(stance != "standing");
            Reset();
            _lastYieldMs = -1f;
            if (animator == null || !animator.isHuman) return;
            _left = new Arm {
                Upper = animator.GetBoneTransform(HumanBodyBones.LeftUpperArm),
                Lower = animator.GetBoneTransform(HumanBodyBones.LeftLowerArm),
                Hand = animator.GetBoneTransform(HumanBodyBones.LeftHand),
                Index = animator.GetBoneTransform(HumanBodyBones.LeftIndexProximal),
                Middle = animator.GetBoneTransform(HumanBodyBones.LeftMiddleProximal),
                Ring = animator.GetBoneTransform(HumanBodyBones.LeftRingProximal),
            };
            _right = new Arm {
                Upper = animator.GetBoneTransform(HumanBodyBones.RightUpperArm),
                Lower = animator.GetBoneTransform(HumanBodyBones.RightLowerArm),
                Hand = animator.GetBoneTransform(HumanBodyBones.RightHand),
                Index = animator.GetBoneTransform(HumanBodyBones.RightIndexProximal),
                Middle = animator.GetBoneTransform(HumanBodyBones.RightMiddleProximal),
                Ring = animator.GetBoneTransform(HumanBodyBones.RightRingProximal),
            };
            Vector3 right = _left.Upper != null && _right.Upper != null
                ? _right.Upper.position - _left.Upper.position : animator.transform.right;
            _right.Outward = Vector3.ProjectOnPlane(right, Vector3.up).normalized;
            _left.Outward = -_right.Outward;
        }

        public void Reset()
        {
            _touch = _notifyYield = _reduced = false;
            _singIntensity = _singSway = _singAccent = _singPhase = _singSide = 0f;
            _poseAt = float.NegativeInfinity;
            _cue = _localAction = null;
            _cueWeight = _phase = _blend = 0f;
            if (_left != null) _left.Lift = _left.Elbow = _left.Wrist = _left.Fingers = 0f;
            if (_right != null) _right.Lift = _right.Elbow = _right.Wrist = _right.Fingers = 0f;
        }

        public void SetPoseMeta(bool touchActive, JObject gestureCue, JObject singingCue = null, bool reduced = false)
        {
            _poseAt = Time.unscaledTime;
            if (touchActive && !_touch) {
                _touchAt = Time.realtimeSinceStartup;
                _notifyYield = true;
                _lastYieldMs = -1f;
            }
            _touch = touchActive;
            _reduced = reduced;
            _singIntensity = Mathf.Clamp01(singingCue?.Value<float?>("intensity") ?? 0f);
            _singSway = Mathf.Clamp(singingCue?.Value<float?>("sway") ?? 0f, -1f, 1f);
            _singAccent = Mathf.Clamp01(singingCue?.Value<float?>("accent") ?? 0f);
            _singPhase = Mathf.Clamp01(singingCue?.Value<float?>("phase") ?? 0f);
            _singSide = singingCue?.Value<float?>("side") ?? 0f;
            _localAction = null;
            _cue = _touch ? null : gestureCue?.Value<string>("name");
            _cueWeight = Mathf.Clamp01(gestureCue?.Value<float?>("weight") ?? 0f);
            _phase = Mathf.Clamp01(gestureCue?.Value<float?>("phase") ?? 0f);
        }

        public void TriggerAction(string action)
        {
            // During conversation the director owns timing, including reduced-motion scaling.
            if (Time.unscaledTime - _poseAt <= 0.45f || ActionSeconds(action) == 0f) return;
            _localAction = action;
            _localAt = Time.unscaledTime;
        }

        private static float ActionSeconds(string name)
        {
            switch (name) {
                case "greet": return 1.8f;
                case "happy": return 1.65f;
                case "think": return 2.2f;
                case "shy": return 2f;
                case "surprise": return 1.4f;
                default: return 0f;
            }
        }

        public void Apply(float deltaTime, bool hasActivePoseFrame)
        {
            if (_left == null) return;
            bool fresh = Time.unscaledTime - _poseAt <= 0.45f;
            bool yielding = fresh && _touch;
            _blend = Mathf.MoveTowards(_blend, yielding ? 0f : 1f, deltaTime / (yielding ? 0.048f : 0.20f));
            if (yielding && _blend == 0f && _notifyYield) {
                _notifyYield = false;
                _lastYieldMs = (Time.realtimeSinceStartup - _touchAt) * 1000f;
                TouchSettled?.Invoke(_lastYieldMs);
            }
            if (_blend == 0f) return;

            // Freeze the previous joint offsets while the touch envelope fades them to rest.
            if (!yielding)
            {
                string name = hasActivePoseFrame && fresh ? _cue : null;
                float weight = name == null ? 0f : _cueWeight;
                float phase = _phase;
                if (_localAction != null && !fresh)
                {
                    phase = (Time.unscaledTime - _localAt) / ActionSeconds(_localAction);
                    if (phase >= 1f) _localAction = null;
                    name = _localAction;
                    weight = Mathf.SmoothStep(0f, 1f, Mathf.Min(phase / 0.24f, (1f - phase) / 0.46f));
                }
                float idle = 0.16f + 0.12f * Mathf.Sin(Time.unscaledTime * 1.35f);
                float gain = _reduced ? .30f : 1f;
                float left = idle * gain, right = left;
                float wave = 0f;
                switch (name)
                {
                    case "greet":
                        right += 3.5f * weight;
                        wave = weight * (2f + 1.8f * Mathf.Sin((phase - 0.18f) * 4f * Mathf.PI));
                        break;
                    case "happy": left += 1.9f * weight; right += 2.2f * weight; break;
                    case "think": right += 2.1f * weight; break;
                    case "shy": left += 1.8f * weight; right += 0.7f * weight; break;
                    case "surprise": left += 2.4f * weight; right += 2.8f * weight; break;
                }
                float leftWrist = 0f;
                if (fresh && hasActivePoseFrame && name == null && _singIntensity > 0f)
                {
                    // Positive lifts only. The existing clearance test rejects any inward/downward step.
                    float intensity = gain * _singIntensity * (_seated ? .58f : 1f);
                    float ease = Mathf.Sin(Mathf.PI * _singPhase);
                    left += intensity * (.43f + .32f * _singSway + .16f * ease);
                    right += intensity * (.43f - .32f * _singSway + .11f * ease);
                    float lift = intensity * _singAccent * (.55f + .74f * ease);
                    if (_singSide < 0f) leftWrist = lift;
                    else wave = lift;
                }
                Follow(_left, left, leftWrist, deltaTime);
                Follow(_right, right, wave, deltaTime);
            }
            ApplyArm(_left);
            ApplyArm(_right);
        }

        private static void Follow(Arm arm, float target, float wave, float deltaTime)
        {
            arm.Lift = Mathf.MoveTowards(arm.Lift, target, deltaTime * 18f);
            arm.Elbow = Mathf.Lerp(arm.Elbow, arm.Lift, 1f - Mathf.Exp(-deltaTime / .055f));
            arm.Wrist = Mathf.Lerp(arm.Wrist, arm.Elbow + wave, 1f - Mathf.Exp(-deltaTime / 0.095f));
            arm.Fingers = Mathf.Lerp(arm.Fingers, arm.Wrist * 0.85f, 1f - Mathf.Exp(-deltaTime / 0.065f));
        }

        private void ApplyArm(Arm arm)
        {
            if (arm.Hand == null) return;
            float lift = arm.Lift * _blend;
            float fingers = arm.Fingers * _blend;
            Vector3 clearance = (Vector3.up + arm.Outward * (_seated ? 0.7f : 1.1f)).normalized;
            LiftJoint(arm.Upper, arm.Hand, clearance, arm.Outward, lift * 0.43f);
            LiftJoint(arm.Lower, arm.Hand, clearance, arm.Outward, arm.Elbow * _blend * 0.85f);
            LiftJoint(arm.Hand, arm.Middle, clearance, arm.Outward, arm.Wrist * _blend);
            OpenFinger(arm.Index, clearance, fingers);
            OpenFinger(arm.Middle, clearance, fingers * 0.86f);
            OpenFinger(arm.Ring, clearance, fingers * 0.74f);
        }

        private static void LiftJoint(Transform joint, Transform tip, Vector3 clearance, Vector3 outward, float degrees)
        {
            if (joint == null || tip == null) return;
            Vector3 lever = tip.position - joint.position;
            Vector3 axis = Vector3.Cross(lever, clearance);
            if (axis.sqrMagnitude < 1e-10f) return;
            Quaternion turn = Quaternion.AngleAxis(degrees, axis.normalized);
            Vector3 step = turn * lever - lever;
            if (step.y < -1e-6f || Vector3.Dot(step, outward) < -1e-6f) return;
            joint.rotation = turn * joint.rotation;
        }

        private static void OpenFinger(Transform finger, Vector3 clearance, float degrees)
        {
            if (finger == null || finger.childCount == 0) return;
            Vector3 axis = Vector3.Cross(finger.GetChild(0).position - finger.position, clearance);
            if (axis.sqrMagnitude > 1e-10f)
                finger.rotation = Quaternion.AngleAxis(degrees, axis.normalized) * finger.rotation;
        }

        public JObject Inspect() => new JObject {
            ["gesture"] = _cue ?? _localAction, ["gesture_weight"] = _cueWeight,
            ["singing_intensity"] = _singIntensity, ["touch_active"] = _touch, ["layer_weight"] = _blend,
            ["last_touch_yield_ms"] = _lastYieldMs,
        };
    }
}
