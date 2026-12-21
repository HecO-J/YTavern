using System;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using Newtonsoft.Json;
using Newtonsoft.Json.Linq;
using UnityEditor;
using UnityEngine;
using VRM;

namespace YousaStage.Editor
{
    /// <summary>
    /// Headless Unity 6 batchmode builder turning Blender-exported FBX + pmx_manifest.json into an LZ4 .yousapack bundle.
    /// </summary>
    public static class YousaPackBuilder
    {
        public static void BuildFromCommandLine()
        {
            string[] argv = Environment.GetCommandLineArgs();
            string outfitId = ReadArg(argv, "-outfitId") ?? "outfit";
            string assetDir = ReadArg(argv, "-assetDir") ?? throw new ArgumentException("Missing -assetDir");
            string outBundle = ReadArg(argv, "-outBundle") ?? throw new ArgumentException("Missing -outBundle");
            string outAudit = ReadArg(argv, "-outAudit");

            assetDir = assetDir.Replace('\\', '/').TrimEnd('/');
            string manifestPath = assetDir + "/pmx_manifest.json";
            string fbxPath = assetDir + "/model.fbx";
            if (!File.Exists(manifestPath)) throw new FileNotFoundException("Missing pmx_manifest.json", manifestPath);
            if (!File.Exists(fbxPath)) throw new FileNotFoundException("Missing model.fbx", fbxPath);

            AssetDatabase.Refresh(ImportAssetOptions.ForceSynchronousImport);
            StageBuilder.EnsureFullLilToonFeatures();
            LivestreamMaterialFactory.EnsureProceduralMatCaps();

            JObject manifest = JObject.Parse(File.ReadAllText(manifestPath));
            var importer = AssetImporter.GetAtPath(fbxPath) as ModelImporter;
            if (importer == null) throw new InvalidOperationException($"ModelImporter not found for {fbxPath}");

            // Pass 1: Generic import preserving exact anime normals and tangents.
            importer.animationType = ModelImporterAnimationType.Generic;
            importer.isReadable = true;
            importer.optimizeGameObjects = false;
            importer.importBlendShapes = true;
            importer.importNormals = ModelImporterNormals.Import;
            importer.importBlendShapeNormals = ModelImporterNormals.None;
            importer.importTangents = ModelImporterTangents.CalculateMikk;
            importer.materialImportMode = ModelImporterMaterialImportMode.ImportStandard;
            importer.materialName = ModelImporterMaterialName.BasedOnMaterialName;
            importer.SaveAndReimport();

            GameObject rawFbx = AssetDatabase.LoadAssetAtPath<GameObject>(fbxPath);
            if (rawFbx == null) throw new InvalidOperationException($"Failed to load imported FBX at {fbxPath}");

            HumanDescription description;
            GameObject tposeTemp = UnityEngine.Object.Instantiate(rawFbx);
            try
            {
                tposeTemp.name = rawFbx.name;
                description = BuildHumanDescription(tposeTemp, manifest["human_bones"] as JObject);
            }
            finally
            {
                UnityEngine.Object.DestroyImmediate(tposeTemp);
            }

            // Create and remap lilToon livestream materials.
            string matDir = assetDir + "/Materials";
            string genDir = assetDir + "/Generated";
            EnsureFolder(matDir);
            EnsureFolder(genDir);

            var roleByMatName = new Dictionary<string, string>(StringComparer.Ordinal);
            var matByName = new Dictionary<string, Material>(StringComparer.Ordinal);
            var faceMatNames = new HashSet<string>(StringComparer.Ordinal);
            var skinMatNames = new HashSet<string>(StringComparer.Ordinal);
            var hairMatNames = new HashSet<string>(StringComparer.Ordinal);
            var bangsMatNames = new HashSet<string>(StringComparer.Ordinal);
            var reducedOutlineMatNames = new HashSet<string>(StringComparer.Ordinal);
            var browOverlayByMat = new Dictionary<Material, Material>();
            var matArray = manifest["materials"] as JArray ?? new JArray();
            var skinCalibration = manifest["skin_calibration"] as JObject;
            var usedShaderNames = new HashSet<string>(StringComparer.Ordinal);

            foreach (JObject matInfo in matArray.Children<JObject>())
            {
                string mName = matInfo.Value<string>("name") ?? string.Empty;
                string role = matInfo.Value<string>("role") ?? "cloth_accent";
                roleByMatName[mName] = role;
                if (role == "face") faceMatNames.Add(mName);
                if (role == "skin") skinMatNames.Add(mName);
                if (role == "hair") hairMatNames.Add(mName);
                if (role == "hair_bangs") bangsMatNames.Add(mName);
                if (IsSecondaryRibbonMaterial(mName)) reducedOutlineMatNames.Add(mName);

                Material mat = LivestreamMaterialFactory.CreateMaterial(matInfo, skinCalibration, assetDir, matDir, out Material overlay);
                matByName[mName] = mat;
                usedShaderNames.Add(mat.shader.name);
                if (overlay != null)
                {
                    browOverlayByMat[mat] = overlay;
                    usedShaderNames.Add(overlay.shader.name);
                }

                importer.AddRemap(new AssetImporter.SourceAssetIdentifier(typeof(Material), mName), mat);
            }

            // Pass 2: Humanoid Avatar creation + material remap.
            importer.animationType = ModelImporterAnimationType.Human;
            importer.avatarSetup = ModelImporterAvatarSetup.CreateFromThisModel;
            importer.importBlendShapeNormals = ModelImporterNormals.None;
            importer.humanDescription = description;
            importer.SaveAndReimport();

            AssetDatabase.Refresh(ImportAssetOptions.ForceSynchronousImport);

            // Build Character prefab with normalized +Z facing and optional Stencil brow-through-hair submesh.
            GameObject prefabAsset;
            string prefabPath = assetDir + "/Character.prefab";
            GameObject instance = UnityEngine.Object.Instantiate(AssetDatabase.LoadAssetAtPath<GameObject>(fbxPath));
            try
            {
                instance.name = "Character";
                instance.transform.SetPositionAndRotation(Vector3.zero, Quaternion.identity);
                EnsureAllRenderersRemapped(instance, matArray, matByName);

                Animator animator = instance.GetComponentInChildren<Animator>();
                if (animator == null || !animator.isHuman || animator.avatar == null || !animator.avatar.isValid)
                {
                    throw new InvalidOperationException("Imported FBX did not produce a valid Humanoid Animator.");
                }

                float eyeFwdZ = ComputeEyeForwardZ(animator);
                if (eyeFwdZ < 0f)
                {
                    Transform modelChild = animator.transform == instance.transform ? null : animator.transform;
                    if (modelChild != null)
                    {
                        modelChild.localRotation = Quaternion.Euler(0f, 180f, 0f) * modelChild.localRotation;
                    }
                    else
                    {
                        Transform rootBone = animator.GetBoneTransform(HumanBodyBones.Hips);
                        if (rootBone != null)
                        {
                            // Rotate mesh + skeleton container around origin if Animator sits directly on root.
                            var holder = new GameObject("ModelRoot");
                            holder.transform.SetParent(instance.transform, false);
                            var children = new List<Transform>();
                            foreach (Transform child in instance.transform)
                            {
                                if (child != holder.transform) children.Add(child);
                            }
                            foreach (Transform child in children)
                            {
                                child.SetParent(holder.transform, true);
                            }
                            holder.transform.localRotation = Quaternion.Euler(0f, 180f, 0f);
                        }
                    }
                }

                bool hasBangs = roleByMatName.Values.Any(r => r == "hair_bangs");
                int appendedSubmeshes = 0;
                if (hasBangs && browOverlayByMat.Count > 0)
                {
                    appendedSubmeshes = AppendBrowOverlaySubmesh(instance, browOverlayByMat, genDir);
                }

                bool bakedSmoothNormals = ProceduralMaskBaker.BakeAnimeSmoothNormals(
                    instance,
                    animator,
                    faceMatNames,
                    skinMatNames,
                    hairMatNames,
                    bangsMatNames,
                    genDir,
                    out int smoothedNormalVerts);

                bool bakedSmoothOutlines = ProceduralMaskBaker.BakeSmoothOutlineVertexColors(
                    instance,
                    animator,
                    faceMatNames,
                    skinMatNames,
                    reducedOutlineMatNames,
                    genDir,
                    out int faceZeroAlphaVerts,
                    out int skinZeroAlphaVerts);

                Texture2D neckMask = ProceduralMaskBaker.BakeNeckGradientMask(
                    instance, animator, skinMatNames, genDir + "/NeckGradientMask.png");
                bool bakedNeckMask = AssignMaskOrDisableMain2nd(matByName, skinMatNames, neckMask);

                Texture2D bangsMask = ProceduralMaskBaker.BakeBangsTipMask(
                    instance, animator, bangsMatNames, genDir + "/BangsTipMask.png");
                bool bakedBangsMask = AssignBangsAlphaMask(matByName, bangsMatNames, bangsMask);

                if (manifest["appearance"] is JObject appearance)
                {
                    var materials = new Dictionary<string, Material>(matByName, StringComparer.Ordinal);
                    foreach (Material overlay in browOverlayByMat.Values) materials[overlay.name] = overlay;
                    LivestreamMaterialFactory.ApplyAppearance(appearance, assetDir, materials);
                }
                AssetDatabase.SaveAssets();

                if (PrefabUtility.IsAnyPrefabInstanceRoot(instance))
                {
                    PrefabUtility.UnpackPrefabInstance(instance, PrefabUnpackMode.Completely, InteractionMode.AutomatedAction);
                }

                SpringBakeStats springStats = AttachSpringBonesAndColliders(
                    instance,
                    animator,
                    manifest["spring_chains"] as JObject);

                prefabAsset = PrefabUtility.SaveAsPrefabAsset(instance, prefabPath, out bool saved);
                if (!saved || prefabAsset == null)
                {
                    throw new IOException($"Failed to save prefab at {prefabPath}");
                }

                // Clear old AssetBundle assignments, then assign our bundle name cleanly.
                string bundleName = $"{outfitId}.yousapack".ToLowerInvariant();
                ClearAllAssetBundleNames();
                AssetDatabase.ImportAsset(prefabPath, ImportAssetOptions.ForceSynchronousImport);
                AssetImporter prefabImporter = AssetImporter.GetAtPath(prefabPath);
                prefabImporter.assetBundleName = bundleName;
                AssetDatabase.SaveAssets();

                string tempBuildDir = Path.Combine(Application.temporaryCachePath, "YousaPackOut_" + outfitId);
                if (Directory.Exists(tempBuildDir)) Directory.Delete(tempBuildDir, true);
                Directory.CreateDirectory(tempBuildDir);

                try
                {
                    AssetBundleManifest abManifest = BuildPipeline.BuildAssetBundles(
                        tempBuildDir,
                        BuildAssetBundleOptions.ChunkBasedCompression | BuildAssetBundleOptions.StrictMode,
                        BuildTarget.StandaloneWindows64);
                    if (abManifest == null)
                    {
                        throw new InvalidOperationException("BuildPipeline.BuildAssetBundles returned null.");
                    }

                    string builtFile = Path.Combine(tempBuildDir, bundleName);
                    if (!File.Exists(builtFile))
                    {
                        throw new FileNotFoundException($"Expected AssetBundle not produced: {builtFile}");
                    }

                    string fullOutBundle = Path.GetFullPath(outBundle);
                    Directory.CreateDirectory(Path.GetDirectoryName(fullOutBundle));
                    File.Copy(builtFile, fullOutBundle, true);

                    if (!string.IsNullOrEmpty(outAudit))
                    {
                        int layer2Count = manifest["layer2_prep"]?["applied"] is JArray app ? app.Count : 0;
                        WriteAudit(
                            outAudit,
                            instance,
                            animator,
                            usedShaderNames,
                            appendedSubmeshes,
                            bakedNeckMask,
                            bakedBangsMask,
                            bakedSmoothNormals,
                            smoothedNormalVerts,
                            bakedSmoothOutlines,
                            faceZeroAlphaVerts,
                            skinZeroAlphaVerts,
                            layer2Count,
                            importer.importBlendShapeNormals.ToString(),
                            fullOutBundle,
                            springStats);
                    }
                }
                finally
                {
                    ClearAllAssetBundleNames();
                    if (Directory.Exists(tempBuildDir)) Directory.Delete(tempBuildDir, true);
                }
            }
            finally
            {
                UnityEngine.Object.DestroyImmediate(instance);
            }
        }

