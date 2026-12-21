using System;
using System.Collections.Generic;
using System.IO;
using UnityEditor;
using UnityEngine;

namespace YousaStage.Editor
{
    /// <summary>
    /// Bakes UV-agnostic 3D Humanoid bone-space gradient masks into 512x512 linear PNGs
    /// for smooth 2D neck shading and airy bangs tip blending across arbitrary outfits.
    /// </summary>
    public static class ProceduralMaskBaker
    {
        private const int MaskSize = 512;

        public static float SmoothStepRange(float edge0, float edge1, float x)
        {
            if (Mathf.Approximately(edge0, edge1)) return x < edge0 ? 0f : 1f;
            float t = Mathf.Clamp01((x - edge0) / (edge1 - edge0));
            return t * t * (3f - 2f * t);
        }

        public static Texture2D BakeNeckGradientMask(
            GameObject root,
            Animator animator,
            HashSet<string> skinMatNames,
            string outAssetPath)
        {
            if (root == null || animator == null || !animator.isHuman || skinMatNames == null || skinMatNames.Count == 0)
            {
                return null;
            }

            Transform head = animator.GetBoneTransform(HumanBodyBones.Head);
            Transform neck = animator.GetBoneTransform(HumanBodyBones.Neck);
            Transform chest = animator.GetBoneTransform(HumanBodyBones.Chest) ?? animator.GetBoneTransform(HumanBodyBones.Spine);
            if (head == null || neck == null) return null;

            Vector3 headPos = head.position;
            Vector3 neckPos = neck.position;
            float neckLen = Mathf.Max(0.04f, headPos.y - neckPos.y);
            float chestSpan = chest != null
                ? Mathf.Clamp(neckPos.y - chest.position.y, 1.0f * neckLen, 2.8f * neckLen)
                : 1.55f * neckLen;
            float yTop = headPos.y - 0.14f * neckLen;
            float yBot = neckPos.y - 0.42f * chestSpan;

            return BakeMask(root, skinMatNames, outAssetPath, worldPos =>
            {
                float u = Mathf.Clamp01((worldPos.y - yBot) / Mathf.Max(0.01f, yTop - yBot));
                float yWeight = Mathf.Clamp01(0.30f * Mathf.Pow(u, 1.85f) + 0.70f * SmoothStepRange(0.45f, 0.96f, u));
                float dx = worldPos.x - neckPos.x;
                float dz = worldPos.z - neckPos.z;
                float radial = Mathf.Sqrt(dx * dx + dz * dz);
                float rWeight = 1f - SmoothStepRange(0.80f * neckLen, 1.34f * neckLen, radial);
                float frontBias = Mathf.Lerp(0.45f, 1.0f, SmoothStepRange(-0.45f * neckLen, 0.30f * neckLen, dz));
                return Mathf.Clamp01(yWeight * rWeight * frontBias);
            });
        }

