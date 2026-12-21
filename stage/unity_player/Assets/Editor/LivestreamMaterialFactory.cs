using System;
using System.Collections.Generic;
using System.IO;
using Newtonsoft.Json.Linq;
using UnityEditor;
using UnityEngine;

namespace YousaStage.Editor
{
    /// <summary>
    /// Creates universal procedural studio MatCaps and role-based MiHoYo-style lilToon 1.10.3 materials
    /// matching real livestream lookdev without per-UV painted texture hacks.
    /// </summary>
    public static class LivestreamMaterialFactory
    {
        private const string MatCapDir = "Assets/StageResources/MatCaps";
        private const string SkinMatCapPath = MatCapDir + "/MatCap_SkinPorcelain.png";
        private const string HairMatCapPath = MatCapDir + "/MatCap_HairAngelRing.png";
        private const string VisorMatCapPath = MatCapDir + "/MatCap_VisorSheen.png";

        public static void EnsureProceduralMatCaps()
        {
            EnsureFolder(MatCapDir);
            EnsureSkinPorcelainMatCap();
            EnsureHairAngelRingMatCap();
            EnsureVisorSheenMatCap();
            AssetDatabase.Refresh(ImportAssetOptions.ForceSynchronousImport);
        }

        public static Material CreateMaterial(
            JObject matInfo,
            string stagingAssetDir,
            string matOutDir,
            out Material browOverlayCompanion)
        {
            return CreateMaterial(matInfo, null, stagingAssetDir, matOutDir, out browOverlayCompanion);
        }

