"""Windows desktop shell. GUI dependencies stay optional for browser and headless installs."""
from __future__ import annotations

import ctypes
import hashlib
import http.client
import json
import logging
import os
import re
import secrets
import socket
import subprocess
import sys
import threading
import time
from dataclasses import asdict, replace
from logging.handlers import RotatingFileHandler
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from backend.core.instance import instance_id
from backend.core.logging_setup import RedactingFormatter
from backend.core.paths import APP_ROOT, USER_DATA_DIR
from backend.services.update_helper import exclusive, workspace
from backend.services.update_package import PackageError
from tools.desktop_window_state import WindowRect, clamp_window_rect, load_window_state, save_window_state
from tools.launch import is_desktop_runtime_available as is_desktop_runtime_available, wait_for_backend
from tools.voice.service_probe import State, probe

LOG = logging.getLogger("desktop-shell")
APP_TITLE = "YTavern"
ICON_PATH = ROOT / "frontend_dist/tavern.ico"
if not ICON_PATH.is_file():
    ICON_PATH = ROOT / "frontend/public/tavern.ico"

_PAGE = """<!doctype html><meta charset=utf-8><style>
body {{background:#f8f7f0;color:#253c40;font:16px/1.68 'Microsoft YaHei UI',sans-serif;
min-height:100vh;margin:0;display:grid;place-content:center}}main {{max-width:32rem;padding:24px}}
h2 {{font:600 26px 'Noto Serif SC','SimSun',serif;margin:0}}p {{margin:.8em 0}}
nav {{display:flex;gap:8px;flex-wrap:wrap}}button:disabled {{opacity:.65}}
button {{font:inherit;background:#265d70;color:#faf8f0;border:0;border-radius:8px;padding:6px 16px}}
@media(prefers-color-scheme:dark){{body {{background:#18242c;color:#ece9e0}} button {{background:#96c1ca;color:#132d38}}}}
</style><main><h2>{title}</h2>{content}</main>"""

_STARTUP_ACTIONS = """<nav>
<button onclick="retry(this)">重试启动</button>
<button onclick="pywebview.api.open_logs_dir()">打开日志文件夹</button>
<button onclick="pywebview.api.quit_app()">彻底退出</button>
</nav><script>
async function retry(button) {
    button.disabled = true;
    button.textContent = '正在重试…';
    try { await pywebview.api.retry_startup(); }
    finally { button.disabled = false; button.textContent = '重试启动'; }
}
</script>"""


class DesktopModeConflict(RuntimeError):
    """The existing window cannot confirm that it was started in safe mode."""