        /// <summary>
        /// Transfers bind-pose 3D mesh normals toward smooth anime reference shapes (ellipsoid face,
        /// continuous neck/clavicle chest, and dome-smoothed outer hair) before tangent-space outline encoding.
        /// </summary>
        public static bool BakeAnimeSmoothNormals(
            GameObject root,
            Animator animator,
            HashSet<string> faceMatNames,
            HashSet<string> skinMatNames,
            HashSet<string> hairMatNames,
            HashSet<string> bangsMatNames,
            string genDir,
            out int smoothedNormalVerts)
        {
            smoothedNormalVerts = 0;
            if (root == null || animator == null || !animator.isHuman) return false;
            string genDirNorm = genDir.Replace('\\', '/').TrimEnd('/');

            Transform head = animator.GetBoneTransform(HumanBodyBones.Head);
            Transform neck = animator.GetBoneTransform(HumanBodyBones.Neck);
            Transform chest = animator.GetBoneTransform(HumanBodyBones.Chest) ?? animator.GetBoneTransform(HumanBodyBones.Spine);
            Transform leftUpperArm = animator.GetBoneTransform(HumanBodyBones.LeftUpperArm);
            Transform rightUpperArm = animator.GetBoneTransform(HumanBodyBones.RightUpperArm);
            Transform leftEye = animator.GetBoneTransform(HumanBodyBones.LeftEye);
            Transform rightEye = animator.GetBoneTransform(HumanBodyBones.RightEye);
            if (head == null) return false;

            Vector3 headPos = head.position;
            bool hasEyes = leftEye != null && rightEye != null;
            Vector3 eyeMid = hasEyes ? 0.5f * (leftEye.position + rightEye.position) : headPos + new Vector3(0f, 0.054f, 0.04f);
            float eyeSpan = hasEyes ? Mathf.Max(0.035f, Vector3.Distance(leftEye.position, rightEye.position)) : 0.07f;

            bool hasSkinFrame = neck != null && leftUpperArm != null && rightUpperArm != null;
            Vector3 neckPos = neck != null ? neck.position : headPos - new Vector3(0f, 0.08f, 0f);
            float neckLen = Mathf.Max(0.04f, headPos.y - neckPos.y);
            float armHalfSpan = hasSkinFrame
                ? Mathf.Max(0.08f, 0.5f * Mathf.Abs(leftUpperArm.position.x - rightUpperArm.position.x))
                : 0.14f;
            float collarYBot = chest != null ? chest.position.y - 0.10f * neckLen : neckPos.y - 1.6f * neckLen;

            Vector3 faceCenter = new Vector3(eyeMid.x, eyeMid.y - 0.18f * eyeSpan, headPos.z - 0.10f * eyeSpan);
            Vector3 hairCenter = new Vector3(eyeMid.x, eyeMid.y + 0.25f * eyeSpan, headPos.z - 0.10f * eyeSpan);

            bool updatedAny = false;
            SkinnedMeshRenderer[] renderers = root.GetComponentsInChildren<SkinnedMeshRenderer>(true);
            for (int r = 0; r < renderers.Length; r++)
            {
                SkinnedMeshRenderer smr = renderers[r];
                if (smr == null || smr.sharedMesh == null) continue;

                Mesh mesh = smr.sharedMesh;
                string existingPath = AssetDatabase.GetAssetPath(mesh)?.Replace('\\', '/') ?? string.Empty;
                if (!existingPath.StartsWith(genDirNorm + "/", StringComparison.OrdinalIgnoreCase))
                {
                    mesh = UnityEngine.Object.Instantiate(smr.sharedMesh);
                    string rawName = smr.sharedMesh.name;
                    foreach (char ch in Path.GetInvalidFileNameChars()) rawName = rawName.Replace(ch, '_');
                    mesh.name = rawName + "_SmoothOutline";
                    string assetPath = AssetDatabase.GenerateUniqueAssetPath($"{genDirNorm}/{mesh.name}.asset");
                    AssetDatabase.CreateAsset(mesh, assetPath);
                    smr.sharedMesh = mesh;
                }

                Vector3[] verts = mesh.vertices;
                Vector3[] origNormals = mesh.normals;
                if (verts == null || origNormals == null || verts.Length == 0 || origNormals.Length != verts.Length) continue;

                Vector3[] worldVerts = null;
                Vector3[] worldNormals = null;
                Mesh baked = new Mesh();
                try
                {
                    smr.BakeMesh(baked, false);
                    Vector3[] bakedVerts = baked.vertices;
                    Vector3[] bakedNorms = baked.normals;
                    if (bakedVerts != null && bakedVerts.Length == verts.Length && bakedNorms != null && bakedNorms.Length == verts.Length)
                    {
                        worldVerts = new Vector3[verts.Length];
                        worldNormals = new Vector3[verts.Length];
                        for (int i = 0; i < verts.Length; i++)
                        {
                            worldVerts[i] = smr.transform.TransformPoint(bakedVerts[i]);
                            Vector3 wn = smr.transform.TransformDirection(bakedNorms[i]);
                            worldNormals[i] = wn.sqrMagnitude > 1e-8f ? wn.normalized : Vector3.forward;
                        }
                    }
                }
                finally
                {
                    UnityEngine.Object.DestroyImmediate(baked);
                }

                if (worldVerts == null || worldNormals == null) continue;

                Material[] mats = smr.sharedMaterials;
                int subCount = Mathf.Min(mesh.subMeshCount, mats != null ? mats.Length : 0);
                byte[] roleFlags = new byte[verts.Length]; // bit 0=face, 1=skin, 2=hair, 3=bangs
                for (int s = 0; s < subCount; s++)
                {
                    Material m = mats[s];
                    if (m == null) continue;
                    byte flag = 0;
                    if (faceMatNames != null && faceMatNames.Contains(m.name)) flag |= 1;
                    if (hasSkinFrame && skinMatNames != null && skinMatNames.Contains(m.name)) flag |= 2;
                    if (hairMatNames != null && hairMatNames.Contains(m.name)) flag |= 4;
                    if (bangsMatNames != null && bangsMatNames.Contains(m.name)) flag |= 8;
                    if (flag == 0) continue;

                    int[] tris = mesh.GetTriangles(s);
                    for (int t = 0; t < tris.Length; t++)
                    {
                        roleFlags[tris[t]] |= flag;
                    }
                }

                Vector3[] newNormals = new Vector3[verts.Length];
                Array.Copy(origNormals, newNormals, verts.Length);
                bool modifiedMesh = false;

                for (int i = 0; i < verts.Length; i++)
                {
                    byte flag = roleFlags[i];
                    if (flag == 0) continue;

                    Vector3 wp = worldVerts[i];
                    Vector3 wn = worldNormals[i];
                    Vector3 targetWn = wn;
                    float appliedBlend = 0f;

                    if ((flag & 1) != 0)
                    {
                        Vector3 d = wp - faceCenter;
                        Vector3 ellipRaw = new Vector3(d.x, d.y / 1.18f, d.z / 1.05f);
                        Vector3 ellipN = ellipRaw.sqrMagnitude > 1e-8f ? ellipRaw.normalized : Vector3.forward;
                        float dx = Mathf.Abs(wp.x - eyeMid.x) / eyeSpan;
                        float frontMask = SmoothStepRange(-0.15f, 0.35f, ellipN.z);
                        float earKeep = 1f - 0.35f * SmoothStepRange(1.05f, 1.45f, dx);
                        float blend = Mathf.Lerp(0.45f, 0.82f, frontMask) * earKeep;
                        if (blend > 0.01f)
                        {
                            targetWn = Vector3.Slerp(wn, ellipN, blend).normalized;
                            appliedBlend = blend;
                        }
                    }
                    else if ((flag & 2) != 0)
                    {
                        float yMask = SmoothStepRange(collarYBot - 0.35f * neckLen, collarYBot + 0.20f * neckLen, wp.y)
                                    * (1f - SmoothStepRange(headPos.y + 0.05f * neckLen, headPos.y + 0.35f * neckLen, wp.y));
                        float xMask = 1f - SmoothStepRange(0.70f * armHalfSpan, 1.05f * armHalfSpan, Mathf.Abs(wp.x - neckPos.x));
                        float zMask = SmoothStepRange(-0.35f * neckLen, 0.15f * neckLen, wp.z - neckPos.z);
                        float blend = 0.82f * yMask * xMask * zMask;
                        if (blend > 0.01f)
                        {
                            float neckZone = SmoothStepRange(neckPos.y - 0.25f * neckLen, neckPos.y + 0.10f * neckLen, wp.y);
                            Vector3 neckCylRaw = new Vector3(wp.x - neckPos.x, 0f, (wp.z - neckPos.z) + 0.55f * neckLen);
                            Vector3 neckCylN = neckCylRaw.sqrMagnitude > 1e-8f ? neckCylRaw.normalized : Vector3.forward;
                            Vector3 chestPlaneRaw = new Vector3((wp.x - neckPos.x) * 0.45f, 0.08f * neckLen, Mathf.Max(0.40f * neckLen, (wp.z - neckPos.z) + 0.90f * neckLen));
                            Vector3 chestPlaneN = chestPlaneRaw.sqrMagnitude > 1e-8f ? chestPlaneRaw.normalized : Vector3.forward;
                            Vector3 smoothSkinN = Vector3.Slerp(chestPlaneN, neckCylN, neckZone).normalized;
                            targetWn = Vector3.Slerp(wn, smoothSkinN, blend).normalized;
                            appliedBlend = blend;
                        }
                    }
                    else if ((flag & (4 | 8)) != 0)
                    {
                        Vector3 d = wp - hairCenter;
                        Vector3 domeRaw = new Vector3(d.x / 1.05f, d.y / 1.12f, d.z / 1.05f);
                        Vector3 domeN = domeRaw.sqrMagnitude > 1e-8f ? domeRaw.normalized : Vector3.up;
                        float frontness = SmoothStepRange(-0.45f, 0.20f, Vector3.Dot(wn, domeN));
                        Vector3 inwardN = (Vector3.down * 0.78f - domeN * 0.22f).normalized;
                        Vector3 smoothHairN = Vector3.Slerp(inwardN, domeN, frontness).normalized;
                        float blend = Mathf.Lerp(0.85f, 0.98f, frontness);
                        targetWn = Vector3.Slerp(wn, smoothHairN, blend).normalized;
                        appliedBlend = blend;
                    }

                    if (appliedBlend > 0.01f)
                    {
                        Vector3 localN = smr.transform.InverseTransformDirection(targetWn);
                        if (localN.sqrMagnitude > 1e-8f)
                        {
                            newNormals[i] = localN.normalized;
                            smoothedNormalVerts++;
                            modifiedMesh = true;
                        }
                    }
                }

                if (modifiedMesh)
                {
                    mesh.normals = newNormals;
                    mesh.RecalculateTangents();
                    EditorUtility.SetDirty(mesh);
                    updatedAny = true;
                }
            }

            return updatedAny;
        }

