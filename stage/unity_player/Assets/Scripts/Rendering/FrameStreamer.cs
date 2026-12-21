using System;
using System.Threading;
using System.Threading.Tasks;
using Unity.Collections;
using UnityEngine;
using UnityEngine.Rendering;
using YousaStage.Net;

namespace YousaStage.Rendering
{
    /// <summary>
    /// Renders camera into a multisampled Linear HDR RenderTexture, applies alpha-safe Soft Bloom + Straight-Alpha Post-FX, and streams QOI via AsyncGPUReadback.
    /// </summary>
    public sealed class FrameStreamer : IDisposable
    {
        private readonly Camera _targetCamera;
        private readonly StageWsServer _wsServer;
        private int _width;
        private int _height;
        private int _msaaSamples;
        private volatile int _generation;
        private Task _encodeTask;
        private readonly QoiEncoder _encoder = new QoiEncoder();

        private RenderTexture _msaaRt;
        private RenderTexture _resolvedHdrRt;
        private RenderTexture _bloomHalfA;
        private RenderTexture _bloomHalfB;
        private RenderTexture _bloomQuarterA;
        private RenderTexture _bloomQuarterB;
        private RenderTexture _bloomEighthA;
        private RenderTexture _bloomEighthB;
        private readonly RenderTexture[] _straightRts = new RenderTexture[2];
        private readonly bool[] _slotInFlight = new bool[2];
        private readonly Action<AsyncGPUReadbackRequest>[] _readbackCallbacks = new Action<AsyncGPUReadbackRequest>[2];
        private Material _blitMat;
        private bool _hasPostFxShader;
        private byte[] _stagingRgba;
        private byte[] _qoiOutBuffer;

        private float _targetInterval;
        private float _lastCaptureTime = -999f;
        private float _brightness = 0.96f;
        private float _bloomIntensity;
        private float _bloomThreshold = 0.72f;
        private float _bloomKnee = 0.30f;
        private float _diffusionIntensity;
        private float _diffusionThreshold = 0.48f;
        private float _diffusionKnee = 0.35f;
        private float _toneShoulder;
        private Color _warmTint = Color.white;
        private float _silhouetteWidth;
        private float _silhouetteStrength;
        private Color _silhouetteTint = new Color(0.54f, 0.43f, 0.56f, 1f);
        private int _activeSlot;
        private int _readbacksInFlight;
        private int _encodeInFlight;

        private volatile bool _paused = true;
        private volatile bool _holdOutput;
        private volatile bool _disposed;

        private int _framesSentWindow;
        private long _lastFpsTicks;
        private float _measuredFps;

        public float MeasuredFps => _measuredFps;
        public float Brightness => _brightness;
        public float BloomIntensity => _bloomIntensity;
        public float BloomThreshold => _bloomThreshold;
        public float BloomKnee => _bloomKnee;
        public float DiffusionIntensity => _diffusionIntensity;
        public float DiffusionThreshold => _diffusionThreshold;
        public float DiffusionKnee => _diffusionKnee;
        public float ToneShoulder => _toneShoulder;
        public Color WarmTint => _warmTint;
        public float SilhouetteWidth => _silhouetteWidth;
        public float SilhouetteStrength => _silhouetteStrength;
        public Color SilhouetteTint => _silhouetteTint;

        public FrameStreamer(Camera targetCamera, StageWsServer wsServer, int width, int height, int targetFps)
        {
            _targetCamera = targetCamera ?? throw new ArgumentNullException(nameof(targetCamera));
            _wsServer = wsServer ?? throw new ArgumentNullException(nameof(wsServer));
            Resize(width, height, targetFps, height > 720 ? 4 : 8);
            _targetCamera.clearFlags = CameraClearFlags.SolidColor;
            _targetCamera.backgroundColor = new Color(0f, 0f, 0f, 0f);
            _targetCamera.allowHDR = true;
            _targetCamera.allowMSAA = true;

            Shader postFxShader = Shader.Find("Hidden/YousaStage/PostFx")
                                  ?? Resources.Load<Shader>("Shaders/YousaStagePostFx");
            if (postFxShader != null)
            {
                _blitMat = new Material(postFxShader);
                _hasPostFxShader = true;
                SyncPostFxUniforms();
            }
            else
            {
                Shader fallbackShader = Shader.Find("Hidden/YousaStage/StraightAlphaBlit")
                                        ?? Resources.Load<Shader>("Shaders/StraightAlphaBlit");
                if (fallbackShader != null)
                {
                    _blitMat = new Material(fallbackShader);
                    _blitMat.SetFloat("_Brightness", _brightness);
                }
                else
                {
                    Debug.LogError("[FrameStreamer] Neither PostFx nor StraightAlphaBlit shader was found!");
                }
            }

            _lastFpsTicks = DateTime.UtcNow.Ticks;

            Camera.onPostRender += OnCameraPostRender;
        }

