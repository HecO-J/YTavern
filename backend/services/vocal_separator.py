"""Unified stage-batched offline worker queue for separation, AI lyrics transcription, and word-level alignment."""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import json
import logging
import os
from pathlib import Path
import signal
import subprocess
import tempfile
import threading
from typing import Callable

from backend.core.config_manager import load_user_config
from backend.core.performance import _gpu_readings
from backend.services import song_store
from backend.services.demucs_installer import _own_windows_tree
from tools.songs.prepare_demucs import RUNTIME, ROOT, python_exe, read_runtime_manifest, worker_env
from tools.songs.prepare_lyrics import read_lyrics_runtime

SEPARATE_SCRIPT = ROOT / "tools/songs/separate_vocals.py"
LYRICS_SCRIPT = ROOT / "tools/songs/lyrics_worker.py"
_LOG = logging.getLogger(__name__)


@dataclass
class _SepJob:
    character: str
    song: str
    stage: str = "separate"  # "separate" | "dereverb" | "transcribe" | "align"
    engine: str = "auto"
    prefer_cpu: bool = False
    overwrite: bool = False
    protect_manual: bool = True
    pause_tts_for_gpu: bool | None = None
    audio_source: str = "auto"  # "auto" | "vocal" | "full"


def choose_separation_device(prefer_cpu: bool, *, min_free_mb: int = 3200) -> str:
    if not prefer_cpu:
        readings = _gpu_readings()
        if readings and (memory := readings[0]["memory"]):
            if memory["total_bytes"] - memory["used_bytes"] >= min_free_mb * 1024 * 1024:
                return "cuda"
    return "cpu"