        /// <summary>
        /// Computes spatial smooth normals across split seams into vertex color RGB (tangent space)
        /// and attenuates interior eye/nose/mouth face contours plus secondary rear ribbons into Alpha,
        /// consumed natively by lilToon when _OutlineVertexR2Width == 2.
        /// </summary>
        public static bool BakeSmoothOutlineVertexColors(
            GameObject root,
            Animator animator,
            HashSet<string> faceMatNames,
            HashSet<string> skinMatNames,
            HashSet<string> reducedOutlineMatNames,
            string genDir)
        {
            return BakeSmoothOutlineVertexColors(
                root,
                animator,
                faceMatNames,
                skinMatNames,
                reducedOutlineMatNames,
                genDir,
                out _,
                out _);
        }

        public static bool BakeSmoothOutlineVertexColors(
            GameObject root,
            Animator animator,
            HashSet<string> faceMatNames,
            HashSet<string> skinMatNames,
            HashSet<string> reducedOutlineMatNames,
            string genDir,
            out int faceZeroAlphaVerts,
            out int skinZeroAlphaVerts)
        {
            faceZeroAlphaVerts = 0;
            skinZeroAlphaVerts = 0;
            if (root == null) return false;
            string genDirNorm = genDir.Replace('\\', '/').TrimEnd('/');

            Transform head = animator != null && animator.isHuman ? animator.GetBoneTransform(HumanBodyBones.Head) : null;
            Transform neck = animator != null && animator.isHuman ? animator.GetBoneTransform(HumanBodyBones.Neck) : null;
            Transform chest = animator != null && animator.isHuman
                ? (animator.GetBoneTransform(HumanBodyBones.Chest) ?? animator.GetBoneTransform(HumanBodyBones.Spine))
                : null;
            Transform leftUpperArm = animator != null && animator.isHuman ? animator.GetBoneTransform(HumanBodyBones.LeftUpperArm) : null;
            Transform rightUpperArm = animator != null && animator.isHuman ? animator.GetBoneTransform(HumanBodyBones.RightUpperArm) : null;
            Transform leftEye = animator != null && animator.isHuman ? animator.GetBoneTransform(HumanBodyBones.LeftEye) : null;
            Transform rightEye = animator != null && animator.isHuman ? animator.GetBoneTransform(HumanBodyBones.RightEye) : null;
            bool hasEyeMask = head != null && leftEye != null && rightEye != null;
            Vector3 eyeMid = hasEyeMask ? 0.5f * (leftEye.position + rightEye.position) : Vector3.zero;
            float eyeSpan = hasEyeMask ? Mathf.Max(0.035f, Vector3.Distance(leftEye.position, rightEye.position)) : 0.07f;

            bool hasCollarMask = head != null && neck != null && leftUpperArm != null && rightUpperArm != null;
            Vector3 neckPos = neck != null ? neck.position : Vector3.zero;
            float neckLen = hasCollarMask ? Mathf.Max(0.04f, head.position.y - neckPos.y) : 0.08f;
            float armHalfSpan = hasCollarMask
                ? Mathf.Max(0.08f, 0.5f * Mathf.Abs(leftUpperArm.position.x - rightUpperArm.position.x))
                : 0.14f;
            float collarYBot = hasCollarMask
                ? (chest != null ? chest.position.y - 0.10f * neckLen : neckPos.y - 1.6f * neckLen)
                : 0f;

            bool bakedAny = false;
            SkinnedMeshRenderer[] renderers = root.GetComponentsInChildren<SkinnedMeshRenderer>(true);
            for (int r = 0; r < renderers.Length; r++)
            {
                SkinnedMeshRenderer smr = renderers[r];
                if (smr == null || smr.sharedMesh == null) continue;

                Mesh mesh = smr.sharedMesh;
                string existingPath = AssetDatabase.GetAssetPath(mesh)?.Replace('\\', '/') ?? string.Empty;
                if (!existingPath.StartsWith(genDirNorm + "/", StringComparison.OrdinalIgnoreCase))
                {
                    mesh = UnityEngine.Object.Instantiate(smr.sharedMesh);
                    string rawName = smr.sharedMesh.name;
                    foreach (char ch in Path.GetInvalidFileNameChars()) rawName = rawName.Replace(ch, '_');
                    mesh.name = rawName + "_SmoothOutline";
                    string assetPath = AssetDatabase.GenerateUniqueAssetPath($"{genDirNorm}/{mesh.name}.asset");
                    AssetDatabase.CreateAsset(mesh, assetPath);
                    smr.sharedMesh = mesh;
                }

                Vector3[] verts = mesh.vertices;
                Vector3[] normals = mesh.normals;
                if (verts == null || normals == null || verts.Length == 0 || normals.Length != verts.Length)
                {
                    continue;
                }

                Vector4[] tangents = mesh.tangents;
                if (tangents == null || tangents.Length != verts.Length)
                {
                    mesh.RecalculateTangents();
                    tangents = mesh.tangents;
                }

                var accum = new Dictionary<(int, int, int), Vector3>(verts.Length);
                var keys = new (int, int, int)[verts.Length];
                for (int i = 0; i < verts.Length; i++)
                {
                    Vector3 v = verts[i];
                    var key = (Mathf.RoundToInt(v.x * 10000f), Mathf.RoundToInt(v.y * 10000f), Mathf.RoundToInt(v.z * 10000f));
                    keys[i] = key;
                    Vector3 n = normals[i].sqrMagnitude > 1e-8f ? normals[i].normalized : Vector3.up;
                    if (accum.TryGetValue(key, out Vector3 sum))
                    {
                        accum[key] = sum + n;
                    }
                    else
                    {
                        accum[key] = n;
                    }
                }

                float[] widthMask = new float[verts.Length];
                for (int i = 0; i < widthMask.Length; i++) widthMask[i] = 1.0f;

                Vector3[] worldVerts = null;
                Vector3[] worldNormals = null;
                Mesh baked = new Mesh();
                try
                {
                    smr.BakeMesh(baked, false);
                    Vector3[] bakedVerts = baked.vertices;
                    Vector3[] bakedNorms = baked.normals;
                    if (bakedVerts != null && bakedVerts.Length == verts.Length)
                    {
                        worldVerts = new Vector3[verts.Length];
                        for (int i = 0; i < verts.Length; i++)
                        {
                            worldVerts[i] = smr.transform.TransformPoint(bakedVerts[i]);
                        }
                    }
                    if (bakedNorms != null && bakedNorms.Length == verts.Length)
                    {
                        worldNormals = new Vector3[verts.Length];
                        for (int i = 0; i < verts.Length; i++)
                        {
                            Vector3 wn = smr.transform.TransformDirection(bakedNorms[i]);
                            worldNormals[i] = wn.sqrMagnitude > 1e-8f ? wn.normalized : Vector3.forward;
                        }
                    }
                }
                finally
                {
                    UnityEngine.Object.DestroyImmediate(baked);
                }

                Material[] mats = smr.sharedMaterials;
                int subCount = Mathf.Min(mesh.subMeshCount, mats != null ? mats.Length : 0);
                var faceVertSet = new HashSet<int>();
                var skinVertSet = new HashSet<int>();
                for (int s = 0; s < subCount; s++)
                {
                    Material m = mats[s];
                    if (m == null) continue;
                    bool isFace = hasEyeMask && worldVerts != null && faceMatNames != null && faceMatNames.Contains(m.name);
                    bool isSkin = hasCollarMask && worldVerts != null && skinMatNames != null && skinMatNames.Contains(m.name);
                    bool isReduced = reducedOutlineMatNames != null && reducedOutlineMatNames.Contains(m.name);
                    if (!isFace && !isSkin && !isReduced) continue;

                    int[] tris = mesh.GetTriangles(s);
                    for (int t = 0; t < tris.Length; t++)
                    {
                        int vi = tris[t];
                        if (isReduced)
                        {
                            widthMask[vi] = Mathf.Min(widthMask[vi], 0.32f);
                        }
                        if (isFace)
                        {
                            faceVertSet.Add(vi);
                            Vector3 wp = worldVerts[vi];
                            float dx = Mathf.Abs(wp.x - eyeMid.x) / eyeSpan;
                            float dyEye = (wp.y - eyeMid.y) / eyeSpan;
                            float dz = (wp.z - head.position.z) / eyeSpan;
                            float eyeX = 1f - SmoothStepRange(0.94f, 1.12f, dx);
                            float eyeY = SmoothStepRange(-0.56f, -0.34f, dyEye) * (1f - SmoothStepRange(0.32f, 0.56f, dyEye));
                            float eyeZ = SmoothStepRange(0.05f, 0.30f, dz);
                            float centerX = 1f - SmoothStepRange(0.52f, 0.78f, dx);
                            float centerY = SmoothStepRange(-0.98f, -0.78f, dyEye) * (1f - SmoothStepRange(0.15f, 0.35f, dyEye));
                            float centerZ = SmoothStepRange(0.25f, 0.50f, dz);
                            float suppress = Mathf.Clamp01(Mathf.Max(eyeX * eyeY * eyeZ, centerX * centerY * centerZ));
                            widthMask[vi] = Mathf.Min(widthMask[vi], 1f - suppress);
                        }
                        if (isSkin)
                        {
                            skinVertSet.Add(vi);
                            Vector3 wp = worldVerts[vi];
                            Vector3 wn = worldNormals != null ? worldNormals[vi] : Vector3.forward;
                            float yCollar = SmoothStepRange(collarYBot - 0.25f * neckLen, collarYBot + 0.10f * neckLen, wp.y)
                                          * (1f - SmoothStepRange(neckPos.y - 0.08f * neckLen, neckPos.y + 0.20f * neckLen, wp.y));
                            float xCollar = 1f - SmoothStepRange(0.72f * armHalfSpan, 0.95f * armHalfSpan, Mathf.Abs(wp.x - neckPos.x));
                            float zCollar = SmoothStepRange(-0.15f * neckLen, 0.15f * neckLen, wp.z - neckPos.z);
                            float fwdCollar = SmoothStepRange(0.25f, 0.55f, wn.z);
                            float suppressSkin = Mathf.Clamp01(yCollar * xCollar * zCollar * fwdCollar);
                            widthMask[vi] = Mathf.Min(widthMask[vi], 1f - suppressSkin);
                        }
                    }
                }
                foreach (int vi in faceVertSet)
                {
                    if (widthMask[vi] < 0.01f) faceZeroAlphaVerts++;
                }
                foreach (int vi in skinVertSet)
                {
                    if (widthMask[vi] < 0.01f) skinZeroAlphaVerts++;
                }

                var colors = new Color[verts.Length];
                for (int i = 0; i < verts.Length; i++)
                {
                    Vector3 sNorm = accum[keys[i]];
                    sNorm = sNorm.sqrMagnitude > 1e-8f ? sNorm.normalized : Vector3.up;
                    Vector3 nOS = normals[i].sqrMagnitude > 1e-8f ? normals[i].normalized : Vector3.up;

                    float tx = 0f, ty = 0f, tz = 1f;
                    if (tangents != null && tangents.Length == verts.Length)
                    {
                        Vector4 tan = tangents[i];
                        Vector3 tOS = new Vector3(tan.x, tan.y, tan.z);
                        if (tOS.sqrMagnitude > 1e-6f)
                        {
                            tOS.Normalize();
                            Vector3 crossNT = Vector3.Cross(nOS, tOS);
                            if (crossNT.sqrMagnitude > 1e-6f)
                            {
                                Vector3 bOS = crossNT.normalized * (tan.w >= 0f ? 1f : -1f);
                                float dotSN = Vector3.Dot(sNorm, nOS);
                                if (dotSN > 0.10f)
                                {
                                    Vector3 enc = new Vector3(Vector3.Dot(sNorm, tOS), Vector3.Dot(sNorm, bOS), dotSN).normalized;
                                    tx = enc.x;
                                    ty = enc.y;
                                    tz = enc.z;
                                }
                            }
                        }
                    }

                    colors[i] = new Color(tx * 0.5f + 0.5f, ty * 0.5f + 0.5f, tz * 0.5f + 0.5f, Mathf.Clamp01(widthMask[i]));
                }

                mesh.colors = colors;
                EditorUtility.SetDirty(mesh);
                bakedAny = true;
            }

            return bakedAny;
        }