        private static int AppendBrowOverlaySubmesh(
            GameObject root,
            Dictionary<Material, Material> browOverlayByMat,
            string genDir)
        {
            int appended = 0;
            SkinnedMeshRenderer[] renderers = root.GetComponentsInChildren<SkinnedMeshRenderer>(true);
            for (int r = 0; r < renderers.Length; r++)
            {
                SkinnedMeshRenderer smr = renderers[r];
                if (smr == null || smr.sharedMesh == null) continue;

                Material[] origMats = smr.sharedMaterials;
                var extraSlots = new List<(int subIdx, Material overlayMat)>();
                for (int i = 0; i < origMats.Length; i++)
                {
                    if (origMats[i] != null && browOverlayByMat.TryGetValue(origMats[i], out Material overlay))
                    {
                        extraSlots.Add((i, overlay));
                    }
                }

                if (extraSlots.Count == 0) continue;

                Mesh cloned = UnityEngine.Object.Instantiate(smr.sharedMesh);
                cloned.name = smr.sharedMesh.name + "_Livestream";
                int origCount = cloned.subMeshCount;
                cloned.subMeshCount = origCount + extraSlots.Count;

                var newMats = new Material[origMats.Length + extraSlots.Count];
                Array.Copy(origMats, newMats, origMats.Length);

                for (int k = 0; k < extraSlots.Count; k++)
                {
                    int srcSub = extraSlots[k].subIdx;
                    int dstSub = origCount + k;
                    int[] tris = cloned.GetTriangles(srcSub);
                    cloned.SetTriangles(tris, dstSub);
                    newMats[dstSub] = extraSlots[k].overlayMat;
                    appended++;
                }

                string meshPath = AssetDatabase.GenerateUniqueAssetPath($"{genDir}/{cloned.name}.asset");
                AssetDatabase.CreateAsset(cloned, meshPath);
                smr.sharedMesh = cloned;
                smr.sharedMaterials = newMats;
            }
            return appended;
        }

