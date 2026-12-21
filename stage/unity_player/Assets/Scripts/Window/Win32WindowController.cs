using System;
using System.Collections;
using System.Diagnostics;
using System.Runtime.InteropServices;
using System.Text;
using UnityEngine;
using YousaStage.Rendering;

namespace YousaStage.Window
{
    /// <summary>
    /// Hides the standalone Windows player from taskbar/Alt+Tab and enforces the Sleep Gate FPS/camera state.
    /// </summary>
    public sealed class Win32WindowController : MonoBehaviour
    {
        private int _configuredFps = 30;
        private string _currentMode = "sleep";
        private volatile bool _quitRequested;

        public string CurrentMode => _currentMode;
        public bool IsSleeping => string.Equals(_currentMode, "sleep", StringComparison.Ordinal);

        private void Awake()
        {
            QualitySettings.vSyncCount = 0;
            Application.runInBackground = true;
            Application.targetFrameRate = 60;
        }

        private IEnumerator Start()
        {
            yield return new WaitForEndOfFrame();
            yield return new WaitForEndOfFrame();
            HideFromTaskbarOffscreen();
        }

        private void Update()
        {
            if (_quitRequested)
            {
                _quitRequested = false;
                Application.Quit();
            }
        }

        /// <summary>
        /// Thread-safe quit request (safe to call from background watchdog thread).
        /// </summary>
        public void RequestQuit()
        {
            _quitRequested = true;
        }

        /// <summary>
        /// Updates the target FPS used whenever the player is awake.
        /// </summary>
        public void SetConfiguredFps(int fps)
        {
            _configuredFps = Mathf.Clamp(fps, 1, 120);
            if (!IsSleeping)
            {
                Application.targetFrameRate = _configuredFps;
            }
        }

        /// <summary>
        /// Applies Sleep Gate mode: "sleep" (camera off, 60 Hz idle tick) or "embedded" / "desktop_pet" (camera on, configured FPS).
        /// </summary>
        public void SetMode(string mode, bool spoutEnabled, Camera mainCamera, FrameStreamer streamer)
        {
            string normalized = string.IsNullOrWhiteSpace(mode) ? "sleep" : mode.Trim().ToLowerInvariant();
            if (normalized != "sleep" && normalized != "embedded" && normalized != "desktop_pet")
            {
                normalized = "embedded";
            }

            _currentMode = normalized;
            bool sleeping = normalized == "sleep";

            if (mainCamera != null)
            {
                mainCamera.enabled = !sleeping;
            }
            if (streamer != null)
            {
                streamer.SetPaused(sleeping);
            }

            QualitySettings.vSyncCount = 0;
            Application.runInBackground = true;
            // Camera is disabled and FrameStreamer is paused during sleep (~0% GPU), while a
            // 60 Hz PlayerLoop tick lets embedded wake-up respond in <= 16.7 ms with Camera.onPostRender single-pass capture.
            Application.targetFrameRate = sleeping ? 60 : _configuredFps;
        }

        private void HideFromTaskbarOffscreen()
        {
#if UNITY_STANDALONE_WIN && !UNITY_EDITOR
            try
            {
                IntPtr hwnd = FindUnityWindowHandle();
                if (hwnd == IntPtr.Zero)
                {
                    UnityEngine.Debug.LogWarning("[Win32WindowController] Could not locate UnityWndClass window.");
                    return;
                }

                long exStyle = GetWindowLongPtrCompat(hwnd, GWL_EXSTYLE).ToInt64();
                exStyle &= ~WS_EX_APPWINDOW;
                exStyle |= WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE;

                ShowWindow(hwnd, SW_HIDE);
                SetWindowLongPtrCompat(hwnd, GWL_EXSTYLE, new IntPtr(exStyle));
                SetWindowPos(
                    hwnd,
                    IntPtr.Zero,
                    -32000,
                    -32000,
                    128,
                    72,
                    SWP_NOZORDER | SWP_NOACTIVATE | SWP_FRAMECHANGED);
                ShowWindow(hwnd, SW_SHOWNOACTIVATE);
            }
            catch (Exception ex)
            {
                UnityEngine.Debug.LogWarning($"[Win32WindowController] Win32 window hide failed: {ex.Message}");
            }
#endif
        }

#if UNITY_STANDALONE_WIN && !UNITY_EDITOR
        private const int GWL_EXSTYLE = -20;
        private const long WS_EX_TOOLWINDOW = 0x00000080L;
        private const long WS_EX_APPWINDOW = 0x00040000L;
        private const long WS_EX_NOACTIVATE = 0x08000000L;