        public int MsaaSamples => _msaaRt != null ? _msaaRt.antiAliasing : 0;

        public void Resize(int width, int height, int fps, int msaaSamples)
        {
            width = Mathf.Clamp(width, 64, 4096) & ~1;
            height = Mathf.Clamp(height, 64, 4096) & ~1;
            int samples = msaaSamples >= 8 && height <= 720 ? 8 :
                          msaaSamples >= 4 ? 4 : msaaSamples >= 2 ? 2 : 1;
            SetTargetFps(fps);
            if (width == _width && height == _height && samples == _msaaSamples) return;

            InvalidateCaptures();
            ReleaseTargets();
            _width = width;
            _height = height;
            _msaaSamples = samples;
            try
            {
                CreateTargets();
            }
            catch
            {
                ReleaseTargets();
                _width = _height = 0; // Allow a retry of the same viewport.
                _targetCamera.enabled = false;
                throw;
            }
            _targetCamera.targetTexture = _msaaRt;
            _targetCamera.aspect = (float)_width / _height;
            _lastCaptureTime = -999f;
        }

        private void CreateTargets()
        {
            _msaaRt = CreateHdrRt(_width, _height, "YousaStage_MSAA_HDR", _msaaSamples, 24);
            _resolvedHdrRt = CreateHdrRt(_width, _height, "YousaStage_Resolved_HDR");
            int halfW = Mathf.Max(1, _width / 2);
            int halfH = Mathf.Max(1, _height / 2);
            int quarterW = Mathf.Max(1, _width / 4);
            int quarterH = Mathf.Max(1, _height / 4);
            int eighthW = Mathf.Max(1, _width / 8);
            int eighthH = Mathf.Max(1, _height / 8);
            _bloomHalfA = CreateHdrRt(halfW, halfH, "YousaStage_BloomHalf_A");
            _bloomHalfB = CreateHdrRt(halfW, halfH, "YousaStage_BloomHalf_B");
            _bloomQuarterA = CreateHdrRt(quarterW, quarterH, "YousaStage_BloomQuarter_A");
            _bloomQuarterB = CreateHdrRt(quarterW, quarterH, "YousaStage_BloomQuarter_B");
            _bloomEighthA = CreateHdrRt(eighthW, eighthH, "YousaStage_BloomEighth_A");
            _bloomEighthB = CreateHdrRt(eighthW, eighthH, "YousaStage_BloomEighth_B");

            for (int i = 0; i < _straightRts.Length; i++)
            {
                _straightRts[i] = new RenderTexture(_width, _height, 0, RenderTextureFormat.ARGB32, RenderTextureReadWrite.sRGB)
                {
                    antiAliasing = 1,
                    name = $"YousaStage_Straight_{i}",
                };
                CreateTexture(_straightRts[i]);
            }

            _stagingRgba = new byte[_width * _height * 4];
            _qoiOutBuffer = new byte[14 + (_width * _height * 5) + 8];
        }

        // Called on the player thread. Fence both consumers before reusing slots or buffers.
        private void InvalidateCaptures()
        {
            int generation = ++_generation;
            if (_readbacksInFlight > 0) AsyncGPUReadback.WaitAllRequests();
            _encodeTask?.GetAwaiter().GetResult();
            _encodeTask = null;
            _readbacksInFlight = 0;
            for (int i = 0; i < _slotInFlight.Length; i++)
            {
                int slot = i;
                _slotInFlight[i] = false;
                _readbackCallbacks[i] = req => OnReadbackComplete(req, slot, generation);
            }
        }

