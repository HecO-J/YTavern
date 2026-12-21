"""A persistent CPU recognizer using the existing bundle's interpreter."""
from __future__ import annotations

import base64
import json
import os
from pathlib import Path
import queue
import subprocess
import threading
import time

from backend.core.paths import APP_ROOT, TMP_DIR
from backend.voice.cosyvoice_process import _worker_io
from backend.voice.worker_process import VoiceWorkerProcess, stop_voice_worker


class ASRProcess:
    def __init__(self, python: Path, model_dir: Path):
        cache = TMP_DIR / "asr-worker"
        cache.mkdir(parents=True, exist_ok=True)
        env = os.environ.copy()
        for key in ("PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV", "__PYVENV_LAUNCHER__"):
            env.pop(key, None)
        for key in ("HF_HOME", "TORCH_HOME", "MODELSCOPE_CACHE", "MPLCONFIGDIR", "XDG_CACHE_HOME",
                    "NUMBA_CACHE_DIR", "TEMP", "TMP", "TMPDIR"):
            env[key] = str(cache)
        env.update(CUDA_VISIBLE_DEVICES="", HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1",
                   MODELSCOPE_OFFLINE="1", PIP_NO_INDEX="1", OMP_NUM_THREADS="4")
        env["PATH"] = os.pathsep.join((str(python.parent), str(python.parent / "Library/bin"), env.get("PATH", "")))
        script = APP_ROOT / "tools/voice/asr_worker.py"
        self.child = VoiceWorkerProcess([python, "-I", "-B", "-X", "utf8", "-u", script, model_dir],
                                      cwd=cache, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                      stderr=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        self._closed = threading.Event()
        self._close_lock = threading.Lock()
        self._request_lock = threading.Lock()
        self._stopped = False
        self.requests, self.replies = queue.Queue(), queue.Queue()
        self.io = threading.Thread(target=_worker_io, args=(self.child.stdin, self.child.stdout, self.requests, self.replies),
                                   name="funasr-io", daemon=True)
        try:
            self.io.start()
        except BaseException:
            self.close()
            raise

    def transcribe(self, audio: bytes, timeout: float = 180.0) -> dict:
        return self._request(base64.b64encode(audio), timeout, "text")

    def prepare(self) -> None:
        # '@' is outside the base64 alphabet, including for empty recordings.
        self._request(b"@prepare", 180.0, "prepared")

    def _request(self, payload: bytes, timeout: float, expected: str) -> dict:
        # This worker has no response IDs. Only one recording may be in flight,
        # and a late response after a timeout must never match a new recording.
        with self._request_lock:
            with self._close_lock:
                if self._closed.is_set():
                    raise RuntimeError("离线语音识别进程已关闭")
                self.requests.put_nowait(payload + b"\n")
            try:
                result = self._read_result(timeout)
                if not {expected, "invalid_audio", "error"}.intersection(result):
                    raise RuntimeError("离线语音识别进程返回的数据不完整")
            except Exception:
                self.close()
                raise
            if "invalid_audio" in result:
                raise ValueError(result["invalid_audio"])
            if "error" in result:
                raise RuntimeError(result["error"])
            return result

    def _read_result(self, timeout: float) -> dict:
        deadline = time.monotonic() + max(0.05, float(timeout))
        while True:
            if self._closed.is_set():
                raise RuntimeError("离线语音识别进程已关闭")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("等待离线语音识别超时")
            try:
                reply = self.replies.get(timeout=min(0.05, remaining))
                break
            except queue.Empty:
                continue
        if reply is None or isinstance(reply, OSError):
            raise RuntimeError("离线语音识别进程已退出")
        try:
            result = json.loads(reply)
        except ValueError as exc:
            raise RuntimeError("离线语音识别进程返回的格式不正确") from exc
        if not isinstance(result, dict):
            raise RuntimeError("离线语音识别进程返回的数据不完整")
        return result

    def request_stop(self) -> None:
        self._closed.set()

    def close(self):
        with self._close_lock:
            if self._stopped:
                return
            self.request_stop()
            stop_voice_worker(self.child, self.requests, self.io, self.replies)
            self._stopped = True