        private static HumanDescription BuildHumanDescription(GameObject model, JObject boneMap)
        {
            if (boneMap == null || boneMap.Count == 0)
            {
                throw new InvalidDataException("pmx_manifest.json human_bones map is empty.");
            }

            Transform[] transforms = model.GetComponentsInChildren<Transform>(true);
            var byName = transforms.ToLookup(t => t.name, StringComparer.Ordinal);
            var roles = new Dictionary<HumanBodyBones, Transform>();

            foreach (JProperty prop in boneMap.Properties())
            {
                if (!Enum.TryParse(prop.Name, out HumanBodyBones role)) continue;
                string srcName = prop.Value?.Value<string>();
                if (string.IsNullOrEmpty(srcName)) continue;
                Transform match = byName[srcName].FirstOrDefault();
                if (match != null)
                {
                    roles[role] = match;
                }
            }

            for (int i = 0; i < HumanTrait.BoneCount; i++)
            {
                if (HumanTrait.RequiredBone(i) && !roles.ContainsKey((HumanBodyBones)i))
                {
                    throw new InvalidDataException($"Missing required Humanoid bone: {HumanTrait.BoneName[i]}");
                }
            }

            Transform leftArm = roles[HumanBodyBones.LeftUpperArm];
            Transform rightArm = roles[HumanBodyBones.RightUpperArm];
            Vector3 up = (roles[HumanBodyBones.Head].position - roles[HumanBodyBones.Hips].position).normalized;
            Vector3 toLeft = Vector3.ProjectOnPlane(leftArm.position - rightArm.position, up).normalized;
            if (toLeft.sqrMagnitude > 0.5f)
            {
                AlignArm(leftArm, roles[HumanBodyBones.LeftLowerArm], roles[HumanBodyBones.LeftHand], toLeft);
                AlignArm(rightArm, roles[HumanBodyBones.RightLowerArm], roles[HumanBodyBones.RightHand], -toLeft);
            }

            return new HumanDescription
            {
                human = roles.Select(kv => new HumanBone
                {
                    humanName = HumanTrait.BoneName[(int)kv.Key],
                    boneName = kv.Value.name,
                    limit = new HumanLimit { useDefaultValues = true },
                }).ToArray(),
                skeleton = transforms.Select(t => new SkeletonBone
                {
                    name = t.name,
                    position = t.localPosition,
                    rotation = t.localRotation,
                    scale = t.localScale,
                }).ToArray(),
                upperArmTwist = 0.5f,
                lowerArmTwist = 0.5f,
                upperLegTwist = 0.5f,
                lowerLegTwist = 0.5f,
                armStretch = 0.05f,
                legStretch = 0.05f,
            };
        }