        private static void CreateTexture(RenderTexture rt)
        {
            if (!rt.Create()) throw new InvalidOperationException("Could not create " + rt.name);
        }

        private static RenderTexture CreateHdrRt(int width, int height, string rtName, int requestedMsaa = 1, int depth = 0)
        {
            var rt = new RenderTexture(width, height, depth, RenderTextureFormat.DefaultHDR, RenderTextureReadWrite.Linear)
            {
                antiAliasing = requestedMsaa,
                filterMode = FilterMode.Bilinear,
                wrapMode = TextureWrapMode.Clamp,
                name = rtName,
            };
            while (!rt.Create())
            {
                if (rt.antiAliasing <= 1)
                {
                    ReleaseRt(ref rt);
                    throw new InvalidOperationException("Could not create " + rtName);
                }
                rt.Release();
                rt.antiAliasing /= 2;
            }
            return rt;
        }

        public void SetPaused(bool paused)
        {
            bool wasPaused = _paused;
            _paused = paused;
            if (paused)
            {
                if (!wasPaused) InvalidateCaptures();
                _measuredFps = 0f;
            }
            else if (wasPaused)
            {
                _lastCaptureTime = -999f;
            }
        }

        public void SetHoldOutput(bool hold)
        {
            bool wasHeld = _holdOutput;
            _holdOutput = hold;
            if (hold && !wasHeld) InvalidateCaptures();
            if (!hold && wasHeld)
            {
                _lastCaptureTime = -999f;
            }
        }

        public void SetBrightness(float brightness)
        {
            _brightness = Mathf.Clamp(brightness, 0.1f, 3.0f);
            SyncPostFxUniforms();
        }

        public void SetBloom(float intensity, float threshold = 0.72f, float knee = 0.30f)
        {
            _bloomIntensity = Mathf.Clamp(intensity, 0.0f, 1.5f);
            _bloomThreshold = Mathf.Clamp(threshold, 0.1f, 4.0f);
            _bloomKnee = Mathf.Clamp(knee, 0.01f, 1.0f);
            SyncPostFxUniforms();
        }

        public void SetDiffusion(float intensity, float threshold = 0.48f, float knee = 0.35f)
        {
            _diffusionIntensity = Mathf.Clamp(intensity, 0.0f, 1.5f);
            _diffusionThreshold = Mathf.Clamp(threshold, 0.05f, 4.0f);
            _diffusionKnee = Mathf.Clamp(knee, 0.01f, 1.0f);
            SyncPostFxUniforms();
        }

        public void SetToneShoulder(float shoulder)
        {
            _toneShoulder = Mathf.Clamp01(shoulder);
            SyncPostFxUniforms();
        }

        public void SetWarmTint(Color tint)
        {
            _warmTint = new Color(
                Mathf.Clamp(tint.r, 0.7f, 1.3f),
                Mathf.Clamp(tint.g, 0.7f, 1.3f),
                Mathf.Clamp(tint.b, 0.7f, 1.3f),
                1f);
            SyncPostFxUniforms();
        }

        public void SetSilhouette(float width, float strength, Color tint)
        {
            _silhouetteWidth = Mathf.Clamp(width, 0f, 5f);
            _silhouetteStrength = Mathf.Clamp01(strength);
            _silhouetteTint = new Color(
                Mathf.Clamp01(tint.r),
                Mathf.Clamp01(tint.g),
                Mathf.Clamp01(tint.b),
                1f);
            SyncPostFxUniforms();
        }

        private void SyncPostFxUniforms()
        {
            if (_blitMat == null) return;
            _blitMat.SetFloat("_Brightness", _brightness);
            if (_hasPostFxShader)
            {
                _blitMat.SetFloat("_BloomIntensity", _bloomIntensity);
                _blitMat.SetFloat("_BloomThreshold", _bloomThreshold);
                _blitMat.SetFloat("_BloomKnee", _bloomKnee);
                _blitMat.SetFloat("_DiffusionIntensity", _diffusionIntensity);
                _blitMat.SetFloat("_DiffusionThreshold", _diffusionThreshold);
                _blitMat.SetFloat("_DiffusionKnee", _diffusionKnee);
                _blitMat.SetFloat("_ToneShoulder", _toneShoulder);
                _blitMat.SetColor("_WarmTint", _warmTint);
                _blitMat.SetFloat("_SilhouetteWidth", _silhouetteWidth);
                _blitMat.SetFloat("_SilhouetteStrength", _silhouetteStrength);
                _blitMat.SetColor("_SilhouetteTint", _silhouetteTint);
            }
        }