class SingleInstanceGuard:
    def __init__(self, data_dir):
        self.path = data_dir / "desktop_wake.json"
        self.key = instance_id(APP_ROOT, data_dir)
        # Earlier launchers use this same mutex to wake an existing desktop.
        self._mutex_name = "Local\\YousaTavern-" + self.key
        self._safe_mode = os.environ.get("YTAVERN_SAFE_MODE") == "1"
        self._handle = self._listener = self._thread = self._lockfile = None
        self._stop = threading.Event()

    def _claim(self):
        if os.name != "nt":
            import fcntl
            file = self.path.with_suffix(".lock").open("a")
            try:
                fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                file.close()
                return False
            self._lockfile = file
            return True
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_wchar_p]
        kernel.CreateMutexW.restype = ctypes.c_void_p
        handle = kernel.CreateMutexW(None, False, self._mutex_name)
        error = ctypes.get_last_error()
        if not handle:
            raise ctypes.WinError(error)
        if error == 183:  # ERROR_ALREADY_EXISTS
            kernel.CloseHandle(ctypes.c_void_p(handle))
            return False
        self._handle = handle
        return True

    def wake_running_windows_desktop(self):
        """Check the actual mutex before spawning pythonw, ignoring abandoned wake files."""
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenMutexW.argtypes = [ctypes.c_ulong, ctypes.c_int, ctypes.c_wchar_p]
        kernel.OpenMutexW.restype = ctypes.c_void_p
        handle = kernel.OpenMutexW(0x00100000, False, self._mutex_name)  # SYNCHRONIZE
        if not handle:
            error = ctypes.get_last_error()
            if error == 2:  # ERROR_FILE_NOT_FOUND
                return False
            raise ctypes.WinError(error)
        kernel.CloseHandle(ctypes.c_void_p(handle))
        self._wake_existing()
        return True

    def _wake_existing(self):
        # Ask the lock owner itself. Its HTTP server may be on a different port
        # or still starting. An older listener will not accept the safe suffix.
        suffix = b" safe\n" if self._safe_mode else b"\n"
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            try:
                info = json.loads(self.path.read_text(encoding="utf-8"))
                with socket.create_connection(("127.0.0.1", info["port"]), timeout=.5) as conn:
                    conn.sendall(info["token"].encode() + suffix)
                    if conn.recv(1) == b"1":
                        return
                    if self._safe_mode:
                        raise DesktopModeConflict("请先彻底退出已打开的酒馆窗口，再启动安全模式。")
            except (KeyError, OSError, ValueError, TypeError):
                pass
            time.sleep(.05)
        raise RuntimeError("已有桌面窗口未响应唤醒请求。")

    def acquire(self, on_wake):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if not self._claim():
            self._wake_existing()
            return False
        token = secrets.token_hex(32)
        listener = self._listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        listener.listen(4)
        listener.settimeout(.25)

        def serve():
            while not self._stop.is_set():
                try:
                    conn, _ = listener.accept()
                    with conn:
                        conn.settimeout(.5)
                        with conn.makefile("rb") as incoming:
                            request = incoming.readline(80)
                            safe = secrets.compare_digest(request, token.encode() + b" safe\n")
                            if safe and not self._safe_mode:
                                conn.sendall(b"0")
                            elif safe or secrets.compare_digest(request, token.encode() + b"\n"):
                                conn.sendall(b"1")
                                on_wake()
                except OSError:
                    continue
                except Exception:
                    LOG.exception("桌面唤醒失败")

        self._thread = threading.Thread(target=serve, name="desktop-wake", daemon=True)
        self._thread.start()
        self.path.write_text(json.dumps({"port": listener.getsockname()[1], "token": token}), encoding="utf-8")
        return True

    def close(self):
        if self._handle is None and self._lockfile is None:
            return
        self._stop.set()
        try:
            if self._listener:
                self._listener.close()
            if self._thread:
                self._thread.join(1)
            self.path.unlink(missing_ok=True)
        finally:
            if self._handle:
                ctypes.windll.kernel32.CloseHandle(ctypes.c_void_p(self._handle))
                self._handle = None
            if self._lockfile:
                self._lockfile.close()
                self._lockfile = None


def _desktop_entry_url(port: int, root: Path = APP_ROOT) -> str:
    base = f"http://127.0.0.1:{port}/?desktop=1"
    index_file = root / "frontend_dist" / "index.html"
    try:
        tag = hashlib.sha256(index_file.read_bytes()).hexdigest()[:10]
    except OSError:
        return base
    return f"{base}&v={tag}"


def _local_origin(uri, port):
    try:
        parsed = urlsplit(str(uri))
        return parsed.scheme == "http" and parsed.netloc.lower() in (f"127.0.0.1:{port}", f"localhost:{port}")
    except ValueError:
        return False


def install_permission_hook(core, port, allow):
    def requested(_, args):
        if str(args.PermissionKind) == "Microphone" and _local_origin(args.Uri, port):
            args.State = allow
    core.PermissionRequested += requested


def _configure_webview(window, port):
    from Microsoft.Web.WebView2.Core import CoreWebView2PermissionState

    def initialized(sender, args):
        if args is None or args.IsSuccess:
            core = sender.CoreWebView2
            install_permission_hook(core, port, CoreWebView2PermissionState.Allow)

            def navigation(_, event):
                if str(event.Uri) != "about:blank" and not _local_origin(event.Uri, port):
                    event.Cancel = True
            core.NavigationStarting += navigation

            form = window.native
            previous_hidden = None

            def visibility_changed(*_, force=False):
                nonlocal previous_hidden
                if form.IsDisposed or form.Disposing:
                    return
                tray_hidden = not form.Visible
                minimized = str(form.WindowState) == "Minimized"
                visibility = (tray_hidden, minimized)
                if force or visibility != previous_hidden:
                    previous_hidden = visibility
                    core.ExecuteScriptAsync(
                        f"document.documentElement.dataset.trayHidden = '{str(tray_hidden).lower()}';"
                        f"document.documentElement.toggleAttribute('data-desktop-hidden', {str(tray_hidden or minimized).lower()});"
                        "window.dispatchEvent(new Event('desktopvisibilitychange'));"
                    )

            # These events run on the WinForms UI thread. Do not wait on the JS promise here.
            form.VisibleChanged += visibility_changed
            form.Resize += visibility_changed
            core.NavigationCompleted += lambda *_: visibility_changed(force=True)

    control = window.native.webview
    if control.CoreWebView2 is None:
        control.CoreWebView2InitializationCompleted += initialized
    else:
        initialized(control, None)


