using System;
using System.Collections.Generic;
using System.IO;
using System.Reflection;
using UnityEditor;
using UnityEditor.Build;
using UnityEditor.Build.Reporting;
using UnityEditor.SceneManagement;
using UnityEngine;
using UnityEngine.Rendering;
using UnityEngine.SceneManagement;
using YousaStage;

namespace YousaStage.Editor
{
    /// <summary>
    /// Headless Unity 6 project configurator and Windows x64 player builder for YousaStage.
    /// </summary>
    public static class StageBuilder
    {
        private const string MainScenePath = "Assets/Scenes/StageMain.unity";
        private const string LilToonDisableOptimizationDefine = "LILTOON_DISABLE_OPTIMIZATION";

        private static readonly string[] RequiredLilToonPassShaderNames =
        {
            "Hidden/ltspass_opaque",
            "Hidden/ltspass_cutout",
            "Hidden/ltspass_transparent",
        };

        private static readonly string[] RequiredLilToonFeatureDefines =
        {
            "#define LIL_FEATURE_SHADOW",
            "#define LIL_FEATURE_MAIN2ND",
            "#define LIL_FEATURE_MAIN_TONE_CORRECTION",
            "#define LIL_FEATURE_ALPHAMASK",
            "#define LIL_FEATURE_AlphaMask",
            "#define LIL_FEATURE_MATCAP",
            "#define LIL_FEATURE_MATCAP_2ND",
            "#define LIL_FEATURE_RIMLIGHT",
            "#define LIL_FEATURE_RIMLIGHT_DIRECTION",
            "#define LIL_FEATURE_BACKLIGHT",
            "#define LIL_FEATURE_EMISSION_1ST",
            "#define LIL_FEATURE_OUTLINE_TONE_CORRECTION",
            "#define LIL_FEATURE_OutlineTex",
        };

        private static readonly string[] AlwaysIncludedShaderNames =
        {
            "Standard",
            "VRM/MToon",
            "VRM10/MToon10",
            "UniGLTF/UniUnlit",
            "Hidden/UniGLTF/NormalMapExporter",
            "Hidden/YousaStage/StraightAlphaBlit",
            "Hidden/YousaStage/PostFx",
            "lilToon",
            "Hidden/lilToonOutline",
            "Hidden/lilToonCutout",
            "Hidden/lilToonCutoutOutline",
            "Hidden/lilToonTransparent",
            "Hidden/lilToonTransparentOutline",
            "Hidden/ltspass_opaque",
            "Hidden/ltspass_cutout",
            "Hidden/ltspass_transparent",
        };

        /// <summary>
        /// Configures Built-in RP PlayerSettings, QualitySettings, and AlwaysIncludedShaders.
        /// </summary>
        public static void ConfigureProjectSettings()
        {
            if (GraphicsSettings.currentRenderPipeline != null)
            {
                throw new InvalidOperationException(
                    "YousaStage requires the Built-in Render Pipeline (GraphicsSettings.currentRenderPipeline must be null).");
            }

            PlayerSettings.companyName = "YTavern";
            PlayerSettings.productName = "YousaStage";
            PlayerSettings.colorSpace = ColorSpace.Linear;
            PlayerSettings.meshDeformation = MeshDeformation.GPUBatched;
            // CRITICAL: Flip-model swapchain breaks D3D11 transparent layered/DWM window composition.
            PlayerSettings.useFlipModelSwapchain = false;
            PlayerSettings.runInBackground = true;
            PlayerSettings.SplashScreen.show = false;
            PlayerSettings.SplashScreen.showUnityLogo = false;
            PlayerSettings.fullScreenMode = FullScreenMode.Windowed;
            PlayerSettings.defaultIsNativeResolution = false;
            PlayerSettings.defaultScreenWidth = 1280;
            PlayerSettings.defaultScreenHeight = 720;
            PlayerSettings.resizableWindow = false;
            PlayerSettings.visibleInBackground = true;
            PlayerSettings.SetScriptingBackend(NamedBuildTarget.Standalone, ScriptingImplementation.Mono2x);
            PlayerSettings.SetApiCompatibilityLevel(NamedBuildTarget.Standalone, ApiCompatibilityLevel.NET_Unity_4_8);

            ConfigureAllQualityLevels();
            EnsureFullLilToonFeatures();
            EnsureAlwaysIncludedShaders();

            AssetDatabase.SaveAssets();
        }

        /// <summary>
        /// Ensures LILTOON_DISABLE_OPTIMIZATION is active and all required LIL_FEATURE_* defines exist in ltspass shaders.
        /// </summary>
        public static void EnsureFullLilToonFeatures()
        {
            EnsureLilToonDisableOptimizationDefine();

            List<string> missingBefore = FindMissingLilToonFeatureDefines();
            if (missingBefore.Count > 0)
            {
                Debug.LogWarning("[StageBuilder] Detected stripped lilToon pass shaders; restoring full features: " +
                                 string.Join(", ", missingBefore));
                RestoreFullLilToonShaderFeatures();
                AssetDatabase.Refresh(ImportAssetOptions.ForceSynchronousImport);

                List<string> missingAfter = FindMissingLilToonFeatureDefines();
                if (missingAfter.Count > 0)
                {
                    throw new InvalidOperationException(
                        "Failed to restore required lilToon feature defines: " + string.Join(", ", missingAfter));
                }
            }
        }