        public void SetTargetFps(int fps)
        {
            if (fps <= 0 && !float.IsPositiveInfinity(_targetInterval))
                InvalidateCaptures();
            _targetInterval = fps <= 0 ? float.PositiveInfinity : 1f / Mathf.Clamp(fps, 1, 120);
            _lastCaptureTime = -999f;
        }

        private void OnCameraPostRender(Camera cam)
        {
            if (cam != _targetCamera) return;
            CaptureIfDue();
        }

        /// <summary>
        /// Driven by Camera.onPostRender right after MainCamera renders into _msaaRt.
        /// </summary>
        private void CaptureIfDue()
        {
            if (_disposed || _paused || _holdOutput || _msaaRt == null || !_wsServer.IsAuthenticated)
            {
                return;
            }

            if (_readbacksInFlight >= 2 || _slotInFlight[_activeSlot])
            {
                return;
            }

            float now = Time.unscaledTime;
            if (now - _lastCaptureTime < (_targetInterval * 0.85f))
            {
                return;
            }

            int slot = _activeSlot;
            _activeSlot = (slot + 1) & 1;
            _lastCaptureTime = now;
            _slotInFlight[slot] = true;
            Interlocked.Increment(ref _readbacksInFlight);

            RenderTexture targetRt = _straightRts[slot];
            RenderTexture prevActive = RenderTexture.active;
            try
            {
                if (_blitMat != null && _hasPostFxShader)
                {
                    SyncPostFxUniforms();
                    Graphics.Blit(_msaaRt, _resolvedHdrRt, _blitMat, 0);
                    if (_diffusionIntensity > 0.001f)
                    {
                        Graphics.Blit(_resolvedHdrRt, _bloomHalfA, _blitMat, 4);
                        Graphics.Blit(_bloomHalfA, _bloomQuarterA);
                        BlurSeparable(_bloomQuarterA, _bloomQuarterB, 1.5f);
                        Graphics.Blit(_bloomQuarterA, _bloomEighthA);
                        BlurSeparable(_bloomEighthA, _bloomEighthB, 1.5f);
                        BlurSeparable(_bloomEighthA, _bloomEighthB, 2.5f);
                        _blitMat.SetTexture("_DiffusionTex", _bloomEighthA);
                    }
                    else
                    {
                        _blitMat.SetTexture("_DiffusionTex", Texture2D.blackTexture);
                    }

                    if (_bloomIntensity > 0.001f)
                    {
                        Graphics.Blit(_resolvedHdrRt, _bloomHalfA, _blitMat, 1);
                        BlurSeparable(_bloomHalfA, _bloomHalfB, 1.0f);
                        Graphics.Blit(_bloomHalfA, _bloomQuarterA);
                        BlurSeparable(_bloomQuarterA, _bloomQuarterB, 1.0f);
                        _blitMat.SetTexture("_BloomTex", _bloomQuarterA);
                    }
                    else
                    {
                        _blitMat.SetTexture("_BloomTex", Texture2D.blackTexture);
                    }

                    Graphics.Blit(_resolvedHdrRt, targetRt, _blitMat, 3);
                }
                else if (_blitMat != null)
                {
                    Graphics.Blit(_msaaRt, targetRt, _blitMat);
                }
                else
                {
                    Graphics.Blit(_msaaRt, targetRt);
                }
            }
            finally
            {
                RenderTexture.active = prevActive;
            }

            try
            {
                AsyncGPUReadback.Request(targetRt, 0, TextureFormat.RGBA32, _readbackCallbacks[slot]);
            }
            catch (Exception ex)
            {
                _slotInFlight[slot] = false;
                Interlocked.Decrement(ref _readbacksInFlight);
                Debug.LogWarning($"[FrameStreamer] AsyncGPUReadback.Request error: {ex.Message}");
            }
        }