        public static Texture2D BakeBangsTipMask(
            GameObject root,
            Animator animator,
            HashSet<string> bangsMatNames,
            string outAssetPath)
        {
            if (root == null || animator == null || !animator.isHuman || bangsMatNames == null || bangsMatNames.Count == 0)
            {
                return null;
            }

            Transform head = animator.GetBoneTransform(HumanBodyBones.Head);
            if (head == null) return null;
            Transform leftEye = animator.GetBoneTransform(HumanBodyBones.LeftEye);
            Transform rightEye = animator.GetBoneTransform(HumanBodyBones.RightEye);
            float centerX = head.position.x;
            float eyeSpan = (leftEye != null && rightEye != null)
                ? Mathf.Max(0.035f, Vector3.Distance(leftEye.position, rightEye.position))
                : 0.07f;

            float yMin = float.MaxValue;
            float yMax = float.MinValue;
            SkinnedMeshRenderer[] renderers = root.GetComponentsInChildren<SkinnedMeshRenderer>(true);
            for (int r = 0; r < renderers.Length; r++)
            {
                SkinnedMeshRenderer smr = renderers[r];
                if (smr == null || smr.sharedMesh == null) continue;
                Mesh baked = new Mesh();
                try
                {
                    smr.BakeMesh(baked, false);
                    Vector3[] verts = baked.vertices;
                    Material[] mats = smr.sharedMaterials;
                    int subCount = Mathf.Min(baked.subMeshCount, mats.Length);
                    for (int s = 0; s < subCount; s++)
                    {
                        Material m = mats[s];
                        if (m == null || !bangsMatNames.Contains(m.name)) continue;
                        int[] tris = baked.GetTriangles(s);
                        for (int i = 0; i < tris.Length; i++)
                        {
                            Vector3 wp = smr.transform.TransformPoint(verts[tris[i]]);
                            if (wp.y < yMin) yMin = wp.y;
                            if (wp.y > yMax) yMax = wp.y;
                        }
                    }
                }
                finally
                {
                    UnityEngine.Object.DestroyImmediate(baked);
                }
            }

            if (yMin >= yMax || float.IsInfinity(yMin)) return null;
            float tipSpan = Mathf.Max(0.01f, (yMax - yMin) * 0.38f);

            return BakeMask(root, bangsMatNames, outAssetPath, worldPos =>
            {
                float vertical = Mathf.Pow(1f - SmoothStepRange(yMin, yMin + tipSpan, worldPos.y), 1.25f);
                float centerFocus = 1f - SmoothStepRange(0.80f * eyeSpan, 1.35f * eyeSpan, Mathf.Abs(worldPos.x - centerX));
                return Mathf.Clamp01(vertical * centerFocus);
            });
        }

