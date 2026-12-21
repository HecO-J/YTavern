using System;
using System.Collections.Generic;
using System.IO;
using System.Text.RegularExpressions;
using Newtonsoft.Json.Linq;
using UnityEngine;

namespace YousaStage.Rig
{
    /// <summary>
    /// Runtime material inspector and non-destructive hot-tuner for sub-second LookDev iterations.
    /// Tracks unique materials on the active outfit root, snapshots original values, applies JSON patches,
    /// and cleanly restores/disposes dynamic textures on reset or outfit unload.
    /// </summary>
    public sealed class StageMaterialHotTuner
    {
        private static readonly string[] ColorProps =
        {
            "_Color",
            "_Color2nd",
            "_ShadowColor",
            "_Shadow2ndColor",
            "_Shadow3rdColor",
            "_ShadowBorderColor",
            "_MatCapColor",
            "_MatCap2ndColor",
            "_RimColor",
            "_RimIndirColor",
            "_BacklightColor",
            "_EmissionColor",
            "_Emission2ndColor",
            "_OutlineColor",
            "_OutlineLitColor",
            "_ShadeColor",
            "_BaseColor",
        };

        private static readonly string[] VectorProps =
        {
            "_MainTexHSVG",
            "_LightDirectionOverride",
            "_OutlineTexHSVG",
        };

        private static readonly string[] FloatProps =
        {
            "_AsUnlit",
            "_LightMinLimit",
            "_LightMaxLimit",
            "_Cutoff",
            "_AAStrength",
            "_UseShadow",
            "_ShadowStrength",
            "_ShadowReceive",
            "_ShadowNormalStrength",
            "_ShadowBorder",
            "_ShadowBlur",
            "_ShadowBorderRange",
            "_Shadow2ndNormalStrength",
            "_Shadow2ndBorder",
            "_Shadow2ndBlur",
            "_Shadow3rdBorder",
            "_Shadow3rdBlur",
            "_ShadowMainStrength",
            "_ShadowEnvStrength",
            "_UseMain2ndTex",
            "_Main2ndEnableLighting",
            "_UseMatCap",
            "_MatCapBlend",
            "_MatCapLod",
            "_MatCapEnableLighting",
            "_UseMatCap2nd",
            "_MatCap2ndBlend",
            "_MatCap2ndEnableLighting",
            "_UseRim",
            "_RimBorder",
            "_RimBlur",
            "_RimFresnelPower",
            "_RimDirStrength",
            "_RimDirRange",
            "_RimIndirBorder",
            "_RimIndirBlur",
            "_RimIndirRange",
            "_RimEnableLighting",
            "_RimShadowMask",
            "_RimBackfaceMask",
            "_UseBacklight",
            "_BacklightBorder",
            "_BacklightBlur",
            "_BacklightDirectStrength",
            "_BacklightNormalStrength",
            "_BacklightReceiveShadow",
            "_BacklightBackfaceMask",
            "_UseEmission",
            "_EmissionBlend",
            "_EmissionMainStrength",
            "_OutlineWidth",
            "_OutlineFixWidth",
            "_OutlineEnableLighting",
            "_AlphaMaskScale",
            "_AlphaMaskValue",
            "_ShadeShift",
            "_ShadeToony",
            "_ReceiveShadowRate",
            "_ShadingGradeRate",
            "_LightColorAttenuation",
            "_IndirectLightIntensity",
            "_ShadingToonyFactor",
            "_ShadingShiftFactor",
            "_GiEqualization",
            "_RimFresnelPowerFactor",
            "_RimLiftFactor",
            "_RimLightingMixFactor",
            "_OutlineLightingMixFactor",
        };

        private static readonly string[] IntProps =
        {
            "_Cull",
            "_ZWrite",
            "_ZTest",
            "_Invisible",
            "_Main2ndTexBlendMode",
            "_MatCapBlendMode",
            "_MatCapApplyTransparency",
            "_MatCap2ndBlendMode",
            "_MatCap2ndApplyTransparency",
            "_RimBlendMode",
            "_EmissionBlendMode",
            "_AlphaMaskMode",
            "_StencilRef",
            "_StencilReadMask",
            "_StencilWriteMask",
            "_StencilComp",
            "_StencilPass",
            "_StencilFail",
            "_StencilZFail",
            "_OutlineVertexR2Width",
            "_OutlineDeleteMesh",
            "_OutlineLitApplyTex",
            "_OutlineWidthMode",
        };