        private void OnReadbackComplete(AsyncGPUReadbackRequest req, int slot, int generation)
        {
            if (generation != _generation) return;
            _slotInFlight[slot] = false;
            Interlocked.Decrement(ref _readbacksInFlight);

            if (_disposed || _paused || _holdOutput || req.hasError)
            {
                return;
            }

            if (Interlocked.CompareExchange(ref _encodeInFlight, 1, 0) != 0)
            {
                return;
            }

            try
            {
                NativeArray<byte> data = req.GetData<byte>();
                if (data.Length != _stagingRgba.Length)
                {
                    Interlocked.Exchange(ref _encodeInFlight, 0);
                    return;
                }

                data.CopyTo(_stagingRgba);
                _encodeTask = Task.Run(() => EncodeAndSend(generation));
            }
            catch (Exception ex)
            {
                Interlocked.Exchange(ref _encodeInFlight, 0);
                Debug.LogWarning($"[FrameStreamer] Readback error: {ex.Message}");
            }
        }

        private void EncodeAndSend(int generation)
        {
            try
            {
                if (_disposed || _paused || _holdOutput || !_wsServer.IsAuthenticated)
                {
                    return;
                }

                int encodedLen = _encoder.EncodeRgba(_stagingRgba, _width, _height, true, ref _qoiOutBuffer);
                if (generation == _generation && !_disposed && !_paused && !_holdOutput && encodedLen > 0 && encodedLen <= 16 * 1024 * 1024)
                {
                    if (_wsServer.SendBinary(_qoiOutBuffer, encodedLen))
                    {
                        UpdateFpsCounter();
                    }
                }
            }
            catch (Exception ex)
            {
                if (!_disposed)
                {
                    Debug.LogWarning($"[FrameStreamer] Encode/send error: {ex.Message}");
                }
            }
            finally
            {
                Interlocked.Exchange(ref _encodeInFlight, 0);
            }
        }

        private void UpdateFpsCounter()
        {
            Interlocked.Increment(ref _framesSentWindow);
            long nowTicks = DateTime.UtcNow.Ticks;
            long prevTicks = Interlocked.Read(ref _lastFpsTicks);
            double elapsedSec = (nowTicks - prevTicks) / (double)TimeSpan.TicksPerSecond;
            if (elapsedSec >= 1.0 && Interlocked.CompareExchange(ref _lastFpsTicks, nowTicks, prevTicks) == prevTicks)
            {
                int sent = Interlocked.Exchange(ref _framesSentWindow, 0);
                _measuredFps = (float)(sent / elapsedSec);
            }
        }

        public void Dispose()
        {
            if (_disposed) return;
            _disposed = true;
            _paused = true;
            Camera.onPostRender -= OnCameraPostRender;

            InvalidateCaptures();
            ReleaseTargets();
            if (_blitMat != null)
            {
                UnityEngine.Object.Destroy(_blitMat);
                _blitMat = null;
            }
        }

        private void ReleaseTargets()
        {
            if (_targetCamera != null && _targetCamera.targetTexture == _msaaRt)
            {
                _targetCamera.targetTexture = null;
            }

            ReleaseRt(ref _msaaRt);
            ReleaseRt(ref _resolvedHdrRt);
            ReleaseRt(ref _bloomHalfA);
            ReleaseRt(ref _bloomHalfB);
            ReleaseRt(ref _bloomQuarterA);
            ReleaseRt(ref _bloomQuarterB);
            ReleaseRt(ref _bloomEighthA);
            ReleaseRt(ref _bloomEighthB);

            for (int i = 0; i < _straightRts.Length; i++)
            {
                ReleaseRt(ref _straightRts[i]);
            }
            _stagingRgba = null;
            _qoiOutBuffer = null;
        }

        private void BlurSeparable(RenderTexture srcDst, RenderTexture scratch, float stride)
        {
            _blitMat.SetVector("_BlurDir", new Vector4(stride / srcDst.width, 0f, 0f, 0f));
            Graphics.Blit(srcDst, scratch, _blitMat, 2);
            _blitMat.SetVector("_BlurDir", new Vector4(0f, stride / srcDst.height, 0f, 0f));
            Graphics.Blit(scratch, srcDst, _blitMat, 2);
        }

        private static void ReleaseRt(ref RenderTexture rt)
        {
            if (rt == null) return;
            rt.Release();
            UnityEngine.Object.Destroy(rt);
            rt = null;
        }
    }
}