def _scale_monitor_areas(raw_monitors):
    """Convert physical monitor work areas to non-overlapping logical rects across mixed DPIs."""
    if not raw_monitors:
        return []
    ordered = sorted(raw_monitors, key=lambda item: 0 if item[6] else 1)
    primary_dpi = max(1, ordered[0][4])
    areas = []
    for left, top, right, bottom, dpi_x, dpi_y, _is_primary in ordered:
        dx = max(1, dpi_x)
        dy = max(1, dpi_y)
        log_left = round(left * 96 / primary_dpi)
        log_top = round(top * 96 / primary_dpi)
        log_w = max(1, round((right - left) * 96 / dx))
        log_h = max(1, round((bottom - top) * 96 / dy))
        areas.append((log_left, log_top, log_left + log_w, log_top + log_h))
    return areas


def _monitor_areas():
    from ctypes import wintypes

    class MonitorInfo(ctypes.Structure):
        _fields_ = [("size", wintypes.DWORD), ("bounds", wintypes.RECT),
                    ("work", wintypes.RECT), ("flags", wintypes.DWORD)]

    raw = []
    callback = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HANDLE, wintypes.HDC, ctypes.c_void_p, wintypes.LPARAM)

    @callback
    def visit(monitor, dc, rect, data):
        info = MonitorInfo(size=ctypes.sizeof(MonitorInfo))
        if ctypes.windll.user32.GetMonitorInfoW(ctypes.c_void_p(monitor), ctypes.byref(info)):
            dpi_x, dpi_y = wintypes.UINT(96), wintypes.UINT(96)
            ctypes.windll.shcore.GetDpiForMonitor(ctypes.c_void_p(monitor), 0, ctypes.byref(dpi_x), ctypes.byref(dpi_y))
            r = info.work
            raw.append((r.left, r.top, r.right, r.bottom, dpi_x.value or 96, dpi_y.value or 96, bool(info.flags & 1)))
        return True

    ctypes.windll.user32.EnumDisplayMonitors(None, None, visit, 0)
    return _scale_monitor_areas(raw)


