"""Run the fixed optional Qwen3 lyrics & word-alignment installer only after a local user requests it."""
import logging
import os
from pathlib import Path
import signal
import subprocess
import sys
import threading

from backend.services.demucs_installer import _START_GATE, _own_windows_tree
from tools.songs.prepare_demucs import RUNTIME, ROOT, installation_in_progress, worker_env
from tools.songs.prepare_lyrics import read_lyrics_runtime

SETUP_SCRIPT = ROOT / "tools/songs/prepare_lyrics.py"
_LOG = logging.getLogger(__name__)


class LyricsInstaller:
    def __init__(self, runtime: Path = RUNTIME):
        self.runtime = runtime
        self._lock = threading.RLock()
        self._process = self._job = None
        self._closed = self._failed = False

    def _release_job(self):
        if self._job:
            import ctypes
            ctypes.windll.kernel32.CloseHandle(self._job)
            self._job = None

    def status(self) -> dict:
        with self._lock:
            info = read_lyrics_runtime(self.runtime)
            installed = bool(info["installed"])
            extra = {
                "device": info["device"],
                "asr_model": info["asr_model"],
                "aligner_model": info["aligner_model"],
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

    def start(self, *, asr_size: str = "1.7b") -> dict:
        if asr_size not in ("1.7b", "0.6b"):
            raise ValueError("不支持的模型规格")
        with self._lock:
            if self._closed:
                raise RuntimeError("酒馆正在关闭")
            state = self.status()
            if state["state"] in ("running", "ready"):
                return state
            try:
                env = worker_env(self.runtime)
                python = sys._base_executable if os.name == "nt" else sys.executable
                cmd = [python, "-I", "-B", "-u", "-c", _START_GATE, SETUP_SCRIPT, "--asr-size", asr_size]
                with (self.runtime / "lyrics_install.log").open("wb") as log:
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
                _LOG.exception("无法启动歌词生成与对轴组件安装程序")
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
