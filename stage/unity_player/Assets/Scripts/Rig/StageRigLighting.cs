using System;
using Newtonsoft.Json.Linq;
using UnityEngine;
using UnityEngine.Rendering;
using YousaStage.Rendering;
using YousaStage.Window;
using Object = UnityEngine.Object;

namespace YousaStage.Rig
{
    /// <summary>
    /// Configures the R05 Warudo parity camera, Key/Fill directional lights, and environment lighting.
    /// </summary>
    public sealed class StageRigLighting
    {
        private static readonly Vector3 DefaultCamPos = new Vector3(0.0f, 0.977f, 0.925f);
        private static readonly Vector3 DefaultCamEuler = new Vector3(1.0f, 180.0f, 0.0f);
        private const float DefaultFov = 28.0f;

        private static readonly Color DefaultKeyColor = new Color(0.9961f, 0.9922f, 0.9804f, 1.0f);
        private const float DefaultKeyIntensity = 0.76f;
        private static readonly Vector3 DefaultKeyEuler = new Vector3(23.6245613f, 186.6768f, 322.515f);

        private static readonly Color DefaultFillColor = new Color(0.92f, 0.95f, 1.0f, 1.0f);
        private const float DefaultFillIntensity = 0.13f;
        private static readonly Vector3 DefaultFillEuler = new Vector3(7.0f, 178.0f, 0.0f);

        private static readonly Color DefaultRimColor = new Color(1.0f, 0.92f, 0.96f, 1.0f);
        private const float DefaultRimIntensity = 0.0f;
        private static readonly Vector3 DefaultRimEuler = new Vector3(-18.0f, 35.0f, 0.0f);

        private const float DefaultBrightness = 0.96f;
        private const float DefaultBloomThreshold = 0.72f;
        private const float DefaultBloomKnee = 0.30f;
        private const float DefaultDiffusionThreshold = 0.48f;
        private const float DefaultDiffusionKnee = 0.35f;
        private static readonly Color DefaultSilhouetteTint = new Color(0.54f, 0.43f, 0.56f, 1.0f);

        public Camera MainCamera { get; private set; }
        public Light KeyLight { get; private set; }
        public Light FillLight { get; private set; }
        public Light RimLight { get; private set; }

        private static readonly Vector3 DefaultEyeOffset = new Vector3(0.0f, -0.052f, 1.045f);

        private float _baseFov = DefaultFov;
        private float _zoomScale = 1.0f;
        private float _outfitKeyIntensity = DefaultKeyIntensity;
        private float _outfitFillIntensity = DefaultFillIntensity;
        private float _outfitRimIntensity = DefaultRimIntensity;
        private float _bloomIntensity;
        private float _bloomThreshold = DefaultBloomThreshold;
        private float _bloomKnee = DefaultBloomKnee;
        private float _diffusionIntensity;
        private float _diffusionThreshold = DefaultDiffusionThreshold;
        private float _diffusionKnee = DefaultDiffusionKnee;
        private float _silhouetteWidth;
        private float _silhouetteStrength;
        private Color _silhouetteTint = DefaultSilhouetteTint;
        private bool _outfitHasExplicitCamPos;
        private Vector3 _outfitStreamBustCamPos = DefaultCamPos;
        private bool _outfitHasCamEyeOffset;
        private Vector3 _outfitCamEyeOffset;
        private Animator _boundAnimator;
        private GameObject _boundRoot;
        private string _currentCameraPreset = "stream_bust";
        private float _lastEyeY = 0.974f;
        private float _lastCrownSpan = 0.24f;
        private float _lastCrownScale = 1.0f;
        private float _lastBoundsHeight = 1.15f;
        private float _lastBoundsCenterY = 0.65f;
        private bool _hasValidBounds;

        public void Initialize()
        {
            MainCamera = EnsureMainCamera();
            EnsureLights();
            ResetToBaseline();
        }

        private void ResetCameraFramingState()
        {
            _outfitHasExplicitCamPos = false;
            _outfitStreamBustCamPos = DefaultCamPos;
            _outfitHasCamEyeOffset = false;
            _outfitCamEyeOffset = Vector3.zero;
            _boundAnimator = null;
            _boundRoot = null;
            _currentCameraPreset = "stream_bust";
            _lastEyeY = 0.974f;
            _lastCrownSpan = 0.24f;
            _lastCrownScale = 1.0f;
            _lastBoundsHeight = 1.15f;
            _lastBoundsCenterY = 0.65f;
            _hasValidBounds = false;
        }