        public static Material CreateMaterial(
            JObject matInfo,
            JObject skinCalibration,
            string stagingAssetDir,
            string matOutDir,
            out Material browOverlayCompanion)
        {
            browOverlayCompanion = null;
            string matName = matInfo.Value<string>("name") ?? "Material";
            string role = matInfo.Value<string>("role") ?? "cloth_accent";
            bool doubleSided = matInfo.Value<bool?>("double_sided") ?? false;
            bool isSemiTransparent = matInfo.Value<bool?>("is_semi_transparent") ?? false;
            bool isCutout = matInfo.Value<bool?>("is_cutout") ?? false;
            float uvLuma = matInfo.Value<float?>("uv_luma") ?? 128f;
            float uvAlphaP50 = matInfo.Value<float?>("uv_alpha_p50") ?? 1.0f;

            Texture2D mainTex = LoadStagingTexture(stagingAssetDir, matInfo.Value<string>("base_texture"), isData: false);
            Texture2D sphereTex = LoadStagingTexture(stagingAssetDir, matInfo.Value<string>("sphere_texture"), isData: false);
            string sphereMode = matInfo.Value<string>("sphere_mode") ?? "off";
            bool transparentAddSphereEyeHighlight =
                role == "eye_highlight" && uvAlphaP50 < 0.05f && sphereTex != null && sphereMode == "add";

            string shaderName = ResolveShaderName(role, isSemiTransparent, isCutout, transparentAddSphereEyeHighlight);
            Shader shader = Shader.Find(shaderName);
            if (shader == null)
            {
                throw new InvalidOperationException($"Required lilToon shader not found: '{shaderName}' (material '{matName}', role '{role}').");
            }

            var mat = new Material(shader) { name = matName };
            if (mainTex != null)
            {
                mat.SetTexture("_MainTex", mainTex);
            }

            int cullMode = doubleSided ? 0 : 2;
            if (role == "hair" || role == "brow_lash" || role == "face_overlay" || role == "visor" || role == "cloth_transparent")
            {
                cullMode = 0;
            }
            SetIntIfHas(mat, "_Cull", cullMode);
            SetFloatIfHas(mat, "_Cutoff", 0.35f);
            SetFloatIfHas(mat, "_AAStrength", 0.90f);

            Color pmxDiffuse = ReadColor4(matInfo["diffuse"], Color.white);
            SetColorIfHas(mat, "_Color", pmxDiffuse);

            switch (role)
            {
                case "hidden":
                    SetIntIfHas(mat, "_Invisible", 1);
                    SetColorIfHas(mat, "_Color", new Color(1f, 1f, 1f, 0f));
                    SetIntIfHas(mat, "_ZWrite", 0);
                    mat.renderQueue = 3000;
                    break;

                case "face":
                    ApplyFacePreset(mat, mainTex, ReadTint3(skinCalibration?["face_tint"], Color.white));
                    break;

                case "skin":
                    ApplySkinPreset(mat, mainTex, ReadTint3(skinCalibration?["skin_tint"], Color.white));
                    break;

                case "hair_bangs":
                    ApplyHairPreset(mat, mainTex, sphereTex, sphereMode, uvLuma, writeBangsStencil: true);
                    mat.renderQueue = 2460;
                    break;

                case "hair":
                    ApplyHairPreset(mat, mainTex, sphereTex, sphereMode, uvLuma, writeBangsStencil: false);
                    mat.renderQueue = 2450;
                    break;

                case "brow_lash":
                    ApplyBrowLashPreset(mat);
                    mat.renderQueue = 2450;
                    browOverlayCompanion = CreateBrowOverlayMaterial(matName, mainTex, matOutDir);
                    break;

                case "iris":
                    ApplyIrisPreset(mat, sphereTex, sphereMode);
                    mat.renderQueue = 2000;
                    break;

                case "eye_highlight":
                    if (transparentAddSphereEyeHighlight)
                    {
                        SetColorIfHas(mat, "_Color", new Color(1f, 1f, 1f, 0f));
                        SetIntIfHas(mat, "_ZWrite", 0);
                        SetFloatIfHas(mat, "_AsUnlit", 1.0f);
                        SetFloatIfHas(mat, "_UseShadow", 0f);
                        SetFloatIfHas(mat, "_UseMatCap", 1f);
                        mat.SetTexture("_MatCapTex", sphereTex);
                        SetIntIfHas(mat, "_MatCapBlendMode", 1); // Add
                        SetFloatIfHas(mat, "_MatCapBlend", 0.75f);
                        SetIntIfHas(mat, "_MatCapApplyTransparency", 0);
                        SetFloatIfHas(mat, "_MatCapEnableLighting", 0f);
                        mat.renderQueue = 2459;
                    }
                    else
                    {
                        SetFloatIfHas(mat, "_AsUnlit", 1.0f);
                        SetColorIfHas(mat, "_Color", new Color(1.38f, 1.36f, 1.38f, pmxDiffuse.a));
                        SetFloatIfHas(mat, "_UseShadow", 0f);
                        if (isSemiTransparent)
                        {
                            SetIntIfHas(mat, "_ZWrite", 0);
                            mat.renderQueue = 2458;
                        }
                        else
                        {
                            SetFloatIfHas(mat, "_Cutoff", 0.30f);
                            mat.renderQueue = 2456;
                        }
                    }
                    break;

                case "sclera":
                    SetFloatIfHas(mat, "_LightMinLimit", 0.72f);
                    SetFloatIfHas(mat, "_UseShadow", 1f);
                    SetFloatIfHas(mat, "_ShadowReceive", 0.0f);
                    SetColorIfHas(mat, "_ShadowColor", new Color(0.92f, 0.89f, 0.95f, 1f));
                    SetFloatIfHas(mat, "_ShadowBorder", 0.35f);
                    SetFloatIfHas(mat, "_ShadowBlur", 0.35f);
                    mat.renderQueue = 2000;
                    break;

                case "mouth":
                    SetFloatIfHas(mat, "_LightMinLimit", 0.42f);
                    SetFloatIfHas(mat, "_UseShadow", 1f);
                    SetFloatIfHas(mat, "_ShadowReceive", 0.0f);
                    SetColorIfHas(mat, "_ShadowColor", new Color(0.90f, 0.76f, 0.78f, 1f));
                    SetFloatIfHas(mat, "_ShadowBorder", 0.45f);
                    SetFloatIfHas(mat, "_ShadowBlur", 0.30f);
                    mat.renderQueue = 2000;
                    break;

                case "face_overlay":
                    SetIntIfHas(mat, "_ZWrite", 0);
                    SetFloatIfHas(mat, "_ShadowReceive", 0.0f);
                    SetFloatIfHas(mat, "_LightMinLimit", 0.45f);
                    mat.renderQueue = 2480;
                    break;

                case "visor":
                    ApplyVisorPreset(mat, sphereTex, sphereMode);
                    mat.renderQueue = 2490;
                    break;

                case "metal_gem":
                    ApplyMetalPreset(mat, mainTex, sphereTex, sphereMode);
                    mat.renderQueue = 2000;
                    break;

                case "cloth_transparent":
                    SetIntIfHas(mat, "_ZWrite", 0);
                    SetFloatIfHas(mat, "_LightMinLimit", 0.34f);
                    SetFloatIfHas(mat, "_UseShadow", 1f);
                    SetColorIfHas(mat, "_ShadowColor", new Color(0.84f, 0.82f, 0.94f, 1f));
                    SetFloatIfHas(mat, "_ShadowBorder", 0.46f);
                    SetFloatIfHas(mat, "_ShadowBlur", 0.22f);
                    ApplyDirectionalCelRim(mat, new Color(1.0f, 0.99f, 1.0f, 1f), 0.52f, 0.08f, 3.8f, 0.90f, 0.08f);
                    mat.renderQueue = 2485;
                    break;

                case "cloth_light":
                    ApplyClothLightPreset(mat, mainTex, sphereTex, sphereMode);
                    mat.renderQueue = 2000;
                    break;

                default:
                    ApplyClothAccentPreset(mat, mainTex, matInfo, sphereTex, sphereMode, uvLuma);
                    mat.renderQueue = 2000;
                    break;
            }

            string assetPath = $"{matOutDir}/{SanitizeFileName(matName)}.mat";
            assetPath = AssetDatabase.GenerateUniqueAssetPath(assetPath);
            AssetDatabase.CreateAsset(mat, assetPath);
            return mat;
        }

        private static void ApplyFacePreset(Material mat, Texture2D mainTex, Color tint)
        {
            SetColorIfHas(mat, "_Color", new Color(tint.r * 1.025f, tint.g * 0.960f, tint.b * 0.958f, 1f));
            SetFloatIfHas(mat, "_AsUnlit", 0.14f);
            SetFloatIfHas(mat, "_LightMinLimit", 0.44f);
            SetFloatIfHas(mat, "_LightMaxLimit", 1.06f);
            SetVectorIfHas(mat, "_LightDirectionOverride", new Vector4(0.05f, 0.18f, 0.95f, 0f));
            SetFloatIfHas(mat, "_UseShadow", 1f);
            SetFloatIfHas(mat, "_ShadowStrength", 0.28f);
            SetFloatIfHas(mat, "_ShadowReceive", 0.0f);
            SetFloatIfHas(mat, "_ShadowNormalStrength", 0.16f);
            SetColorIfHas(mat, "_ShadowColor", new Color(0.99f, 0.79f, 0.77f, 1f));
            SetFloatIfHas(mat, "_ShadowBorder", 0.38f);
            SetFloatIfHas(mat, "_ShadowBlur", 0.52f);
            SetColorIfHas(mat, "_ShadowBorderColor", new Color(1.0f, 0.54f, 0.47f, 1f));
            SetFloatIfHas(mat, "_ShadowBorderRange", 0.12f);

            Texture2D skinCap = AssetDatabase.LoadAssetAtPath<Texture2D>(SkinMatCapPath);
            if (skinCap != null)
            {
                SetFloatIfHas(mat, "_UseMatCap", 1f);
                mat.SetTexture("_MatCapTex", skinCap);
                SetIntIfHas(mat, "_MatCapBlendMode", 2); // Screen
                SetFloatIfHas(mat, "_MatCapBlend", 0.13f);
                SetFloatIfHas(mat, "_MatCapLod", 2.0f);
                SetColorIfHas(mat, "_MatCapColor", new Color(1.0f, 0.95f, 0.93f, 1f));
                SetFloatIfHas(mat, "_MatCapEnableLighting", 0.35f);
            }

            ApplyDirectionalCelRim(mat, new Color(0.42f, 0.37f, 0.36f, 0.55f), 0.46f, 0.22f, 3.2f, 0.95f, -0.25f, 1);
            ApplyColorMatchedOutline(mat, mainTex, new Color(0.45f, 0.21f, 0.19f, 1f), 0.095f, 0.08f, new Vector4(0f, 1.05f, 1.00f, 1.00f));
        }

