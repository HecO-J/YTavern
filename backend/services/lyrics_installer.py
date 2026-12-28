"""Run the fixed optional Qwen3 lyrics & word-alignment installer only after a local user requests it."""
import logging
from pathlib import Path
import threading

from backend.core.process_tree import GatedProcess
from tools.songs.prepare_demucs import RUNTIME, ROOT, installation_in_progress, worker_env
from tools.songs.prepare_lyrics import read_lyrics_runtime

SETUP_SCRIPT = ROOT / "tools/songs/prepare_lyrics.py"
_LOG = logging.getLogger(__name__)


class LyricsInstaller:
    def __init__(self, runtime: Path = RUNTIME):
        self.runtime = runtime
        self._lock = threading.RLock()
        self._process: GatedProcess | None = None
        self._closed = self._failed = False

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
            args = ["--asr-size", asr_size]
            try:
                self._process = GatedProcess.start(
                    SETUP_SCRIPT, args, cwd=ROOT, env=worker_env(self.runtime),
                    log_path=self.runtime / "lyrics_install.log",
                )
                self._failed = False
            except (OSError, RuntimeError) as exc:
                _LOG.error("无法启动歌词生成与对轴组件安装程序 (%s)", type(exc).__name__)
                self._failed = True
            return self.status()

    def close(self):
        with self._lock:
            self._closed = True
            if self._process is not None:
                self._process.close()
                self._process = None