        public void ResetToBaseline()
        {
            _baseFov = DefaultFov;
            _zoomScale = 1.0f;
            _outfitKeyIntensity = DefaultKeyIntensity;
            _outfitFillIntensity = DefaultFillIntensity;
            _outfitRimIntensity = DefaultRimIntensity;
            _bloomIntensity = 0f;
            _bloomThreshold = DefaultBloomThreshold;
            _bloomKnee = DefaultBloomKnee;
            _diffusionIntensity = 0f;
            _diffusionThreshold = DefaultDiffusionThreshold;
            _diffusionKnee = DefaultDiffusionKnee;
            _silhouetteWidth = 0f;
            _silhouetteStrength = 0f;
            _silhouetteTint = DefaultSilhouetteTint;
            ResetCameraFramingState();

            if (MainCamera != null)
            {
                MainCamera.fieldOfView = DefaultFov;
                MainCamera.nearClipPlane = 0.01f;
                MainCamera.farClipPlane = 5000f;
                MainCamera.transform.position = DefaultCamPos;
                MainCamera.transform.rotation = Quaternion.Euler(DefaultCamEuler);
                MainCamera.allowHDR = true;
                MainCamera.allowMSAA = true;
                MainCamera.clearFlags = CameraClearFlags.SolidColor;
                MainCamera.backgroundColor = new Color(0f, 0f, 0f, 0f);
            }

            if (KeyLight != null)
            {
                KeyLight.type = LightType.Directional;
                KeyLight.color = DefaultKeyColor;
                KeyLight.intensity = DefaultKeyIntensity;
                KeyLight.transform.rotation = Quaternion.Euler(DefaultKeyEuler);
                KeyLight.shadows = LightShadows.Soft;
                KeyLight.shadowStrength = 1.0f;
                KeyLight.shadowBias = 0.002f;
                KeyLight.shadowNormalBias = 0.06f;
            }

            QualitySettings.shadowResolution = ShadowResolution.VeryHigh;
            QualitySettings.shadowDistance = 6.0f;
            QualitySettings.shadowCascades = 2;
            QualitySettings.shadowCascade2Split = 0.50f;

            if (FillLight != null)
            {
                FillLight.type = LightType.Directional;
                FillLight.color = DefaultFillColor;
                FillLight.intensity = DefaultFillIntensity;
                FillLight.transform.rotation = Quaternion.Euler(DefaultFillEuler);
                FillLight.shadows = LightShadows.None;
            }

            if (RimLight != null)
            {
                RimLight.type = LightType.Directional;
                RimLight.color = DefaultRimColor;
                RimLight.intensity = DefaultRimIntensity;
                RimLight.transform.rotation = Quaternion.Euler(DefaultRimEuler);
                RimLight.shadows = LightShadows.None;
            }

            RenderSettings.sun = KeyLight;
            RenderSettings.ambientMode = AmbientMode.Trilight;
            RenderSettings.ambientSkyColor = new Color(0.75f, 0.78f, 0.88f, 1.0f);
            RenderSettings.ambientEquatorColor = new Color(0.68f, 0.70f, 0.77f, 1.0f);
            RenderSettings.ambientGroundColor = new Color(0.62f, 0.60f, 0.64f, 1.0f);
            RenderSettings.ambientIntensity = 1.0f;
            RenderSettings.fog = false;
            DynamicGI.UpdateEnvironment();
        }

        public void ResetFrameDefaults(FrameStreamer streamer, Win32WindowController windowController, int defaultFps = 60)
        {
            int clampedFps = Mathf.Clamp(defaultFps, 0, 120);
            _bloomIntensity = 0f;
            _bloomThreshold = DefaultBloomThreshold;
            _bloomKnee = DefaultBloomKnee;
            _diffusionIntensity = 0f;
            _diffusionThreshold = DefaultDiffusionThreshold;
            _diffusionKnee = DefaultDiffusionKnee;
            _silhouetteWidth = 0f;
            _silhouetteStrength = 0f;
            _silhouetteTint = DefaultSilhouetteTint;
            ResetCameraFramingState();
            streamer?.SetBrightness(DefaultBrightness);
            streamer?.SetBloom(0f, DefaultBloomThreshold, DefaultBloomKnee);
            streamer?.SetDiffusion(0f, DefaultDiffusionThreshold, DefaultDiffusionKnee);
            streamer?.SetToneShoulder(0f);
            streamer?.SetWarmTint(Color.white);
            streamer?.SetSilhouette(0f, 0f, DefaultSilhouetteTint);
            streamer?.SetTargetFps(clampedFps);
            windowController?.SetConfiguredFps(clampedFps == 0 ? 60 : clampedFps);
        }

