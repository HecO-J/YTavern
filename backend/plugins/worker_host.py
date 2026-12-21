"""Bounded JSON-RPC calls to a gated worker process tree."""
from collections import deque
import json
import os
from pathlib import Path
import subprocess
import sys
import threading

from backend.core.process_tree import START_GATE_SCRIPT, kill_process_tree, own_windows_tree
from backend.core.security import redact_text
from backend.plugins.manifest import safe_path
from backend.plugins.sdk_runtime import MAX_FRAME


class PluginWorkerHost:
    def __init__(self, manifest, plugin_dir, data_dir, registry, on_trip=None):
        self.manifest, self.root, self.data_dir = manifest, plugin_dir, data_dir
        self.registry, self.on_trip = registry, on_trip
        self._lock = threading.RLock()
        self._write = threading.Lock()
        self._process = self._job = self._sandbox = None
        self._closed = False
        self._sequence = 0
        self._pending = {}
        self._stderr = deque(maxlen=200)

    @property
    def is_running(self):
        return self._process is not None and self._process.poll() is None

    def stderr_tail(self, limit=30):
        with self._lock:
            return list(self._stderr)[-max(1, min(200, limit)):]

    def start(self):
        with self._lock:
            if self.is_running:
                return
            record = self.registry.get_record(self.manifest.id)
            if self._closed or self.registry.is_safe_mode() or record.tripped or not record.enabled:
                raise ValueError("插件已停用")
            entry = safe_path(self.root, self.manifest.runtime["entry"])
            if not entry.is_file():
                raise ValueError("后台程序入口不存在")
            self.data_dir.mkdir(parents=True, exist_ok=True)
            env = {"PLUGIN_ID": self.manifest.id, "PLUGIN_ROOT": str(self.root),
                   "PLUGIN_DATA_DIR": str(self.data_dir), "PYTHONUTF8": "1"}
            args = [sys.executable, "-I", "-B", "-u", "-X", "utf8", "-c", START_GATE_SCRIPT]
            try:
                if os.name == "nt":
                    from backend.plugins.windows_worker import WorkerSandbox
                    for key in ("SystemRoot", "WINDIR", "TEMP", "TMP", "LOCALAPPDATA", "APPDATA", "USERPROFILE",
                                "SystemDrive", "ProgramData", "PUBLIC", "ProgramFiles", "USERNAME"):
                        if key in os.environ:
                            env[key] = os.environ[key]
                    sandbox = WorkerSandbox(self.root, self.data_dir, safe_path(self.registry.root, "tmp"),
                                            "plugin:storage" in self.manifest.permissions)
                    self._sandbox = sandbox
                    args.extend([Path(__file__).with_name("windows_worker.py"), sandbox.name, sandbox.python, entry])
                else:
                    raise ValueError("后台程序需要 Windows 进程隔离支持")
                proc = subprocess.Popen(args, cwd=sandbox.root, env=env, stdin=subprocess.PIPE,
                                        stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0,
                                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                self._process = proc
                self._job = own_windows_tree(proc)
                proc.stdin.write(b"1")
                threading.Thread(target=self._read_replies, args=(proc,), daemon=True).start()
                threading.Thread(target=self._read_logs, args=(proc,), daemon=True).start()
            except BaseException:
                self.stop()
                raise

    def _read_logs(self, proc):
        try:
            while line := proc.stderr.readline(4096):
                with self._lock:
                    if proc is self._process:
                        self._stderr.append(redact_text(line.decode("utf-8", "replace").rstrip()))
        except (ValueError, OSError):
            pass

    def _failure(self, error, *, fatal=False):
        tripped = self.registry.record_failure(self.manifest.id, redact_text(str(error)), self.stderr_tail(),
                                               trip_threshold=1 if fatal else 3)
        if tripped:
            self.stop()
            if self.on_trip:
                self.on_trip(self.manifest.id)

    def _read_replies(self, proc):
        error = "后台进程意外退出"
        try:
            while line := proc.stdout.readline(MAX_FRAME + 1):
                if len(line) > MAX_FRAME or not line.endswith(b"\n"):
                    raise ValueError("后台响应超过上限")
                msg = json.loads(line)
                with self._lock:
                    if self._process is not proc:
                        return
                    key = msg["id"]
                    if (msg.get("jsonrpc") != "2.0" or type(key) is not int or key not in self._pending
                            or not isinstance(msg.get("result", msg.get("error")), dict)):
                        raise ValueError("后台响应格式错误")
                    event, result = self._pending[key]
                    result.update(msg)
                    event.set()
        except (KeyError, ValueError, OSError, TypeError, AttributeError) as exc:
            error = f"后台协议错误 · {exc}"
        with self._lock:
            if self._process is proc:
                self._failure(error)
                self.stop()

    def call(self, method: str, params: dict, *, timeout_s=None) -> dict:
        event, reply = threading.Event(), {}
        with self._lock:
            record = self.registry.get_record(self.manifest.id)
            if self._closed or record.tripped or not record.enabled:
                return {}
            try:
                self.start()
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                self._failure(f"后台启动失败 · {exc}")
                return {}
            self._sequence += 1
            key, proc = self._sequence, self._process
            frame = json.dumps({"jsonrpc": "2.0", "id": key, "method": method, "params": params},
                               ensure_ascii=False).encode("utf-8") + b"\n"
            if len(frame) > MAX_FRAME:
                return {}
            self._pending[key] = (event, reply)

        # A worker can stop reading stdin. Include the pipe write in the same deadline.
        def send():
            try:
                with self._write:
                    proc.stdin.write(frame)
            except (OSError, ValueError):
                event.set()

        threading.Thread(target=send, daemon=True).start()
        ready = event.wait(timeout_s or self.manifest.runtime["timeout_ms"] / 1000)
        with self._lock:
            self._pending.pop(key, None)
            if proc is not self._process:
                return {}
            if not ready:
                self._failure("后台调用超时，已自动停用", fatal=True)
            elif "result" in reply:
                self.registry.reset_fault(self.manifest.id)
                return reply["result"]
            else:
                self._failure(reply.get("error", {}).get("message", "后台通信失败"))
            return {}

    def health(self):
        return self.call("plugin.health", {})

    def close(self):
        with self._lock:
            self._closed = True
            self.stop()

    def stop(self):
        with self._lock:
            proc, self._process = self._process, None
            if proc:
                kill_process_tree(proc, self._job)
                self._job = None
                for pipe in (proc.stdin, proc.stdout, proc.stderr):
                    pipe.close()
            for event, _ in self._pending.values():
                event.set()
            self._pending.clear()
            if self._sandbox:
                self._sandbox.close()
                self._sandbox = None