        private static void ApplySkinPreset(Material mat, Texture2D mainTex, Color tint)
        {
            SetColorIfHas(mat, "_Color", new Color(tint.r * 1.095f, tint.g * 1.115f, tint.b * 1.125f, 1f));
            SetFloatIfHas(mat, "_AsUnlit", 0.18f);
            SetFloatIfHas(mat, "_LightMinLimit", 0.48f);
            SetFloatIfHas(mat, "_LightMaxLimit", 1.14f);
            SetVectorIfHas(mat, "_LightDirectionOverride", Vector4.zero);
            SetFloatIfHas(mat, "_UseShadow", 1f);
            SetFloatIfHas(mat, "_ShadowStrength", 0.72f);
            SetFloatIfHas(mat, "_ShadowReceive", 0.95f);
            SetFloatIfHas(mat, "_ShadowNormalStrength", 0.28f);
            SetColorIfHas(mat, "_ShadowColor", new Color(0.86f, 0.73f, 0.70f, 1f));
            SetFloatIfHas(mat, "_ShadowBorder", 0.45f);
            SetFloatIfHas(mat, "_ShadowBlur", 0.42f);
            SetColorIfHas(mat, "_ShadowBorderColor", new Color(0.92f, 0.72f, 0.68f, 1f));
            SetFloatIfHas(mat, "_ShadowBorderRange", 0.06f);

            // Soft low-saturation warm-taupe under-chin AO falloff (linear HDR Color2nd) paired with real-time chin cast shadow.
            SetFloatIfHas(mat, "_UseMain2ndTex", 1f);
            SetTextureIfHas(mat, "_Main2ndTex", Texture2D.whiteTexture);
            SetIntIfHas(mat, "_Main2ndTexBlendMode", 3); // Multiply
            SetColorIfHas(mat, "_Color2nd", new Color(0.82f, 0.67f, 0.62f, 0.80f));
            SetFloatIfHas(mat, "_Main2ndEnableLighting", 1.0f);

            Texture2D skinCap = AssetDatabase.LoadAssetAtPath<Texture2D>(SkinMatCapPath);
            if (skinCap != null)
            {
                SetFloatIfHas(mat, "_UseMatCap", 1f);
                mat.SetTexture("_MatCapTex", skinCap);
                SetIntIfHas(mat, "_MatCapBlendMode", 2); // Screen
                SetFloatIfHas(mat, "_MatCapBlend", 0.16f);
                SetFloatIfHas(mat, "_MatCapLod", 2.0f);
                SetColorIfHas(mat, "_MatCapColor", new Color(1.0f, 0.96f, 0.93f, 1f));
                SetFloatIfHas(mat, "_MatCapEnableLighting", 0.35f);
            }

            ApplyDirectionalCelRim(mat, new Color(0.96f, 0.94f, 0.95f, 0.55f), 0.46f, 0.14f, 4.2f, 1.0f, -0.22f, 2);
            ApplyColorMatchedOutline(mat, mainTex, new Color(0.45f, 0.20f, 0.18f, 1f), 0.088f, 0.08f, new Vector4(0f, 1.05f, 1.00f, 1.00f));
        }