        private static readonly string[] TextureProps =
        {
            "_MainTex",
            "_Main2ndTex",
            "_Main2ndTexBlendMask",
            "_MatCapTex",
            "_MatCap2ndTex",
            "_AlphaMask",
            "_ShadowBorderMask",
            "_ShadowStrengthMask",
            "_ShadowBlurMask",
            "_OutlineTex",
            "_OutlineWidthMask",
            "_ShadeTexture",
            "_RimTexture",
            "_OutlineWidthTexture",
        };

        private sealed class MaterialEntry
        {
            public Material Material;
            public Shader OriginalShader;
            public int OriginalRenderQueue;
            public string[] OriginalKeywords;
            public List<string> RendererNames = new List<string>();
            public Dictionary<string, float> OriginalFloats = new Dictionary<string, float>(StringComparer.Ordinal);
            public Dictionary<string, int> OriginalInts = new Dictionary<string, int>(StringComparer.Ordinal);
            public Dictionary<string, Color> OriginalColors = new Dictionary<string, Color>(StringComparer.Ordinal);
            public Dictionary<string, Vector4> OriginalVectors = new Dictionary<string, Vector4>(StringComparer.Ordinal);
            public Dictionary<string, Texture> OriginalTextures = new Dictionary<string, Texture>(StringComparer.Ordinal);
        }

        private readonly List<MaterialEntry> _entries = new List<MaterialEntry>();
        private readonly List<Texture2D> _dynamicTextures = new List<Texture2D>();
        private readonly Dictionary<string, Texture2D> _textureCache = new Dictionary<string, Texture2D>(StringComparer.OrdinalIgnoreCase);

        public void Bind(GameObject rootGo)
        {
            Unbind();
            if (rootGo == null) return;

            var byInstanceId = new Dictionary<int, MaterialEntry>();
            Renderer[] renderers = rootGo.GetComponentsInChildren<Renderer>(true);
            for (int r = 0; r < renderers.Length; r++)
            {
                Renderer renderer = renderers[r];
                if (renderer == null) continue;
                Material[] mats = renderer.sharedMaterials;
                if (mats == null) continue;

                string rendererName = renderer.gameObject.name;
                for (int m = 0; m < mats.Length; m++)
                {
                    Material mat = mats[m];
                    if (mat == null) continue;

                    int id = mat.GetInstanceID();
                    if (!byInstanceId.TryGetValue(id, out MaterialEntry entry))
                    {
                        entry = CreateSnapshot(mat);
                        byInstanceId[id] = entry;
                        _entries.Add(entry);
                    }

                    if (!entry.RendererNames.Contains(rendererName))
                    {
                        entry.RendererNames.Add(rendererName);
                    }
                }
            }
        }

        public void Unbind()
        {
            _entries.Clear();
            DestroyDynamicTextures();
        }

        public void ResetAll()
        {
            for (int i = 0; i < _entries.Count; i++)
            {
                MaterialEntry entry = _entries[i];
                Material mat = entry.Material;
                if (mat == null) continue;

                if (entry.OriginalShader != null && !ReferenceEquals(mat.shader, entry.OriginalShader))
                {
                    mat.shader = entry.OriginalShader;
                }
                mat.renderQueue = entry.OriginalRenderQueue;
                mat.shaderKeywords = entry.OriginalKeywords != null
                    ? (string[])entry.OriginalKeywords.Clone()
                    : Array.Empty<string>();

                foreach (KeyValuePair<string, float> kv in entry.OriginalFloats)
                {
                    if (mat.HasProperty(kv.Key)) mat.SetFloat(kv.Key, kv.Value);
                }
                foreach (KeyValuePair<string, int> kv in entry.OriginalInts)
                {
                    if (mat.HasProperty(kv.Key)) mat.SetInt(kv.Key, kv.Value);
                }
                foreach (KeyValuePair<string, Color> kv in entry.OriginalColors)
                {
                    if (mat.HasProperty(kv.Key)) mat.SetColor(kv.Key, kv.Value);
                }
                foreach (KeyValuePair<string, Vector4> kv in entry.OriginalVectors)
                {
                    if (mat.HasProperty(kv.Key)) mat.SetVector(kv.Key, kv.Value);
                }
                foreach (KeyValuePair<string, Texture> kv in entry.OriginalTextures)
                {
                    if (mat.HasProperty(kv.Key)) mat.SetTexture(kv.Key, kv.Value);
                }
            }

            DestroyDynamicTextures();
        }