        private const int SW_HIDE = 0;
        private const int SW_SHOWNOACTIVATE = 4;

        private const uint SWP_NOZORDER = 0x0004;
        private const uint SWP_NOACTIVATE = 0x0010;
        private const uint SWP_FRAMECHANGED = 0x0020;

        private delegate bool EnumWindowsProc(IntPtr hWnd, IntPtr lParam);

        [DllImport("user32.dll")]
        private static extern bool EnumWindows(EnumWindowsProc lpEnumFunc, IntPtr lParam);

        [DllImport("user32.dll")]
        private static extern uint GetWindowThreadProcessId(IntPtr hWnd, out uint lpdwProcessId);

        [DllImport("user32.dll", CharSet = CharSet.Unicode)]
        private static extern int GetClassNameW(IntPtr hWnd, StringBuilder lpClassName, int nMaxCount);

        [DllImport("user32.dll")]
        private static extern IntPtr GetActiveWindow();

        [DllImport("user32.dll")]
        private static extern bool ShowWindow(IntPtr hWnd, int nCmdShow);

        [DllImport("user32.dll", SetLastError = true)]
        private static extern bool SetWindowPos(
            IntPtr hWnd,
            IntPtr hWndInsertAfter,
            int x,
            int y,
            int cx,
            int cy,
            uint uFlags);

        [DllImport("user32.dll", EntryPoint = "GetWindowLongPtrW", SetLastError = true)]
        private static extern IntPtr GetWindowLongPtr64(IntPtr hWnd, int nIndex);

        [DllImport("user32.dll", EntryPoint = "GetWindowLongW", SetLastError = true)]
        private static extern IntPtr GetWindowLong32(IntPtr hWnd, int nIndex);

        [DllImport("user32.dll", EntryPoint = "SetWindowLongPtrW", SetLastError = true)]
        private static extern IntPtr SetWindowLongPtr64(IntPtr hWnd, int nIndex, IntPtr dwNewLong);

        [DllImport("user32.dll", EntryPoint = "SetWindowLongW", SetLastError = true)]
        private static extern IntPtr SetWindowLong32(IntPtr hWnd, int nIndex, IntPtr dwNewLong);

        private static IntPtr GetWindowLongPtrCompat(IntPtr hWnd, int nIndex)
        {
            return IntPtr.Size == 8 ? GetWindowLongPtr64(hWnd, nIndex) : GetWindowLong32(hWnd, nIndex);
        }

        private static IntPtr SetWindowLongPtrCompat(IntPtr hWnd, int nIndex, IntPtr dwNewLong)
        {
            return IntPtr.Size == 8 ? SetWindowLongPtr64(hWnd, nIndex, dwNewLong) : SetWindowLong32(hWnd, nIndex, dwNewLong);
        }

        private static IntPtr FindUnityWindowHandle()
        {
            uint currentPid = (uint)Process.GetCurrentProcess().Id;
            IntPtr found = IntPtr.Zero;
            var sb = new StringBuilder(64);

            EnumWindows((hWnd, _) =>
            {
                GetWindowThreadProcessId(hWnd, out uint pid);
                if (pid != currentPid)
                {
                    return true;
                }

                sb.Clear();
                if (GetClassNameW(hWnd, sb, sb.Capacity) > 0 &&
                    string.Equals(sb.ToString(), "UnityWndClass", StringComparison.Ordinal))
                {
                    found = hWnd;
                    return false;
                }
                return true;
            }, IntPtr.Zero);

            return found != IntPtr.Zero ? found : GetActiveWindow();
        }
#endif
    }
}
