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
        private sealed class RenderTargets : IDisposable
        {
            public int Width, Height, Samples;
            public byte[] StagingRgba, QoiBuffer;
            public RenderTexture Msaa;
            public RenderTexture ResolvedHdr;
            public RenderTexture HalfA;
            public RenderTexture HalfB;
            public RenderTexture QuarterA;
            public RenderTexture QuarterB;
            public RenderTexture EighthA;
            public RenderTexture EighthB;
            public readonly RenderTexture[] Straight = new RenderTexture[2];

            public void Allocate(int width, int height, int samples)
            {
                Width = width;
                Height = height;
                Samples = samples;
                Msaa = CreateHdrRt(Width, Height, "YousaStage_MSAA_HDR", Samples, 24);
                ResolvedHdr = CreateHdrRt(Width, Height, "YousaStage_Resolved_HDR");
                int halfW = Mathf.Max(1, Width / 2);
                int halfH = Mathf.Max(1, Height / 2);
                int quarterW = Mathf.Max(1, Width / 4);
                int quarterH = Mathf.Max(1, Height / 4);
                int eighthW = Mathf.Max(1, Width / 8);
                int eighthH = Mathf.Max(1, Height / 8);
                HalfA = CreateHdrRt(halfW, halfH, "YousaStage_BloomHalf_A");
                HalfB = CreateHdrRt(halfW, halfH, "YousaStage_BloomHalf_B");
                QuarterA = CreateHdrRt(quarterW, quarterH, "YousaStage_BloomQuarter_A");
                QuarterB = CreateHdrRt(quarterW, quarterH, "YousaStage_BloomQuarter_B");
                EighthA = CreateHdrRt(eighthW, eighthH, "YousaStage_BloomEighth_A");
                EighthB = CreateHdrRt(eighthW, eighthH, "YousaStage_BloomEighth_B");

                for (int i = 0; i < Straight.Length; i++)
                {
                    Straight[i] = new RenderTexture(Width, Height, 0, RenderTextureFormat.ARGB32, RenderTextureReadWrite.sRGB)
                    {
                        antiAliasing = 1,
                        name = $"YousaStage_Straight_{i}",
                    };
                    CreateTexture(Straight[i]);
                }

                StagingRgba = new byte[Width * Height * 4];
                QoiBuffer = new byte[14 + (Width * Height * 5) + 8];
            }

            public void Dispose()
            {
                ReleaseRt(ref Msaa);
                ReleaseRt(ref ResolvedHdr);
                ReleaseRt(ref HalfA);
                ReleaseRt(ref HalfB);
                ReleaseRt(ref QuarterA);
                ReleaseRt(ref QuarterB);
                ReleaseRt(ref EighthA);
                ReleaseRt(ref EighthB);

                for (int i = 0; i < Straight.Length; i++)
                {
                    ReleaseRt(ref Straight[i]);
                }
                StagingRgba = null;
                QoiBuffer = null;
            }
        }

        private RenderTargets _targets = new RenderTargets();
        private long _outputSession;
        private volatile int _generation;
        private Task _encodeTask;
        private readonly QoiEncoder _encoder = new QoiEncoder();

        private readonly bool[] _slotInFlight = new bool[2];
        private readonly Action<AsyncGPUReadbackRequest>[] _readbackCallbacks = new Action<AsyncGPUReadbackRequest>[2];
        private Material _blitMat;
        private bool _hasPostFxShader;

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
        private volatile bool _holdOutput = true;
        private volatile bool _disposed;

        private int _framesSentWindow;
        private long _lastFpsTicks;
        private volatile float _measuredFps;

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
            _wsServer.PictureSent += UpdateFpsCounter;
            Camera.onPostRender += OnCameraPostRender;
        }

        public int MsaaSamples => _targets.Msaa != null ? _targets.Msaa.antiAliasing : 0;

        public void Resize(int width, int height, int fps, int msaaSamples)
        {
            width = Mathf.Clamp(width, 64, 4096) & ~1;
            height = Mathf.Clamp(height, 64, 4096) & ~1;
            int samples = msaaSamples >= 8 && height <= 720 ? 8 :
                          msaaSamples >= 4 ? 4 : msaaSamples >= 2 ? 2 : 1;
            if (width == _targets.Width && height == _targets.Height && samples == _targets.Samples &&
                _targets.Msaa != null && _targets.Msaa.IsCreated())
            {
                SetTargetFps(fps);
                return;
            }

            var candidate = new RenderTargets();
            RenderTargets previous = _targets;
            try
            {
                candidate.Allocate(width, height, samples);
                InvalidateCaptures();
                _targetCamera.targetTexture = candidate.Msaa;
                _targetCamera.aspect = (float)width / height;
            }
            catch
            {
                if (_targetCamera.targetTexture == candidate.Msaa)
                    _targetCamera.targetTexture = previous.Msaa;
                candidate.Dispose();
                throw;
            }

            _targets = candidate;
            SetTargetFps(fps);
            previous.Dispose();
        }

        public int Width => _targets.Width;
        public int Height => _targets.Height;
        public int RequestedMsaa => _targets.Samples;

        // Called on the player thread. Fence both consumers before reusing slots or buffers.
        private void InvalidateCaptures()
        {
            int generation = ++_generation;
            if (_readbacksInFlight > 0) AsyncGPUReadback.WaitAllRequests();
            _encodeTask?.GetAwaiter().GetResult();
            _encodeTask = null;
            _wsServer.DiscardPendingFrame();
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
            try
            {
                while (!rt.Create())
                {
                    if (rt.antiAliasing <= 1) throw new InvalidOperationException("Could not create " + rtName);
                    rt.Release();
                    rt.antiAliasing /= 2;
                }
                return rt;
            }
            catch
            {
                ReleaseRt(ref rt);
                throw;
            }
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

        public void SetHoldOutput(bool hold, long session = 0)
        {
            bool wasHeld = _holdOutput;
            if (!hold) _outputSession = session;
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
        /// Driven by Camera.onPostRender right after MainCamera renders into _targets.Msaa.
        /// </summary>
        private void CaptureIfDue()
        {
            if (_disposed || _paused || _holdOutput || _targets.Msaa == null || !_wsServer.IsAuthenticated)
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

            RenderTexture prevActive = RenderTexture.active;
            bool submitted = false;
            int slot = _activeSlot;
            _activeSlot = (slot + 1) & 1;
            _lastCaptureTime = now;
            _slotInFlight[slot] = true;
            Interlocked.Increment(ref _readbacksInFlight);

            try
            {
                RenderTexture targetRt = _targets.Straight[slot];
                if (_blitMat != null && _hasPostFxShader)
                {
                    SyncPostFxUniforms();
                    Graphics.Blit(_targets.Msaa, _targets.ResolvedHdr, _blitMat, 0);
                    if (_diffusionIntensity > 0.001f)
                    {
                        Graphics.Blit(_targets.ResolvedHdr, _targets.HalfA, _blitMat, 4);
                        Graphics.Blit(_targets.HalfA, _targets.QuarterA);
                        BlurSeparable(_targets.QuarterA, _targets.QuarterB, 1.5f);
                        Graphics.Blit(_targets.QuarterA, _targets.EighthA);
                        BlurSeparable(_targets.EighthA, _targets.EighthB, 1.5f);
                        BlurSeparable(_targets.EighthA, _targets.EighthB, 2.5f);
                        _blitMat.SetTexture("_DiffusionTex", _targets.EighthA);
                    }
                    else
                    {
                        _blitMat.SetTexture("_DiffusionTex", Texture2D.blackTexture);
                    }

                    if (_bloomIntensity > 0.001f)
                    {
                        Graphics.Blit(_targets.ResolvedHdr, _targets.HalfA, _blitMat, 1);
                        BlurSeparable(_targets.HalfA, _targets.HalfB, 1.0f);
                        Graphics.Blit(_targets.HalfA, _targets.QuarterA);
                        BlurSeparable(_targets.QuarterA, _targets.QuarterB, 1.0f);
                        _blitMat.SetTexture("_BloomTex", _targets.QuarterA);
                    }
                    else
                    {
                        _blitMat.SetTexture("_BloomTex", Texture2D.blackTexture);
                    }

                    Graphics.Blit(_targets.ResolvedHdr, targetRt, _blitMat, 3);
                }
                else if (_blitMat != null)
                {
                    Graphics.Blit(_targets.Msaa, targetRt, _blitMat);
                }
                else
                {
                    Graphics.Blit(_targets.Msaa, targetRt);
                }

                AsyncGPUReadback.Request(targetRt, 0, TextureFormat.RGBA32, _readbackCallbacks[slot]);
                submitted = true;
            }
            catch (Exception ex)
            {
                Debug.LogWarning($"[FrameStreamer] Post-FX/readback error: {ex.Message}");
            }
            finally
            {
                if (!submitted && _slotInFlight[slot])
                {
                    _slotInFlight[slot] = false;
                    Interlocked.Decrement(ref _readbacksInFlight);
                }
                RenderTexture.active = prevActive;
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
                if (data.Length != _targets.StagingRgba.Length)
                {
                    Interlocked.Exchange(ref _encodeInFlight, 0);
                    return;
                }

                data.CopyTo(_targets.StagingRgba);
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

                int encodedLen = _encoder.EncodeRgba(_targets.StagingRgba, _targets.Width, _targets.Height, true, ref _targets.QoiBuffer);
                if (generation == _generation && !_disposed && !_paused && !_holdOutput && encodedLen > 0 && encodedLen <= 16 * 1024 * 1024)
                {
                    _wsServer.SendBinary(_outputSession, ref _targets.QoiBuffer, encodedLen);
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
            if (_disposed || _paused || _holdOutput) return;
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
            _wsServer.PictureSent -= UpdateFpsCounter;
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
            if (_targetCamera != null && _targetCamera.targetTexture == _targets.Msaa)
            {
                _targetCamera.targetTexture = null;
            }

            _targets.Dispose();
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