        public JArray BuildMaterialsArray()
        {
            var result = new JArray();
            for (int i = 0; i < _entries.Count; i++)
            {
                MaterialEntry entry = _entries[i];
                Material mat = entry.Material;
                if (mat == null) continue;

                var props = new JObject();
                for (int p = 0; p < ColorProps.Length; p++)
                {
                    string prop = ColorProps[p];
                    if (mat.HasProperty(prop))
                    {
                        Color c = mat.GetColor(prop);
                        props[prop] = new JArray(
                            Math.Round(c.r, 4),
                            Math.Round(c.g, 4),
                            Math.Round(c.b, 4),
                            Math.Round(c.a, 4));
                    }
                }
                for (int p = 0; p < VectorProps.Length; p++)
                {
                    string prop = VectorProps[p];
                    if (mat.HasProperty(prop))
                    {
                        Vector4 v = mat.GetVector(prop);
                        props[prop] = new JArray(
                            Math.Round(v.x, 4),
                            Math.Round(v.y, 4),
                            Math.Round(v.z, 4),
                            Math.Round(v.w, 4));
                    }
                }
                for (int p = 0; p < FloatProps.Length; p++)
                {
                    string prop = FloatProps[p];
                    if (mat.HasProperty(prop))
                    {
                        props[prop] = Math.Round(mat.GetFloat(prop), 4);
                    }
                }
                for (int p = 0; p < IntProps.Length; p++)
                {
                    string prop = IntProps[p];
                    if (mat.HasProperty(prop))
                    {
                        props[prop] = mat.GetInt(prop);
                    }
                }

                var textures = new JObject();
                for (int p = 0; p < TextureProps.Length; p++)
                {
                    string prop = TextureProps[p];
                    if (!mat.HasProperty(prop)) continue;
                    Texture tex = mat.GetTexture(prop);
                    if (tex != null)
                    {
                        textures[prop] = new JObject
                        {
                            ["name"] = tex.name,
                            ["width"] = tex.width,
                            ["height"] = tex.height,
                        };
                    }
                    else
                    {
                        textures[prop] = null;
                    }
                }

                result.Add(new JObject
                {
                    ["name"] = mat.name,
                    ["shader"] = mat.shader != null ? mat.shader.name : string.Empty,
                    ["render_queue"] = mat.renderQueue,
                    ["renderers"] = new JArray(entry.RendererNames),
                    ["props"] = props,
                    ["textures"] = textures,
                });
            }

            return result;
        }

        public JObject ApplyMaterialPatches(JToken patchesToken)
        {
            int matchedMaterials = 0;
            int appliedProps = 0;
            var warnings = new JArray();

            if (patchesToken == null || patchesToken.Type == JTokenType.Null)
            {
                return new JObject
                {
                    ["matched_materials"] = 0,
                    ["applied_props"] = 0,
                    ["warnings"] = warnings,
                };
            }

            var rules = new List<JObject>();
            if (patchesToken is JObject singleRule)
            {
                rules.Add(singleRule);
            }
            else if (patchesToken is JArray ruleArray)
            {
                foreach (JToken item in ruleArray)
                {
                    if (item is JObject obj)
                    {
                        rules.Add(obj);
                    }
                    else
                    {
                        warnings.Add($"Ignored non-object material rule of type {item.Type}.");
                    }
                }
            }
            else
            {
                warnings.Add($"Invalid materials payload type {patchesToken.Type}; expected object or array.");
            }

            var matchedSet = new HashSet<int>();
            for (int r = 0; r < rules.Count; r++)
            {
                JObject rule = rules[r];
                int ruleMatches = 0;
                for (int e = 0; e < _entries.Count; e++)
                {
                    MaterialEntry entry = _entries[e];
                    Material mat = entry.Material;
                    if (mat == null) continue;
                    if (!DoesRuleMatch(rule, mat.name)) continue;

                    ruleMatches++;
                    matchedSet.Add(mat.GetInstanceID());
                    appliedProps += ApplyRuleToMaterial(entry, rule, warnings);
                }

                if (ruleMatches == 0)
                {
                    string desc = rule["names"] != null
                        ? rule["names"].ToString(Newtonsoft.Json.Formatting.None)
                        : (rule.Value<string>("match") ?? "*");
                    warnings.Add($"Rule #{r} ({desc}) matched 0 materials.");
                }
            }

            matchedMaterials = matchedSet.Count;
            return new JObject
            {
                ["matched_materials"] = matchedMaterials,
                ["applied_props"] = appliedProps,
                ["warnings"] = warnings,
            };
        }