        private static bool TryGetEyeWorldY(Animator animator, out float eyeY)
        {
            eyeY = 0f;
            if (animator == null || !animator.isHuman || animator.avatar == null) return false;
            Transform leftEye = animator.GetBoneTransform(HumanBodyBones.LeftEye);
            Transform rightEye = animator.GetBoneTransform(HumanBodyBones.RightEye);
            if (leftEye != null && rightEye != null)
            {
                eyeY = 0.5f * (leftEye.position.y + rightEye.position.y);
                return true;
            }
            Transform head = animator.GetBoneTransform(HumanBodyBones.Head);
            if (head == null) return false;
            eyeY = head.position.y + 0.054f;
            return true;
        }

        /// <summary>
        /// Automatically aligns camera height and distance using eye level + active mesh bounds across body types.
        /// </summary>
        public void ApplyAutoFraming(Animator animator, JObject tuning)
        {
            ApplyAutoFraming(animator, animator != null ? animator.gameObject : null, tuning);
        }

        public void ApplyAutoFraming(Animator animator, GameObject rootGo, JObject tuning)
        {
            _boundAnimator = animator;
            _boundRoot = rootGo != null ? rootGo : (animator != null ? animator.gameObject : null);
            if (MainCamera == null) return;

            bool hasEyeY = TryGetEyeWorldY(animator, out float eyeY);
            bool hasBounds = ComputeActiveMeshBounds(_boundRoot, out Bounds bounds);
            if (!hasEyeY && !hasBounds) return;

            if (!hasEyeY)
            {
                eyeY = bounds.min.y + bounds.size.y * 0.85f;
            }
            _lastEyeY = eyeY;

            if (hasBounds)
            {
                _hasValidBounds = true;
                _lastCrownSpan = Mathf.Clamp(bounds.max.y - eyeY, 0.12f, 1.20f);
                _lastCrownScale = Mathf.Max(1.0f, _lastCrownSpan / 0.24f);
                _lastBoundsHeight = Mathf.Clamp(bounds.size.y, 0.45f, 2.50f);
                _lastBoundsCenterY = bounds.center.y;
            }
            else
            {
                _hasValidBounds = false;
                _lastCrownSpan = 0.24f;
                _lastCrownScale = 1.0f;
                _lastBoundsHeight = 1.15f;
                _lastBoundsCenterY = eyeY - 0.35f;
            }

            if (tuning != null)
            {
                string presetToken = tuning["camera_preset"]?.Type == JTokenType.String
                    ? NormalizeCameraPreset(tuning["camera_preset"].Value<string>())
                    : null;
                if (!string.IsNullOrEmpty(presetToken))
                {
                    _currentCameraPreset = presetToken;
                }
            }

            if (_currentCameraPreset == "stream_bust" &&
                ((tuning != null && tuning["cam_pos"] != null && tuning["cam_pos"].Type != JTokenType.Null) || _outfitHasExplicitCamPos))
            {
                return;
            }

            ApplyCameraPresetPosition(_currentCameraPreset, tuning);
        }

        private void ApplyCameraPresetPosition(string preset, JObject overrideTuning = null)
        {
            if (MainCamera == null) return;

            switch (preset)
            {
                case "bust":
                {
                    float bustScale = Mathf.Max(_lastCrownScale, _lastBoundsHeight / 1.45f);
                    float y = _lastEyeY - 0.024f + (bustScale > 1.001f ? (_lastCrownSpan - 0.24f) * 0.38f : 0f);
                    float z = 1.25f * bustScale;
                    MainCamera.transform.position = new Vector3(0.0f, y, z);
                    break;
                }
                case "full":
                {
                    float halfFovRad = Mathf.Deg2Rad * (Mathf.Clamp(_baseFov, 5.0f, 120.0f) * 0.5f);
                    float tanHalf = Mathf.Max(0.05f, Mathf.Tan(halfFovRad));
                    float heightScale = Mathf.Max(1.0f, _lastBoundsHeight / 1.15f);
                    float fullScale = Mathf.Max(heightScale, _lastCrownScale * 0.72f);
                    float z = _hasValidBounds
                        ? Mathf.Max(2.35f * fullScale, (_lastBoundsHeight * 0.60f) / tanHalf)
                        : 2.35f;
                    float y = _hasValidBounds ? _lastBoundsCenterY : 0.65f;
                    MainCamera.transform.position = new Vector3(0.0f, y, z);
                    break;
                }
                default:
                {
                    if (_outfitHasExplicitCamPos)
                    {
                        MainCamera.transform.position = _outfitStreamBustCamPos;
                        return;
                    }

                    Vector3 eyeOffset = DefaultEyeOffset;
                    if (_outfitHasCamEyeOffset)
                    {
                        eyeOffset = _outfitCamEyeOffset;
                    }
                    else if (overrideTuning != null && TryReadVector3(overrideTuning["cam_eye_offset"], out Vector3 tuneOffset))
                    {
                        eyeOffset = tuneOffset;
                    }

                    MainCamera.transform.position = ComputeStreamBustPosition(eyeOffset);
                    break;
                }
            }
        }

