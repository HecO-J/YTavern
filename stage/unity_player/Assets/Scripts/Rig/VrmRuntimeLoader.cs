using System;
using System.IO;
using System.Text;
using System.Threading;
using System.Threading.Tasks;
using Newtonsoft.Json.Linq;
using UniGLTF;
using UnityEngine;
using UniVRM10;
using VRM;

namespace YousaStage.Rig
{
    /// <summary>
    /// Dual-track runtime loader for VRM 0.x (native VrmUtility parity) and VRM 1.0 (UniVRM10).
    /// </summary>
    public sealed class VrmRuntimeLoader
    {
        private const uint GlbMagic = 0x46546C67u;
        private const uint GlbJsonChunkType = 0x4E4F534Au;
        private const uint MaxJsonChunkBytes = 64u * 1024u * 1024u;

        public GameObject CurrentInstance { get; private set; }

        /// <summary>
        /// Inspects GLB header + JSON chunk to detect VRM 1.0 ("VRMC_vrm") vs VRM 0.x.
        /// </summary>
        public static bool IsVrm10File(string path)
        {
            if (string.IsNullOrWhiteSpace(path) || !File.Exists(path))
            {
                return false;
            }

            try
            {
                using var fs = new FileStream(path, FileMode.Open, FileAccess.Read, FileShare.Read);
                if (fs.Length < 20)
                {
                    return false;
                }

                using var reader = new BinaryReader(fs, Encoding.UTF8, leaveOpen: true);
                uint magic = reader.ReadUInt32();
                uint version = reader.ReadUInt32();
                uint totalLength = reader.ReadUInt32();
                if (magic != GlbMagic || version != 2u || totalLength < 20u)
                {
                    return false;
                }

                uint chunkLength = reader.ReadUInt32();
                uint chunkType = reader.ReadUInt32();
                if (chunkType != GlbJsonChunkType || chunkLength == 0u || chunkLength > MaxJsonChunkBytes)
                {
                    return false;
                }

                if (chunkLength > (ulong)(fs.Length - 20L))
                {
                    return false;
                }

                byte[] jsonBytes = reader.ReadBytes((int)chunkLength);
                if (jsonBytes.Length != (int)chunkLength)
                {
                    return false;
                }

                string jsonText = Encoding.UTF8.GetString(jsonBytes).TrimEnd('\0', ' ', '\t', '\r', '\n');
                JObject root = JObject.Parse(jsonText);

                if (root["extensionsUsed"] is JArray extensionsUsed)
                {
                    for (int i = 0; i < extensionsUsed.Count; i++)
                    {
                        if (string.Equals(extensionsUsed[i]?.Value<string>(), "VRMC_vrm", StringComparison.Ordinal))
                        {
                            return true;
                        }
                    }
                }

                if (root["extensions"] is JObject extensions && extensions["VRMC_vrm"] != null)
                {
                    return true;
                }
            }
            catch (Exception ex)
            {
                Debug.LogWarning($"[VrmRuntimeLoader] GLB header probe failed for '{path}': {ex.Message}");
            }

            return false;
        }

        public async Task<GameObject> LoadVrmAsync(string path, CancellationToken ct)
        {
            if (string.IsNullOrWhiteSpace(path))
            {
                throw new ArgumentException("VRM path is empty.", nameof(path));
            }

            if (!File.Exists(path))
            {
                throw new FileNotFoundException($"VRM file not found: {path}", path);
            }

            GameObject loadedRoot;
            if (IsVrm10File(path))
            {
                Vrm10Instance vrm10;
                try
                {
                    vrm10 = await Vrm10.LoadPathAsync(
                        path,
                        canLoadVrm0X: false,
                        controlRigGenerationOption: ControlRigGenerationOption.None,
                        showMeshes: true,
                        awaitCaller: new RuntimeOnlyAwaitCaller(),
                        ct: ct,
                        springboneRuntime: new Vrm10FastSpringboneRuntimeStandalone());
                }
                catch (OperationCanceledException) when (ct.IsCancellationRequested)
                {
                    return null;
                }

                if (vrm10 == null)
                {
                    throw new InvalidOperationException($"Vrm10.LoadPathAsync returned null for {path}");
                }

                if (ct.IsCancellationRequested)
                {
                    UnityEngine.Object.Destroy(vrm10.gameObject);
                    return null;
                }

                vrm10.UpdateType = Vrm10Instance.UpdateTypes.None;
                loadedRoot = vrm10.gameObject;
                PrepareLoadedHierarchy(loadedRoot);
            }
            else
            {
                RuntimeGltfInstance instance = await VrmUtility.LoadAsync(path, new RuntimeOnlyAwaitCaller());
                if (instance == null)
                {
                    throw new InvalidOperationException($"VrmUtility.LoadAsync returned null for {path}");
                }

                if (ct.IsCancellationRequested)
                {
                    UnityEngine.Object.Destroy(instance.gameObject);
                    return null;
                }

                instance.ShowMeshes();
                instance.EnableUpdateWhenOffscreen();

                VRMBlendShapeProxy proxy = instance.GetComponent<VRMBlendShapeProxy>();
                if (proxy != null)
                {
                    proxy.enabled = false;
                }

                loadedRoot = instance.gameObject;
                PrepareLoadedHierarchy(loadedRoot);
            }

            GameObject previous = CurrentInstance;
            CurrentInstance = loadedRoot;
            if (previous != null)
            {
                UnityEngine.Object.Destroy(previous);
            }

            return loadedRoot;
        }

        public void UnloadCurrent()
        {
            if (CurrentInstance != null)
            {
                UnityEngine.Object.Destroy(CurrentInstance);
                CurrentInstance = null;
            }
        }

        private static void PrepareLoadedHierarchy(GameObject root)
        {
            if (root == null) return;

            SkinnedMeshRenderer[] skinned = root.GetComponentsInChildren<SkinnedMeshRenderer>(true);
            for (int i = 0; i < skinned.Length; i++)
            {
                if (skinned[i] != null)
                {
                    skinned[i].updateWhenOffscreen = true;
                }
            }

            Animator[] animators = root.GetComponentsInChildren<Animator>(true);
            for (int i = 0; i < animators.Length; i++)
            {
                if (animators[i] != null)
                {
                    // Disable Animator so Unity does not overwrite procedural seated & L2 bone rotations.
                    animators[i].enabled = false;
                }
            }

            AuditShaders(root);
        }

        private static void AuditShaders(GameObject root)
        {
            int errorShaderCount = 0;
            Renderer[] renderers = root.GetComponentsInChildren<Renderer>(true);
            for (int r = 0; r < renderers.Length; r++)
            {
                Renderer renderer = renderers[r];
                if (renderer == null) continue;
                Material[] mats = renderer.sharedMaterials;
                if (mats == null) continue;
                for (int m = 0; m < mats.Length; m++)
                {
                    Material mat = mats[m];
                    if (mat == null) continue;
                    if (mat.shader == null ||
                        string.Equals(mat.shader.name, "Hidden/InternalErrorShader", StringComparison.Ordinal) ||
                        !mat.shader.isSupported)
                    {
                        errorShaderCount++;
                        string shaderName = mat.shader != null ? mat.shader.name : "<null>";
                        Debug.LogError($"[VrmRuntimeLoader] Material '{mat.name}' resolved to unsupported/error shader '{shaderName}'!");
                    }
                }
            }

            if (errorShaderCount > 0)
            {
                Debug.LogError($"[VrmRuntimeLoader] Found {errorShaderCount} material(s) using unsupported or InternalErrorShader.");
            }
        }
    }
}