        private static void ApplyHairPreset(
            Material mat,
            Texture2D mainTex,
            Texture2D nativeSphere,
            string sphereMode,
            float uvLuma,
            bool writeBangsStencil)
        {
            bool isDarkHair = uvLuma < 85f;
            if (isDarkHair)
            {
                SetColorIfHas(mat, "_Color", new Color(1.54f, 1.18f, 1.07f, 1f));
                SetVectorIfHas(mat, "_MainTexHSVG", new Vector4(0.010f, 1.08f, 1.30f, 0.94f));
            }
            else
            {
                SetColorIfHas(mat, "_Color", Color.white);
                SetVectorIfHas(mat, "_MainTexHSVG", new Vector4(0f, 1f, 1f, 1f));
            }
            SetFloatIfHas(mat, "_UseEmission", 0f);

            SetFloatIfHas(mat, "_AsUnlit", 0.28f);
            SetFloatIfHas(mat, "_LightMinLimit", 0.44f);
            SetFloatIfHas(mat, "_LightMaxLimit", 1.04f);
            SetVectorIfHas(mat, "_LightDirectionOverride", new Vector4(0.18f, 0.26f, 0.92f, 0f));
            SetFloatIfHas(mat, "_UseShadow", 1f);
            SetFloatIfHas(mat, "_ShadowStrength", 0.18f);
            SetFloatIfHas(mat, "_ShadowReceive", 0.0f);
            SetFloatIfHas(mat, "_ShadowNormalStrength", 0.12f);
            SetColorIfHas(mat, "_ShadowColor", new Color(0.78f, 0.64f, 0.65f, 1f));
            SetFloatIfHas(mat, "_ShadowBorder", 0.34f);
            SetFloatIfHas(mat, "_ShadowBlur", 0.62f);
            SetColorIfHas(mat, "_ShadowBorderColor", new Color(0.92f, 0.50f, 0.48f, 1f));
            SetFloatIfHas(mat, "_ShadowBorderRange", 0.04f);

            // Keep hair purely matte without MatCaps, reflections, glitter, or backlight haze.
            SetFloatIfHas(mat, "_UseMatCap", 0f);
            SetFloatIfHas(mat, "_UseMatCap2nd", 0f);
            SetFloatIfHas(mat, "_UseReflection", 0f);
            SetFloatIfHas(mat, "_UseBacklight", 0f);
            SetFloatIfHas(mat, "_UseGlitter", 0f);

            ApplyDirectionalCelRim(
                mat,
                new Color(0.84f, 0.78f, 0.76f, 0.28f),
                0.56f,
                0.14f,
                9.0f,
                1.0f,
                -0.45f,
                0);
            SetFloatIfHas(mat, "_RimBackfaceMask", 1.0f);

            if (writeBangsStencil)
            {
                SetIntIfHas(mat, "_Cull", 2);
                SetIntIfHas(mat, "_ZWrite", 1);
                SetIntIfHas(mat, "_StencilRef", 2);
                SetIntIfHas(mat, "_StencilReadMask", 255);
                SetIntIfHas(mat, "_StencilWriteMask", 255);
                SetFloatIfHas(mat, "_StencilComp", 8f); // Always
                SetFloatIfHas(mat, "_StencilPass", 2f); // Replace
                SetFloatIfHas(mat, "_StencilFail", 0f); // Keep
                SetFloatIfHas(mat, "_StencilZFail", 0f); // Keep

                SetFloatIfHas(mat, "_UseMain2ndTex", 0f);
                SetIntIfHas(mat, "_AlphaMaskMode", 0);
            }
        }

        private static void ApplyBrowLashPreset(Material mat)
        {
            SetColorIfHas(mat, "_Color", new Color(1.06f, 0.86f, 0.84f, 1.0f));
            SetVectorIfHas(mat, "_MainTexHSVG", new Vector4(0.010f, 1.00f, 1.10f, 0.92f));
            SetFloatIfHas(mat, "_Cutoff", 0.45f);
            SetFloatIfHas(mat, "_LightMinLimit", 0.36f);
            SetFloatIfHas(mat, "_UseShadow", 1f);
            SetFloatIfHas(mat, "_ShadowReceive", 0.0f);
            SetColorIfHas(mat, "_ShadowColor", new Color(0.80f, 0.62f, 0.64f, 1f));
            SetFloatIfHas(mat, "_UseEmission", 1f);
            SetColorIfHas(mat, "_EmissionColor", new Color(0.028f, 0.012f, 0.012f, 1f));
            SetFloatIfHas(mat, "_EmissionMainStrength", 0.0f);
            SetIntIfHas(mat, "_EmissionBlendMode", 1);
            SetFloatIfHas(mat, "_EmissionBlend", 1.0f);
        }

        private static Material CreateBrowOverlayMaterial(string baseName, Texture2D mainTex, string matOutDir)
        {
            Shader transShader = Shader.Find("Hidden/lilToonTransparent");
            if (transShader == null) return null;

            var overlay = new Material(transShader) { name = baseName + "_Overlay" };
            if (mainTex != null)
            {
                overlay.SetTexture("_MainTex", mainTex);
            }
            SetColorIfHas(overlay, "_Color", new Color(1.0f, 0.92f, 0.90f, 0.18f));
            SetIntIfHas(overlay, "_Cull", 0);
            SetIntIfHas(overlay, "_ZWrite", 0);
            SetIntIfHas(overlay, "_ZTest", 8); // Always
            SetIntIfHas(overlay, "_StencilRef", 2);
            SetIntIfHas(overlay, "_StencilReadMask", 255);
            SetIntIfHas(overlay, "_StencilWriteMask", 0);
            SetFloatIfHas(overlay, "_StencilComp", 3f); // Equal
            SetFloatIfHas(overlay, "_StencilPass", 0f); // Keep
            SetFloatIfHas(overlay, "_StencilFail", 0f); // Keep
            SetFloatIfHas(overlay, "_StencilZFail", 0f); // Keep
            SetFloatIfHas(overlay, "_UseShadow", 0f);
            SetFloatIfHas(overlay, "_AsUnlit", 0.35f);
            SetFloatIfHas(overlay, "_LightMinLimit", 0.42f);
            overlay.renderQueue = 2470;

            string assetPath = AssetDatabase.GenerateUniqueAssetPath($"{matOutDir}/{SanitizeFileName(overlay.name)}.mat");
            AssetDatabase.CreateAsset(overlay, assetPath);
            return overlay;
        }

        private static void ApplyIrisPreset(Material mat, Texture2D nativeSphere, string sphereMode)
        {
            SetColorIfHas(mat, "_Color", Color.white);
            SetFloatIfHas(mat, "_Cutoff", 0.30f);
            SetFloatIfHas(mat, "_LightMinLimit", 0.58f);
            SetFloatIfHas(mat, "_UseShadow", 1f);
            SetFloatIfHas(mat, "_ShadowStrength", 0.18f);
            SetFloatIfHas(mat, "_ShadowReceive", 0.0f);
            SetColorIfHas(mat, "_ShadowColor", new Color(0.88f, 0.80f, 0.88f, 1f));

            SetFloatIfHas(mat, "_UseEmission", 1f);
            SetColorIfHas(mat, "_EmissionColor", new Color(0.16f, 0.13f, 0.15f, 1f));
            SetFloatIfHas(mat, "_EmissionMainStrength", 1.0f);
            SetIntIfHas(mat, "_EmissionBlendMode", 1);
            SetFloatIfHas(mat, "_EmissionBlend", 1.0f);

            if (nativeSphere != null && sphereMode == "add")
            {
                SetFloatIfHas(mat, "_UseMatCap", 1f);
                mat.SetTexture("_MatCapTex", nativeSphere);
                SetIntIfHas(mat, "_MatCapBlendMode", 1);
                SetFloatIfHas(mat, "_MatCapBlend", 0.32f);
            }
        }