        private static void AlignArm(Transform arm, Transform elbow, Transform hand, Vector3 outwards)
        {
            if (arm == null || elbow == null || hand == null) return;
            arm.rotation = Quaternion.FromToRotation(elbow.position - arm.position, outwards) * arm.rotation;
            elbow.rotation = Quaternion.FromToRotation(hand.position - elbow.position, outwards) * elbow.rotation;
        }

        private static float ComputeEyeForwardZ(Animator animator)
        {
            Transform head = animator.GetBoneTransform(HumanBodyBones.Head);
            Transform leftEye = animator.GetBoneTransform(HumanBodyBones.LeftEye);
            Transform rightEye = animator.GetBoneTransform(HumanBodyBones.RightEye);
            if (head == null || leftEye == null || rightEye == null) return 1f;
            Vector3 eyeMid = 0.5f * (leftEye.position + rightEye.position);
            return (eyeMid - head.position).z;
        }

        private static bool AssignMaskOrDisableMain2nd(
            Dictionary<string, Material> matByName,
            HashSet<string> targetMatNames,
            Texture2D mask)
        {
            bool assigned = false;
            foreach (string mName in targetMatNames)
            {
                if (!matByName.TryGetValue(mName, out Material mat) || mat == null) continue;
                if (mask != null && mat.HasProperty("_Main2ndBlendMask"))
                {
                    mat.SetTexture("_Main2ndBlendMask", mask);
                    if (mat.HasProperty("_UseMain2ndTex")) mat.SetFloat("_UseMain2ndTex", 1f);
                    EditorUtility.SetDirty(mat);
                    assigned = true;
                }
                else if (mat.HasProperty("_UseMain2ndTex"))
                {
                    mat.SetFloat("_UseMain2ndTex", 0f);
                    EditorUtility.SetDirty(mat);
                }
            }
            return assigned;
        }

        private static bool AssignBangsAlphaMask(
            Dictionary<string, Material> matByName,
            HashSet<string> bangsMatNames,
            Texture2D mask)
        {
            bool assigned = false;
            foreach (string mName in bangsMatNames)
            {
                if (!matByName.TryGetValue(mName, out Material mat) || mat == null) continue;
                if (mat.HasProperty("_UseMain2ndTex"))
                {
                    mat.SetFloat("_UseMain2ndTex", 0f);
                }
                if (mask != null && mat.HasProperty("_AlphaMask"))
                {
                    mat.SetTexture("_AlphaMask", mask);
                    if (mat.HasProperty("_AlphaMaskMode")) mat.SetInt("_AlphaMaskMode", 2); // Multiply
                    if (mat.HasProperty("_AlphaMaskScale")) mat.SetFloat("_AlphaMaskScale", -0.36f);
                    if (mat.HasProperty("_AlphaMaskValue")) mat.SetFloat("_AlphaMaskValue", 1.0f);
                    EditorUtility.SetDirty(mat);
                    assigned = true;
                }
                else if (mat.HasProperty("_AlphaMaskMode"))
                {
                    mat.SetInt("_AlphaMaskMode", 0);
                    EditorUtility.SetDirty(mat);
                }
            }
            return assigned;
        }

        private readonly struct SpringGroupSpec
        {
            public readonly string Name;
            public readonly float Stiffness;
            public readonly float Drag;
            public readonly float GravityPower;
            public readonly float BaseHitRadius;
            public readonly bool IncludeLegColliders;

            public SpringGroupSpec(
                string name,
                float stiffness,
                float drag,
                float gravityPower,
                float baseHitRadius,
                bool includeLegColliders)
            {
                Name = name;
                Stiffness = stiffness;
                Drag = drag;
                GravityPower = gravityPower;
                BaseHitRadius = baseHitRadius;
                IncludeLegColliders = includeLegColliders;
            }
        }

        private struct SpringBakeStats
        {
            public JObject GroupCounts;
            public int SpringRootCount;
            public int ColliderGroupCount;
            public int SeatedLegColliderCount;
        }

        private static readonly SpringGroupSpec[] SpringGroupSpecs =
        {
            new SpringGroupSpec("hair",   1.35f, 0.68f, 0.10f, 0.018f, false),
            new SpringGroupSpec("ribbon", 0.95f, 0.58f, 0.18f, 0.018f, false),
            new SpringGroupSpec("sleeve", 1.20f, 0.65f, 0.14f, 0.022f, true),
            new SpringGroupSpec("skirt",  1.15f, 0.72f, 0.22f, 0.026f, true),
        };

