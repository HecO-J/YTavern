"""Offline song worker lifecycle, GPU handoff and the line-oriented worker protocol."""
from __future__ import annotations

from contextlib import contextmanager
import json
import logging
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
from typing import Callable

from backend.core import process_tree
from backend.core.config_manager import load_user_config
from backend.services.song_job_queue import _SepJob

_LOG = logging.getLogger(__name__)
_THREAD_JOIN_SECONDS = 10.0
_STARTUP_TIMEOUT = 300.0
_JOB_IDLE_TIMEOUT = 900.0


class HandoffError(RuntimeError):
    """TTS did not grant exclusive use of the GPU."""


# The Windows venv launcher can spawn python.exe before Popen returns.
# Hold a base interpreter at the pipe until it belongs to the job so that
# both the redirector and its descendants inherit the same lifetime.
_WINDOWS_WORKER_GATE = """import os, subprocess, sys
if os.read(0, 1) == b'1':
    raise SystemExit(subprocess.call(sys.argv[1:], stdin=sys.stdin, stdout=sys.stdout,
                                     stderr=sys.stderr, creationflags=subprocess.CREATE_NO_WINDOW))
"""


def worker_engine(job: _SepJob, device: str, info: dict, linfo: dict) -> str:
    if job.stage == "dereverb":
        return "dereverb"
    if job.stage == "transcribe":
        return linfo["asr_model"]
    if job.stage == "align":
        return linfo["aligner_model"] or "Qwen3-ForcedAligner-0.6B"
    if job.engine != "auto":
        return job.engine
    if device == "cuda" and "roformer" in info["engines"]:
        return "roformer"
    return "demucs" if "demucs" in info["engines"] else "roformer"