        private Vector3 ComputeStreamBustPosition(Vector3 eyeOffset)
        {
            float baseEyeY = TryGetEyeWorldY(_boundAnimator, out float curEyeY) ? curEyeY : _lastEyeY;
            _lastEyeY = baseEyeY;
            float z = eyeOffset.z * _lastCrownScale;
            float y = baseEyeY + eyeOffset.y + (_lastCrownScale > 1.001f ? (_lastCrownSpan - 0.24f) * 0.42f : 0f);
            return new Vector3(eyeOffset.x, y, z);
        }

        private static string NormalizeCameraPreset(string raw)
        {
            if (string.IsNullOrWhiteSpace(raw)) return null;
            string s = raw.Trim().ToLowerInvariant();
            return (s == "stream_bust" || s == "bust" || s == "full") ? s : null;
        }

        private static bool ComputeActiveMeshBounds(GameObject rootGo, out Bounds combined)
        {
            combined = new Bounds();
            bool hasAny = false;
            if (rootGo == null) return false;

            Renderer[] renderers = rootGo.GetComponentsInChildren<Renderer>(false);
            Mesh bakedMesh = null;
            try
            {
                for (int i = 0; i < renderers.Length; i++)
                {
                    Renderer r = renderers[i];
                    if (r == null || !r.enabled || !r.gameObject.activeInHierarchy) continue;

                    Material[] mats = r.sharedMaterials;
                    if (mats == null || mats.Length == 0) continue;

                    bool hasVisibleMat = false;
                    bool hasHiddenSubmesh = false;
                    for (int m = 0; m < mats.Length; m++)
                    {
                        if (IsMaterialHidden(mats[m]))
                        {
                            hasHiddenSubmesh = true;
                        }
                        else
                        {
                            hasVisibleMat = true;
                        }
                    }
                    if (!hasVisibleMat) continue;

                    Bounds worldBounds = default;
                    bool validRendererBounds = false;

                    if (r is SkinnedMeshRenderer smr && smr.sharedMesh != null)
                    {
                        if (smr.sharedMesh.isReadable)
                        {
                            if (bakedMesh == null)
                            {
                                bakedMesh = new Mesh();
                            }
                            else
                            {
                                bakedMesh.Clear();
                            }

                            smr.BakeMesh(bakedMesh, false);
                            if (!hasHiddenSubmesh)
                            {
                                Bounds localBounds = bakedMesh.bounds;
                                if (localBounds.size.sqrMagnitude > 1e-8f)
                                {
                                    worldBounds = TransformBounds(smr.transform.localToWorldMatrix, localBounds);
                                    validRendererBounds = worldBounds.size.sqrMagnitude > 1e-8f;
                                }
                            }
                            else
                            {
                                validRendererBounds = TryComputeVisibleSubmeshWorldBounds(
                                    bakedMesh,
                                    mats,
                                    smr.transform.localToWorldMatrix,
                                    out worldBounds);
                            }
                        }
                        else
                        {
                            worldBounds = r.bounds;
                            validRendererBounds = worldBounds.size.sqrMagnitude > 1e-8f;
                        }
                    }
                    else
                    {
                        worldBounds = r.bounds;
                        validRendererBounds = worldBounds.size.sqrMagnitude > 1e-8f;
                    }

                    if (!validRendererBounds) continue;

                    if (!hasAny)
                    {
                        combined = worldBounds;
                        hasAny = true;
                    }
                    else
                    {
                        combined.Encapsulate(worldBounds);
                    }
                }
            }
            finally
            {
                if (bakedMesh != null)
                {
                    Object.Destroy(bakedMesh);
                }
            }

            return hasAny && combined.size.sqrMagnitude > 1e-8f;
        }

        private static bool TryComputeVisibleSubmeshWorldBounds(
            Mesh mesh,
            Material[] mats,
            Matrix4x4 localToWorld,
            out Bounds worldBounds)
        {
            worldBounds = new Bounds();
            Vector3[] verts = mesh.vertices;
            if (verts == null || verts.Length == 0) return false;

            int subCount = Mathf.Min(mesh.subMeshCount, mats.Length);
            bool any = false;
            for (int s = 0; s < subCount; s++)
            {
                if (IsMaterialHidden(mats[s])) continue;
                int[] tris = mesh.GetTriangles(s);
                if (tris == null || tris.Length == 0) continue;
                for (int t = 0; t < tris.Length; t++)
                {
                    int idx = tris[t];
                    if (idx < 0 || idx >= verts.Length) continue;
                    Vector3 wp = localToWorld.MultiplyPoint3x4(verts[idx]);
                    if (!any)
                    {
                        worldBounds = new Bounds(wp, Vector3.zero);
                        any = true;
                    }
                    else
                    {
                        worldBounds.Encapsulate(wp);
                    }
                }
            }

            return any && worldBounds.size.sqrMagnitude > 1e-8f;
        }

