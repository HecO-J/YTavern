using System;
using System.IO;
using System.Threading;
using System.Threading.Tasks;
using UnityEngine;

namespace YousaStage.Rig
{
    /// <summary>
    /// Loads LZ4-compressed .yousapack AssetBundle outfits cleanly on the Unity main thread.
    /// </summary>
    public sealed class YousaPackLoader
    {
        private AssetBundle _currentBundle;
        public GameObject CurrentInstance { get; private set; }

        public async Task<GameObject> LoadPackAsync(string path, CancellationToken ct)
        {
            if (string.IsNullOrWhiteSpace(path))
            {
                throw new ArgumentException("YousaPack path is empty.", nameof(path));
            }

            if (!File.Exists(path))
            {
                throw new FileNotFoundException($"YousaPack bundle not found: {path}", path);
            }

            AssetBundle bundle = await AwaitAssetBundleCreateAsync(AssetBundle.LoadFromFileAsync(path));
            if (bundle == null)
            {
                throw new InvalidOperationException($"AssetBundle.LoadFromFileAsync returned null for {path}");
            }

            if (ct.IsCancellationRequested)
            {
                bundle.Unload(true);
                return null;
            }

            string prefabAssetName = ResolvePrefabAssetName(bundle);
            if (string.IsNullOrEmpty(prefabAssetName))
            {
                bundle.Unload(true);
                throw new InvalidOperationException($"No Character/GameObject prefab found inside bundle '{path}'.");
            }

            GameObject prefab = await AwaitBundleAssetAsync<GameObject>(bundle.LoadAssetAsync<GameObject>(prefabAssetName));
            if (prefab == null)
            {
                bundle.Unload(true);
                throw new InvalidOperationException($"Failed to load prefab '{prefabAssetName}' from '{path}'.");
            }

            if (ct.IsCancellationRequested)
            {
                bundle.Unload(true);
                return null;
            }

            GameObject instance = UnityEngine.Object.Instantiate(prefab, Vector3.zero, Quaternion.identity);
            instance.name = prefab.name;

            SkinnedMeshRenderer[] skinned = instance.GetComponentsInChildren<SkinnedMeshRenderer>(true);
            for (int i = 0; i < skinned.Length; i++)
            {
                if (skinned[i] != null)
                {
                    skinned[i].updateWhenOffscreen = true;
                }
            }

            Animator animator = instance.GetComponentInChildren<Animator>();
            if (animator != null)
            {
                // Disable Animator so Unity does not overwrite procedural seated & L2 bone rotations.
                animator.enabled = false;
            }

            AuditAndRepairShaders(instance);

            GameObject previousInstance = CurrentInstance;
            AssetBundle previousBundle = _currentBundle;
            CurrentInstance = instance;
            _currentBundle = bundle;

            if (previousInstance != null)
            {
                UnityEngine.Object.Destroy(previousInstance);
            }
            if (previousBundle != null)
            {
                previousBundle.Unload(true);
            }

            return instance;
        }

        public void UnloadCurrent()
        {
            if (CurrentInstance != null)
            {
                UnityEngine.Object.Destroy(CurrentInstance);
                CurrentInstance = null;
            }

            if (_currentBundle != null)
            {
                _currentBundle.Unload(true);
                _currentBundle = null;
            }
        }

        private static string ResolvePrefabAssetName(AssetBundle bundle)
        {
            string[] names = bundle.GetAllAssetNames();
            if (names == null || names.Length == 0) return null;

            for (int i = 0; i < names.Length; i++)
            {
                string n = names[i];
                if (n.EndsWith("/character.prefab", StringComparison.OrdinalIgnoreCase) ||
                    string.Equals(n, "character.prefab", StringComparison.OrdinalIgnoreCase))
                {
                    return n;
                }
            }

            for (int i = 0; i < names.Length; i++)
            {
                if (names[i].EndsWith(".prefab", StringComparison.OrdinalIgnoreCase))
                {
                    return names[i];
                }
            }

            return null;
        }

        private static void AuditAndRepairShaders(GameObject root)
        {
            int errorCount = 0;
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

                    string shaderName = mat.shader != null ? mat.shader.name : string.Empty;
                    if (!string.IsNullOrEmpty(shaderName) &&
                        !string.Equals(shaderName, "Hidden/InternalErrorShader", StringComparison.Ordinal))
                    {
                        Shader builtInMatch = Shader.Find(shaderName);
                        if (builtInMatch != null && !ReferenceEquals(builtInMatch, mat.shader))
                        {
                            // Assigning a shader resets its queue override. Preserve the bundle's
                            // order for intersecting transparent layers such as fringe and visors.
                            int authoredQueue = mat.rawRenderQueue;
                            mat.shader = builtInMatch;
                            mat.renderQueue = authoredQueue;
                        }
                    }

                    if (mat.shader == null ||
                        string.Equals(mat.shader.name, "Hidden/InternalErrorShader", StringComparison.Ordinal) ||
                        !mat.shader.isSupported)
                    {
                        errorCount++;
                        Debug.LogError($"[YousaPackLoader] Material '{mat.name}' resolved to unsupported/error shader '{shaderName}'.");
                    }
                }
            }

            if (errorCount > 0)
            {
                Debug.LogError($"[YousaPackLoader] Found {errorCount} material(s) with unsupported or InternalErrorShader.");
            }
        }

        private static Task<AssetBundle> AwaitAssetBundleCreateAsync(AssetBundleCreateRequest req)
        {
            if (req == null) return Task.FromResult<AssetBundle>(null);
            if (req.isDone) return Task.FromResult(req.assetBundle);

            var tcs = new TaskCompletionSource<AssetBundle>();
            req.completed += _ => tcs.TrySetResult(req.assetBundle);
            return tcs.Task;
        }

        private static Task<T> AwaitBundleAssetAsync<T>(AssetBundleRequest req) where T : UnityEngine.Object
        {
            if (req == null) return Task.FromResult<T>(null);
            if (req.isDone) return Task.FromResult(req.asset as T);

            var tcs = new TaskCompletionSource<T>();
            req.completed += _ => tcs.TrySetResult(req.asset as T);
            return tcs.Task;
        }
    }
}