class DesktopAppController:
    def __init__(self, port, data_dir, monitors):
        self.port = port
        self.data_dir = data_dir
        self.state_path = data_dir / "desktop_window.json"
        self.monitors = monitors
        self.state = load_window_state(self.state_path, monitors)
        self.window = self.tray = self.child = None
        self._job = None
        self.allow_close = self.hidden = self.backend_ready = False
        self._startup_failed = False
        self._startup_engine = None
        self.companion_status = ""
        self._companion_indicators: list[str] = []
        self.remote_enabled = False
        self.remote_listener_running = False
        self.remote_device_count = 0
        self.remote_status = ""
        self._remote_poll_stop = threading.Event()
        self._remote_poll_thread = None
        self.shutdown_token = secrets.token_urlsafe(32)
        self._lifecycle = threading.Lock()

    @property
    def owns_backend(self):
        return self.child is not None

    def stop_companion(self):
        self._dispatch_companion_event("tavern:companion-stop")

    def _dispatch_companion_event(self, event):
        window = self.window
        if not window or self.allow_close:
            return
        script = f"window.dispatchEvent(new Event('{event}'))"

        def _dispatch():
            try:
                if not self.allow_close:
                    window.evaluate_js(script)
            except Exception as exc:
                LOG.debug("发送伴随状态事件失败: %s", exc)

        threading.Thread(target=_dispatch, name="tray-companion", daemon=True).start()

    def get_json(self, path):
        if not self.port:
            return {}
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=2)
        try:
            conn.request("GET", path)
            response = conn.getresponse()
            if response.status != 200:
                return {}
            data = json.loads(response.read())
            return data if isinstance(data, dict) else {}
        except (OSError, http.client.HTTPException, ValueError) as exc:
            LOG.debug("%s 获取失败 (%s)", path, exc)
            return {}
        finally:
            conn.close()

    def _build_tray_title(self):
        parts = [APP_TITLE]
        if self.remote_enabled and self.remote_listener_running:
            parts.append("远程待命中")
        elif self.remote_enabled:
            parts.append("远程待命中（未就绪）")
        parts.extend(self._companion_indicators)
        return " · ".join(parts)

    def _refresh_tray_title(self):
        if self.tray:
            self.tray.title = self._build_tray_title()

    def refresh_remote_status(self, health=None):
        if health is None:
            health = self.get_json("/api/health?startup=1")
        if not isinstance(health, dict) or not health:
            return {}
        enabled = bool(health.get("remote_enabled", False))
        running = bool(health.get("remote_listener_running", False))
        try:
            dev_count = max(0, int(health.get("remote_device_count", 0) or 0))
        except (TypeError, ValueError):
            dev_count = 0
        self.remote_enabled = enabled
        self.remote_listener_running = running
        self.remote_device_count = dev_count
        if enabled and running:
            self.remote_status = f"远程待命中（已连 {dev_count} 台）"
        elif enabled:
            self.remote_status = "远程待命中（端口未就绪）"
        else:
            self.remote_status = ""
        self._refresh_tray_title()
        return health

    def _start_remote_poller(self, interval=5.0):
        if self.allow_close or (self._remote_poll_thread is not None and self._remote_poll_thread.is_alive()):
            return

        def _poll():
            while not self._remote_poll_stop.wait(interval):
                if self.allow_close:
                    break
                if self.backend_ready:
                    self.refresh_remote_status()

        self._remote_poll_thread = threading.Thread(target=_poll, name="tray-remote-status", daemon=True)
        self._remote_poll_thread.start()

    def post(self, path, payload=None, *, token=None):
        headers = {"Content-Type": "application/json"}
        if token:
            headers["X-YTavern-Shutdown-Token"] = token
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=45 if path == "/api/stage/restart" else 2)
        try:
            conn.request("POST", path, json.dumps(payload or {}), headers)
            response = conn.getresponse()
            if response.status != 200:
                raise OSError(f"HTTP {response.status}")
            return json.loads(response.read())
        except (OSError, http.client.HTTPException, ValueError) as exc:
            LOG.warning("%s 请求失败 (%s)", path, exc)
            return {"ok": False}
        finally:
            conn.close()

    def remember(self):
        window = self.window
        native = getattr(window, "native", None) if window is not None else None
        if window is None or native is None:
            return
        if getattr(native, "IsDisposed", False) is True or getattr(native, "Disposing", False) is True:
            return
        try:
            mode = self.state.mode
            native_state = str(native.WindowState)
            rect = getattr(self.state, mode)
            if native_state == "Normal":
                rect = WindowRect(int(window.x), int(window.y), int(window.width), int(window.height))
            elif native_state == "Maximized":
                rect = replace(rect, maximized=True)
            self.state = replace(self.state, **{mode: rect})
            save_window_state(self.state_path, self.state)
        except Exception as exc:
            LOG.debug("保存窗口位置时窗口已释放，跳过: %s", exc)

    def notify_mode(self):
        mode = json.dumps(self.state.mode)
        self.window.evaluate_js(f"document.documentElement.dataset.desktopMode = {mode}")

    def set_window_on_top(self, enabled):
        # WinForms' TopMost setter sends synchronous window messages. Run it on
        # the UI thread so the WebView2 bridge can finish dispatching the click.
        native = self.window.native
        if native is not None and getattr(native, "InvokeRequired", False) is True:
            from System import Action
            native.BeginInvoke(Action(lambda: setattr(self.window, "on_top", enabled)))
        else:
            self.window.on_top = enabled

    def toggle_mini(self):
        self.remember()
        mode = "mini" if self.state.mode == "main" else "main"
        self.state = replace(self.state, mode=mode, always_on_top=mode == "mini")
        areas = _monitor_areas() if os.name == "nt" else self.monitors
        rect = clamp_window_rect(getattr(self.state, mode), areas, (260, 240) if mode == "mini" else (640, 480))
        self.window.restore()
        self.window.move(rect.x, rect.y)
        self.window.resize(rect.width, rect.height)
        self.set_window_on_top(self.state.always_on_top)
        if rect.maximized:
            self.window.maximize()
        save_window_state(self.state_path, self.state)
        self.notify_mode()
        return asdict(self.state)

    def show(self):
        if not self.window or not self.window.native or self.allow_close:
            return
        self.window.show()
        if str(self.window.native.WindowState) == "Minimized":
            self.window.restore()
        self.hidden = False
        if self.backend_ready:
            self.post("/api/stage/sleep", {"sleep": False})

    def handle_window_closing(self):
        if self.allow_close:
            return True
        if self._companion_indicators:
            # The native closing callback cannot wait on WebView2's UI thread.
            self._dispatch_companion_event("tavern:companion-close")
            return False
        self.hide_to_tray()
        return False

    def hide_to_tray(self):
        if self.hidden or self.allow_close:
            return
        try:
            self.remember()
        except OSError:
            LOG.exception("保存窗口位置失败")
        self.window.hide()
        self.hidden = True
        if self.backend_ready:
            self.post("/api/stage/sleep", {"sleep": True})

    def spawn_owned(self, engine):
        """Put the suspended venv launcher in a private job before it can start CPython."""
        from ctypes import wintypes
        import clr
        clr.AddReference("System")
        from System.Diagnostics import Process
        from tools.launch import spawn_backend

        class BasicLimits(ctypes.Structure):
            _fields_ = [
                ("process_time", ctypes.c_int64), ("job_time", ctypes.c_int64),
                ("flags", wintypes.DWORD), ("min_working_set", ctypes.c_size_t),
                ("max_working_set", ctypes.c_size_t), ("active_process_limit", wintypes.DWORD),
                ("affinity", ctypes.c_size_t), ("priority_class", wintypes.DWORD),
                ("scheduling_class", wintypes.DWORD),
            ]

        class ExtendedLimits(ctypes.Structure):
            _fields_ = [
                ("basic", BasicLimits), ("io_counters", ctypes.c_uint64 * 6),
                ("process_memory", ctypes.c_size_t), ("job_memory", ctypes.c_size_t),
                ("peak_process_memory", ctypes.c_size_t), ("peak_job_memory", ctypes.c_size_t),
            ]

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.CreateJobObjectW.restype = kernel.OpenThread.restype = ctypes.c_void_p
        job = ctypes.c_void_p(kernel.CreateJobObjectW(None, None))
        if not job:
            raise ctypes.WinError(ctypes.get_last_error())
        child = None
        try:
            limits = ExtendedLimits()
            limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            if not kernel.SetInformationJobObject(job, 9, ctypes.byref(limits), ctypes.sizeof(limits)):
                raise ctypes.WinError(ctypes.get_last_error())
            child = spawn_backend(self.port, engine, self.data_dir, self.shutdown_token,
                                  creationflags=0x00000004)  # CREATE_SUSPENDED
            if not kernel.AssignProcessToJobObject(job, ctypes.c_void_p(int(child._handle))):
                raise ctypes.WinError(ctypes.get_last_error())
            process = Process.GetProcessById(child.pid)
            try:
                tid = process.Threads[0].Id
            finally:
                process.Dispose()
            thread = ctypes.c_void_p(kernel.OpenThread(0x0002, False, tid))  # THREAD_SUSPEND_RESUME
            if not thread:
                raise ctypes.WinError(ctypes.get_last_error())
            try:
                if kernel.ResumeThread(thread) == -1:
                    raise ctypes.WinError(ctypes.get_last_error())
            finally:
                kernel.CloseHandle(thread)
        except BaseException:
            if child:
                child.kill()
                child.wait()
            kernel.CloseHandle(job)
            raise
        self.child, self._job = child, job

    def _shutdown_owned_backend(self):
        # While the server is booting, wait until its identity can be checked.
        # One POST before it binds would miss the server and always force-kill it.
        timeout = 5
        deadline = None
        ready = self.backend_ready
        if not ready:
            deadline = time.monotonic() + 7  # previous 2s HTTP timeout plus 5s process wait
            ready = wait_for_backend(self.child, self.port, instance_id(APP_ROOT, self.data_dir), timeout=5)
        if ready:
            self.post("/api/system/shutdown", token=self.shutdown_token)
        if deadline is not None:
            timeout = min(timeout, max(0, deadline - time.monotonic())) if ready else 0
        try:
            self.child.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            if self.child.poll() is None:
                try:
                    subprocess.run(["taskkill", "/T", "/F", "/PID", str(self.child.pid)],
                                   capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW,
                                   timeout=2, check=True)
                except (OSError, subprocess.SubprocessError):
                    LOG.warning("taskkill 未完成，按本实例的 Windows 作业对象结束子进程")
                if self._job:
                    ctypes.windll.kernel32.TerminateJobObject(self._job, 1)
                self.child.wait(timeout=5)

    def _finish_update(self):
        # The helper and its replacement server inherit this desktop's Windows job.
        # Closing its handle mid-transaction would kill both, including the rollback.
        try:
            folder = workspace(APP_ROOT)
            while (folder / "state.json").is_file():
                state = json.loads((folder / "state.json").read_bytes())
                if not isinstance(state, dict) or state.get("state") != "applying":
                    break
                time.sleep(.25)
                try:
                    with exclusive(folder):
                        break  # Interrupted helper, or the transaction just finished.
                except PackageError:
                    continue
        except (OSError, ValueError):
            LOG.warning("无法读取更新状态")

    def _shutdown_replacement(self):
        if self.get_json("/api/health?startup=true").get("instance_id") != instance_id(APP_ROOT, self.data_dir):
            return
        result = self.post("/api/system/shutdown", token=self.shutdown_token)
        if result.get("ok") and result.get("pid"):
            import _winapi
            try:
                handle = _winapi.OpenProcess(0x00100000, False, result["pid"])
                try:
                    _winapi.WaitForSingleObject(handle, 5000)
                finally:
                    _winapi.CloseHandle(handle)
            except OSError:
                pass  # Already shut down.

    def handle_quit(self):
        with self._lifecycle:
            if self.allow_close:
                return
            self.allow_close = True
            self._remote_poll_stop.set()
        LOG.info("桌面退出，后端归属本实例=%s", self.owns_backend)
        try:
            self.remember()
            if self.window and self.window.native and not self.hidden:
                try:
                    if self.window.events.shown.is_set():
                        self.window.hide()
                except Exception:
                    LOG.debug("窗口正在释放，跳过隐藏", exc_info=True)
        finally:
            try:
                if self.owns_backend:
                    if self._job and self.backend_ready:
                        self._finish_update()
                    if self.child.poll() is None:
                        self._shutdown_owned_backend()
                    elif self._job and self.backend_ready:
                        self._shutdown_replacement()
            finally:
                if self._job:
                    ctypes.windll.kernel32.CloseHandle(self._job)
                    self._job = None
                if self.tray:
                    self.tray.stop()
                if self.window and self.window.native:
                    self.window.destroy()

    def start_backend(self, engine):
        self._startup_engine = engine
        expected = instance_id(APP_ROOT, self.data_dir)
        message = "本地服务未能启动。请打开日志查看原因，修复后重试。"
        try:
            with self._lifecycle:
                if self.allow_close:
                    return
                # A failed child may have exited while the error page was open.
                if self.owns_backend and self.child.poll() is not None:
                    if self._job:
                        ctypes.windll.kernel32.CloseHandle(self._job)
                    self.child = self._job = None
            state = probe(self.port, expected, "auto")
            if state == State.FREE or (self.owns_backend and state != State.READY):
                with self._lifecycle:
                    if self.allow_close:
                        return
                    if not self.owns_backend:
                        self.spawn_owned(engine)
                if wait_for_backend(self.child, self.port, expected, cancelled=lambda: self.allow_close):
                    state = State.READY
                elif self.child.poll() is None:
                    message = "等待本地服务超时。重试会继续等待当前服务启动。"
            elif state == State.OCCUPIED:
                message = f"无法连接到本地酒馆。请检查端口 {self.port} 是否被其他程序占用。"
            elif state == State.NORMAL_INSTANCE:
                message = "普通模式的酒馆正在运行。请先彻底退出，再重试安全模式。"
            if self.allow_close:
                return
            if state != State.READY or (self.child and self.child.poll() is not None):
                raise RuntimeError(message)
            self.backend_ready = True
            self.window.load_url(_desktop_entry_url(self.port))
            if self.hidden:
                self.post("/api/stage/sleep", {"sleep": True})
            if self.allow_close:
                return
            self.refresh_remote_status()
            self._start_remote_poller()
            LOG.info("主窗口连接就绪，后端归属本实例=%s", self.owns_backend)
        except Exception:
            LOG.exception("后端启动失败")
            with self._lifecycle:
                if self.allow_close:
                    return
                self.backend_ready = False
                self._startup_failed = True
            self.window.load_html(_PAGE.format(title=APP_TITLE, content=f"<p>{message}</p>" + _STARTUP_ACTIONS))

    def retry_startup(self):
        # pywebview runs bridge calls on worker threads, including concurrent clicks.
        with self._lifecycle:
            if not self._startup_failed or self.allow_close:
                return False
            self._startup_failed = False
        self.start_backend(self._startup_engine)
        return self.backend_ready