        private static Texture2D BakeMask(
            GameObject root,
            HashSet<string> targetMatNames,
            string outAssetPath,
            Func<Vector3, float> weightFunc)
        {
            float[] accum = new float[MaskSize * MaskSize];
            bool[] written = new bool[MaskSize * MaskSize];
            int bakedTris = 0;

            SkinnedMeshRenderer[] renderers = root.GetComponentsInChildren<SkinnedMeshRenderer>(true);
            for (int r = 0; r < renderers.Length; r++)
            {
                SkinnedMeshRenderer smr = renderers[r];
                if (smr == null || smr.sharedMesh == null) continue;

                Mesh baked = new Mesh();
                try
                {
                    smr.BakeMesh(baked, false);
                    Vector3[] verts = baked.vertices;
                    Vector2[] uvs = baked.uv;
                    if (uvs == null || uvs.Length != verts.Length) continue;

                    float[] vertWeights = new float[verts.Length];
                    for (int v = 0; v < verts.Length; v++)
                    {
                        Vector3 wp = smr.transform.TransformPoint(verts[v]);
                        vertWeights[v] = weightFunc(wp);
                    }

                    Material[] mats = smr.sharedMaterials;
                    int subCount = Mathf.Min(baked.subMeshCount, mats.Length);
                    for (int s = 0; s < subCount; s++)
                    {
                        Material m = mats[s];
                        if (m == null || !targetMatNames.Contains(m.name)) continue;
                        int[] tris = baked.GetTriangles(s);
                        for (int t = 0; t + 2 < tris.Length; t += 3)
                        {
                            int i0 = tris[t];
                            int i1 = tris[t + 1];
                            int i2 = tris[t + 2];
                            RasterizeTriangle(
                                uvs[i0], uvs[i1], uvs[i2],
                                vertWeights[i0], vertWeights[i1], vertWeights[i2],
                                accum, written);
                            bakedTris++;
                        }
                    }
                }
                finally
                {
                    UnityEngine.Object.DestroyImmediate(baked);
                }
            }

            if (bakedTris == 0)
            {
                return null;
            }

            DilateMask(accum, written, passes: 4);

            var tex = new Texture2D(MaskSize, MaskSize, TextureFormat.RGBA32, false, true);
            var pixels = new Color32[MaskSize * MaskSize];
            for (int i = 0; i < pixels.Length; i++)
            {
                byte v = (byte)Mathf.Clamp(Mathf.RoundToInt(accum[i] * 255f), 0, 255);
                pixels[i] = new Color32(v, v, v, 255);
            }
            tex.SetPixels32(pixels);
            tex.Apply();

            string dir = Path.GetDirectoryName(outAssetPath);
            if (!string.IsNullOrEmpty(dir)) Directory.CreateDirectory(dir);
            File.WriteAllBytes(outAssetPath, tex.EncodeToPNG());
            UnityEngine.Object.DestroyImmediate(tex);

            AssetDatabase.ImportAsset(outAssetPath, ImportAssetOptions.ForceSynchronousImport);
            if (AssetImporter.GetAtPath(outAssetPath) is TextureImporter importer)
            {
                importer.sRGBTexture = false;
                importer.alphaIsTransparency = false;
                importer.mipmapEnabled = true;
                importer.wrapMode = TextureWrapMode.Repeat;
                importer.maxTextureSize = MaskSize;
                importer.SaveAndReimport();
            }

            return AssetDatabase.LoadAssetAtPath<Texture2D>(outAssetPath);
        }

