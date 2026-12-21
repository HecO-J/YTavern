# -*- coding: utf-8 -*-
"""Windows keep-awake controller (keeps system awake while allowing the display to sleep)."""
from __future__ import annotations

import ctypes
import os
import queue
import threading
from typing import Any, Optional, Tuple

from backend.core.logging_setup import get_logger

ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001
# Deliberately omit ES_DISPLAY_REQUIRED (0x00000002) so the monitor sleeps normally.

_LOGGER = get_logger("remote.power")


class PowerKeepAwake:
    """Thread-safe wrapper around Win32 SetThreadExecutionState on a dedicated worker thread."""

    def __init__(self, kernel32: Any = None) -> None:
        self._kernel32 = kernel32
        self._lock = threading.RLock()
        self._queue: Optional[queue.Queue[Optional[Tuple[int, threading.Event, list[Any]]]]] = None
        self._thread: Optional[threading.Thread] = None
        self._active = False
        self._closed = False

    def _resolve_kernel32(self) -> Any:
        if self._kernel32 is not None:
            return self._kernel32
        if os.name != "nt":
            return None
        from ctypes import wintypes

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.SetThreadExecutionState.argtypes = [wintypes.DWORD]
        kernel.SetThreadExecutionState.restype = wintypes.DWORD
        self._kernel32 = kernel
        return kernel

    def _ensure_worker_unlocked(self, kernel32: Any) -> queue.Queue[Optional[Tuple[int, threading.Event, list[Any]]]]:
        if self._queue is not None and self._thread is not None and self._thread.is_alive():
            return self._queue

        q: queue.Queue[Optional[Tuple[int, threading.Event, list[Any]]]] = queue.Queue()

        def _worker() -> None:
            while True:
                item = q.get()
                if item is None:
                    break
                flags, done, box = item
                try:
                    res = kernel32.SetThreadExecutionState(flags)
                    box.append((bool(res), None))
                except Exception as exc:
                    box.append((False, exc))
                finally:
                    done.set()

        thread = threading.Thread(target=_worker, name="tavern-power-keepalive", daemon=True)
        thread.start()
        self._queue = q
        self._thread = thread
        return q

    def _invoke_unlocked(self, kernel32: Any, flags: int) -> bool:
        q = self._ensure_worker_unlocked(kernel32)
        done = threading.Event()
        box: list[Any] = []
        q.put((flags, done, box))
        if not done.wait(timeout=5.0) or not box:
            _LOGGER.warning("SetThreadExecutionState 调用超时 (flags=0x%08x)", flags)
            return False
        ok, exc = box[0]
        if exc is not None:
            _LOGGER.warning("SetThreadExecutionState 调用失败: %s", exc)
            return False
        return bool(ok)

    @property
    def active(self) -> bool:
        with self._lock:
            return self._active

    def acquire(self) -> bool:
        """Keep the system awake for network connections while letting the monitor turn off."""
        with self._lock:
            if self._closed:
                return False
            kernel32 = self._resolve_kernel32()
            if kernel32 is None:
                self._active = False
                return False
            ok = self._invoke_unlocked(kernel32, ES_CONTINUOUS | ES_SYSTEM_REQUIRED)
            self._active = bool(ok)
            return self._active

    def release(self) -> None:
        """Restore default system sleep behavior on the exact thread that acquired it."""
        with self._lock:
            if not self._active:
                return
            kernel32 = self._resolve_kernel32()
            if kernel32 is not None:
                self._invoke_unlocked(kernel32, ES_CONTINUOUS)
            self._active = False

    def close(self) -> None:
        """Release any active keep-awake state and shut down the worker thread."""
        thread: Optional[threading.Thread] = None
        with self._lock:
            if self._closed:
                return
            try:
                self.release()
            finally:
                self._closed = True
                q = self._queue
                thread = self._thread
                self._queue = None
                self._thread = None
                if q is not None:
                    q.put(None)
        if thread is not None and thread.is_alive():
            thread.join(timeout=2.0)