        private int ApplyRuleToMaterial(MaterialEntry entry, JObject rule, JArray warnings)
        {
            Material mat = entry.Material;
            int count = 0;

            if (rule["shader"] != null && rule["shader"].Type == JTokenType.String)
            {
                string shaderName = rule.Value<string>("shader");
                if (!string.IsNullOrWhiteSpace(shaderName))
                {
                    Shader found = Shader.Find(shaderName);
                    if (found != null && found.isSupported)
                    {
                        mat.shader = found;
                        count++;
                    }
                    else
                    {
                        warnings.Add($"Shader '{shaderName}' not found or unsupported (material '{mat.name}').");
                    }
                }
            }

            if (rule["render_queue"] != null && rule["render_queue"].Type != JTokenType.Null)
            {
                try
                {
                    mat.renderQueue = rule["render_queue"].Value<int>();
                    count++;
                }
                catch (Exception ex)
                {
                    warnings.Add($"Invalid render_queue for '{mat.name}': {ex.Message}");
                }
            }

            if (rule["keywords_on"] is JArray kwOn)
            {
                foreach (JToken kw in kwOn)
                {
                    string s = kw?.Value<string>();
                    if (!string.IsNullOrEmpty(s))
                    {
                        mat.EnableKeyword(s);
                        count++;
                    }
                }
            }

            if (rule["keywords_off"] is JArray kwOff)
            {
                foreach (JToken kw in kwOff)
                {
                    string s = kw?.Value<string>();
                    if (!string.IsNullOrEmpty(s))
                    {
                        mat.DisableKeyword(s);
                        count++;
                    }
                }
            }

            if (rule["floats"] is JObject floatsObj)
            {
                foreach (JProperty prop in floatsObj.Properties())
                {
                    if (!mat.HasProperty(prop.Name))
                    {
                        warnings.Add($"Material '{mat.name}' has no float property '{prop.Name}'.");
                        continue;
                    }
                    try
                    {
                        float val = prop.Value.Value<float>();
                        if (float.IsNaN(val) || float.IsInfinity(val)) continue;
                        if (!entry.OriginalFloats.ContainsKey(prop.Name))
                        {
                            entry.OriginalFloats[prop.Name] = mat.GetFloat(prop.Name);
                        }
                        mat.SetFloat(prop.Name, val);
                        count++;
                    }
                    catch (Exception ex)
                    {
                        warnings.Add($"Float '{prop.Name}' on '{mat.name}': {ex.Message}");
                    }
                }
            }

            if (rule["ints"] is JObject intsObj)
            {
                foreach (JProperty prop in intsObj.Properties())
                {
                    if (!mat.HasProperty(prop.Name))
                    {
                        warnings.Add($"Material '{mat.name}' has no int property '{prop.Name}'.");
                        continue;
                    }
                    try
                    {
                        int val = prop.Value.Value<int>();
                        if (!entry.OriginalInts.ContainsKey(prop.Name))
                        {
                            entry.OriginalInts[prop.Name] = mat.GetInt(prop.Name);
                        }
                        mat.SetInt(prop.Name, val);
                        count++;
                    }
                    catch (Exception ex)
                    {
                        warnings.Add($"Int '{prop.Name}' on '{mat.name}': {ex.Message}");
                    }
                }
            }

            if (rule["colors"] is JObject colorsObj)
            {
                foreach (JProperty prop in colorsObj.Properties())
                {
                    if (!mat.HasProperty(prop.Name))
                    {
                        warnings.Add($"Material '{mat.name}' has no color property '{prop.Name}'.");
                        continue;
                    }
                    if (!TryParseColor(prop.Value, out Color col))
                    {
                        warnings.Add($"Invalid color array for '{prop.Name}' on '{mat.name}'.");
                        continue;
                    }
                    if (!entry.OriginalColors.ContainsKey(prop.Name))
                    {
                        entry.OriginalColors[prop.Name] = mat.GetColor(prop.Name);
                    }
                    mat.SetColor(prop.Name, col);
                    count++;
                }
            }

            if (rule["vectors"] is JObject vectorsObj)
            {
                foreach (JProperty prop in vectorsObj.Properties())
                {
                    if (!mat.HasProperty(prop.Name))
                    {
                        warnings.Add($"Material '{mat.name}' has no vector property '{prop.Name}'.");
                        continue;
                    }
                    if (!TryParseVector4(prop.Value, out Vector4 vec))
                    {
                        warnings.Add($"Invalid vector array for '{prop.Name}' on '{mat.name}'.");
                        continue;
                    }
                    if (!entry.OriginalVectors.ContainsKey(prop.Name))
                    {
                        entry.OriginalVectors[prop.Name] = mat.GetVector(prop.Name);
                    }
                    mat.SetVector(prop.Name, vec);
                    count++;
                }
            }

            if (rule["textures"] is JObject texObj)
            {
                foreach (JProperty prop in texObj.Properties())
                {
                    if (!mat.HasProperty(prop.Name))
                    {
                        warnings.Add($"Material '{mat.name}' has no texture property '{prop.Name}'.");
                        continue;
                    }
                    if (!entry.OriginalTextures.ContainsKey(prop.Name))
                    {
                        entry.OriginalTextures[prop.Name] = mat.GetTexture(prop.Name);
                    }

                    if (prop.Value == null || prop.Value.Type == JTokenType.Null)
                    {
                        mat.SetTexture(prop.Name, null);
                        count++;
                        continue;
                    }

                    string rawPath = null;
                    bool linear = false;
                    if (prop.Value.Type == JTokenType.String)
                    {
                        rawPath = prop.Value.Value<string>();
                    }
                    else if (prop.Value is JObject texSpec)
                    {
                        rawPath = texSpec.Value<string>("path");
                        linear = texSpec.Value<bool?>("linear") ?? false;
                    }

                    Texture2D loaded = LoadRuntimeTexture(rawPath, linear, warnings);
                    if (loaded != null)
                    {
                        mat.SetTexture(prop.Name, loaded);
                        count++;
                    }
                }
            }

            return count;
        }