        private static void RasterizeTriangle(
            Vector2 uv0, Vector2 uv1, Vector2 uv2,
            float w0, float w1, float w2,
            float[] accum, bool[] written)
        {
            float shiftU = Mathf.Floor((uv0.x + uv1.x + uv2.x) / 3f);
            float shiftV = Mathf.Floor((uv0.y + uv1.y + uv2.y) / 3f);
            Vector2 p0 = new Vector2((uv0.x - shiftU) * (MaskSize - 1), (uv0.y - shiftV) * (MaskSize - 1));
            Vector2 p1 = new Vector2((uv1.x - shiftU) * (MaskSize - 1), (uv1.y - shiftV) * (MaskSize - 1));
            Vector2 p2 = new Vector2((uv2.x - shiftU) * (MaskSize - 1), (uv2.y - shiftV) * (MaskSize - 1));

            int minX = Mathf.FloorToInt(Mathf.Min(p0.x, Mathf.Min(p1.x, p2.x)));
            int maxX = Mathf.CeilToInt(Mathf.Max(p0.x, Mathf.Max(p1.x, p2.x)));
            int minY = Mathf.FloorToInt(Mathf.Min(p0.y, Mathf.Min(p1.y, p2.y)));
            int maxY = Mathf.CeilToInt(Mathf.Max(p0.y, Mathf.Max(p1.y, p2.y)));

            // Skip degenerate UV spans crossing tiles wildly.
            if (maxX - minX > MaskSize || maxY - minY > MaskSize) return;

            float area = EdgeFunction(p0, p1, p2);
            if (Mathf.Abs(area) < 1e-4f) return;
            float invArea = 1f / area;

            for (int y = minY; y <= maxY; y++)
            {
                int py = ((y % MaskSize) + MaskSize) % MaskSize;
                for (int x = minX; x <= maxX; x++)
                {
                    Vector2 p = new Vector2(x + 0.5f, y + 0.5f);
                    float a = EdgeFunction(p1, p2, p) * invArea;
                    float b = EdgeFunction(p2, p0, p) * invArea;
                    float c = EdgeFunction(p0, p1, p) * invArea;
                    if (a >= -0.02f && b >= -0.02f && c >= -0.02f)
                    {
                        float val = Mathf.Clamp01(a * w0 + b * w1 + c * w2);
                        int px = ((x % MaskSize) + MaskSize) % MaskSize;
                        int idx = py * MaskSize + px;
                        if (!written[idx] || val > accum[idx])
                        {
                            accum[idx] = val;
                            written[idx] = true;
                        }
                    }
                }
            }
        }