        /// <summary>
        /// Bakes torso/head + seated-leg VRMSpringBoneColliderGroups and grouped Manual VRMSpringBone components onto Character.
        /// </summary>
        private static SpringBakeStats AttachSpringBonesAndColliders(
            GameObject instance,
            Animator animator,
            JObject springChainsObj)
        {
            var groupCounts = new JObject();
            foreach (SpringGroupSpec spec in SpringGroupSpecs)
            {
                groupCounts[spec.Name] = 0;
            }

            if (instance == null || animator == null)
            {
                return new SpringBakeStats { GroupCounts = groupCounts };
            }

            CleanupExistingSpringObjects(instance);
            Dictionary<string, Transform> uniqueBoneMap = BuildUniqueBoneMap(instance);

            Transform hips = animator.GetBoneTransform(HumanBodyBones.Hips);
            Transform head = animator.GetBoneTransform(HumanBodyBones.Head);
            float bodyScale = (hips != null && head != null)
                ? Mathf.Clamp(Vector3.Distance(hips.position, head.position) / 0.46f, 0.45f, 1.35f)
                : 1.0f;

            // Instance orientation is already normalized to +Z forward prior to baking.
            Vector3 modelForward = Vector3.forward;

            List<VRMSpringBoneColliderGroup> torsoHeadGroups = BuildTorsoHeadColliderGroups(animator, bodyScale, modelForward);
            List<VRMSpringBoneColliderGroup> legGroups = BuildSeatedLegColliderGroups(animator, bodyScale);
            VRMSpringBoneColliderGroup[] torsoArray = torsoHeadGroups.ToArray();
            VRMSpringBoneColliderGroup[] allArray = torsoHeadGroups.Concat(legGroups).ToArray();

            var springContainer = new GameObject("StageSpringBones");
            springContainer.transform.SetParent(instance.transform, false);
            springContainer.transform.localPosition = Vector3.zero;
            springContainer.transform.localRotation = Quaternion.identity;
            springContainer.transform.localScale = Vector3.one;

            var seenRootNames = new HashSet<string>(StringComparer.Ordinal);
            var seenRootTransforms = new HashSet<Transform>();
            int totalRoots = 0;

            foreach (SpringGroupSpec spec in SpringGroupSpecs)
            {
                var resolvedRoots = new List<Transform>();
                JArray entries = springChainsObj?[spec.Name] as JArray;
                if (entries != null)
                {
                    foreach (JObject entry in entries.Children<JObject>())
                    {
                        string rootName = entry.Value<string>("root_bone");
                        if (string.IsNullOrWhiteSpace(rootName)) continue;
                        if (!seenRootNames.Add(rootName)) continue;
                        if (!uniqueBoneMap.TryGetValue(rootName, out Transform rootBone) || rootBone == null) continue;
                        if (!seenRootTransforms.Add(rootBone)) continue;
                        resolvedRoots.Add(rootBone);
                    }
                }

                groupCounts[spec.Name] = resolvedRoots.Count;
                totalRoots += resolvedRoots.Count;
                if (resolvedRoots.Count == 0) continue;

                VRMSpringBone spring = springContainer.AddComponent<VRMSpringBone>();
                spring.m_comment = spec.Name;
                spring.m_updateType = VRMSpringBone.SpringBoneUpdateType.Manual;
                spring.m_center = hips != null ? hips : animator.transform;
                spring.m_stiffnessForce = spec.Stiffness;
                spring.m_dragForce = spec.Drag;
                spring.m_gravityPower = spec.GravityPower;
                spring.m_gravityDir = new Vector3(0f, -1f, 0f);
                spring.m_hitRadius = spec.BaseHitRadius * bodyScale;
                spring.RootBones = resolvedRoots;
                spring.ColliderGroups = spec.IncludeLegColliders
                    ? (VRMSpringBoneColliderGroup[])allArray.Clone()
                    : (VRMSpringBoneColliderGroup[])torsoArray.Clone();
                spring.UseRuntimeScalingSupport = true;
            }

            return new SpringBakeStats
            {
                GroupCounts = groupCounts,
                SpringRootCount = totalRoots,
                ColliderGroupCount = torsoHeadGroups.Count + legGroups.Count,
                SeatedLegColliderCount = legGroups.Count,
            };
        }

        private static void CleanupExistingSpringObjects(GameObject root)
        {
            VRMSpringBone[] existingSprings = root.GetComponentsInChildren<VRMSpringBone>(true);
            for (int i = 0; i < existingSprings.Length; i++)
            {
                if (existingSprings[i] != null)
                {
                    UnityEngine.Object.DestroyImmediate(existingSprings[i]);
                }
            }

            Transform[] transforms = root.GetComponentsInChildren<Transform>(true);
            for (int i = transforms.Length - 1; i >= 0; i--)
            {
                Transform t = transforms[i];
                if (t == null || t == root.transform) continue;
                string name = t.name;
                if (string.Equals(name, "StageSpringBones", StringComparison.Ordinal)
                    || name.StartsWith("StageCol_", StringComparison.Ordinal)
                    || name.StartsWith("SeatedLegCollider", StringComparison.Ordinal))
                {
                    UnityEngine.Object.DestroyImmediate(t.gameObject);
                }
            }
        }