class DesktopBridgeApi:
    def __init__(self, controller):
        self._controller = controller

    def get_window_state(self):
        ctrl = self._controller
        native = ctrl.window.native if ctrl.window else None
        return {**asdict(ctrl.state), "tray_hidden": ctrl.hidden,
                "minimized": bool(native and str(native.WindowState) == "Minimized")}

    def report_companion_status(self, mic_active, vision_active):
        indicators = []
        if mic_active is True:
            indicators.append("语音监听中")
        if vision_active is True:
            indicators.append("视觉已开启")
        self._controller._companion_indicators = indicators
        self._controller.companion_status = "，".join(indicators)
        self._controller._refresh_tray_title()
        return {"ok": True}

    def set_tray_palette(self, palette):
        keys = {"surface", "text", "muted", "hover", "accent", "line"}
        if (not isinstance(palette, dict) or palette.keys() != keys or
                not all(isinstance(v, str) and re.fullmatch(r"#[0-9a-fA-F]{6}", v) for v in palette.values())):
            return {"ok": False}
        if self._controller.tray:
            self._controller.tray.palette = palette.copy()
        return {"ok": True}

    def toggle_mini_mode(self):
        return self._controller.toggle_mini()

    def set_always_on_top(self, enabled):
        ctrl = self._controller
        ctrl.set_window_on_top(enabled is True)
        ctrl.state = replace(ctrl.state, always_on_top=enabled is True)
        save_window_state(ctrl.state_path, ctrl.state)
        return asdict(ctrl.state)

    def hide_to_tray(self):
        self._controller.handle_window_closing()
        return {"ok": True}

    minimize_to_tray = hide_to_tray

    def confirm_hide_to_tray(self):
        self._controller.hide_to_tray()
        return {"ok": self._controller.hidden}

    def retry_startup(self):
        return {"ok": self._controller.retry_startup()}

    def open_logs_dir(self):
        os.startfile(self._controller.data_dir / "logs")
        return {"ok": True}

    open_logs_folder = open_logs_dir

    def restart_stage(self):
        if not self._controller.backend_ready:
            return {"ok": False}
        return self._controller.post("/api/stage/restart")

    def quit_app(self):
        self._controller.handle_quit()
        return {"ok": True}