class VocalSeparationManager:
    def __init__(self, runtime: Path = RUNTIME):
        self.runtime = runtime
        self._lock = threading.RLock()
        self._queue: deque[_SepJob] = deque()
        self._active: _SepJob | None = None
        self._process: subprocess.Popen | None = None
        self._proc_jobs: dict[int, object] = {}
        self._proc_stderr: dict[int, deque[str]] = {}
        self._thread: threading.Thread | None = None
        self._closed = False
        self._errors: dict[str, str] = {}
        self._progress = 0
        self._active_engine = ""
        self._active_detail = ""
        self._batch_total: dict[str, int] = {}
        self._batch_completed: dict[str, int] = {}
        self._tts_pause_fn: Callable[[], bool] | None = None
        self._tts_resume_fn: Callable[[], None] | None = None
        self._tts_paused = False

    def bind_tts_controller(self, pause_fn: Callable[[], bool], resume_fn: Callable[[], None]) -> None:
        with self._lock:
            self._tts_pause_fn = pause_fn
            self._tts_resume_fn = resume_fn

    def installed(self) -> bool:
        return bool(read_runtime_manifest(self.runtime)["installed"])

    def dereverb_installed(self) -> bool:
        return bool(read_runtime_manifest(self.runtime).get("dereverb_installed", False))

    def lyrics_installed(self) -> bool:
        return bool(read_lyrics_runtime(self.runtime)["installed"])

    def runtime_device(self) -> str | None:
        return read_runtime_manifest(self.runtime)["device"]

    def get_status(self, character: str) -> dict:
        with self._lock:
            # Self-heal: if jobs sit in queue without a live worker thread, wake the worker immediately.
            if not self._closed and self._queue and (self._thread is None or not self._thread.is_alive()):
                self._ensure_thread()
            info = read_runtime_manifest(self.runtime)
            linfo = read_lyrics_runtime(self.runtime)
            active = self._active and self._active.character == character
            queued = [job.song for job in self._queue if job.character == character]
            has_work = bool(active or queued)
            if not has_work:
                self._batch_total.pop(character, None)
                self._batch_completed.pop(character, None)
            return {
                "runtime_installed": bool(info["installed"]),
                "runtime_device": info["device"],
                "engines": list(info["engines"]),
                "upgrade_available": bool(info["upgrade_available"]),
                "dereverb_installed": bool(info.get("dereverb_installed", False)),
                "lyrics_installed": bool(linfo["installed"]),
                "asr_model": linfo["asr_model"],
                "aligner_model": linfo["aligner_model"],
                "active_song_id": self._active.song if active else "",
                "active_stage": self._active.stage if active else "",
                "active_engine": self._active_engine if active else "",
                "active_detail": self._active_detail if active else "",
                "progress": self._progress if active else 0,
                "queue": queued,
                "batch_total": self._batch_total.get(character, 0) if has_work else 0,
                "batch_completed": self._batch_completed.get(character, 0) if has_work else 0,
                "tts_paused_for_gpu": self._tts_paused,
                "error": self._errors.get(character, ""),
            }

    def _is_queued_or_active(self, character: str, song: str, stage: str | None = None) -> bool:
        if self._active and self._active.character == character and self._active.song == song:
            if stage is None or self._active.stage == stage:
                return True
        return any(
            j.character == character and j.song == song and (stage is None or j.stage == stage)
            for j in self._queue
        )

    def _should_enqueue_separate(self, entry: dict, *, overwrite: bool, protect_manual: bool) -> bool:
        if entry["kind"] != "song":
            return False
        if entry["vocal_audio"] and not overwrite:
            return False
        if entry.get("vocal_source") == "manual" and protect_manual:
            return False
        return True

    def enqueue(
        self,
        character_id: str,
        song_id: str,
        prefer_cpu: bool = False,
        *,
        engine: str = "auto",
        overwrite: bool = False,
        protect_manual: bool = True,
        pause_tts_for_gpu: bool | None = None,
    ) -> dict:
        entry = song_store.get_song(character_id, song_id)
        if entry["kind"] != "song":
            raise ValueError("哼唱片段无需分离人声")
        if not self.installed():
            raise ValueError("请先在歌本中安装人声分离组件（或运行 python tools/songs/prepare_demucs.py）")
        if engine not in ("auto", "roformer", "demucs"):
            raise ValueError("不支持的分离引擎")
        with self._lock:
            if self._closed:
                raise ValueError("酒馆正在关闭")
            if self._is_queued_or_active(character_id, song_id, "separate"):
                self._ensure_thread()
                return self.get_status(character_id)
            if not self._should_enqueue_separate(entry, overwrite=overwrite, protect_manual=protect_manual):
                return self.get_status(character_id)
            self._errors.pop(character_id, None)
            self._queue.append(
                _SepJob(
                    character=character_id,
                    song=song_id,
                    stage="separate",
                    engine=engine,
                    prefer_cpu=prefer_cpu,
                    overwrite=overwrite,
                    protect_manual=protect_manual,
                    pause_tts_for_gpu=pause_tts_for_gpu,
                )
            )
            self._batch_total[character_id] = self._batch_total.get(character_id, 0) + 1
            self._ensure_thread()
            return self.get_status(character_id)

    def enqueue_dereverb(
        self,
        character_id: str,
        song_id: str,
        *,
        prefer_cpu: bool = False,
        overwrite: bool = False,
        pause_tts_for_gpu: bool | None = None,
    ) -> dict:
        entry = song_store.get_song(character_id, song_id)
        if not entry.get("vocal_audio"):
            raise ValueError("这首歌还没有纯人声轨，请先提取或导入纯人声")
        if not self.dereverb_installed():
            raise ValueError("清唱去混响模型尚未安装，请先在演唱曲库中一键安装")
        with self._lock:
            if self._closed:
                raise ValueError("酒馆正在关闭")
            if self._is_queued_or_active(character_id, song_id, "dereverb"):
                self._ensure_thread()
                return self.get_status(character_id)
            if entry.get("vocal_dereverbed") and not overwrite:
                return self.get_status(character_id)
            self._errors.pop(character_id, None)
            self._queue.append(
                _SepJob(
                    character=character_id,
                    song=song_id,
                    stage="dereverb",
                    engine="dereverb",
                    prefer_cpu=prefer_cpu,
                    overwrite=overwrite,
                    pause_tts_for_gpu=pause_tts_for_gpu,
                )
            )
            self._batch_total[character_id] = self._batch_total.get(character_id, 0) + 1
            self._ensure_thread()
            return self.get_status(character_id)

    def enqueue_batch_dereverb(
        self,
        character_id: str,
        song_ids: list[str],
        *,
        prefer_cpu: bool = False,
        overwrite: bool = False,
        pause_tts_for_gpu: bool | None = None,
    ) -> dict:
        if not self.dereverb_installed():
            raise ValueError("清唱去混响模型尚未安装，请先在演唱曲库中一键安装")
        songs_by_id = {row["id"]: row for row in song_store.list_songs(character_id)}
        queued_count = 0
        skipped_count = 0
        with self._lock:
            if self._closed:
                raise ValueError("酒馆正在关闭")
            self._errors.pop(character_id, None)
            for sid in song_ids:
                entry = songs_by_id.get(sid)
                if not entry or not entry.get("vocal_audio") or self._is_queued_or_active(character_id, sid, "dereverb"):
                    skipped_count += 1
                    continue
                if entry.get("vocal_dereverbed") and not overwrite:
                    skipped_count += 1
                    continue
                self._queue.append(
                    _SepJob(
                        character=character_id,
                        song=sid,
                        stage="dereverb",
                        engine="dereverb",
                        prefer_cpu=prefer_cpu,
                        overwrite=overwrite,
                        pause_tts_for_gpu=pause_tts_for_gpu,
                    )
                )
                queued_count += 1
            if queued_count:
                self._batch_total[character_id] = self._batch_total.get(character_id, 0) + queued_count
                self._ensure_thread()
            status = self.get_status(character_id)
        return {"queued": queued_count, "skipped": skipped_count, "status": status}

    def enqueue_lyrics(
        self,
        character_id: str,
        song_id: str,
        stage: str,
        *,
        prefer_cpu: bool = False,
        pause_tts_for_gpu: bool | None = None,
        chain_align: bool = True,
        audio_source: str = "auto",
    ) -> dict:
        if stage not in ("transcribe", "align"):
            raise ValueError("不支持的歌词处理阶段")
        if audio_source not in ("auto", "vocal", "full"):
            audio_source = "auto"
        song_store.get_song(character_id, song_id)
        if not self.lyrics_installed():
            raise ValueError("请先在演唱曲库中安装歌词生成与字字对轴组件")
        if stage == "align":
            raw_text = song_store.read_raw_lyrics(character_id, song_id)
            _meta, sung = song_store.extract_alignment_lines(raw_text)
            if not sung:
                raise ValueError("这首歌还没有可用于对轴的歌词文本，请先导入、粘贴或生成歌词")
        with self._lock:
            if self._closed:
                raise ValueError("酒馆正在关闭")
            self._errors.pop(character_id, None)
            added = 0
            if not self._is_queued_or_active(character_id, song_id, stage):
                self._queue.append(
                    _SepJob(
                        character=character_id,
                        song=song_id,
                        stage=stage,
                        prefer_cpu=prefer_cpu,
                        pause_tts_for_gpu=pause_tts_for_gpu,
                        audio_source=audio_source,
                    )
                )
                added += 1
            if stage == "transcribe" and chain_align and not self._is_queued_or_active(character_id, song_id, "align"):
                self._queue.append(
                    _SepJob(
                        character=character_id,
                        song=song_id,
                        stage="align",
                        prefer_cpu=prefer_cpu,
                        pause_tts_for_gpu=pause_tts_for_gpu,
                        audio_source=audio_source,
                    )
                )
                added += 1
            if added:
                self._batch_total[character_id] = self._batch_total.get(character_id, 0) + added
                self._ensure_thread()
            elif self._queue:
                self._ensure_thread()
            return self.get_status(character_id)

    def enqueue_batch(
        self,
        character_id: str,
        song_ids: list[str],
        *,
        engine: str = "auto",
        prefer_cpu: bool = False,
        overwrite: bool = False,
        protect_manual: bool = True,
        pause_tts_for_gpu: bool | None = None,
    ) -> dict:
        if not self.installed():
            raise ValueError("请先在歌本中安装人声分离组件（或运行 python tools/songs/prepare_demucs.py）")
        if engine not in ("auto", "roformer", "demucs"):
            raise ValueError("不支持的分离引擎")
        songs_by_id = {row["id"]: row for row in song_store.list_songs(character_id)}
        queued_count = 0
        skipped_count = 0
        with self._lock:
            if self._closed:
                raise ValueError("酒馆正在关闭")
            self._errors.pop(character_id, None)
            for sid in song_ids:
                entry = songs_by_id.get(sid)
                if not entry or self._is_queued_or_active(character_id, sid, "separate"):
                    skipped_count += 1
                    continue
                if not self._should_enqueue_separate(entry, overwrite=overwrite, protect_manual=protect_manual):
                    skipped_count += 1
                    continue
                self._queue.append(
                    _SepJob(
                        character=character_id,
                        song=sid,
                        stage="separate",
                        engine=engine,
                        prefer_cpu=prefer_cpu,
                        overwrite=overwrite,
                        protect_manual=protect_manual,
                        pause_tts_for_gpu=pause_tts_for_gpu,
                    )
                )
                queued_count += 1
            if queued_count:
                self._batch_total[character_id] = self._batch_total.get(character_id, 0) + queued_count
                self._ensure_thread()
            status = self.get_status(character_id)
        return {"queued": queued_count, "skipped": skipped_count, "status": status}

    def enqueue_batch_lyrics(
        self,
        character_id: str,
        song_ids: list[str],
        action: str,
        *,
        engine: str = "auto",
        prefer_cpu: bool = False,
        overwrite: bool = False,
        protect_manual: bool = True,
        pause_tts_for_gpu: bool | None = None,
    ) -> dict:
        if action not in ("transcribe", "align", "pipeline"):
            raise ValueError("不支持的歌词批量操作")
        if not self.lyrics_installed():
            raise ValueError("请先在歌本中安装歌词生成与字字对轴组件")
        if action == "pipeline" and not self.installed():
            raise ValueError("一键全流程需要同时安装人声分离与歌词对轴组件")
        songs_by_id = {row["id"]: row for row in song_store.list_songs(character_id)}
        sep_jobs: list[_SepJob] = []
        asr_jobs: list[_SepJob] = []
        align_jobs: list[_SepJob] = []
        skipped_count = 0

        with self._lock:
            if self._closed:
                raise ValueError("酒馆正在关闭")
            self._errors.pop(character_id, None)
            for sid in song_ids:
                entry = songs_by_id.get(sid)
                if not entry:
                    skipped_count += 1
                    continue
                has_raw = bool(entry.get("lrc_file") or song_store.read_raw_lyrics(character_id, sid).strip())
                if action == "transcribe":
                    if has_raw and not overwrite:
                        skipped_count += 1
                        continue
                    if not self._is_queued_or_active(character_id, sid, "transcribe"):
                        asr_jobs.append(_SepJob(character_id, sid, "transcribe", prefer_cpu=prefer_cpu, pause_tts_for_gpu=pause_tts_for_gpu))
                    if not self._is_queued_or_active(character_id, sid, "align"):
                        align_jobs.append(_SepJob(character_id, sid, "align", prefer_cpu=prefer_cpu, pause_tts_for_gpu=pause_tts_for_gpu))
                elif action == "align":
                    if not has_raw:
                        skipped_count += 1
                        continue
                    if not self._is_queued_or_active(character_id, sid, "align"):
                        align_jobs.append(_SepJob(character_id, sid, "align", prefer_cpu=prefer_cpu, pause_tts_for_gpu=pause_tts_for_gpu))
                elif action == "pipeline":
                    song_added = False
                    if self._should_enqueue_separate(entry, overwrite=overwrite, protect_manual=protect_manual) and not self._is_queued_or_active(character_id, sid, "separate"):
                        sep_jobs.append(_SepJob(
                            character_id, sid, "separate", engine=engine, prefer_cpu=prefer_cpu,
                            overwrite=overwrite, protect_manual=protect_manual, pause_tts_for_gpu=pause_tts_for_gpu,
                        ))
                        song_added = True
                    will_have_lyrics = has_raw
                    if not has_raw and not self._is_queued_or_active(character_id, sid, "transcribe"):
                        asr_jobs.append(_SepJob(character_id, sid, "transcribe", prefer_cpu=prefer_cpu, pause_tts_for_gpu=pause_tts_for_gpu))
                        will_have_lyrics = True
                        song_added = True
                    if will_have_lyrics and (entry.get("lyrics_mode") != "word" or overwrite or not has_raw) and not self._is_queued_or_active(character_id, sid, "align"):
                        align_jobs.append(_SepJob(character_id, sid, "align", prefer_cpu=prefer_cpu, pause_tts_for_gpu=pause_tts_for_gpu))
                        song_added = True
                    if not song_added:
                        skipped_count += 1

            # Stage-batched order: all separate -> all transcribe -> all align (minimizes GPU model reloads).
            all_new = [*sep_jobs, *asr_jobs, *align_jobs]
            for job in all_new:
                self._queue.append(job)
            if all_new:
                self._batch_total[character_id] = self._batch_total.get(character_id, 0) + len(all_new)
                self._ensure_thread()
            status = self.get_status(character_id)
        return {"queued": len(all_new), "skipped": skipped_count, "status": status}

    def _ensure_thread(self) -> None:
        if self._thread is None or not self._thread.is_alive():
            self._thread = threading.Thread(target=self._run, name="vocal-separation", daemon=True)
            self._thread.start()

    def _release_proc_job(self, pid: int) -> bool:
        with self._lock:
            job_handle = self._proc_jobs.pop(pid, None)
        if job_handle:
            try:
                import ctypes
                ctypes.windll.kernel32.CloseHandle(job_handle)
                return True
            except Exception:
                pass
        return False

    def _terminate_process_tree(self, proc: subprocess.Popen | None) -> None:
        if proc is None:
            return
        killed_via_job = self._release_proc_job(proc.pid)
        if proc.poll() is None:
            if os.name == "nt":
                if not killed_via_job:
                    try:
                        subprocess.run(
                            ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                            timeout=4.0,
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                        )
                    except Exception:
                        pass
                try:
                    proc.kill()
                except OSError:
                    pass
            else:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError, OSError):
                    try:
                        proc.kill()
                    except OSError:
                        pass

    def _kill_worker_locked(self) -> None:
        proc = self._process
        if proc is not None:
            self._terminate_process_tree(proc)

    def _drain_stderr(self, stream, tail: deque[str]) -> None:
        try:
            for line in stream:
                text = line.strip()
                if text:
                    tail.append(text)
        except Exception:
            pass
        finally:
            try:
                stream.close()
            except Exception:
                pass

    def _stderr_summary(self, proc: subprocess.Popen | None) -> str:
        if proc is None:
            return ""
        with self._lock:
            tail = self._proc_stderr.get(proc.pid)
            return "\n".join(tail) if tail else ""

    def cancel_song(self, character: str, song: str) -> None:
        with self._lock:
            before = len(self._queue)
            self._queue = deque(j for j in self._queue if not (j.character == character and j.song == song))
            removed = before - len(self._queue)
            cancelled_active = bool(self._active and self._active.character == character and self._active.song == song)
            if cancelled_active:
                self._active = None
                self._kill_worker_locked()
            total_removed = removed + (1 if cancelled_active else 0)
            if total_removed and character in self._batch_total:
                self._batch_total[character] = max(
                    self._batch_completed.get(character, 0),
                    self._batch_total[character] - total_removed,
                )

    def cancel_all(self, character: str) -> None:
        with self._lock:
            self._queue = deque(j for j in self._queue if j.character != character)
            if self._active and self._active.character == character:
                self._active = None
                self._kill_worker_locked()
            self._batch_total.pop(character, None)
            self._batch_completed.pop(character, None)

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
        with self._lock:
            if self._tts_paused or self._tts_pause_fn is None:
                return
            pause_fn = self._tts_pause_fn
        try:
            paused = bool(pause_fn())
        except Exception:
            _LOG.warning("暂停本地语音释放显存失败，将按当前可用显存继续", exc_info=True)
            paused = False
        if paused:
            with self._lock:
                self._tts_paused = True

    def _resume_tts_if_paused(self) -> None:
        with self._lock:
            if not self._tts_paused:
                return
            self._tts_paused = False
            resume_fn = self._tts_resume_fn
        if resume_fn is not None:
            try:
                resume_fn()
            except Exception:
                _LOG.warning("恢复本地语音引擎失败", exc_info=True)

    def _spawn_worker(self, engine: str, device: str, *, stage: str = "separate", asr_model: str = "") -> subprocess.Popen:
        env = worker_env(self.runtime)
        models_dir = self.runtime / "models"
        if stage in ("separate", "dereverb"):
            cmd = [
                str(python_exe(self.runtime)), "-I", "-B", "-X", "utf8", "-u", str(SEPARATE_SCRIPT),
                "--batch-stdio", "--device", device, "--engine", engine, "--models-dir", str(models_dir),
            ]
        else:
            cmd = [
                str(python_exe(self.runtime)), "-I", "-B", "-X", "utf8", "-u", str(LYRICS_SCRIPT),
                "--batch-stdio", "--task", stage, "--device", device, "--models-dir", str(models_dir),
                "--asr-model", asr_model or "Qwen3-ASR-1.7B",
            ]
        with self._lock:
            self._active_detail = "正在加载离线模型…"
        proc = subprocess.Popen(
            cmd,
            env=env,
            cwd=self.runtime,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            start_new_session=os.name != "nt",
        )
        job_handle = None
        if os.name == "nt":
            try:
                job_handle = _own_windows_tree(proc)
            except OSError:
                job_handle = None
        stderr_tail: deque[str] = deque(maxlen=25)
        with self._lock:
            if job_handle:
                self._proc_jobs[proc.pid] = job_handle
            self._proc_stderr[proc.pid] = stderr_tail
            if self._closed or self._active is None:
                self._terminate_process_tree(proc)
                raise RuntimeError("提取任务已取消")
            self._process = proc
        if proc.stderr is not None:
            threading.Thread(
                target=self._drain_stderr,
                args=(proc.stderr, stderr_tail),
                name=f"song-worker-stderr-{proc.pid}",
                daemon=True,
            ).start()
        try:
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
            self._close_worker(proc)
            raise

    def _close_worker(self, proc: subprocess.Popen | None) -> None:
        if proc is None:
            return
        try:
            if proc.stdin and not proc.stdin.closed:
                proc.stdin.close()
        except OSError:
            pass
        try:
            proc.wait(timeout=2.5)
        except subprocess.TimeoutExpired:
            self._terminate_process_tree(proc)
            try:
                proc.wait(timeout=2.0)
            except (OSError, subprocess.TimeoutExpired):
                pass
        else:
            self._release_proc_job(proc.pid)
        try:
            if proc.stdout and not proc.stdout.closed:
                proc.stdout.close()
        except OSError:
            pass
        with self._lock:
            self._proc_stderr.pop(proc.pid, None)
            if self._process is proc:
                self._process = None

    def _run(self) -> None:
        proc: subprocess.Popen | None = None
        proc_key: tuple[str, str, str] | None = None
        try:
            while True:
                with self._lock:
                    if self._closed:
                        self._active = None
                        self._active_engine = ""
                        self._active_detail = ""
                        self._progress = 0
                        return
                    if not self._queue:
                        self._active = None
                        self._active_engine = ""
                        self._active_detail = ""
                        self._progress = 0
                        need_teardown = proc is not None or self._tts_paused
                        if not need_teardown:
                            return
                        job = None
                    else:
                        job = self._queue.popleft()
                        self._active = job
                        self._active_detail = "正在准备任务…"
                        self._progress = 0

                if job is None:
                    # Tear down idle worker first; if new work arrived while closing, continue immediately without reloading TTS!
                    if proc is not None:
                        self._close_worker(proc)
                        proc = None
                        proc_key = None
                    with self._lock:
                        if not self._closed and self._queue:
                            continue
                    # Resume TTS outside lock; re-check queue afterward so tasks enqueued during the 10-25s reload are never orphaned!
                    self._resume_tts_if_paused()
                    with self._lock:
                        if not self._closed and self._queue:
                            continue
                        return

                info = read_runtime_manifest(self.runtime)
                linfo = read_lyrics_runtime(self.runtime)
                runtime_has_cuda = (info["device"] == "cuda") or (linfo["device"] == "cuda")
                want_gpu = (not job.prefer_cpu) and runtime_has_cuda
                allow_pause = self._resolve_pause_tts(job)
                if want_gpu and allow_pause:
                    with self._lock:
                        if not self._tts_paused and self._tts_pause_fn is not None:
                            self._active_detail = "正在暂停本地语音释放显存…"
                    self._maybe_pause_tts(True, True)
                with self._lock:
                    if self._closed or self._active is None:
                        continue
                device = choose_separation_device(not want_gpu)

                if job.stage == "separate":
                    engine = job.engine
                    if engine == "auto":
                        if device == "cuda" and "roformer" in info["engines"]:
                            engine = "roformer"
                        elif "demucs" in info["engines"]:
                            engine = "demucs"
                        else:
                            engine = "roformer"
                    desired_key = ("separate", engine, device)
                elif job.stage == "dereverb":
                    engine = "dereverb"
                    desired_key = ("dereverb", engine, device)
                else:
                    engine = linfo["asr_model"] if job.stage == "transcribe" else (linfo["aligner_model"] or "Qwen3-ForcedAligner-0.6B")
                    desired_key = (job.stage, engine, device)

                if proc is not None and (proc.poll() is not None or proc_key != desired_key):
                    self._close_worker(proc)
                    proc = None
                    proc_key = None

                try:
                    if proc is None:
                        if job.stage in ("separate", "dereverb"):
                            proc = self._spawn_worker(engine, device, stage=job.stage)
                        else:
                            proc = self._spawn_worker(engine, device, stage=job.stage, asr_model=linfo["asr_model"])
                        proc_key = desired_key
                    with self._lock:
                        self._active_detail = ""

                    if job.stage == "separate":
                        work = self.runtime / "tmp"
                        work.mkdir(parents=True, exist_ok=True)
                        with tempfile.TemporaryDirectory(dir=work) as temp:
                            vocals_out = Path(temp) / "vocals.flac"
                            inst_out = Path(temp) / "instrumental.flac"
                            with song_store.stream_audio(job.character, job.song, "full") as source:
                                model_used = self._run_one_job(proc, job, source, vocals_out, inst_out)
                            clip = load_user_config()["singing_settings"]["default_clip_seconds"]
                            with vocals_out.open("rb") as v_stream, inst_out.open("rb") as i_stream:
                                song_store.install_separated_tracks(
                                    job.character,
                                    job.song,
                                    vocals_out.name,
                                    v_stream,
                                    inst_out.name,
                                    i_stream,
                                    clip,
                                    separator_model=model_used,
                                    overwrite=job.overwrite,
                                    protect_manual=job.protect_manual,
                                )
                        self._rebuild_mouth_safe(job.character, job.song)
                    elif job.stage == "dereverb":
                        work = self.runtime / "tmp"
                        work.mkdir(parents=True, exist_ok=True)
                        with tempfile.TemporaryDirectory(dir=work) as temp:
                            dry_out = Path(temp) / "vocals_dry.flac"
                            with song_store.stream_audio(job.character, job.song, "vocal_raw") as source:
                                self._run_one_job(proc, job, source, dry_out, None)
                            with dry_out.open("rb") as d_stream:
                                song_store.install_dereverbed_vocal(job.character, job.song, dry_out.name, d_stream)
                        self._rebuild_mouth_safe(job.character, job.song)
                    else:
                        entry = song_store.get_song(job.character, job.song)
                        if job.audio_source == "full":
                            audio_track = "full"
                        else:
                            audio_track = "vocal" if entry.get("vocal_audio") else "full"
                        vocal_offset_s = (
                            float(entry.get("vocal_offset_ms") or 0) / 1000.0
                            if audio_track == "vocal" and entry.get("vocal_source") == "manual"
                            else 0.0
                        )
                        duration_s = float(entry.get("vocal_duration_s") or entry["duration_s"]) if audio_track == "vocal" else float(entry["duration_s"])
                        meta_lines: list[dict] = []
                        sung_lines: list[dict] = []
                        if job.stage == "align":
                            raw_text = song_store.read_raw_lyrics(job.character, job.song)
                            meta_lines, sung_lines = song_store.extract_alignment_lines(raw_text)
                            if not sung_lines:
                                raise ValueError("没有可用于对轴的歌词行")
                            if vocal_offset_s:
                                sung_lines = [
                                    {**ln, "time_s": round(max(0.0, float(ln["time_s"]) + vocal_offset_s), 3)}
                                    if ln.get("time_s") is not None else dict(ln)
                                    for ln in sung_lines
                                ]
                        with song_store.stream_audio(job.character, job.song, audio_track) as source:
                            lrc_text = self._run_one_lyrics_job(proc, job, source, duration_s, meta_lines, sung_lines)
                        if vocal_offset_s:
                            shifted_lines = song_store.parse_lrc(lrc_text)
                            for ln in shifted_lines:
                                ln["time_s"] = round(max(0.0, float(ln["time_s"]) - vocal_offset_s), 3)
                                if ln.get("words"):
                                    for w in ln["words"]:
                                        w["start_s"] = round(max(0.0, float(w["start_s"]) - vocal_offset_s), 3)
                                        w["end_s"] = round(max(w["start_s"], float(w["end_s"]) - vocal_offset_s), 3)
                                    ln["end_s"] = ln["words"][-1]["end_s"]
                            if shifted_lines:
                                lrc_text = song_store.format_enhanced_lrc(shifted_lines)
                        src_tag = "asr" if job.stage == "transcribe" else "aligned"
                        song_store.set_lyrics(job.character, job.song, lrc_text.encode("utf-8"), source=src_tag, backup=True)
                        self._rebuild_mouth_safe(job.character, job.song)

                    with self._lock:
                        self._batch_completed[job.character] = self._batch_completed.get(job.character, 0) + 1
                except Exception as exc:
                    stderr_info = self._stderr_summary(proc)
                    if proc is not None and proc.poll() is not None:
                        self._close_worker(proc)
                        proc = None
                        proc_key = None
                    with self._lock:
                        cancelled = self._closed or self._active is None
                    if cancelled:
                        continue
                    _LOG.warning(
                        "曲库后台任务失败 stage=%s song=%s: %s%s",
                        job.stage,
                        job.song,
                        exc,
                        f"\n{stderr_info}" if stderr_info else "",
                        exc_info=True,
                    )
                    if job.stage == "transcribe":
                        # Drop any chained align job for the same song so it won't fail again and overwrite the error.
                        with self._lock:
                            before = len(self._queue)
                            self._queue = deque(
                                j for j in self._queue
                                if not (j.character == job.character and j.song == job.song and j.stage == "align")
                            )
                            dropped = before - len(self._queue)
                            if dropped and job.character in self._batch_total:
                                self._batch_total[job.character] = max(
                                    self._batch_completed.get(job.character, 0),
                                    self._batch_total[job.character] - dropped,
                                )
                    detail = str(exc).strip().splitlines()[0][:120] if str(exc).strip() else ""
                    if job.stage == "separate":
                        try:
                            if not song_store.mark_separation_failed(job.character, job.song):
                                continue
                        except FileNotFoundError:
                            continue
                        except (OSError, ValueError):
                            pass
                        err_msg = f"提取人声失败：{detail}" if detail else "提取人声失败，请检查分离组件和音频文件后重试。"
                    elif job.stage == "dereverb":
                        err_msg = f"清唱去混响失败：{detail}" if detail else "清唱去混响失败，请检查去混响模型与人声音轨后重试。"
                    else:
                        err_msg = f"歌词生成或字字对轴失败：{detail}" if detail else "歌词生成或字字对轴失败，请检查歌词组件和音频文件后重试。"
                    with self._lock:
                        self._errors[job.character] = err_msg
        finally:
            self._close_worker(proc)
            self._resume_tts_if_paused()
            with self._lock:
                self._active = None
                self._active_engine = ""
                self._active_detail = ""
                self._progress = 0
                if self._thread is threading.current_thread():
                    self._thread = None
                if not self._closed and self._queue:
                    self._ensure_thread()

    def _rebuild_mouth_safe(self, character: str, song: str) -> None:
        try:
            from backend.avatar.song_mouth import ensure_mouth_cache
            ensure_mouth_cache(character, song, "vocal")
        except Exception:
            _LOG.debug("口型缓存预计算跳过: %s/%s", character, song)

    def _run_one_job(self, proc: subprocess.Popen, job: _SepJob, source: Path, vocals_out: Path, inst_out: Path | None) -> str:
        assert proc.stdin is not None and proc.stdout is not None
        payload: dict[str, object] = {
            "id": job.song,
            "source": str(source),
            "vocals_out": str(vocals_out),
            "instrumental_out": str(inst_out) if inst_out is not None else None,
        }
        proc.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
        proc.stdin.flush()
        for raw_line in proc.stdout:
            line = raw_line.strip()
            if not line:
                continue
            msg = json.loads(line)
            event = msg.get("event")
            if event == "progress":
                with self._lock:
                    self._progress = min(99, max(0, int(msg.get("progress", 0))))
            elif event == "done":
                if not vocals_out.is_file() or (inst_out is not None and not inst_out.is_file()):
                    raise RuntimeError("分离进程未完整产生音频文件")
                return str(msg.get("model") or self._active_engine or "separated")
            elif event == "error":
                raise RuntimeError(str(msg.get("error") or "处理失败"))
        raise RuntimeError("处理进程意外提前结束")

    def _run_one_lyrics_job(
        self,
        proc: subprocess.Popen,
        job: _SepJob,
        source: Path,
        duration_s: float,
        meta_lines: list[dict],
        sung_lines: list[dict],
    ) -> str:
        assert proc.stdin is not None and proc.stdout is not None
        payload = {
            "id": job.song,
            "source": str(source),
            "duration_s": duration_s,
            "meta_lines": meta_lines,
            "sung_lines": sung_lines,
        }
        proc.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
        proc.stdin.flush()
        for raw_line in proc.stdout:
            line = raw_line.strip()
            if not line:
                continue
            msg = json.loads(line)
            event = msg.get("event")
            if event == "progress":
                with self._lock:
                    self._progress = min(99, max(0, int(msg.get("progress", 0))))
            elif event == "done":
                lrc_text = str(msg.get("lrc") or "")
                if not lrc_text.strip():
                    raise RuntimeError("未生成有效歌词内容")
                return lrc_text
            elif event == "error":
                raise RuntimeError(str(msg.get("error") or "歌词任务失败"))
        raise RuntimeError("歌词进程意外提前结束")

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._queue.clear()
            self._active = None
            self._kill_worker_locked()
            thread = self._thread
        if thread:
            thread.join()
        self._resume_tts_if_paused()