        private static Bounds TransformBounds(Matrix4x4 localToWorld, Bounds localBounds)
        {
            Vector3 c = localBounds.center;
            Vector3 e = localBounds.extents;
            Vector3 worldCenter = localToWorld.MultiplyPoint3x4(c);
            Vector3 axisX = localToWorld.MultiplyVector(new Vector3(e.x, 0f, 0f));
            Vector3 axisY = localToWorld.MultiplyVector(new Vector3(0f, e.y, 0f));
            Vector3 axisZ = localToWorld.MultiplyVector(new Vector3(0f, 0f, e.z));
            Vector3 worldExtents = new Vector3(
                Mathf.Abs(axisX.x) + Mathf.Abs(axisY.x) + Mathf.Abs(axisZ.x),
                Mathf.Abs(axisX.y) + Mathf.Abs(axisY.y) + Mathf.Abs(axisZ.y),
                Mathf.Abs(axisX.z) + Mathf.Abs(axisY.z) + Mathf.Abs(axisZ.z));
            return new Bounds(worldCenter, worldExtents * 2f);
        }

        private static bool IsMaterialHidden(Material mat)
        {
            if (mat == null) return true;
            if (mat.HasProperty("_Invisible") && mat.GetFloat("_Invisible") > 0.5f)
            {
                return true;
            }

            bool isTransparentQueue = mat.renderQueue >= 2450;
            if (!isTransparentQueue) return false;

            bool hasMatCap = mat.HasProperty("_UseMatCap") && mat.GetFloat("_UseMatCap") > 0.5f;
            bool hasEmission = mat.HasProperty("_UseEmission") && mat.GetFloat("_UseEmission") > 0.5f;
            if (hasMatCap || hasEmission) return false;

            if (mat.HasProperty("_Color") && mat.GetColor("_Color").a <= 0.005f) return true;
            if (mat.HasProperty("_BaseColor") && mat.GetColor("_BaseColor").a <= 0.005f) return true;
            return false;
        }