DesktopJsApi = DesktopBridgeApi


def _make_tray(ctrl, api):
    import pystray
    from PIL import Image
    from tools.desktop_tray import ThemedTrayIcon

    with Image.open(ICON_PATH) as source:
        image = source.copy()

    def needs_show():
        native = ctrl.window.native if ctrl.window else None
        return ctrl.hidden or not native or str(native.WindowState) == "Minimized"

    def restart_stage_async():
        threading.Thread(target=api.restart_stage, name="tray-restart-stage", daemon=True).start()

    item = pystray.MenuItem
    return ThemedTrayIcon("YTavern", image, ctrl._build_tray_title(), pystray.Menu(
        item(lambda _: ctrl.remote_status, None, enabled=False, visible=lambda _: bool(ctrl.remote_status)),
        item(lambda _: "显示窗口" if needs_show() else "隐藏窗口",
             lambda: ctrl.show() if needs_show() else ctrl.handle_window_closing(), default=True),
        item("迷你置顶小窗", lambda: (ctrl.show(), api.toggle_mini_mode()), checked=lambda _: ctrl.state.mode == "mini"),
        pystray.Menu.SEPARATOR,
        item(lambda _: ctrl.companion_status, None, enabled=False, visible=lambda _: bool(ctrl.companion_status)),
        item("一键关闭通话和视觉", ctrl.stop_companion),
        item("重启 3D 舞台", restart_stage_async, enabled=lambda _: ctrl.backend_ready), item("打开日志文件夹", api.open_logs_dir),
        pystray.Menu.SEPARATOR, item("彻底退出", api.quit_app)))