        private static void ApplyVisorPreset(Material mat, Texture2D nativeSphere, string sphereMode)
        {
            SetIntIfHas(mat, "_ZWrite", 0);
            SetColorIfHas(mat, "_Color", new Color(0.18f, 0.18f, 0.24f, 0.56f));
            SetFloatIfHas(mat, "_LightMinLimit", 0.30f);
            SetFloatIfHas(mat, "_UseShadow", 1f);
            SetFloatIfHas(mat, "_ShadowReceive", 0.0f);
            SetColorIfHas(mat, "_ShadowColor", new Color(0.74f, 0.72f, 0.88f, 1f));

            Texture2D visorCap = AssetDatabase.LoadAssetAtPath<Texture2D>(VisorMatCapPath);
            if (visorCap != null)
            {
                SetFloatIfHas(mat, "_UseMatCap", 1f);
                mat.SetTexture("_MatCapTex", visorCap);
                SetIntIfHas(mat, "_MatCapBlendMode", 1);
                SetFloatIfHas(mat, "_MatCapBlend", 0.20f);
                SetColorIfHas(mat, "_MatCapColor", new Color(0.85f, 0.90f, 1.12f, 1f));
                SetIntIfHas(mat, "_MatCapApplyTransparency", 0);
                SetFloatIfHas(mat, "_MatCapEnableLighting", 0.0f);
            }
            else if (nativeSphere != null && sphereMode == "add")
            {
                SetFloatIfHas(mat, "_UseMatCap", 1f);
                mat.SetTexture("_MatCapTex", nativeSphere);
                SetIntIfHas(mat, "_MatCapBlendMode", 1);
                SetFloatIfHas(mat, "_MatCapBlend", 0.35f);
            }

            ApplyDirectionalCelRim(mat, new Color(0.94f, 0.96f, 1.00f, 0.34f), 0.38f, 0.075f, 3.2f, 1.0f, -0.35f, 0);
        }

        private static void ApplyMetalPreset(Material mat, Texture2D mainTex, Texture2D nativeSphere, string sphereMode)
        {
            SetColorIfHas(mat, "_Color", Color.white);
            SetFloatIfHas(mat, "_LightMinLimit", 0.36f);
            SetFloatIfHas(mat, "_UseShadow", 1f);
            SetColorIfHas(mat, "_ShadowColor", new Color(0.82f, 0.80f, 0.92f, 1f));

            if (nativeSphere != null && (sphereMode == "add" || sphereMode == "multiply"))
            {
                SetFloatIfHas(mat, "_UseMatCap", 1f);
                mat.SetTexture("_MatCapTex", nativeSphere);
                SetIntIfHas(mat, "_MatCapBlendMode", sphereMode == "multiply" ? 3 : 1);
                SetFloatIfHas(mat, "_MatCapBlend", 0.45f);
            }

            ApplyDirectionalCelRim(mat, new Color(1.0f, 0.98f, 1.0f, 1f), 0.50f, 0.065f, 3.6f, 0.92f, 0.08f);
            ApplyColorMatchedOutline(mat, mainTex, new Color(0.38f, 0.34f, 0.46f, 1f), 0.078f, 0.08f, new Vector4(0f, 1.10f, 0.98f, 1.02f));
        }

        private static void ApplyClothLightPreset(Material mat, Texture2D mainTex, Texture2D nativeSphere, string sphereMode)
        {
            SetColorIfHas(mat, "_Color", Color.white);
            SetFloatIfHas(mat, "_LightMinLimit", 0.25f);
            SetFloatIfHas(mat, "_LightMaxLimit", 1.00f);
            SetFloatIfHas(mat, "_UseShadow", 1f);
            SetFloatIfHas(mat, "_ShadowStrength", 0.84f);
            SetFloatIfHas(mat, "_ShadowReceive", 0.10f);
            SetColorIfHas(mat, "_ShadowColor", new Color(0.76f, 0.78f, 0.96f, 1f));
            SetFloatIfHas(mat, "_ShadowBorder", 0.50f);
            SetFloatIfHas(mat, "_ShadowBlur", 0.11f);

            if (nativeSphere != null && sphereMode == "add")
            {
                SetFloatIfHas(mat, "_UseMatCap", 1f);
                mat.SetTexture("_MatCapTex", nativeSphere);
                SetIntIfHas(mat, "_MatCapBlendMode", 1);
                SetFloatIfHas(mat, "_MatCapBlend", 0.06f);
            }

            ApplyDirectionalCelRim(
                mat,
                new Color(0.98f, 0.97f, 1.00f, 0.70f),
                0.38f,
                0.075f,
                3.8f,
                1.0f,
                -0.22f,
                0,
                new Color(0.96f, 0.96f, 1.00f, 0.56f),
                0.44f,
                0.085f,
                -0.36f);
            ApplyColorMatchedOutline(mat, mainTex, new Color(0.45f, 0.42f, 0.48f, 1f), 0.084f, 0.08f, new Vector4(0f, 1.05f, 1.00f, 1.00f));
        }

