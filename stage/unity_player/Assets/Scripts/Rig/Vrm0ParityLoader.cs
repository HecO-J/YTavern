using System;
using System.Threading;
using System.Threading.Tasks;
using UniGLTF;
using UnityEngine;
using VRM;

namespace YousaStage.Rig
{
    /// <summary>
    /// Loads VRM 0.x outfits via native VrmUtility.LoadAsync (preserving VRM/MToon parity).
    /// </summary>
    public sealed class Vrm0ParityLoader
    {
        public RuntimeGltfInstance CurrentInstance { get; private set; }

        public async Task<RuntimeGltfInstance> LoadVrmAsync(string path, CancellationToken ct)
        {
            if (string.IsNullOrWhiteSpace(path))
            {
                throw new ArgumentException("VRM path is empty.", nameof(path));
            }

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

            Animator animator = instance.GetComponentInChildren<Animator>();
            if (animator != null)
            {
                // Disable Animator so Unity does not overwrite procedural seated & L2 bone rotations.
                // GetBoneTransform(HumanBodyBones) remains valid when animator.avatar != null.
                animator.enabled = false;
            }

            AuditShaders(instance);

            RuntimeGltfInstance previous = CurrentInstance;
            CurrentInstance = instance;
            if (previous != null)
            {
                UnityEngine.Object.Destroy(previous.gameObject);
            }

            return instance;
        }

        public void UnloadCurrent()
        {
            if (CurrentInstance != null)
            {
                UnityEngine.Object.Destroy(CurrentInstance.gameObject);
                CurrentInstance = null;
            }
        }

        private static void AuditShaders(RuntimeGltfInstance instance)
        {
            int errorShaderCount = 0;
            foreach (Renderer renderer in instance.Renderers)
            {
                if (renderer == null) continue;
                Material[] mats = renderer.sharedMaterials;
                if (mats == null) continue;
                foreach (Material mat in mats)
                {
                    if (mat == null) continue;
                    if (mat.shader == null ||
                        string.Equals(mat.shader.name, "Hidden/InternalErrorShader", StringComparison.Ordinal))
                    {
                        errorShaderCount++;
                        Debug.LogError($"[Vrm0ParityLoader] Material '{mat.name}' resolved to Hidden/InternalErrorShader!");
                    }
                }
            }

            if (errorShaderCount > 0)
            {
                Debug.LogError($"[Vrm0ParityLoader] Found {errorShaderCount} material(s) using InternalErrorShader.");
            }
        }
    }
}