def main(argv: list[str] | None = None) -> int:
    from tools import launch
    args = launch.parse_args(argv)
    if args.safe_mode:
        os.environ["YTAVERN_SAFE_MODE"] = "1"
    log_dir = USER_DATA_DIR / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    handler = RotatingFileHandler(log_dir / "desktop-shell.log", maxBytes=5*1024*1024,
                                  backupCount=3, encoding="utf-8")
    handler.setFormatter(RedactingFormatter("%(asctime)s %(levelname)s %(message)s"))
    LOG.addHandler(handler)
    LOG.setLevel(logging.INFO)
    guard = SingleInstanceGuard(USER_DATA_DIR)
    ctrl = None
    try:
        try:
            if os.environ.get("YTAVERN_SAFE_MODE") == "1":
                if probe(args.port, instance_id(APP_ROOT, USER_DATA_DIR), "auto") == State.NORMAL_INSTANCE:
                    LOG.error("请先退出正在运行的普通模式酒馆，再启动安全模式。")
                    return 1
            if not guard.acquire(lambda: ctrl and ctrl.show()):
                LOG.info("已唤醒现有桌面窗口")
                return 0
        except DesktopModeConflict as exc:
            LOG.error("%s", exc)
            return 1
        except Exception:
            LOG.exception("单实例互斥锁获取或唤醒现有桌面窗口失败")
            return 1
        try:
            import webview
            ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
            from webview.platforms.winforms import is_chromium
            if not is_chromium:
                raise RuntimeError("未安装 WebView2")
            webview.settings["ALLOW_DOWNLOADS"] = True  # WebView2 opens its native Save As dialog.
            # Keep existing Windows taskbar pins grouped with the renamed app.
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("YTavern.Desktop")
            ctrl = DesktopAppController(args.port, USER_DATA_DIR, _monitor_areas())
            bridge = DesktopBridgeApi(ctrl)
            rect = getattr(ctrl.state, ctrl.state.mode)
            window = ctrl.window = webview.create_window(
                APP_TITLE, html=_PAGE.format(title=APP_TITLE, content="<p>正在启动本地服务…</p>"), js_api=bridge,
                x=rect.x, y=rect.y, width=rect.width, height=rect.height, min_size=(260, 240),
                maximized=rect.maximized, on_top=ctrl.state.always_on_top, background_color="#f7f5ed",
            )
            ctrl.tray = _make_tray(ctrl, bridge)
            window.events.closing += ctrl.handle_window_closing
            window.events.before_show += lambda: _configure_webview(window, args.port)
            window.events.loaded += ctrl.notify_mode

            def started():
                threading.Thread(target=ctrl.tray.run, name="desktop-tray", daemon=True).start()
                ctrl.start_backend(args.engine)

            LOG.info("打开桌面窗口")
            webview.start(started, gui="edgechromium", icon=str(ICON_PATH), private_mode=False,
                          storage_path=str(USER_DATA_DIR / "webview"))
            return 0
        except Exception:
            LOG.exception("桌面组件未就绪，切换到浏览器")
        finally:
            if ctrl and not ctrl.allow_close:
                ctrl.handle_quit()
        return launch.main(["--browser", "--port", str(args.port)] + (["--engine", args.engine] if args.engine else []))
    finally:
        guard.close()
        LOG.removeHandler(handler)
        handler.close()


if __name__ == "__main__":
    raise SystemExit(main())