        private static void ApplyClothAccentPreset(
            Material mat,
            Texture2D mainTex,
            JObject matInfo,
            Texture2D nativeSphere,
            string sphereMode,
            float uvLuma)
        {
            SetColorIfHas(mat, "_Color", Color.white);
            SetFloatIfHas(mat, "_LightMinLimit", 0.25f);
            SetFloatIfHas(mat, "_LightMaxLimit", uvLuma < 90f ? 1.06f : 0.98f);
            SetFloatIfHas(mat, "_UseShadow", 1f);
            SetFloatIfHas(mat, "_ShadowStrength", 0.82f);
            SetFloatIfHas(mat, "_ShadowReceive", 0.10f);

            Color shadowCol = new Color(0.83f, 0.73f, 0.88f, 1f);
            if (matInfo["toon_ramp"] is JObject ramp && ramp["shadow_rgb"] is JArray arr && arr.Count >= 3)
            {
                float r = Mathf.Max(arr[0].Value<float>() / 255f, 0.72f);
                float g = Mathf.Max(arr[1].Value<float>() / 255f, 0.66f);
                float b = Mathf.Max(arr[2].Value<float>() / 255f, 0.80f);
                shadowCol = new Color(r, g, b, 1f);
            }
            SetColorIfHas(mat, "_ShadowColor", shadowCol);
            SetFloatIfHas(mat, "_ShadowBorder", 0.48f);
            SetFloatIfHas(mat, "_ShadowBlur", 0.10f);

            if (nativeSphere != null && sphereMode == "add")
            {
                SetFloatIfHas(mat, "_UseMatCap", 1f);
                mat.SetTexture("_MatCapTex", nativeSphere);
                SetIntIfHas(mat, "_MatCapBlendMode", 1);
                SetFloatIfHas(mat, "_MatCapBlend", 0.08f);
            }

            ApplyDirectionalCelRim(
                mat,
                new Color(0.98f, 0.96f, 1.00f, 0.74f),
                0.40f,
                0.075f,
                4.0f,
                1.0f,
                -0.25f,
                0,
                new Color(0.96f, 0.95f, 1.00f, 0.58f),
                0.46f,
                0.085f,
                -0.36f);
            ApplyColorMatchedOutline(mat, mainTex, new Color(0.38f, 0.27f, 0.38f, 1f), 0.088f, 0.08f, new Vector4(0f, 1.12f, 0.96f, 1.02f));
        }

        private static void ApplyDirectionalCelRim(
            Material mat,
            Color rimColor,
            float border,
            float blur,
            float fresnelPower,
            float dirStrength,
            float dirRange,
            int blendMode = 0,
            Color? indirRimColor = null,
            float indirBorder = 0.56f,
            float indirBlur = 0.085f,
            float indirRange = -0.25f)
        {
            SetFloatIfHas(mat, "_UseRim", 1f);
            SetColorIfHas(mat, "_RimColor", rimColor);
            if (indirRimColor.HasValue)
            {
                SetColorIfHas(mat, "_RimIndirColor", indirRimColor.Value);
                SetFloatIfHas(mat, "_RimIndirBorder", indirBorder);
                SetFloatIfHas(mat, "_RimIndirBlur", indirBlur);
                SetFloatIfHas(mat, "_RimIndirRange", indirRange);
            }
            else
            {
                SetColorIfHas(mat, "_RimIndirColor", new Color(0f, 0f, 0f, 0f));
                SetFloatIfHas(mat, "_RimIndirBorder", 1.0f);
            }
            SetFloatIfHas(mat, "_RimBorder", border);
            SetFloatIfHas(mat, "_RimBlur", blur);
            SetFloatIfHas(mat, "_RimFresnelPower", fresnelPower);
            SetFloatIfHas(mat, "_RimDirStrength", dirStrength);
            SetFloatIfHas(mat, "_RimDirRange", dirRange);
            SetFloatIfHas(mat, "_RimEnableLighting", 0.05f);
            SetFloatIfHas(mat, "_RimShadowMask", 0.0f);
            SetIntIfHas(mat, "_RimBlendMode", blendMode);
        }

        private static void ApplyColorMatchedOutline(
            Material mat,
            Texture2D outlineTex,
            Color outlineColor,
            float width,
            float enableLighting = 0.08f,
            Vector4? outlineHsvg = null)
        {
            SetTextureIfHas(mat, "_OutlineTex", outlineTex != null ? outlineTex : Texture2D.whiteTexture);
            SetColorIfHas(mat, "_OutlineColor", outlineColor);
            SetColorIfHas(mat, "_OutlineLitColor", new Color(0f, 0f, 0f, 0f));
            SetIntIfHas(mat, "_OutlineLitApplyTex", 0);
            SetFloatIfHas(mat, "_OutlineWidth", width);
            SetFloatIfHas(mat, "_OutlineFixWidth", 0.90f);
            SetIntIfHas(mat, "_OutlineVertexR2Width", 2);
            SetIntIfHas(mat, "_OutlineDeleteMesh", 1);
            SetFloatIfHas(mat, "_OutlineEnableLighting", enableLighting);
            SetVectorIfHas(mat, "_OutlineTexHSVG", outlineHsvg ?? new Vector4(0f, 1.08f, 0.98f, 1.02f));
        }

        private static string ResolveShaderName(
            string role,
            bool isSemiTransparent,
            bool isCutout,
            bool transparentAddSphereEyeHighlight)
        {
            if (transparentAddSphereEyeHighlight || role == "hidden" || role == "face_overlay" || role == "visor" || role == "cloth_transparent" || role == "hair_bangs")
            {
                return "Hidden/lilToonTransparent";
            }

            if (role == "face" || role == "skin" || role == "cloth_light" || role == "cloth_accent" || role == "metal_gem")
            {
                return isCutout ? "Hidden/lilToonCutoutOutline" : "Hidden/lilToonOutline";
            }

            if (role == "eye_highlight" && isSemiTransparent)
            {
                return "Hidden/lilToonTransparent";
            }

            return isCutout ? "Hidden/lilToonCutout" : "lilToon";
        }

