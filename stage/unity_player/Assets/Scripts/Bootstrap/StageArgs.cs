using System;
using System.Diagnostics;
using System.Threading;
using UnityEngine;

namespace YousaStage.Bootstrap
{
    /// <summary>
    /// Parses YousaStage command-line arguments and runs the parent-PID exit watchdog.
    /// </summary>
    public sealed class StageArgs
    {
        public const int DefaultPort = 39540;
        public const int DefaultFps = 30;
        public const int DefaultWidth = 1280;
        public const int DefaultHeight = 720;

        private const int WatchdogPollMs = 1000;
        private const int FailsafeExitDelayMs = 600;

        public int Port { get; private set; } = DefaultPort;
        public string Token { get; private set; } = string.Empty;
        public int ParentPid { get; private set; }
        public string BuiltinStageDir { get; private set; } = string.Empty;
        public string UserStageDir { get; private set; } = string.Empty;
        public int Fps { get; private set; } = DefaultFps;
        public int Width { get; private set; } = DefaultWidth;
        public int Height { get; private set; } = DefaultHeight;

        private Thread _watchdogThread;
        private ManualResetEventSlim _stopEvent;
        private volatile bool _stopped;

        /// <summary>
        /// Parses Environment.GetCommandLineArgs() supporting both --flag value and --flag=value.
        /// </summary>
        public static StageArgs Parse(string[] rawArgs = null)
        {
            var result = new StageArgs();
            string[] args = rawArgs ?? Environment.GetCommandLineArgs();
            if (args == null) return result;

            for (int i = 0; i < args.Length; i++)
            {
                string arg = args[i];
                if (string.IsNullOrEmpty(arg) || !arg.StartsWith("--", StringComparison.Ordinal))
                {
                    continue;
                }

                string key;
                string value = null;
                int eq = arg.IndexOf('=');
                if (eq > 2)
                {
                    key = arg.Substring(2, eq - 2);
                    value = arg.Substring(eq + 1);
                }
                else
                {
                    key = arg.Substring(2);
                    if (i + 1 < args.Length && !args[i + 1].StartsWith("--", StringComparison.Ordinal))
                    {
                        value = args[++i];
                    }
                }

                if (value == null) continue;

                switch (key.ToLowerInvariant())
                {
                    case "port":
                        if (int.TryParse(value, out int port) && port >= 1 && port <= 65535)
                        {
                            result.Port = port;
                        }
                        else
                        {
                            UnityEngine.Debug.LogWarning($"[StageArgs] Invalid --port '{value}', using default {DefaultPort}.");
                        }
                        break;
                    case "token":
                        result.Token = value;
                        break;
                    case "parent-pid":
                        if (int.TryParse(value, out int pid) && pid > 0)
                        {
                            result.ParentPid = pid;
                        }
                        break;
                    case "builtin-stage":
                        result.BuiltinStageDir = value;
                        break;
                    case "user-stage":
                        result.UserStageDir = value;
                        break;
                    case "fps":
                        if (int.TryParse(value, out int fps))
                        {
                            result.Fps = Mathf.Clamp(fps, 1, 120);
                        }
                        break;
                    case "width":
                        if (int.TryParse(value, out int width))
                        {
                            result.Width = Mathf.Clamp(width, 64, 4096);
                        }
                        break;
                    case "height":
                        if (int.TryParse(value, out int height))
                        {
                            result.Height = Mathf.Clamp(height, 64, 4096);
                        }
                        break;
                }
            }

            if (string.IsNullOrWhiteSpace(result.Token))
            {
                result.Token = Guid.NewGuid().ToString("N") + Guid.NewGuid().ToString("N");
            }

            return result;
        }

        /// <summary>
        /// Starts a background watchdog thread that quits the player when ParentPid exits.
        /// </summary>
        public void StartWatchdog(Action onParentExited)
        {
            if (ParentPid <= 0 || _watchdogThread != null)
            {
                return;
            }

            _stopped = false;
            _stopEvent = new ManualResetEventSlim(false);
            _watchdogThread = new Thread(() => WatchdogLoop(onParentExited))
            {
                IsBackground = true,
                Name = "YousaStage-ParentWatchdog",
            };
            _watchdogThread.Start();
        }

        /// <summary>
        /// Stops the parent-PID watchdog thread cleanly.
        /// </summary>
        public void StopWatchdog()
        {
            _stopped = true;
            ManualResetEventSlim ev = Interlocked.Exchange(ref _stopEvent, null);
            if (ev == null) return;

            try
            {
                ev.Set();
            }
            catch (ObjectDisposedException)
            {
            }

            if (_watchdogThread != null && _watchdogThread != Thread.CurrentThread)
            {
                try
                {
                    _watchdogThread.Join(500);
                }
                catch (Exception)
                {
                }
            }

            try
            {
                ev.Dispose();
            }
            catch (ObjectDisposedException)
            {
            }
        }

        private void WatchdogLoop(Action onParentExited)
        {
            try
            {
                while (!_stopped)
                {
                    ManualResetEventSlim ev = _stopEvent;
                    if (ev == null) break;
                    try
                    {
                        if (ev.Wait(WatchdogPollMs))
                        {
                            break;
                        }
                    }
                    catch (ObjectDisposedException)
                    {
                        break;
                    }
                    if (_stopped) break;

                    if (!IsProcessAlive(ParentPid))
                    {
                        UnityEngine.Debug.Log($"[StageArgs] Parent PID {ParentPid} exited; shutting down YousaStage.");
                        try
                        {
                            onParentExited?.Invoke();
                        }
                        catch (Exception ex)
                        {
                            UnityEngine.Debug.LogWarning($"[StageArgs] onParentExited error: {ex.Message}");
                        }

                        Thread.Sleep(FailsafeExitDelayMs);
                        if (!_stopped)
                        {
                            Environment.Exit(0);
                        }
                        break;
                    }
                }
            }
            catch (Exception ex)
            {
                if (!_stopped)
                {
                    UnityEngine.Debug.LogWarning($"[StageArgs] Watchdog error: {ex.Message}");
                }
            }
        }

        private static bool IsProcessAlive(int pid)
        {
            try
            {
                using (Process proc = Process.GetProcessById(pid))
                {
                    return !proc.HasExited;
                }
            }
            catch (ArgumentException)
            {
                return false;
            }
            catch (InvalidOperationException)
            {
                return false;
            }
            catch (Exception)
            {
                return false;
            }
        }
    }
}