        private static Dictionary<string, Transform> BuildUniqueBoneMap(GameObject root)
        {
            var map = new Dictionary<string, Transform>(StringComparer.Ordinal);
            var ambiguous = new HashSet<string>(StringComparer.Ordinal);
            Transform[] transforms = root.GetComponentsInChildren<Transform>(true);
            for (int i = 0; i < transforms.Length; i++)
            {
                Transform t = transforms[i];
                if (t == null || t == root.transform) continue;
                if (t.GetComponent<Renderer>() != null
                    || t.GetComponent<MeshFilter>() != null
                    || t.GetComponent<Animator>() != null)
                {
                    continue;
                }
                if (ambiguous.Contains(t.name)) continue;
                if (map.ContainsKey(t.name))
                {
                    map.Remove(t.name);
                    ambiguous.Add(t.name);
                    continue;
                }
                map[t.name] = t;
            }
            return map;
        }

        private static List<VRMSpringBoneColliderGroup> BuildTorsoHeadColliderGroups(
            Animator animator,
            float bodyScale,
            Vector3 modelForward)
        {
            var groups = new List<VRMSpringBoneColliderGroup>(6);
            Transform head = animator.GetBoneTransform(HumanBodyBones.Head);
            Transform neck = animator.GetBoneTransform(HumanBodyBones.Neck);
            Transform chest = animator.GetBoneTransform(HumanBodyBones.Chest);
            Transform spine = animator.GetBoneTransform(HumanBodyBones.Spine);
            Transform leftUpperArm = animator.GetBoneTransform(HumanBodyBones.LeftUpperArm);
            Transform leftLowerArm = animator.GetBoneTransform(HumanBodyBones.LeftLowerArm);
            Transform rightUpperArm = animator.GetBoneTransform(HumanBodyBones.RightUpperArm);
            Transform rightLowerArm = animator.GetBoneTransform(HumanBodyBones.RightLowerArm);

            if (head != null)
            {
                AddGroupIfPresent(groups, GetOrCreateTorsoCollider(head, "StageCol_Head", new[]
                {
                    (head.position + Vector3.up * (0.065f * bodyScale), 0.095f * bodyScale),
                }));
            }

            if (neck != null)
            {
                AddGroupIfPresent(groups, GetOrCreateTorsoCollider(neck, "StageCol_Neck", new[]
                {
                    (neck.position, 0.052f * bodyScale),
                }));
            }

            if (chest != null)
            {
                Vector3 chestCenter = (neck != null && (neck.position - chest.position).sqrMagnitude > 1e-6f)
                    ? Vector3.Lerp(chest.position, neck.position, 0.25f)
                    : chest.position + Vector3.up * (0.04f * bodyScale);
                float chestRadius = 0.105f * bodyScale;
                AddGroupIfPresent(groups, GetOrCreateTorsoCollider(chest, "StageCol_Chest", new[]
                {
                    (chestCenter + modelForward * (0.026f * bodyScale), chestRadius),
                    (chestCenter - modelForward * (0.024f * bodyScale), chestRadius),
                }));
            }

            if (spine != null)
            {
                AddGroupIfPresent(groups, GetOrCreateTorsoCollider(spine, "StageCol_Spine", new[]
                {
                    (spine.position, 0.095f * bodyScale),
                }));
            }

            AddUpperArmCollider(groups, leftUpperArm, leftLowerArm, "StageCol_LeftUpperArm", bodyScale);
            AddUpperArmCollider(groups, rightUpperArm, rightLowerArm, "StageCol_RightUpperArm", bodyScale);

            return groups;
        }

        private static void AddUpperArmCollider(
            List<VRMSpringBoneColliderGroup> groups,
            Transform upperArm,
            Transform lowerArm,
            string childName,
            float bodyScale)
        {
            if (upperArm == null) return;
            float r = 0.048f * bodyScale;
            Vector3 endPos = lowerArm != null
                ? lowerArm.position
                : upperArm.position + Vector3.down * (0.18f * bodyScale);
            AddGroupIfPresent(groups, GetOrCreateTorsoCollider(upperArm, childName, new[]
            {
                (Vector3.Lerp(upperArm.position, endPos, 0.28f), r),
                (Vector3.Lerp(upperArm.position, endPos, 0.72f), r),
            }));
        }

        private static List<VRMSpringBoneColliderGroup> BuildSeatedLegColliderGroups(
            Animator animator,
            float bodyScale)
        {
            var groups = new List<VRMSpringBoneColliderGroup>(4);
            AddLegSideColliders(
                groups,
                animator.GetBoneTransform(HumanBodyBones.LeftUpperLeg),
                animator.GetBoneTransform(HumanBodyBones.LeftLowerLeg),
                animator.GetBoneTransform(HumanBodyBones.LeftFoot),
                "SeatedLegCollider_L",
                "SeatedLegCollider_Shin_L",
                bodyScale);
            AddLegSideColliders(
                groups,
                animator.GetBoneTransform(HumanBodyBones.RightUpperLeg),
                animator.GetBoneTransform(HumanBodyBones.RightLowerLeg),
                animator.GetBoneTransform(HumanBodyBones.RightFoot),
                "SeatedLegCollider_R",
                "SeatedLegCollider_Shin_R",
                bodyScale);
            return groups;
        }