        /// <summary>
        /// Applies outfit_tuning or set_tuning JSON fields cleanly.
        /// Note: offset_x_pct / offset_y_pct are frontend CSS viewport hints and intentionally ignored here.
        /// </summary>
        public void ApplyTuning(JObject tuning, FrameStreamer streamer, Win32WindowController windowController, bool isUserOverride = false, bool allowFramingOverride = false)
        {
            if (tuning == null) return;

            if (MainCamera != null)
            {
                if (TryReadFloat(tuning["fov"], out float fov))
                {
                    _baseFov = Mathf.Clamp(fov, 5.0f, 120.0f);
                }

                if (TryReadFloat(tuning["zoom_scale"], out float zoom) && zoom > 0.2f)
                {
                    _zoomScale = Mathf.Clamp(zoom, 0.5f, 2.0f);
                }

                string requestedPreset = tuning["camera_preset"]?.Type == JTokenType.String
                    ? NormalizeCameraPreset(tuning["camera_preset"].Value<string>())
                    : null;
                if (!string.IsNullOrEmpty(requestedPreset))
                {
                    _currentCameraPreset = requestedPreset;
                }

                if (allowFramingOverride && tuning["cam_pos"] != null && tuning["cam_pos"].Type == JTokenType.Null)
                {
                    _outfitHasExplicitCamPos = false;
                }

                bool hasExplicitCamPos = TryReadVector3(tuning["cam_pos"], out Vector3 camPos);
                if (hasExplicitCamPos && (!isUserOverride || allowFramingOverride))
                {
                    _outfitHasExplicitCamPos = true;
                    _outfitStreamBustCamPos = camPos;
                }

                bool hasCamEyeOffset = TryReadVector3(tuning["cam_eye_offset"], out Vector3 eyeOffset);
                if (hasCamEyeOffset && (!isUserOverride || allowFramingOverride))
                {
                    _outfitHasCamEyeOffset = true;
                    _outfitCamEyeOffset = eyeOffset;
                }

                if (hasExplicitCamPos && (isUserOverride || _currentCameraPreset == "stream_bust"))
                {
                    MainCamera.transform.position = camPos;
                }
                else if (hasCamEyeOffset && _currentCameraPreset == "stream_bust")
                {
                    MainCamera.transform.position = ComputeStreamBustPosition(eyeOffset);
                }
                else if (!string.IsNullOrEmpty(requestedPreset))
                {
                    ApplyCameraPresetPosition(requestedPreset, tuning);
                }

                if (TryReadVector3(tuning["cam_rot"], out Vector3 camRot))
                {
                    MainCamera.transform.rotation = Quaternion.Euler(camRot);
                }

                MainCamera.fieldOfView = Mathf.Abs(_zoomScale - 1.0f) > 1e-4f
                    ? Mathf.Clamp(_baseFov / _zoomScale, 5.0f, 120.0f)
                    : _baseFov;
            }

            bool hasLightMult = TryReadFloat(tuning["light_intensity"], out float lightMult);
            float clampedMult = hasLightMult ? Mathf.Clamp(lightMult, 0.0f, 5.0f) : 1.0f;

            if (KeyLight != null)
            {
                if (TryReadFloat(tuning["key_light_intensity"], out float keyInt))
                {
                    _outfitKeyIntensity = Mathf.Clamp(keyInt, 0.0f, 8.0f);
                    KeyLight.intensity = hasLightMult ? _outfitKeyIntensity * clampedMult : _outfitKeyIntensity;
                }
                else if (hasLightMult)
                {
                    KeyLight.intensity = _outfitKeyIntensity * clampedMult;
                }

                if (TryReadColor(tuning["key_light_color"], out Color keyCol))
                {
                    KeyLight.color = keyCol;
                }

                if (TryReadVector3(tuning["key_light_rot"], out Vector3 keyRot))
                {
                    KeyLight.transform.rotation = Quaternion.Euler(keyRot);
                }

                if (TryReadFloat(tuning["shadow_strength"], out float shadowStrength))
                {
                    KeyLight.shadowStrength = Mathf.Clamp01(shadowStrength);
                }
            }

            if (FillLight != null)
            {
                if (TryReadFloat(tuning["fill_light_intensity"], out float fillInt))
                {
                    _outfitFillIntensity = Mathf.Clamp(fillInt, 0.0f, 8.0f);
                    FillLight.intensity = hasLightMult ? _outfitFillIntensity * clampedMult : _outfitFillIntensity;
                }
                else if (hasLightMult)
                {
                    FillLight.intensity = _outfitFillIntensity * clampedMult;
                }

                if (TryReadColor(tuning["fill_light_color"], out Color fillCol))
                {
                    FillLight.color = fillCol;
                }

                if (TryReadVector3(tuning["fill_light_rot"], out Vector3 fillRot))
                {
                    FillLight.transform.rotation = Quaternion.Euler(fillRot);
                }
            }

            if (RimLight != null)
            {
                if (TryReadFloat(tuning["rim_light_intensity"], out float rimInt))
                {
                    _outfitRimIntensity = Mathf.Clamp(rimInt, 0.0f, 8.0f);
                    RimLight.intensity = hasLightMult ? _outfitRimIntensity * clampedMult : _outfitRimIntensity;
                }
                else if (hasLightMult)
                {
                    RimLight.intensity = _outfitRimIntensity * clampedMult;
                }

                if (TryReadColor(tuning["rim_light_color"], out Color rimCol))
                {
                    RimLight.color = rimCol;
                }

                if (TryReadVector3(tuning["rim_light_rot"], out Vector3 rimRot))
                {
                    RimLight.transform.rotation = Quaternion.Euler(rimRot);
                }
            }

            bool ambientChanged = false;
            if (TryReadColor(tuning["ambient_sky"], out Color skyCol))
            {
                RenderSettings.ambientSkyColor = skyCol;
                ambientChanged = true;
            }
            if (TryReadColor(tuning["ambient_equator"], out Color eqCol))
            {
                RenderSettings.ambientEquatorColor = eqCol;
                ambientChanged = true;
            }
            if (TryReadColor(tuning["ambient_ground"], out Color groundCol))
            {
                RenderSettings.ambientGroundColor = groundCol;
                ambientChanged = true;
            }
            if (TryReadFloat(tuning["ambient_intensity"], out float ambientInt))
            {
                RenderSettings.ambientIntensity = Mathf.Clamp(ambientInt, 0.0f, 3.0f);
                ambientChanged = true;
            }
            if (ambientChanged)
            {
                DynamicGI.UpdateEnvironment();
            }

            if (TryReadFloat(tuning["brightness"], out float brightness))
            {
                streamer?.SetBrightness(brightness);
            }

            bool bloomChanged = false;
            if (TryReadFloat(tuning["bloom_intensity"], out float bloomInt))
            {
                _bloomIntensity = Mathf.Clamp(bloomInt, 0.0f, 1.5f);
                bloomChanged = true;
            }
            if (TryReadFloat(tuning["bloom_threshold"], out float bloomThresh))
            {
                _bloomThreshold = Mathf.Clamp(bloomThresh, 0.1f, 4.0f);
                bloomChanged = true;
            }
            if (TryReadFloat(tuning["bloom_knee"], out float bloomKnee))
            {
                _bloomKnee = Mathf.Clamp(bloomKnee, 0.01f, 1.0f);
                bloomChanged = true;
            }
            if (bloomChanged)
            {
                streamer?.SetBloom(_bloomIntensity, _bloomThreshold, _bloomKnee);
            }

            bool diffusionChanged = false;
            if (TryReadFloat(tuning["diffusion_intensity"], out float diffInt))
            {
                _diffusionIntensity = Mathf.Clamp(diffInt, 0.0f, 1.5f);
                diffusionChanged = true;
            }
            if (TryReadFloat(tuning["diffusion_threshold"], out float diffThresh))
            {
                _diffusionThreshold = Mathf.Clamp(diffThresh, 0.05f, 4.0f);
                diffusionChanged = true;
            }
            if (TryReadFloat(tuning["diffusion_knee"], out float diffKnee))
            {
                _diffusionKnee = Mathf.Clamp(diffKnee, 0.01f, 1.0f);
                diffusionChanged = true;
            }
            if (diffusionChanged)
            {
                streamer?.SetDiffusion(_diffusionIntensity, _diffusionThreshold, _diffusionKnee);
            }

            if (TryReadFloat(tuning["tone_shoulder"], out float toneShoulder))
            {
                streamer?.SetToneShoulder(toneShoulder);
            }

            if (TryReadVector3(tuning["warm_tint"], out Vector3 warmVec))
            {
                streamer?.SetWarmTint(new Color(
                    Mathf.Clamp(warmVec.x, 0.7f, 1.3f),
                    Mathf.Clamp(warmVec.y, 0.7f, 1.3f),
                    Mathf.Clamp(warmVec.z, 0.7f, 1.3f),
                    1.0f));
            }

            bool silhouetteChanged = false;
            if (TryReadFloat(tuning["silhouette_width"], out float silWidth))
            {
                _silhouetteWidth = Mathf.Clamp(silWidth, 0f, 5f);
                silhouetteChanged = true;
            }
            if (TryReadFloat(tuning["silhouette_strength"], out float silStrength))
            {
                _silhouetteStrength = Mathf.Clamp01(silStrength);
                silhouetteChanged = true;
            }
            if (TryReadColor(tuning["silhouette_tint"], out Color silTint))
            {
                _silhouetteTint = silTint;
                silhouetteChanged = true;
            }
            if (silhouetteChanged)
            {
                streamer?.SetSilhouette(_silhouetteWidth, _silhouetteStrength, _silhouetteTint);
            }

            if (TryReadFloat(tuning["fps_limit"], out float fpsFloat))
            {
                int fps = Mathf.Clamp(Mathf.RoundToInt(fpsFloat), 1, 120);
                streamer?.SetTargetFps(fps);
                windowController?.SetConfiguredFps(fps);
            }
        }