        // Persist the same PNG sampling and material values used by the LookDev player.
        public static void ApplyAppearance(JObject profile, string assetDir, Dictionary<string, Material> materials)
        {
            if (profile == null) return;
            var textures = new Dictionary<string, Texture2D>(StringComparer.Ordinal);
            foreach (var binding in ((JObject)profile["materials"]).Properties())
            {
                var style = (JObject)profile["styles"][binding.Name];
                foreach (string name in binding.Value.Values<string>())
                {
                    if (!materials.TryGetValue(name, out Material mat))
                        throw new InvalidDataException($"Unknown material '{name}' for appearance style '{binding.Name}'.");
                    foreach (var group in style.Properties())
                    {
                        if (group.Name == "render_queue") { mat.renderQueue = group.Value.Value<int>(); continue; }
                        foreach (var prop in ((JObject)group.Value).Properties())
                        {
                            string key = prop.Name;
                            JToken val = prop.Value;
                            switch (group.Name)
                            {
                                case "floats": SetFloatIfHas(mat, key, val.Value<float>()); break;
                                case "ints": SetIntIfHas(mat, key, val.Value<int>()); break;
                                case "colors": SetColorIfHas(mat, key, ReadColor4(val, Color.white)); break;
                                case "vectors": SetVectorIfHas(mat, key, (Vector4)ReadColor4(val, Color.clear)); break;
                                case "textures":
                                    bool linear = val is JObject data && data.Value<bool>("linear");
                                    string file = val is JObject info ? info.Value<string>("path") : val.Value<string>();
                                    string stem = Path.GetFileNameWithoutExtension(file) + (linear ? "_linear" : "_srgb");
                                    if (!textures.TryGetValue(stem, out Texture2D texture))
                                    {
                                        texture = new Texture2D(2, 2, TextureFormat.RGBA32, true, linear)
                                        {
                                            name = stem, wrapMode = TextureWrapMode.Clamp, filterMode = FilterMode.Bilinear
                                        };
                                        byte[] png = File.ReadAllBytes(Path.Combine(assetDir, "LookDev", file + ".bytes"));
                                        if (!ImageConversion.LoadImage(texture, png))
                                            throw new InvalidDataException($"Failed to decode appearance texture '{file}'.");
                                        // These atlases overlap briefly during wardrobe changes. Preserve
                                        // their authored resolution with GPU-native compression on Windows.
                                        if (texture.width >= 1024 && texture.height >= 1024)
                                            EditorUtility.CompressTexture(texture, TextureFormat.BC7, TextureCompressionQuality.Best);
                                        AssetDatabase.CreateAsset(texture, assetDir + "/Generated/" + stem + ".asset");
                                        textures[stem] = texture;
                                    }
                                    SetTextureIfHas(mat, key, texture);
                                    break;
                                default: throw new InvalidDataException($"Unknown material property group '{group.Name}'.");
                            }
                        }
                    }
                    EditorUtility.SetDirty(mat);
                }
            }
        }

        private static Texture2D LoadStagingTexture(string stagingAssetDir, string relativePath, bool isData)
        {
            if (string.IsNullOrWhiteSpace(relativePath)) return null;
            string normalized = relativePath.Replace('\\', '/').TrimStart('/');
            string assetPath = $"{stagingAssetDir}/{normalized}";
            if (!File.Exists(assetPath)) return null;

            if (AssetImporter.GetAtPath(assetPath) is TextureImporter importer)
            {
                bool dirty = false;
                if (importer.sRGBTexture != !isData)
                {
                    importer.sRGBTexture = !isData;
                    dirty = true;
                }
                if (importer.alphaIsTransparency != !isData)
                {
                    importer.alphaIsTransparency = !isData;
                    dirty = true;
                }
                if (importer.maxTextureSize < 2048)
                {
                    importer.maxTextureSize = 2048;
                    dirty = true;
                }
                if (dirty) importer.SaveAndReimport();
            }

            return AssetDatabase.LoadAssetAtPath<Texture2D>(assetPath);
        }

        private static void EnsureSkinPorcelainMatCap()
        {
            const int size = 256;
            var tex = new Texture2D(size, size, TextureFormat.RGBA32, false, false);
            for (int y = 0; y < size; y++)
            {
                float ny = (y / (float)(size - 1)) * 2f - 1f;
                for (int x = 0; x < size; x++)
                {
                    float nx = (x / (float)(size - 1)) * 2f - 1f;
                    float dx = nx * 0.9f;
                    float dy = (ny - 0.15f) * 1.05f;
                    float d2 = dx * dx + dy * dy;
                    float glow = Mathf.Exp(-d2 * 2.8f) * 0.42f;
                    tex.SetPixel(x, y, new Color(glow * 1.0f, glow * 0.94f, glow * 0.90f, 1f));
                }
            }
            tex.Apply();
            File.WriteAllBytes(SkinMatCapPath, tex.EncodeToPNG());
            UnityEngine.Object.DestroyImmediate(tex);
        }