        private static float EdgeFunction(Vector2 a, Vector2 b, Vector2 c)
        {
            return (c.x - a.x) * (b.y - a.y) - (c.y - a.y) * (b.x - a.x);
        }

        private static void DilateMask(float[] accum, bool[] written, int passes)
        {
            bool[] curWritten = (bool[])written.Clone();
            float[] nextAccum = new float[accum.Length];
            bool[] nextWritten = new bool[written.Length];

            for (int p = 0; p < passes; p++)
            {
                Array.Copy(accum, nextAccum, accum.Length);
                Array.Copy(curWritten, nextWritten, curWritten.Length);

                for (int y = 0; y < MaskSize; y++)
                {
                    int y0 = Mathf.Max(0, y - 1);
                    int y1 = Mathf.Min(MaskSize - 1, y + 1);
                    for (int x = 0; x < MaskSize; x++)
                    {
                        int idx = y * MaskSize + x;
                        if (curWritten[idx]) continue;

                        int x0 = Mathf.Max(0, x - 1);
                        int x1 = Mathf.Min(MaskSize - 1, x + 1);
                        float best = 0f;
                        bool found = false;
                        for (int ny = y0; ny <= y1; ny++)
                        {
                            for (int nx = x0; nx <= x1; nx++)
                            {
                                int nIdx = ny * MaskSize + nx;
                                if (curWritten[nIdx] && (!found || accum[nIdx] > best))
                                {
                                    best = accum[nIdx];
                                    found = true;
                                }
                            }
                        }

                        if (found)
                        {
                            nextAccum[idx] = best;
                            nextWritten[idx] = true;
                        }
                    }
                }

                Array.Copy(nextAccum, accum, accum.Length);
                Array.Copy(nextWritten, curWritten, curWritten.Length);
            }
        }
    }
}
