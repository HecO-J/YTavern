# -*- coding: utf-8 -*-
"""零显存纯 CPU 离线语音转写引擎：懒加载本地 FunASR Paraformer + VAD + Punctuation 三件套。"""
from __future__ import annotations

import gc
import importlib.util
import os
import threading
import time
from pathlib import Path
from typing import Any, Dict, Optional

import numpy as np

from backend.core.logging_setup import get_logger
from backend.core.config_manager import load_user_config
from backend.core.paths import discover_gsv_root, nonempty_file, resolve_asr_models_dir, resolve_engine_layout
from backend.voice.asr_process import ASRProcess
from backend.voice.audio_decode import decode_audio_to_16k_mono
from backend.voice.funasr_inference import load_cpu_model, recognize

_LOGGER = get_logger("voice.funasr_cpu_asr")
_ASR_PACKAGES = ("funasr", "av", "torch", "torchaudio")


def is_asr_dependencies_installed() -> bool:
    try:
        return all(importlib.util.find_spec(name) is not None for name in _ASR_PACKAGES)
    except (ImportError, ValueError):
        return False


def _bundled_layout():
    configured = load_user_config().get("voice_settings", {}).get("gsv_root")
    root = discover_gsv_root(configured_root=configured)
    if root:
        layout = resolve_engine_layout(gsv_root=root)
        packages = layout.python_exe.parent / "Lib/site-packages"
        if nonempty_file(layout.python_exe) and all((packages / name).is_dir() for name in _ASR_PACKAGES):
            return layout
    return None


def _local_models() -> Optional[Path]:
    configured = load_user_config().get("voice_settings", {}).get("gsv_root")
    return resolve_asr_models_dir(configured_root=configured)


class FunASRCpuEngine:
    """严格锁死 CPU 的 FunASR 识别服务（独立锁防阻塞 TTS，闲置自动释放内存）。"""

    def __init__(self, *, idle_unload_sec: float = 600.0) -> None:
        self._lock = threading.Lock()
        self._stopping = threading.Event()
        self._model: Optional[Any] = None
        self._worker: Optional[ASRProcess] = None
        self._worker_ready = False
        self._model_dir: Optional[Path] = None
        self._idle_unload_sec = max(60.0, float(idle_unload_sec))
        self._unload_timer: Optional[threading.Timer] = None
        self._release_at = 0.0

    def models_present(self) -> bool:
        if is_asr_dependencies_installed():
            return _local_models() is not None
        layout = _bundled_layout()
        return layout is not None and resolve_asr_models_dir(layout) is not None

    def dependencies_present(self) -> bool:
        return is_asr_dependencies_installed() or _bundled_layout() is not None

    def is_ready(self) -> bool:
        return self._model is not None or self._worker_ready

    def _schedule_idle_unload(self, *, standby: bool = False) -> None:
        if self._unload_timer is not None:
            if standby:
                return  # Opening another tab must not shorten or extend a live session.
            self._unload_timer.cancel()
        delay = min(120.0, self._idle_unload_sec) if standby else self._idle_unload_sec
        self._release_at = time.monotonic() + delay
        t = threading.Timer(delay, self._maybe_unload_if_idle)
        t.daemon = True
        t.start()
        self._unload_timer = t

    def _maybe_unload_if_idle(self) -> None:
        with self._lock:
            if time.monotonic() >= self._release_at - 2.0:
                self._unload_locked()

    def request_stop(self) -> None:
        """关服时立即唤醒外置识别请求，避免等待持有 _lock 的推理线程。"""
        self._stopping.set()
        worker = self._worker
        if worker is not None:
            worker.request_stop()

    def _check_running(self) -> None:
        if self._stopping.is_set():
            raise RuntimeError("语音识别服务正在关闭")

    def unload(self) -> None:
        pre_closed = self._worker
        if pre_closed is not None:
            # 先中断可能正在等待子进程回包的 transcribe()，避免停机被 180s 超时卡死
            pre_closed.close()
        with self._lock:
            self._unload_locked(skip_close=pre_closed)

    def _unload_locked(self, *, skip_close: Any = None) -> None:
        if self._unload_timer is not None:
            self._unload_timer.cancel()
            self._unload_timer = None
        if self._model is not None:
            self._model = None
            gc.collect()
            _LOGGER.info("FunASR CPU 引擎已释放内存")
        if self._worker is not None:
            self._worker_ready = False
            if self._worker is not skip_close:
                self._worker.close()
            self._worker = None

    def _ensure_loaded_locked(self) -> Any:
        if self._model is not None:
            return self._model
        base_dir = _local_models()
        if base_dir is None:
            raise RuntimeError("未检测到本地 FunASR 离线语音模型包")

        os.environ["MODELSCOPE_OFFLINE"] = "1"
        os.environ["HF_HUB_OFFLINE"] = "1"
        t0 = time.perf_counter()
        self._model = load_cpu_model(base_dir)
        self._model_dir = base_dir
        elapsed_ms = int((time.perf_counter() - t0) * 1000)
        _LOGGER.info("FunASR CPU 语音识别引擎已就绪 (zero-VRAM, dir=%s, load=%dms)", base_dir, elapsed_ms)
        return self._model

    def _ensure_worker_locked(self) -> ASRProcess:
        self._check_running()
        if self._worker is None:
            layout = _bundled_layout()
            models = resolve_asr_models_dir(layout) if layout else None
            if models is None:
                raise RuntimeError("未检测到可用的离线语音识别环境")
            self._worker = ASRProcess(layout.python_exe, models)
        self._check_running()  # Shutdown may have raced worker creation.
        return self._worker

    def prepare(self, *, standby: bool = False) -> None:
        """Load the same recognizer as the first recording, without opening a device."""
        with self._lock:
            self._check_running()
            try:
                if not self.is_ready():
                    if is_asr_dependencies_installed():
                        self._ensure_loaded_locked()
                    else:
                        self._ensure_worker_locked().prepare()
                        self._worker_ready = True
                self._check_running()
                self._schedule_idle_unload(standby=standby)
            except Exception:
                self._unload_locked()
                raise

    def transcribe_pcm(self, pcm_16k: np.ndarray, duration_ms: int) -> Dict[str, Any]:
        with self._lock:
            self._check_running()
            model = self._ensure_loaded_locked()
            try:
                return recognize(model, pcm_16k, duration_ms)
            finally:
                self._schedule_idle_unload()

    def transcribe_bytes(self, raw_bytes: bytes) -> Dict[str, Any]:
        self._check_running()
        if not is_asr_dependencies_installed():
            with self._lock:
                try:
                    result = self._ensure_worker_locked().transcribe(raw_bytes)
                    self._worker_ready = True
                    return result
                except ValueError:
                    raise
                except Exception:
                    self._unload_locked()
                    raise
                finally:
                    if self._worker is not None:
                        self._schedule_idle_unload()
        pcm, duration_ms = decode_audio_to_16k_mono(raw_bytes)
        return self.transcribe_pcm(pcm, duration_ms)
