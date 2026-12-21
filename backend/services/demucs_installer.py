"""Run the fixed optional song runtime installer only after a local user requests it."""
import ctypes
import logging
import os
from pathlib import Path
import signal
import subprocess
import sys
import threading

from backend.core.process_tree import START_GATE_SCRIPT as _START_GATE, own_windows_tree as _own_windows_tree
from tools.songs.prepare_demucs import (
    RUNTIME,
    ROOT,
    installation_in_progress,
    read_runtime_manifest,
    worker_env,
)

SETUP_SCRIPT = ROOT / "tools/songs/prepare_demucs.py"
_LOG = logging.getLogger(__name__)


class DemucsInstaller:
    def __init__(self, runtime: Path = RUNTIME):
        self.runtime = runtime
        self._lock = threading.RLock()
        self._process = self._job = None
        self._closed = self._failed = False

    def _release_job(self):
        if self._job:
            ctypes.windll.kernel32.CloseHandle(self._job)
            self._job = None

    def status(self):
        with self._lock:
            info = read_runtime_manifest(self.runtime)
            installed = bool(info["installed"])
            extra = {
                "device": info["device"],
                "engines": list(info["engines"]),
                "upgrade_available": bool(info["upgrade_available"]),
                "dereverb_installed": bool(info.get("dereverb_installed", False)),
            }
            if self._process is not None:
                code = self._process.poll()
                if code is None:
                    return {"state": "running", **extra}
                self._failed = bool(code) or not installed
                self._process = None
                self._release_job()
            if installation_in_progress(self.runtime):
                return {"state": "running", **extra}
            state = "ready" if installed else "failed" if self._failed else "idle"
            return {"state": state, **extra}

    def start(self, *, upgrade: bool = False, dereverb_only: bool = False):
        with self._lock:
            if self._closed:
                raise RuntimeError("酒馆正在关闭")
            state = self.status()
            if state["state"] == "running":
                return state
            if dereverb_only:
                if state.get("dereverb_installed"):
                    return state
                if not state.get("engines"):
                    raise RuntimeError("请先安装人声分离工具")
            elif state["state"] == "ready" and not (upgrade and state["upgrade_available"]):
                return state
            try:
                env = worker_env(self.runtime)
                python = sys._base_executable if os.name == "nt" else sys.executable
                cmd = [python, "-I", "-B", "-u", "-c", _START_GATE, SETUP_SCRIPT]
                if dereverb_only:
                    cmd.append("--dereverb-only")
                elif upgrade:
                    cmd.append("--upgrade")
                with (self.runtime / "install.log").open("wb") as log:
                    self._process = subprocess.Popen(
                        cmd,
                        env=env,
                        cwd=ROOT,
                        stdin=subprocess.PIPE,
                        stdout=log,
                        stderr=subprocess.STDOUT,
                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                        start_new_session=os.name != "nt",
                    )
                with self._process.stdin as gate:
                    if os.name == "nt":
                        self._job = _own_windows_tree(self._process)
                    gate.write(b"1")
                self._failed = False
            except OSError:
                _LOG.exception("无法启动人声提取工具安装程序")
                self._stop()
                self._failed = True
            return self.status()

    def _stop(self):
        process = self._process
        if process is not None and process.poll() is None:
            if self._job:
                self._release_job()
            elif os.name == "nt":
                process.kill()
            else:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            process.wait()
        self._release_job()
        self._process = None

    def close(self):
        with self._lock:
            self._closed = True
            self._stop()