        private static void EnsureLilToonDisableOptimizationDefine()
        {
            string existing = PlayerSettings.GetScriptingDefineSymbols(NamedBuildTarget.Standalone) ?? string.Empty;
            string[] tokens = existing.Split(new[] { ';' }, StringSplitOptions.RemoveEmptyEntries);
            for (int i = 0; i < tokens.Length; i++)
            {
                if (string.Equals(tokens[i].Trim(), LilToonDisableOptimizationDefine, StringComparison.Ordinal))
                {
                    return;
                }
            }

            string updated = string.IsNullOrWhiteSpace(existing)
                ? LilToonDisableOptimizationDefine
                : existing.TrimEnd(';') + ";" + LilToonDisableOptimizationDefine;
            PlayerSettings.SetScriptingDefineSymbols(NamedBuildTarget.Standalone, updated);
        }

        private static List<string> FindMissingLilToonFeatureDefines()
        {
            var missing = new List<string>();
            foreach (string shaderName in RequiredLilToonPassShaderNames)
            {
                Shader shader = Shader.Find(shaderName);
                if (shader == null)
                {
                    missing.Add($"{shaderName}:SHADER_NOT_FOUND");
                    continue;
                }

                string assetPath = AssetDatabase.GetAssetPath(shader);
                if (string.IsNullOrEmpty(assetPath))
                {
                    missing.Add($"{shaderName}:EMPTY_ASSET_PATH");
                    continue;
                }

                string fullPath = Path.GetFullPath(assetPath);
                if (!File.Exists(fullPath))
                {
                    missing.Add($"{shaderName}:FILE_NOT_FOUND({fullPath})");
                    continue;
                }

                string sourceText = File.ReadAllText(fullPath);
                foreach (string defineLine in RequiredLilToonFeatureDefines)
                {
                    if (!sourceText.Contains(defineLine, StringComparison.Ordinal))
                    {
                        missing.Add($"{Path.GetFileName(fullPath)}:{defineLine}");
                    }
                }
            }
            return missing;
        }

        private static void RestoreFullLilToonShaderFeatures()
        {
            Type settingType = Type.GetType("lilToonSetting, lilToon.Editor");
            if (settingType == null)
            {
                throw new InvalidOperationException("Type 'lilToonSetting, lilToon.Editor' not found.");
            }

            const BindingFlags flags = BindingFlags.Static | BindingFlags.Public | BindingFlags.NonPublic;
            MethodInfo initMethod = settingType.GetMethod(
                "InitializeShaderSetting",
                flags,
                null,
                new[] { settingType.MakeByRefType() },
                null);
            MethodInfo turnOnAllMethod = settingType.GetMethod(
                "TurnOnAllShaderSetting",
                flags,
                null,
                new[] { settingType.MakeByRefType() },
                null);
            MethodInfo applyMethod = settingType.GetMethod(
                "ApplyShaderSetting",
                flags,
                null,
                new[] { settingType, typeof(string) },
                null);

            if (initMethod == null || turnOnAllMethod == null || applyMethod == null)
            {
                throw new InvalidOperationException("Required lilToonSetting static methods were not found via reflection.");
            }

            object[] settingArgs = new object[] { null };
            initMethod.Invoke(null, settingArgs);
            turnOnAllMethod.Invoke(null, settingArgs);

            Type optimizerType = Type.GetType("lilToon.lilOptimizer, lilToon.Editor");
            MethodInfo resetInputMethod = optimizerType?.GetMethod("ResetInputHLSL", flags, null, Type.EmptyTypes, null);
            resetInputMethod?.Invoke(null, null);

            applyMethod.Invoke(null, new object[] { settingArgs[0], "[YousaStage] Restored full lilToon shader features" });
        }

        /// <summary>
        /// Ensures Assets/Scenes/StageMain.unity exists, contains one root StageApp, and is the active BuildSettings scene.
        /// </summary>
        public static void EnsureMainScene()
        {
            const string scenesDir = "Assets/Scenes";
            if (!Directory.Exists(scenesDir))
            {
                Directory.CreateDirectory(scenesDir);
                AssetDatabase.Refresh();
            }

            Scene scene = File.Exists(MainScenePath)
                ? EditorSceneManager.OpenScene(MainScenePath, OpenSceneMode.Single)
                : EditorSceneManager.NewScene(NewSceneSetup.DefaultGameObjects, NewSceneMode.Single);

            bool dirty = !File.Exists(MainScenePath);

            StageApp[] existingApps = UnityEngine.Object.FindObjectsByType<StageApp>(FindObjectsSortMode.None);
            if (existingApps.Length == 0)
            {
                GameObject appObj = GameObject.Find("StageApp") ?? new GameObject("StageApp");
                appObj.AddComponent<StageApp>();
                dirty = true;
            }
            else if (existingApps.Length > 1)
            {
                for (int i = 1; i < existingApps.Length; i++)
                {
                    UnityEngine.Object.DestroyImmediate(existingApps[i].gameObject);
                }
                dirty = true;
            }

            if (dirty && !EditorSceneManager.SaveScene(scene, MainScenePath))
            {
                throw new IOException($"Failed to save scene at {MainScenePath}");
            }

            EditorBuildSettings.scenes = new[]
            {
                new EditorBuildSettingsScene(MainScenePath, true),
            };
            AssetDatabase.SaveAssets();
        }