class SongWorkerProcess:
    """One reusable model process. The manager shares its lock with cancellation and publication."""

    def __init__(self, runtime: Path):
        self.runtime = runtime
        self._lock = threading.RLock()
        self._active: _SepJob | None = None
        self._process: subprocess.Popen | None = None
        self._proc_jobs: dict[int, object] = {}
        self._pending_job_closes: list[tuple[int, object]] = []
        self._thread: threading.Thread | None = None
        self._closed = False
        self._progress = 0
        self._active_engine = ""
        self._active_detail = ""
        self._tts_pause_fn: Callable[[], bool] | None = None
        self._tts_resume_fn: Callable[[], bool | None] | None = None
        self._tts_paused = False
        self._resume_pending = False

    def bind_tts_controller(self, pause_fn: Callable[[], bool], resume_fn: Callable[[], bool | None]) -> None:
        with self._lock:
            self._tts_pause_fn = pause_fn
            self._tts_resume_fn = resume_fn

    def _release_proc_job(self, pid: int) -> bool:
        with self._lock:
            handle = self._proc_jobs.get(pid)
            if not handle:
                return False
            try:
                process_tree._close_job(handle, pid)
            except Exception as exc:
                # Keep ownership for a retry during normal worker cleanup.
                _LOG.warning("song worker job close failed pid=%s error=%s", pid, type(exc).__name__)
                return False
            del self._proc_jobs[pid]
            return True

    def _terminate_process_tree(self, proc: subprocess.Popen | None) -> None:
        if proc is None:
            return
        killed_via_job = self._release_proc_job(proc.pid)
        if proc.poll() is not None and os.name == "nt":
            return
        if not killed_via_job:
            try:
                process_tree.kill_process_tree(proc, None)
                return
            except Exception as exc:
                # Exceptions may contain a command, local path or worker output.
                _LOG.warning("song worker tree termination failed pid=%s error=%s", proc.pid, type(exc).__name__)
        try:
            proc.kill()
        except OSError as exc:
            _LOG.warning("song worker kill failed pid=%s error=%s", proc.pid, type(exc).__name__)

    def _kill_worker_locked(self) -> None:
        proc = self._process
        if proc is not None:
            self._terminate_process_tree(proc)

    def _retry_job_closes(self) -> None:
        with self._lock:
            pending, self._pending_job_closes = self._pending_job_closes, []
            for pid, handle in pending:
                try:
                    process_tree._close_job(handle, pid)
                except Exception as exc:
                    self._pending_job_closes.append((pid, handle))
                    _LOG.warning("song worker job close retry failed pid=%s error=%s", pid, type(exc).__name__)

    def _resolve_pause_tts(self, job: _SepJob) -> bool:
        if job.pause_tts_for_gpu is not None:
            return bool(job.pause_tts_for_gpu)
        try:
            return bool(load_user_config().get("singing_settings", {}).get("pause_tts_for_gpu", True))
        except Exception:
            return True

    def _maybe_pause_tts(self, want_gpu: bool, allow_pause: bool) -> None:
        if not want_gpu or not allow_pause:
            return
        if self._resume_pending:
            self._resume_tts_if_paused()
        with self._lock:
            if self._resume_pending:
                raise HandoffError("上次语音恢复尚未确认")
            if self._tts_paused:
                return
            pause_fn = self._tts_pause_fn
            if pause_fn is None or self._tts_resume_fn is None:
                raise HandoffError("无法确认语音显存已释放")
        try:
            # The runtime callback waits for the switch lock and engine retirement.
            # A timeout or an ambiguous result is never permission to use CUDA.
            paused = pause_fn() is True
        except Exception as exc:
            _LOG.warning("暂停本地语音释放显存失败 error=%s", type(exc).__name__)
            paused = False
        with self._lock:
            if paused:
                self._tts_paused = True
                return
            self._resume_pending = True
        # Let the manager retire the failed job before the synchronous reload.
        raise HandoffError("无法确认语音显存已释放")

    def _resume_tts_if_paused(self) -> None:
        with self._lock:
            if not (self._tts_paused or self._resume_pending) or self._process is not None:
                return
            self._resume_pending = True
            resume_fn = self._tts_resume_fn
        if resume_fn is not None:
            try:
                if resume_fn() is False:
                    raise RuntimeError("语音恢复尚未确认")
            except Exception as exc:
                _LOG.warning("恢复本地语音引擎失败 error=%s", type(exc).__name__)
                return
            with self._lock:
                self._tts_paused = self._resume_pending = False

    def _prepare_device(self, job: _SepJob, want_gpu: bool, choose_device: Callable[[bool], str]) -> str | None:
        if want_gpu:
            with self._lock:
                if self._closed or self._active is not job:
                    return None
                if not self._tts_paused and self._tts_pause_fn is not None:
                    self._active_detail = "正在暂停本地语音释放显存…"
            self._maybe_pause_tts(True, True)
        with self._lock:
            if self._closed or self._active is not job:
                return None
        return choose_device(False) if want_gpu else "cpu"

    @contextmanager
    def _watchdog(self, proc: subprocess.Popen, timeout: float):
        """Bound blocking pipe I/O, including a partial line or a stuck stdin write."""
        finished = threading.Event()
        expired = threading.Event()
        deadline = time.monotonic() + timeout

        def advance():
            nonlocal deadline
            deadline = time.monotonic() + timeout

        def watch():
            while not finished.wait(max(0., deadline - time.monotonic())):
                if time.monotonic() < deadline:
                    continue
                expired.set()
                self._terminate_process_tree(proc)
                # A failed OS kill must not leave the pipe blocked indefinitely.
                while not finished.wait(.5) and proc.poll() is None:
                    self._terminate_process_tree(proc)
                return

        guard = threading.Thread(target=watch, name="song-worker-watchdog", daemon=True)
        guard.start()
        try:
            yield advance
        finally:
            finished.set()
            guard.join()
            if expired.is_set():
                raise TimeoutError("离线处理进程超时") from None

    def _start_worker(self, engine: str, device: str, stage: str, asr_model: str, *,
                      python: Path, script: Path, env: dict[str, str], own_tree: Callable) -> subprocess.Popen:
        models_dir = Path(env.get("AUDIO_SEPARATOR_MODEL_DIR") or self.runtime / "models")
        if device == "cpu":
            # audio-separator can auto-select CUDA independently of our device argument.
            env = {**env, "CUDA_VISIBLE_DEVICES": "-1"}
        cmd = [str(python), "-I", "-B", "-X", "utf8", "-u", str(script), "--batch-stdio"]
        if stage in ("separate", "dereverb"):
            cmd.extend(["--device", device, "--engine", engine, "--models-dir", str(models_dir)])
        else:
            cmd.extend(["--task", stage, "--device", device, "--models-dir", str(models_dir),
                        "--asr-model", asr_model or "Qwen3-ASR-1.7B"])
        if os.name == "nt":
            cmd = [sys._base_executable, "-I", "-B", "-S", "-u", "-c", _WINDOWS_WORKER_GATE, *cmd]
        with self._lock:
            if device == "cuda" and (not self._tts_paused or self._resume_pending):
                raise HandoffError("无法确认语音显存已释放")
            self._active_engine = ""
            self._active_detail = "正在加载离线模型…"
        proc = subprocess.Popen(
            cmd,
            env=env,
            cwd=self.runtime,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            start_new_session=os.name != "nt",
        )
        try:
            # Without a Job, a surviving descendant could keep stdout open
            # after the watchdog kills the launcher. Fail with the gate shut.
            job_handle = own_tree(proc) if os.name == "nt" else None
            if os.name == "nt" and not job_handle:
                raise RuntimeError("无法接管离线处理进程树")
            with self._lock:
                if job_handle:
                    self._proc_jobs[proc.pid] = job_handle
                self._process = proc
                if self._closed or self._active is None:
                    self._terminate_process_tree(proc)
                    raise RuntimeError("提取任务已取消")
                if os.name == "nt":
                    assert proc.stdin is not None
                    proc.stdin.write("1")
                    proc.stdin.flush()
            with self._watchdog(proc, _STARTUP_TIMEOUT):
                ready_line = proc.stdout.readline() if proc.stdout else ""
            if not ready_line:
                raise RuntimeError("处理进程未能正常启动")
            ready_msg = json.loads(ready_line)
            if ready_msg.get("event") != "ready":
                raise RuntimeError(ready_msg.get("error") or "离线模型初始化失败")
            with self._lock:
                self._active_engine = str(ready_msg.get("model") or engine)
                self._active_detail = ""
            return proc
        except BaseException:
            self._finish_worker(proc)
            raise

    def _finish_worker(self, proc: subprocess.Popen | None) -> None:
        # Only the queue thread waits for exit. Manager shutdown has a bounded
        # join, and cannot start TTS or a replacement worker during retries.
        while self._close_worker(proc) is False:
            time.sleep(0.5)

    def _close_worker(self, proc: subprocess.Popen | None) -> bool:
        self._retry_job_closes()
        if proc is None:
            return True
        try:
            if proc.stdin and not proc.stdin.closed:
                proc.stdin.close()
        except OSError:
            pass
        try:
            proc.wait(timeout=2.5)
        except (OSError, subprocess.TimeoutExpired):
            self._terminate_process_tree(proc)
            try:
                proc.wait(timeout=2.0)
            except (OSError, subprocess.TimeoutExpired) as exc:
                if proc.poll() is None:
                    _LOG.warning("song worker still running, retrying termination pid=%s error=%s",
                                 proc.pid, type(exc).__name__)
                    return False
        with self._lock:
            if not self._release_proc_job(proc.pid) and proc.pid in self._proc_jobs:
                # Keep failed closes separate so PID reuse cannot overwrite them.
                self._pending_job_closes.append((proc.pid, self._proc_jobs.pop(proc.pid)))
        try:
            if proc.stdout and not proc.stdout.closed:
                proc.stdout.close()
        except OSError:
            pass
        with self._lock:
            if self._process is proc:
                self._process = None
        return True

    def _wait_for_shutdown(self, thread: threading.Thread | None) -> None:
        self._retry_job_closes()
        if thread is threading.current_thread():
            return
        if thread:
            thread.join(timeout=_THREAD_JOIN_SECONDS)
            if thread.is_alive():
                # The worker still owns the GPU. Its finally block will resume TTS.
                _LOG.warning("song worker shutdown timed out after %.1fs", _THREAD_JOIN_SECONDS)
                return
        self._retry_job_closes()
        self._resume_tts_if_paused()

    def _request(self, proc: subprocess.Popen, payload: dict, *, failure: str, eof: str) -> dict:
        with self._watchdog(proc, _JOB_IDLE_TIMEOUT) as advance:
            return self._exchange(proc, payload, failure, eof, advance)

    def _exchange(self, proc, payload, failure, eof, advance):
        assert proc.stdin is not None and proc.stdout is not None
        proc.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
        proc.stdin.flush()
        best_percent = best_blocks = 0
        for raw_line in proc.stdout:
            line = raw_line.strip()
            if not line:
                continue
            msg = json.loads(line)
            if msg.get("id") not in (None, payload["id"]):
                continue
            event = msg.get("event")
            if event == "progress":
                percent = min(100, int(msg.get("progress", 0)))
                blocks = int(msg.get("processed_blocks", 0))
                # Many completed blocks can round to the same percentage.
                # Duplicates and regressions are not evidence of progress.
                if percent > best_percent or blocks > best_blocks:
                    best_percent = max(best_percent, percent)
                    best_blocks = max(best_blocks, blocks)
                    advance()
                    with self._lock:
                        self._progress = min(99, best_percent)
            elif event == "done":
                return msg
            elif event == "error":
                raise RuntimeError(str(msg.get("error") or failure))
        raise RuntimeError(eof)

    def _run_one_job(self, proc: subprocess.Popen, job: _SepJob, source: Path, vocals_out: Path, inst_out: Path | None) -> str:
        payload: dict[str, object] = {
            "id": job.song,
            "source": str(source),
            "vocals_out": str(vocals_out),
            "instrumental_out": str(inst_out) if inst_out is not None else None,
        }
        msg = self._request(proc, payload, failure="处理失败", eof="处理进程意外提前结束")
        if not vocals_out.is_file() or (inst_out is not None and not inst_out.is_file()):
            raise RuntimeError("分离进程未完整产生音频文件")
        return str(msg.get("model") or self._active_engine or "separated")

    def _run_one_lyrics_job(
        self,
        proc: subprocess.Popen,
        job: _SepJob,
        source: Path,
        duration_s: float,
        meta_lines: list[dict],
        sung_lines: list[dict],
    ) -> str:
        payload = {
            "id": job.song,
            "source": str(source),
            "duration_s": duration_s,
            "meta_lines": meta_lines,
            "sung_lines": sung_lines,
        }
        msg = self._request(proc, payload, failure="歌词任务失败", eof="歌词进程意外提前结束")
        lrc_text = str(msg.get("lrc") or "")
        if not lrc_text.strip():
            raise RuntimeError("未生成有效歌词内容")
        return lrc_text