        public JObject BuildInspectPayload(FrameStreamer streamer)
        {
            var camObj = new JObject
            {
                ["preset"] = _currentCameraPreset ?? "stream_bust",
                ["base_fov"] = Math.Round(_baseFov, 4),
                ["zoom_scale"] = Math.Round(_zoomScale, 4),
            };
            if (MainCamera != null)
            {
                camObj["pos"] = ToVec3Array(MainCamera.transform.position);
                camObj["rot"] = ToVec3Array(MainCamera.transform.rotation.eulerAngles);
                camObj["fov"] = Math.Round(MainCamera.fieldOfView, 4);
            }

            var lightsObj = new JObject
            {
                ["key"] = BuildLightPayload(KeyLight),
                ["fill"] = BuildLightPayload(FillLight),
                ["rim"] = BuildLightPayload(RimLight),
                ["shadow_strength"] = Math.Round(KeyLight != null ? KeyLight.shadowStrength : 0f, 4),
            };

            var ambientObj = new JObject
            {
                ["sky"] = ToColorRgbArray(RenderSettings.ambientSkyColor),
                ["equator"] = ToColorRgbArray(RenderSettings.ambientEquatorColor),
                ["ground"] = ToColorRgbArray(RenderSettings.ambientGroundColor),
                ["intensity"] = Math.Round(RenderSettings.ambientIntensity, 4),
            };

            var postfxObj = new JObject();
            if (streamer != null)
            {
                postfxObj["brightness"] = Math.Round(streamer.Brightness, 4);
                postfxObj["bloom_intensity"] = Math.Round(streamer.BloomIntensity, 4);
                postfxObj["bloom_threshold"] = Math.Round(streamer.BloomThreshold, 4);
                postfxObj["bloom_knee"] = Math.Round(streamer.BloomKnee, 4);
                postfxObj["diffusion_intensity"] = Math.Round(streamer.DiffusionIntensity, 4);
                postfxObj["diffusion_threshold"] = Math.Round(streamer.DiffusionThreshold, 4);
                postfxObj["diffusion_knee"] = Math.Round(streamer.DiffusionKnee, 4);
                postfxObj["tone_shoulder"] = Math.Round(streamer.ToneShoulder, 4);
                postfxObj["warm_tint"] = ToColorRgbArray(streamer.WarmTint);
                postfxObj["silhouette_width"] = Math.Round(streamer.SilhouetteWidth, 4);
                postfxObj["silhouette_strength"] = Math.Round(streamer.SilhouetteStrength, 4);
                postfxObj["silhouette_tint"] = ToColorRgbArray(streamer.SilhouetteTint);
            }

            return new JObject
            {
                ["camera"] = camObj,
                ["lights"] = lightsObj,
                ["ambient"] = ambientObj,
                ["postfx"] = postfxObj,
            };
        }

