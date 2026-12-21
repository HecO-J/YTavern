"""Bound the lifetime of a speech worker, its helpers and its pipe thread."""
from __future__ import annotations

import os
import queue
import subprocess
import threading
from pathlib import Path
from typing import Callable

from backend.core.process_tree import kill_process_tree, own_windows_tree


class VoiceWorkerProcess(subprocess.Popen):
    """Own a private process group before sending the first inference request."""

    def __init__(self, args, *, log_path: Path | Callable[[int], Path] | None = None,
                 log_barrier: tuple[bytes, threading.Event] | None = None, **kwargs):
        self._log_reader = None
        self._job = None
        self._group_stopped = False
        if log_path is not None:
            kwargs["stderr"] = subprocess.PIPE
        super().__init__(args, start_new_session=os.name != "nt", **kwargs)
        try:
            self._job = own_windows_tree(self)
            if log_path is not None:
                from backend.core.process_log import start_log_reader
                destination = log_path(self.pid) if callable(log_path) else log_path
                self._log_reader = start_log_reader(self.stderr, destination, barrier=log_barrier)
        except BaseException:
            # Startup was never handed to the I/O thread.
            if os.name == "nt" and not self._job:
                self.kill()
                self.wait()
            else:
                self.stop_tree()
            for pipe in (self.stdin, self.stdout, self.stderr):
                if pipe is not None:
                    pipe.close()
            raise

    def stop_tree(self) -> None:
        if not self._group_stopped:
            job, self._job = self._job, None
            kill_process_tree(self, job)
            self._group_stopped = True
        if self._log_reader is not None:
            self._log_reader.join(timeout=3)
            if self._log_reader.is_alive():
                raise RuntimeError("语音进程已结束，但日志线程仍未退出。")
            self._log_reader = None


def stop_voice_worker(child: subprocess.Popen, requests: queue.Queue, io: threading.Thread | None,
                      replies: queue.Queue) -> None:
    requests.put_nowait(None)
    if isinstance(child, VoiceWorkerProcess):
        child.stop_tree()
    else:
        # External workers without a private group must only be stopped by handle.
        if child.poll() is None:
            child.kill()
        child.wait(timeout=10)
    if io is not None and io is not threading.current_thread():
        if io.ident is None:
            for pipe in (child.stdin, child.stdout):
                if pipe is not None:
                    pipe.close()
        elif io.is_alive():
            io.join(timeout=2)
            if io.is_alive():
                raise RuntimeError("语音进程已结束，但通信线程仍未退出。")
    # The stopped generation will never consume a pending recording or PCM reply.
    for channel in (requests, replies):
        while True:
            try:
                channel.get_nowait()
            except queue.Empty:
                break