        private static void AddLegSideColliders(
            List<VRMSpringBoneColliderGroup> groups,
            Transform upperLeg,
            Transform lowerLeg,
            Transform foot,
            string thighColliderName,
            string shinColliderName,
            float bodyScale)
        {
            if (upperLeg != null)
            {
                Vector3 thighEnd = lowerLeg != null
                    ? lowerLeg.position
                    : upperLeg.position + Vector3.down * (0.32f * bodyScale);
                AddGroupIfPresent(groups, CreateColliderChild(upperLeg, thighColliderName, new[]
                {
                    (Vector3.Lerp(upperLeg.position, thighEnd, 0.22f), 0.072f * bodyScale),
                    (Vector3.Lerp(upperLeg.position, thighEnd, 0.54f), 0.068f * bodyScale),
                    (Vector3.Lerp(upperLeg.position, thighEnd, 0.86f), 0.062f * bodyScale),
                }));
            }

            if (lowerLeg != null)
            {
                Vector3 shinPos = foot != null
                    ? Vector3.Lerp(lowerLeg.position, foot.position, 0.12f)
                    : lowerLeg.position + Vector3.down * (0.04f * bodyScale);
                AddGroupIfPresent(groups, CreateColliderChild(lowerLeg, shinColliderName, new[]
                {
                    (shinPos, 0.056f * bodyScale),
                }));
            }
        }

        private static VRMSpringBoneColliderGroup GetOrCreateTorsoCollider(
            Transform bone,
            string childName,
            IReadOnlyList<(Vector3 worldCenter, float worldRadius)> spheres)
        {
            if (bone == null) return null;
            VRMSpringBoneColliderGroup existing = bone.GetComponent<VRMSpringBoneColliderGroup>();
            if (existing != null)
            {
                return existing;
            }
            return CreateColliderChild(bone, childName, spheres);
        }

        private static VRMSpringBoneColliderGroup CreateColliderChild(
            Transform parentBone,
            string childName,
            IReadOnlyList<(Vector3 worldCenter, float worldRadius)> spheres)
        {
            if (parentBone == null || spheres == null || spheres.Count == 0) return null;

            var colliderGo = new GameObject(childName);
            colliderGo.transform.SetParent(parentBone, false);
            colliderGo.transform.localPosition = Vector3.zero;
            colliderGo.transform.localRotation = Quaternion.identity;
            colliderGo.transform.localScale = Vector3.one;

            float scale = GetUniformedLossyScale(colliderGo.transform);
            var group = colliderGo.AddComponent<VRMSpringBoneColliderGroup>();
            group.Colliders = new VRMSpringBoneColliderGroup.SphereCollider[spheres.Count];
            for (int i = 0; i < spheres.Count; i++)
            {
                group.Colliders[i] = new VRMSpringBoneColliderGroup.SphereCollider
                {
                    Offset = colliderGo.transform.InverseTransformPoint(spheres[i].worldCenter),
                    Radius = spheres[i].worldRadius / scale,
                };
            }
            return group;
        }

        private static float GetUniformedLossyScale(Transform t)
        {
            if (t == null) return 1f;
            Vector3 s = t.lossyScale;
            float max = Mathf.Max(Mathf.Max(Mathf.Abs(s.x), Mathf.Abs(s.y)), Mathf.Abs(s.z));
            return max > 1e-4f ? max : 1f;
        }

        private static void AddGroupIfPresent(
            List<VRMSpringBoneColliderGroup> groups,
            VRMSpringBoneColliderGroup group)
        {
            if (group != null)
            {
                groups.Add(group);
            }
        }