        private static JObject BuildLightPayload(Light light)
        {
            if (light == null)
            {
                return new JObject
                {
                    ["intensity"] = 0f,
                    ["color"] = new JArray(1f, 1f, 1f),
                    ["rot"] = new JArray(0f, 0f, 0f),
                };
            }
            return new JObject
            {
                ["intensity"] = Math.Round(light.intensity, 4),
                ["color"] = ToColorRgbArray(light.color),
                ["rot"] = ToVec3Array(light.transform.rotation.eulerAngles),
            };
        }

        private static JArray ToVec3Array(Vector3 v)
        {
            return new JArray(Math.Round(v.x, 4), Math.Round(v.y, 4), Math.Round(v.z, 4));
        }

        private static JArray ToColorRgbArray(Color c)
        {
            return new JArray(Math.Round(c.r, 4), Math.Round(c.g, 4), Math.Round(c.b, 4));
        }

        private static Camera EnsureMainCamera()
        {
            Camera cam = Camera.main;
            if (cam != null) return cam;

            var go = new GameObject("Main Camera");
            go.tag = "MainCamera";
            return go.AddComponent<Camera>();
        }

        private void EnsureLights()
        {
            Light[] existing = Object.FindObjectsByType<Light>(FindObjectsSortMode.None);
            foreach (Light light in existing)
            {
                if (light.type != LightType.Directional) continue;
                if (KeyLight == null)
                {
                    KeyLight = light;
                    KeyLight.gameObject.name = "Key Light";
                }
                else if (FillLight == null)
                {
                    FillLight = light;
                    FillLight.gameObject.name = "Fill Light";
                }
                else if (RimLight == null)
                {
                    RimLight = light;
                    RimLight.gameObject.name = "Rim Light";
                }
            }

            if (KeyLight == null)
            {
                var keyGo = new GameObject("Key Light");
                KeyLight = keyGo.AddComponent<Light>();
                KeyLight.type = LightType.Directional;
            }

            if (FillLight == null)
            {
                var fillGo = new GameObject("Fill Light");
                FillLight = fillGo.AddComponent<Light>();
                FillLight.type = LightType.Directional;
            }

            if (RimLight == null)
            {
                var rimGo = new GameObject("Rim Light");
                RimLight = rimGo.AddComponent<Light>();
                RimLight.type = LightType.Directional;
            }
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

        private static bool TryReadVector3(JToken token, out Vector3 vec)
        {
            vec = Vector3.zero;
            if (!(token is JArray arr) || arr.Count < 3) return false;
            if (!TryReadFloat(arr[0], out float x) ||
                !TryReadFloat(arr[1], out float y) ||
                !TryReadFloat(arr[2], out float z))
            {
                return false;
            }
            vec = new Vector3(x, y, z);
            return true;
        }

        private static bool TryReadColor(JToken token, out Color col)
        {
            col = Color.white;
            if (!(token is JArray arr) || arr.Count < 3) return false;
            if (!TryReadFloat(arr[0], out float r) ||
                !TryReadFloat(arr[1], out float g) ||
                !TryReadFloat(arr[2], out float b))
            {
                return false;
            }
            col = new Color(Mathf.Clamp01(r), Mathf.Clamp01(g), Mathf.Clamp01(b), 1.0f);
            return true;
        }
    }
}