        /// <summary>
        /// Configures project settings, ensures the main scene, and builds StandaloneWindows64 to .runtime/stage_player/YousaStage.exe.
        /// </summary>
        public static void BuildWindows64()
        {
            ConfigureProjectSettings();
            EnsureMainScene();

            string[] args = Environment.GetCommandLineArgs();
            int outputArgument = Array.IndexOf(args, "-stagePlayerOutput");
            if (outputArgument >= 0 && outputArgument + 1 == args.Length)
                throw new ArgumentException("-stagePlayerOutput needs a Windows player path.");
            string exePath = Path.GetFullPath(outputArgument >= 0 ? args[outputArgument + 1]
                : Path.Combine(Application.dataPath, "../../../.runtime/stage_player/YousaStage.exe"));
            string outputDir = Path.GetDirectoryName(exePath);
            if (!string.IsNullOrEmpty(outputDir))
            {
                Directory.CreateDirectory(outputDir);
            }

            var options = new BuildPlayerOptions
            {
                scenes = new[] { MainScenePath },
                locationPathName = exePath,
                target = BuildTarget.StandaloneWindows64,
                options = BuildOptions.None,
            };

            BuildReport report = BuildPipeline.BuildPlayer(options);
            EnsureFullLilToonFeatures();
            BuildSummary summary = report.summary;
            Debug.Log(
                $"[StageBuilder] BuildWindows64 result={summary.result} size={summary.totalSize} " +
                $"errors={summary.totalErrors} warnings={summary.totalWarnings} path={exePath}");

            if (summary.result != BuildResult.Succeeded)
            {
                Debug.LogError($"[StageBuilder] Build failed with {summary.totalErrors} error(s).");
                EditorApplication.Exit(1);
            }
        }

        private static void ConfigureAllQualityLevels()
        {
            int originalLevel = QualitySettings.GetQualityLevel();
            string[] names = QualitySettings.names;
            for (int i = 0; i < names.Length; i++)
            {
                QualitySettings.SetQualityLevel(i, true);
                QualitySettings.antiAliasing = 8;
                QualitySettings.vSyncCount = 0;
                QualitySettings.shadows = ShadowQuality.All;
                QualitySettings.shadowResolution = ShadowResolution.High;
                QualitySettings.shadowDistance = 15f;
            }
            if (originalLevel >= 0 && originalLevel < names.Length)
            {
                QualitySettings.SetQualityLevel(originalLevel, true);
            }
        }

        private static void EnsureAlwaysIncludedShaders()
        {
            UnityEngine.Object[] assets = AssetDatabase.LoadAllAssetsAtPath("ProjectSettings/GraphicsSettings.asset");
            if (assets == null || assets.Length == 0)
            {
                throw new InvalidOperationException("Failed to load ProjectSettings/GraphicsSettings.asset.");
            }

            var serializedGraphics = new SerializedObject(assets[0]);
            SerializedProperty alwaysIncluded = serializedGraphics.FindProperty("m_AlwaysIncludedShaders");
            if (alwaysIncluded == null || !alwaysIncluded.isArray)
            {
                throw new InvalidOperationException("Property m_AlwaysIncludedShaders not found on GraphicsSettings.");
            }

            bool modified = false;
            foreach (string shaderName in AlwaysIncludedShaderNames)
            {
                Shader shader = Shader.Find(shaderName);
                if (shader == null)
                {
                    Debug.Log($"[StageBuilder] Optional shader not found (skipped): {shaderName}");
                    continue;
                }

                if (ContainsShader(alwaysIncluded, shader))
                {
                    continue;
                }

                int insertIndex = alwaysIncluded.arraySize;
                alwaysIncluded.InsertArrayElementAtIndex(insertIndex);
                alwaysIncluded.GetArrayElementAtIndex(insertIndex).objectReferenceValue = shader;
                modified = true;
                Debug.Log($"[StageBuilder] Added AlwaysIncludedShader: {shaderName}");
            }

            if (modified)
            {
                serializedGraphics.ApplyModifiedPropertiesWithoutUndo();
            }
        }

        private static bool ContainsShader(SerializedProperty shaderArray, Shader target)
        {
            for (int i = 0; i < shaderArray.arraySize; i++)
            {
                if (shaderArray.GetArrayElementAtIndex(i).objectReferenceValue == target)
                {
                    return true;
                }
            }

            return false;
        }
    }

    internal sealed class YousaLilToonPreprocessGuard : IPreprocessBuildWithReport
    {
        public int callbackOrder => 200;

        public void OnPreprocessBuild(BuildReport report)
        {
            StageBuilder.EnsureFullLilToonFeatures();
        }
    }
}
