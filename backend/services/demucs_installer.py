"""Run the fixed optional song runtime installer only after a local user requests it."""
import logging
from pathlib import Path
import threading

from backend.core.process_tree import GatedProcess
# Compatibility for the existing vocal separation worker.
from backend.core.process_tree import own_windows_tree as _own_windows_tree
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
        self._process: GatedProcess | None = None
        self._closed = self._failed = False
        self._dereverb_only = False

    def status(self):
        with self._lock:
            # An exit code is meaningful only with a post-exit manifest snapshot.
            code = self._process.poll() if self._process is not None else None
            info = read_runtime_manifest(self.runtime)
            installed = bool(info["installed"])
            extra = {
                "device": info["device"],
                "engines": list(info["engines"]),
                "upgrade_available": bool(info["upgrade_available"]),
                "dereverb_installed": bool(info.get("dereverb_installed", False)),
            }
            if self._process is not None:
                if code is None:
                    return {"state": "running", **extra}
                self._failed = bool(code) or not installed or (self._dereverb_only and not extra["dereverb_installed"])
                self._process = None
            if installation_in_progress(self.runtime):
                return {"state": "running", **extra}
            state = "failed" if self._failed else "ready" if installed else "idle"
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
            args = ["--dereverb-only"] if dereverb_only else ["--upgrade"] if upgrade else []
            self._dereverb_only = dereverb_only
            try:
                self._process = GatedProcess.start(
                    SETUP_SCRIPT, args, cwd=ROOT, env=worker_env(self.runtime),
                    log_path=self.runtime / "install.log",
                )
                self._failed = False
            except (OSError, RuntimeError) as exc:
                _LOG.error("无法启动人声提取工具安装程序 (%s)", type(exc).__name__)
                self._failed = True
            return self.status()

    def close(self):
        with self._lock:
            self._closed = True
            if self._process is not None:
                self._process.close()
                self._process = None