        private static void WriteAudit(
            string outAudit,
            GameObject instance,
            Animator animator,
            HashSet<string> usedShaders,
            int appendedSubmeshes,
            bool bakedNeckMask,
            bool bakedBangsMask,
            bool bakedSmoothNormals,
            int smoothedNormalVerts,
            bool bakedSmoothOutlines,
            int faceZeroAlphaVerts,
            int skinZeroAlphaVerts,
            int layer2AppliedCount,
            string blendShapeNormalsMode,
            string bundlePath,
            SpringBakeStats springStats)
        {
            SkinnedMeshRenderer[] smrs = instance.GetComponentsInChildren<SkinnedMeshRenderer>(true);
            int blendShapes = smrs.Where(r => r.sharedMesh != null).Sum(r => r.sharedMesh.blendShapeCount);
            int submeshes = smrs.Where(r => r.sharedMesh != null).Sum(r => r.sharedMesh.subMeshCount);
            int matCount = smrs.SelectMany(r => r.sharedMaterials).Where(m => m != null).Distinct().Count();
            float eyeFwdZ = ComputeEyeForwardZ(animator);

            Transform head = animator.GetBoneTransform(HumanBodyBones.Head);
            Transform le = animator.GetBoneTransform(HumanBodyBones.LeftEye);
            Transform re = animator.GetBoneTransform(HumanBodyBones.RightEye);
            float eyeY = (le != null && re != null) ? 0.5f * (le.position.y + re.position.y) : (head != null ? head.position.y : 0f);
            Vector3 smrScale = smrs.Length > 0 && smrs[0] != null ? smrs[0].transform.lossyScale : Vector3.one;
            Vector3 boundsSize = smrs.Length > 0 && smrs[0] != null && smrs[0].sharedMesh != null
                ? smrs[0].sharedMesh.bounds.size
                : Vector3.zero;

            var audit = new JObject
            {
                ["unity_version"] = Application.unityVersion,
                ["bundle_file"] = Path.GetFileName(bundlePath),
                ["bundle_bytes"] = new FileInfo(bundlePath).Length,
                ["humanoid"] = animator.isHuman,
                ["blend_shape_count"] = blendShapes,
                ["blend_shape_normals"] = blendShapeNormalsMode,
                ["submesh_count"] = submeshes,
                ["material_count"] = matCount,
                ["appended_brow_overlay_submeshes"] = appendedSubmeshes,
                ["baked_neck_mask"] = bakedNeckMask,
                ["baked_bangs_mask"] = bakedBangsMask,
                ["baked_smooth_normals"] = bakedSmoothNormals,
                ["smoothed_normal_verts"] = smoothedNormalVerts,
                ["baked_smooth_outlines"] = bakedSmoothOutlines,
                ["face_zero_alpha_verts"] = faceZeroAlphaVerts,
                ["skin_zero_alpha_verts"] = skinZeroAlphaVerts,
                ["layer2_applied_count"] = layer2AppliedCount,
                ["spring_group_counts"] = springStats.GroupCounts ?? new JObject(),
                ["spring_root_count"] = springStats.SpringRootCount,
                ["collider_group_count"] = springStats.ColliderGroupCount,
                ["seated_leg_collider_count"] = springStats.SeatedLegColliderCount,
                ["smr_lossy_scale"] = new JArray(Math.Round(smrScale.x, 4), Math.Round(smrScale.y, 4), Math.Round(smrScale.z, 4)),
                ["mesh_bounds_size"] = new JArray(Math.Round(boundsSize.x, 4), Math.Round(boundsSize.y, 4), Math.Round(boundsSize.z, 4)),
                ["eye_world_y"] = Math.Round(eyeY, 4),
                ["eye_forward_z"] = Math.Round(eyeFwdZ, 4),
                ["shaders"] = new JArray(usedShaders.OrderBy(s => s, StringComparer.Ordinal)),
            };

            string fullAudit = Path.GetFullPath(outAudit);
            Directory.CreateDirectory(Path.GetDirectoryName(fullAudit));
            File.WriteAllText(fullAudit, audit.ToString(Formatting.Indented) + "\n");
        }

        private static void EnsureAllRenderersRemapped(
            GameObject root,
            JArray matArray,
            Dictionary<string, Material> matByName)
        {
            var createdSet = new HashSet<Material>(matByName.Values);
            Renderer[] renderers = root.GetComponentsInChildren<Renderer>(true);
            for (int r = 0; r < renderers.Length; r++)
            {
                Renderer rend = renderers[r];
                if (rend == null) continue;
                Material[] mats = rend.sharedMaterials;
                if (mats == null || mats.Length == 0) continue;

                bool changed = false;
                for (int i = 0; i < mats.Length; i++)
                {
                    Material cur = mats[i];
                    if (cur != null && createdSet.Contains(cur)) continue;

                    Material replacement = null;
                    string rawName = cur != null ? cur.name : string.Empty;
                    if (rawName.EndsWith(" (Instance)", StringComparison.Ordinal))
                    {
                        rawName = rawName.Substring(0, rawName.Length - " (Instance)".Length);
                    }
                    if (!string.IsNullOrEmpty(rawName) && matByName.TryGetValue(rawName, out Material byName))
                    {
                        replacement = byName;
                    }
                    else if (mats.Length == matArray.Count && i < matArray.Count)
                    {
                        string manifestName = matArray[i]?.Value<string>("name") ?? string.Empty;
                        matByName.TryGetValue(manifestName, out replacement);
                    }

                    if (replacement == null)
                    {
                        string shaderName = cur != null && cur.shader != null ? cur.shader.name : "null";
                        throw new InvalidOperationException(
                            $"Unremapped material slot {i} ('{rawName}', shader='{shaderName}') on renderer '{rend.name}'.");
                    }

                    mats[i] = replacement;
                    changed = true;
                }

                if (changed)
                {
                    rend.sharedMaterials = mats;
                }
            }
        }

        private static bool IsSecondaryRibbonMaterial(string name)
        {
            if (string.IsNullOrEmpty(name)) return false;
            if (name.Contains("领巾") || name.IndexOf("tie", StringComparison.OrdinalIgnoreCase) >= 0) return false;
            return name.Contains("蝴蝶结")
                || name.Contains("リボン")
                || name.IndexOf("ribbon", StringComparison.OrdinalIgnoreCase) >= 0
                || name.IndexOf("bow", StringComparison.OrdinalIgnoreCase) >= 0;
        }

        private static void ClearAllAssetBundleNames()
        {
            foreach (string name in AssetDatabase.GetAllAssetBundleNames())
            {
                AssetDatabase.RemoveAssetBundleName(name, true);
            }
        }

        private static void EnsureFolder(string assetPath)
        {
            if (AssetDatabase.IsValidFolder(assetPath)) return;
            string parent = Path.GetDirectoryName(assetPath)?.Replace('\\', '/');
            if (!string.IsNullOrEmpty(parent)) EnsureFolder(parent);
            AssetDatabase.CreateFolder(parent, Path.GetFileName(assetPath));
        }

        private static string ReadArg(string[] argv, string flag)
        {
            for (int i = 0; i < argv.Length - 1; i++)
            {
                if (string.Equals(argv[i], flag, StringComparison.Ordinal))
                {
                    return argv[i + 1];
                }
            }
            return null;
        }
    }
}