        private static void EnsureHairAngelRingMatCap()
        {
            const int size = 256;
            var tex = new Texture2D(size, size, TextureFormat.RGBA32, false, false);
            for (int y = 0; y < size; y++)
            {
                float ny = (y / (float)(size - 1)) * 2f - 1f;
                for (int x = 0; x < size; x++)
                {
                    float nx = (x / (float)(size - 1)) * 2f - 1f;
                    float r2 = nx * nx + ny * ny;
                    if (r2 > 1.0f)
                    {
                        tex.SetPixel(x, y, Color.black);
                        continue;
                    }
                    float archY = 0.28f - 0.14f * (nx * nx);
                    float band1 = Mathf.Exp(-Mathf.Pow((ny - archY) / 0.13f, 2f)) * ProceduralMaskBaker.SmoothStepRange(1.0f, 0.2f, Mathf.Abs(nx));
                    float band2 = Mathf.Exp(-Mathf.Pow((ny + 0.08f) / 0.22f, 2f)) * 0.25f * ProceduralMaskBaker.SmoothStepRange(1.0f, 0.3f, Mathf.Abs(nx));
                    float v = Mathf.Clamp01(band1 * 0.85f + band2);
                    tex.SetPixel(x, y, new Color(v * 1.0f, v * 0.85f, v * 0.78f, 1f));
                }
            }
            tex.Apply();
            File.WriteAllBytes(HairMatCapPath, tex.EncodeToPNG());
            UnityEngine.Object.DestroyImmediate(tex);
        }

        private static void EnsureVisorSheenMatCap()
        {
            const int size = 256;
            var tex = new Texture2D(size, size, TextureFormat.RGBA32, false, false);
            Color cyan = new Color(0.30f, 0.86f, 1.0f, 1f);
            Color violet = new Color(0.76f, 0.40f, 1.0f, 1f);
            Color pink = new Color(1.0f, 0.46f, 0.88f, 1f);
            Color ice = new Color(0.96f, 0.98f, 1.0f, 1f);

            for (int y = 0; y < size; y++)
            {
                float ny = (y / (float)(size - 1)) * 2f - 1f;
                for (int x = 0; x < size; x++)
                {
                    float nx = (x / (float)(size - 1)) * 2f - 1f;
                    float r = Mathf.Sqrt(nx * nx + ny * ny);
                    if (r > 1.04f)
                    {
                        tex.SetPixel(x, y, Color.black);
                        continue;
                    }

                    // Full-height vertical holographic prism bands cycling cyan -> neon violet -> magenta-pink.
                    float hPhase = Mathf.InverseLerp(-0.42f, 0.42f, nx);
                    Color irid = hPhase < 0.5f
                        ? Color.Lerp(cyan, violet, hPhase * 2f)
                        : Color.Lerp(violet, pink, (hPhase - 0.5f) * 2f);

                    float vertEnvelope = ProceduralMaskBaker.SmoothStepRange(1.04f, 0.95f, r);
                    float prismBand1 = Mathf.Exp(-Mathf.Pow((nx + 0.14f - 0.08f * ny) / 0.22f, 2f)) * 0.95f;
                    float prismBand2 = Mathf.Exp(-Mathf.Pow((nx - 0.24f - 0.06f * ny) / 0.18f, 2f)) * 0.78f;
                    float softBase = Mathf.Exp(-Mathf.Pow(nx / 0.62f, 2f)) * 0.42f;
                    float rim = Mathf.Clamp01((r - 0.65f) / 0.35f) * 0.35f;

                    Color col = (irid * (prismBand1 + softBase) + Color.Lerp(pink, ice, 0.45f) * prismBand2) * vertEnvelope
                              + Color.Lerp(cyan, violet, 0.5f) * rim;
                    tex.SetPixel(x, y, new Color(Mathf.Clamp01(col.r), Mathf.Clamp01(col.g), Mathf.Clamp01(col.b), 1f));
                }
            }
            tex.Apply();
            File.WriteAllBytes(VisorMatCapPath, tex.EncodeToPNG());
            UnityEngine.Object.DestroyImmediate(tex);
        }

        private static void EnsureFolder(string assetPath)
        {
            if (AssetDatabase.IsValidFolder(assetPath)) return;
            string parent = Path.GetDirectoryName(assetPath)?.Replace('\\', '/');
            if (!string.IsNullOrEmpty(parent)) EnsureFolder(parent);
            AssetDatabase.CreateFolder(parent, Path.GetFileName(assetPath));
        }

        private static Color ReadColor4(JToken token, Color fallback)
        {
            if (!(token is JArray arr) || arr.Count < 3) return fallback;
            float r = arr[0].Value<float>();
            float g = arr[1].Value<float>();
            float b = arr[2].Value<float>();
            float a = arr.Count >= 4 ? arr[3].Value<float>() : 1f;
            return new Color(r, g, b, a);
        }

        private static Color ReadTint3(JToken token, Color fallback)
        {
            if (!(token is JArray arr) || arr.Count < 3) return fallback;
            return new Color(
                Mathf.Clamp(arr[0].Value<float>(), 0.5f, 1.5f),
                Mathf.Clamp(arr[1].Value<float>(), 0.5f, 1.5f),
                Mathf.Clamp(arr[2].Value<float>(), 0.5f, 1.5f),
                1f);
        }

        private static string SanitizeFileName(string name)
        {
            char[] invalid = Path.GetInvalidFileNameChars();
            char[] buf = name.ToCharArray();
            for (int i = 0; i < buf.Length; i++)
            {
                if (Array.IndexOf(invalid, buf[i]) >= 0) buf[i] = '_';
            }
            return new string(buf);
        }

        private static void SetFloatIfHas(Material mat, string prop, float val)
        {
            if (mat.HasProperty(prop)) mat.SetFloat(prop, val);
        }

        private static void SetIntIfHas(Material mat, string prop, int val)
        {
            if (mat.HasProperty(prop)) mat.SetInt(prop, val);
        }

        private static void SetColorIfHas(Material mat, string prop, Color val)
        {
            if (mat.HasProperty(prop)) mat.SetColor(prop, val);
        }

        private static void SetVectorIfHas(Material mat, string prop, Vector4 val)
        {
            if (mat.HasProperty(prop)) mat.SetVector(prop, val);
        }

        private static void SetTextureIfHas(Material mat, string prop, Texture tex)
        {
            if (tex != null && mat.HasProperty(prop)) mat.SetTexture(prop, tex);
        }
    }
}