        private Texture2D LoadRuntimeTexture(string rawPath, bool linear, JArray warnings)
        {
            if (string.IsNullOrWhiteSpace(rawPath))
            {
                warnings.Add("Empty texture path in textures patch.");
                return null;
            }

            string resolved = ResolveTexturePath(rawPath);
            if (string.IsNullOrEmpty(resolved) || !File.Exists(resolved))
            {
                warnings.Add($"Texture file not found: '{rawPath}'.");
                return null;
            }

            string cacheKey = $"{(linear ? "L" : "S")}:{resolved}";
            if (_textureCache.TryGetValue(cacheKey, out Texture2D cached) && cached != null)
            {
                return cached;
            }

            try
            {
                byte[] bytes = File.ReadAllBytes(resolved);
                var tex = new Texture2D(2, 2, TextureFormat.RGBA32, mipChain: true, linear: linear)
                {
                    name = Path.GetFileNameWithoutExtension(resolved),
                    wrapMode = TextureWrapMode.Clamp,
                    filterMode = FilterMode.Bilinear,
                };
                if (!ImageConversion.LoadImage(tex, bytes, markNonReadable: false))
                {
                    UnityEngine.Object.Destroy(tex);
                    warnings.Add($"Failed to decode image bytes: '{resolved}'.");
                    return null;
                }
                _dynamicTextures.Add(tex);
                _textureCache[cacheKey] = tex;
                return tex;
            }
            catch (Exception ex)
            {
                warnings.Add($"Error loading texture '{resolved}': {ex.Message}");
                return null;
            }
        }

        private static string ResolveTexturePath(string rawPath)
        {
            string trimmed = rawPath.Trim();
            if (Path.IsPathRooted(trimmed))
            {
                return Path.GetFullPath(trimmed);
            }

            if (File.Exists(trimmed))
            {
                return Path.GetFullPath(trimmed);
            }

            string fromRepoRoot = Path.GetFullPath(Path.Combine(Application.dataPath, "../../..", trimmed));
            if (File.Exists(fromRepoRoot))
            {
                return fromRepoRoot;
            }

            string fromExeDir = Path.GetFullPath(Path.Combine(Application.dataPath, "..", trimmed));
            if (File.Exists(fromExeDir))
            {
                return fromExeDir;
            }

            return trimmed;
        }

        private void DestroyDynamicTextures()
        {
            for (int i = 0; i < _dynamicTextures.Count; i++)
            {
                if (_dynamicTextures[i] != null)
                {
                    UnityEngine.Object.Destroy(_dynamicTextures[i]);
                }
            }
            _dynamicTextures.Clear();
            _textureCache.Clear();
        }

        private static MaterialEntry CreateSnapshot(Material mat)
        {
            var entry = new MaterialEntry
            {
                Material = mat,
                OriginalShader = mat.shader,
                OriginalRenderQueue = mat.renderQueue,
                OriginalKeywords = mat.shaderKeywords != null ? (string[])mat.shaderKeywords.Clone() : Array.Empty<string>(),
            };

            for (int i = 0; i < ColorProps.Length; i++)
            {
                string prop = ColorProps[i];
                if (mat.HasProperty(prop)) entry.OriginalColors[prop] = mat.GetColor(prop);
            }
            for (int i = 0; i < VectorProps.Length; i++)
            {
                string prop = VectorProps[i];
                if (mat.HasProperty(prop)) entry.OriginalVectors[prop] = mat.GetVector(prop);
            }
            for (int i = 0; i < FloatProps.Length; i++)
            {
                string prop = FloatProps[i];
                if (mat.HasProperty(prop)) entry.OriginalFloats[prop] = mat.GetFloat(prop);
            }
            for (int i = 0; i < IntProps.Length; i++)
            {
                string prop = IntProps[i];
                if (mat.HasProperty(prop)) entry.OriginalInts[prop] = mat.GetInt(prop);
            }
            for (int i = 0; i < TextureProps.Length; i++)
            {
                string prop = TextureProps[i];
                if (mat.HasProperty(prop)) entry.OriginalTextures[prop] = mat.GetTexture(prop);
            }

            return entry;
        }

        private static bool DoesRuleMatch(JObject rule, string matName)
        {
            string target = matName ?? string.Empty;

            if (rule["exclude"] is JArray excludeArr)
            {
                for (int i = 0; i < excludeArr.Count; i++)
                {
                    string exPat = excludeArr[i]?.Value<string>();
                    if (!string.IsNullOrEmpty(exPat) && MatchesPattern(target, exPat))
                    {
                        return false;
                    }
                }
            }

            bool hasNames = rule["names"] is JArray namesArr && namesArr.Count > 0;
            bool hasMatch = rule["match"] != null && rule["match"].Type == JTokenType.String;

            if (hasNames)
            {
                foreach (JToken t in (JArray)rule["names"])
                {
                    string pat = t?.Value<string>();
                    if (!string.IsNullOrEmpty(pat) && MatchesPattern(target, pat))
                    {
                        return true;
                    }
                }
                if (!hasMatch) return false;
            }

            string pattern = hasMatch ? rule.Value<string>("match") : "*";
            return MatchesPattern(target, pattern);
        }

        private static bool MatchesPattern(string value, string pattern)
        {
            if (string.IsNullOrEmpty(pattern)) return false;
            if (pattern == "*") return true;

            if (pattern.StartsWith("re:", StringComparison.OrdinalIgnoreCase))
            {
                string rx = pattern.Substring(3);
                try
                {
                    return Regex.IsMatch(value, rx, RegexOptions.IgnoreCase | RegexOptions.CultureInvariant);
                }
                catch
                {
                    return false;
                }
            }

            if (pattern.IndexOf('*') < 0 && pattern.IndexOf('?') < 0)
            {
                return string.Equals(value, pattern, StringComparison.OrdinalIgnoreCase);
            }

            string regexPattern = "^" + Regex.Escape(pattern).Replace("\\*", ".*").Replace("\\?", ".") + "$";
            return Regex.IsMatch(value, regexPattern, RegexOptions.IgnoreCase | RegexOptions.CultureInvariant);
        }

        private static bool TryParseColor(JToken token, out Color col)
        {
            col = Color.white;
            if (!(token is JArray arr) || arr.Count < 3) return false;
            try
            {
                float r = arr[0].Value<float>();
                float g = arr[1].Value<float>();
                float b = arr[2].Value<float>();
                float a = arr.Count >= 4 ? arr[3].Value<float>() : 1.0f;
                if (float.IsNaN(r) || float.IsNaN(g) || float.IsNaN(b) || float.IsNaN(a)) return false;
                col = new Color(r, g, b, a);
                return true;
            }
            catch
            {
                return false;
            }
        }

        private static bool TryParseVector4(JToken token, out Vector4 vec)
        {
            vec = Vector4.zero;
            if (!(token is JArray arr) || arr.Count < 3) return false;
            try
            {
                float x = arr[0].Value<float>();
                float y = arr[1].Value<float>();
                float z = arr[2].Value<float>();
                float w = arr.Count >= 4 ? arr[3].Value<float>() : 0.0f;
                if (float.IsNaN(x) || float.IsNaN(y) || float.IsNaN(z) || float.IsNaN(w)) return false;
                vec = new Vector4(x, y, z, w);
                return true;
            }
            catch
            {
                return false;
            }
        }
    }
}
