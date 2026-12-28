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
import sys
import tempfile
import threading
from typing import Callable

from backend.core.config_manager import load_user_config
from backend.core.performance import _gpu_readings
from backend.core.process_tree import own_windows_tree as _own_windows_tree
from backend.services import song_job_queue as _queue_types, song_store
from backend.services.song_job_queue import _SepJob
from backend.services.song_lyrics import shift_worker_lyrics as _shift_worker_lyrics
from backend.services.song_worker_process import (
    HandoffError, SongWorkerProcess as _SongWorkerProcess, worker_engine as _worker_engine,
)
from tools.songs.prepare_demucs import (
    RUNTIME, ROOT, active_runtime, pin_worker_directory, python_exe, read_runtime_manifest, worker_env,
)
from tools.songs.prepare_lyrics import lyrics_runtime_info, read_lyrics_runtime

SEPARATE_SCRIPT = ROOT / "tools/songs/separate_vocals.py"
LYRICS_SCRIPT = ROOT / "tools/songs/lyrics_worker.py"
_LOG = logging.getLogger(__name__)


def choose_separation_device(prefer_cpu: bool, *, min_free_mb: int = 3200) -> str:
    if not prefer_cpu:
        readings = _gpu_readings()
        if readings and (memory := readings[0]["memory"]):
            if memory["total_bytes"] - memory["used_bytes"] >= min_free_mb * 1024 * 1024:
                return "cuda"
    return "cpu"


class VocalSeparationManager(_SongWorkerProcess):
    def __init__(self, runtime: Path = RUNTIME):
        super().__init__(runtime)
        self._jobs = _queue_types.SongJobQueue()
        self._worker_pin: Path | None = None

    @property
    def _queue(self) -> deque[_SepJob]:
        return self._jobs.pending

    def installed(self) -> bool:
        return bool(read_runtime_manifest(self.runtime)["installed"])

    def dereverb_installed(self) -> bool:
        return bool(read_runtime_manifest(self.runtime).get("dereverb_installed", False))

    def lyrics_installed(self) -> bool:
        return bool(read_lyrics_runtime(self.runtime)["installed"])

    def runtime_device(self) -> str | None:
        return read_runtime_manifest(self.runtime)["device"]

    def get_status(self, character: str) -> dict:
        return dict(self._status(character))

    def _status(self, character: str) -> _queue_types.JobStatus:
        with self._lock:
            # Self-heal: if jobs sit in queue without a live worker thread, wake the worker immediately.
            if not self._closed and self._queue and (self._thread is None or not self._thread.is_alive()):
                self._ensure_thread()
            info = read_runtime_manifest(self.runtime)
            linfo = lyrics_runtime_info(info)
            return self._jobs.snapshot(
                character, info, linfo, self._active, self._active_engine,
                self._active_detail, self._progress, self._tts_paused,
            )

    def _check_open(self) -> None:
        if self._closed:
            raise ValueError("酒馆正在关闭")

    def _enqueue_audio(self, character: str, song: str, entry: dict, stage: str,
                       revision: object, options: _queue_types.JobOptions) -> _queue_types.JobStatus:
        with self._lock:
            self._check_open()
            if self._jobs.contains(self._active, character, song, stage, revision):
                self._ensure_thread()
            elif options.stages(stage, entry):
                self._jobs.append(character, [options.build(character, song, stage, revision)])
                self._ensure_thread()
            return self._status(character)

    def _enqueue_batch(self, character: str, songs: list[str], inputs: dict[str, song_store.SongJobInput],
                       action: str, options: _queue_types.JobOptions) -> _queue_types.BatchSnapshot:
        with self._lock:
            self._check_open()
            queued, skipped = self._jobs.enqueue_batch(self._active, character, songs, inputs, action, options)
            if queued:
                self._ensure_thread()
            return {"queued": queued, "skipped": skipped, "status": self._status(character)}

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
        entry, revision, _ = song_store.song_job_input(character_id, song_id)
        if entry["kind"] != "song":
            raise ValueError("哼唱片段无需分离人声")
        if not self.installed():
            raise ValueError("请先在歌本中安装人声分离组件（或运行 python tools/songs/prepare_demucs.py）")
        if engine not in ("auto", "roformer", "demucs"):
            raise ValueError("不支持的分离引擎")
        options = _queue_types.JobOptions(prefer_cpu, pause_tts_for_gpu, engine, overwrite, protect_manual)
        return dict(self._enqueue_audio(character_id, song_id, entry, "separate", revision, options))

    def enqueue_dereverb(
        self,
        character_id: str,
        song_id: str,
        *,
        prefer_cpu: bool = False,
        overwrite: bool = False,
        pause_tts_for_gpu: bool | None = None,
    ) -> dict:
        entry, revision, _ = song_store.song_job_input(character_id, song_id)
        if not entry.get("vocal_audio"):
            raise ValueError("这首歌还没有纯人声轨，请先提取或导入纯人声")
        if not self.dereverb_installed():
            raise ValueError("清唱去混响模型尚未安装，请先在演唱曲库中一键安装")
        options = _queue_types.JobOptions(prefer_cpu, pause_tts_for_gpu, overwrite=overwrite)
        return dict(self._enqueue_audio(character_id, song_id, entry, "dereverb", revision, options))

    def enqueue_batch_dereverb(
        self,
        character_id: str,
        song_ids: list[str],
        *,
        prefer_cpu: bool = False,
        overwrite: bool = False,
        pause_tts_for_gpu: bool | None = None,
    ) -> dict:
        inputs = song_store.batch_job_inputs(character_id, song_ids)
        if not self.dereverb_installed():
            raise ValueError("清唱去混响模型尚未安装，请先在演唱曲库中一键安装")
        options = _queue_types.JobOptions(prefer_cpu, pause_tts_for_gpu, overwrite=overwrite)
        return dict(self._enqueue_batch(character_id, song_ids, inputs, "dereverb", options))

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
        on_published: Callable[[str, str], None] | None = None,
    ) -> dict:
        if stage not in ("transcribe", "align"):
            raise ValueError("不支持的歌词处理阶段")
        if audio_source not in ("auto", "vocal", "full"):
            audio_source = "auto"
        revision = song_store.song_job_input(character_id, song_id).lyrics_revision
        if not self.lyrics_installed():
            raise ValueError("请先在演唱曲库中安装歌词生成与字字对轴组件")
        if stage == "align":
            raw_text = song_store.read_raw_lyrics(character_id, song_id)
            _meta, sung = song_store.extract_alignment_lines(raw_text)
            if not sung:
                raise ValueError("这首歌还没有可用于对轴的歌词文本，请先导入、粘贴或生成歌词")
        options = _queue_types.JobOptions(prefer_cpu, pause_tts_for_gpu, audio_source=audio_source,
                                          on_published=on_published)
        stages = [stage, "align"] if stage == "transcribe" and chain_align else [stage]
        with self._lock:
            self._check_open()
            accepted = self._jobs.enqueue_lyrics(self._active, character_id, song_id, stages, revision, options)
            if self._queue:
                self._ensure_thread()
            return {**self._status(character_id), "accepted": accepted}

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
        inputs = song_store.batch_job_inputs(character_id, song_ids)
        if not self.installed():
            raise ValueError("请先在歌本中安装人声分离组件（或运行 python tools/songs/prepare_demucs.py）")
        if engine not in ("auto", "roformer", "demucs"):
            raise ValueError("不支持的分离引擎")
        options = _queue_types.JobOptions(prefer_cpu, pause_tts_for_gpu, engine, overwrite, protect_manual)
        return dict(self._enqueue_batch(character_id, song_ids, inputs, "separate", options))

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
        on_published: Callable[[str, str], None] | None = None,
    ) -> dict:
        if action not in ("transcribe", "align", "pipeline"):
            raise ValueError("不支持的歌词批量操作")
        inputs = song_store.batch_job_inputs(character_id, song_ids, include_drafts=True)
        if not self.lyrics_installed():
            raise ValueError("请先在歌本中安装歌词生成与字字对轴组件")
        if action == "pipeline" and not self.installed():
            raise ValueError("一键全流程需要同时安装人声分离与歌词对轴组件")
        options = _queue_types.JobOptions(prefer_cpu, pause_tts_for_gpu, engine, overwrite, protect_manual,
                                          on_published=on_published)
        return dict(self._enqueue_batch(character_id, song_ids, inputs, action, options))

    def _ensure_thread(self) -> None:
        if self._thread is None or not self._thread.is_alive():
            self._thread = threading.Thread(target=self._run, name="vocal-separation", daemon=True)
            self._thread.start()

    def cancel_song(self, character: str, song: str) -> None:
        with self._lock:
            active = bool(self._active and self._active.character == character and self._active.song == song)
            self._jobs.cancel(character, song, active=active)
            if active:
                self._active = None
                self._kill_worker_locked()

    def cancel_all(self, character: str) -> None:
        with self._lock:
            self._jobs.cancel(character)
            if self._active and self._active.character == character:
                self._active = None
                self._kill_worker_locked()

    def _spawn_worker(self, engine: str, device: str, *, stage: str = "separate", asr_model: str = "",
                      directory: Path | None = None) -> subprocess.Popen:
        script = SEPARATE_SCRIPT if stage in ("separate", "dereverb") else LYRICS_SCRIPT
        directory = directory or active_runtime(self.runtime)
        pin = pin_worker_directory(self.runtime, directory)
        try:
            proc = self._start_worker(
                engine, device, stage, asr_model, env=worker_env(directory, pinned=True),
                python=python_exe(directory, pinned=True), script=script, own_tree=_own_windows_tree,
            )
        except BaseException:
            if pin is not None:
                pin.unlink(missing_ok=True)
            raise
        self._worker_pin = pin
        return proc

    def _finish_worker(self, proc: subprocess.Popen | None) -> None:
        super()._finish_worker(proc)
        if self._worker_pin is not None:
            try:
                self._worker_pin.unlink(missing_ok=True)
            except OSError:
                _LOG.warning("清理歌本组件占用标记失败")
            self._worker_pin = None

    def _publish(self, job: _SepJob, install: Callable, *args, **kwargs):
        # A worker can have buffered a complete result before cancellation.
        # Order the final install against cancellation, never the inference itself.
        with self._lock:
            if self._active is not job:
                return None
            saved = install(job.character, job.song, *args, expected_revision=job.revision, **kwargs)
        # Notify playback only after releasing both the manager and store locks.
        if saved is not None and job.on_published is not None:
            try:
                job.on_published(job.character, job.song)
            except Exception as exc:
                _LOG.warning("歌本更新通知失败 error=%s", type(exc).__name__)
        return saved

    def _process_audio(self, proc: subprocess.Popen, job: _SepJob) -> dict | None:
        work = self.runtime / "tmp"
        work.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=work) as temp:
            if job.stage == "dereverb":
                dry_out = Path(temp) / "vocals_dry.flac"
                with song_store.stream_audio(job.character, job.song, "vocal_raw") as source:
                    self._run_one_job(proc, job, source, dry_out, None)
                with dry_out.open("rb") as d_stream:
                    return self._publish(job, song_store.install_dereverbed_vocal, dry_out.name, d_stream)

            vocals_out = Path(temp) / "vocals.flac"
            inst_out = Path(temp) / "instrumental.flac"
            with song_store.stream_audio(job.character, job.song, "full") as source:
                model_used = self._run_one_job(proc, job, source, vocals_out, inst_out)
            clip = load_user_config()["singing_settings"]["default_clip_seconds"]
            with vocals_out.open("rb") as v_stream, inst_out.open("rb") as i_stream:
                return self._publish(
                    job, song_store.install_separated_tracks,
                    vocals_out.name,
                    v_stream,
                    inst_out.name,
                    i_stream,
                    clip,
                    separator_model=model_used,
                    overwrite=job.overwrite,
                    protect_manual=job.protect_manual,
                )

    def _process_lyrics(self, proc: subprocess.Popen, job: _SepJob) -> dict | None:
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
        vocal_duration = entry.get("vocal_duration_s") if audio_track == "vocal" else None
        duration_s = float(vocal_duration or entry["duration_s"])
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
        lrc_text = _shift_worker_lyrics(lrc_text, vocal_offset_s)
        src_tag = "asr" if job.stage == "transcribe" else "aligned"
        return self._publish(job, song_store.set_lyrics, lrc_text.encode("utf-8"),
                              source=src_tag, backup=True)

    def _record_failure(self, job: _SepJob, exc: Exception) -> None:
        # Worker exceptions may contain stderr, private paths or arbitrary input.
        if isinstance(exc, HandoffError):
            summary = "未能确认语音引擎已释放显存，请稍后重试或选择 CPU 处理。"
        elif isinstance(exc, TimeoutError):
            summary = "离线处理超时，已停止本次任务，请检查处理组件后重试。"
        elif job.stage == "separate":
            summary = "提取人声失败，请检查分离组件和音频文件后重试。"
        elif job.stage == "dereverb":
            summary = "清唱去混响失败，请检查去混响模型与人声音轨后重试。"
        else:
            summary = "歌词生成或字级对轴失败，请检查歌词组件和音频文件后重试。"

        with self._lock:
            # A retry may share the cancelled job's revision. Check identity and
            # commit both queue changes before allowing cancellation or requeue.
            if self._active is not job:
                return
            # A retry during worker teardown or TTS reload must reserve a new slot.
            self._active = None
            if job.revision is not job.current_revision():
                self._jobs.complete(job.character)
                return
            if job.stage == "transcribe":
                self._jobs.cancel(job.character, job.song, failed_transcription=job)
            elif job.stage == "separate":
                try:
                    song_store.mark_separation_failed(job.character, job.song, expected_revision=job.revision)
                except FileNotFoundError:
                    self._jobs.complete(job.character)
                    return
                except (OSError, ValueError):
                    pass
            self._jobs.errors[job.character] = summary
            self._jobs.complete(job.character, succeeded=False)
        _LOG.warning("song worker failed stage=%s error=%s summary=%s",
                     job.stage, type(exc).__name__, summary)

    def _clear_active(self) -> None:
        self._active = None
        self._active_engine = ""
        self._active_detail = ""
        self._progress = 0

    def _run(self) -> None:
        proc: subprocess.Popen | None = None
        proc_key: tuple[str, str, str, Path] | None = None
        try:
            while True:
                with self._lock:
                    if self._closed:
                        self._clear_active()
                        return
                    if not self._queue:
                        self._clear_active()
                        need_teardown = proc is not None or self._tts_paused or self._resume_pending
                        if not need_teardown:
                            return
                        job = None
                    else:
                        job = self._queue.popleft()
                        if job.revision is not job.current_revision():
                            self._jobs.complete(job.character)
                            continue
                        self._active = job
                        if proc_key is None or proc_key[0] != job.stage:
                            self._active_engine = ""
                        self._active_detail = "正在准备任务…"
                        self._progress = 0

                if job is None:
                    # Work can arrive both during teardown and during the slower TTS reload.
                    if proc is not None:
                        self._finish_worker(proc)
                        proc = None
                        proc_key = None
                    with self._lock:
                        if not self._closed and self._queue:
                            continue
                    self._resume_tts_if_paused()
                    with self._lock:
                        if not self._closed and self._queue:
                            continue
                        return

                try:
                    info = read_runtime_manifest(self.runtime)
                    linfo = lyrics_runtime_info(info)
                    directory = active_runtime(self.runtime, info)
                    want_gpu = (not job.prefer_cpu and "cuda" in (info["device"], linfo["device"])
                                and self._resolve_pause_tts(job))
                    # A failed pause needs immediate rollback, which is blocked
                    # while any worker (even a reusable CPU worker) is alive.
                    if want_gpu and proc_key is not None and proc_key[2] == "cpu":
                        self._finish_worker(proc)
                        proc = None
                        proc_key = None
                    device = self._prepare_device(job, want_gpu, choose_separation_device)
                    if device is None:
                        continue
                    engine = _worker_engine(job, device, info, linfo)
                    desired_key = (job.stage, engine, device, directory)
                    release_gpu = device == "cpu" and self._tts_paused
                    if proc is not None and (proc.poll() is not None or proc_key != desired_key or release_gpu):
                        self._finish_worker(proc)
                        proc = None
                        proc_key = None
                    if release_gpu:
                        self._resume_tts_if_paused()
                    if proc is None:
                        proc = self._spawn_worker(engine, device, stage=job.stage,
                                                  asr_model=linfo["asr_model"], directory=directory)
                        proc_key = desired_key
                    with self._lock:
                        self._active_detail = ""

                    if job.stage in ("separate", "dereverb"):
                        saved = self._process_audio(proc, job)
                    else:
                        saved = self._process_lyrics(proc, job)
                    if saved is not None:
                        self._rebuild_mouth_safe(job.character, job.song)
                    with self._lock:
                        if self._active is job:
                            self._jobs.complete(job.character, succeeded=True if saved is not None else None)
                except Exception as exc:
                    self._record_failure(job, exc)
                    if proc is not None and (isinstance(exc, TimeoutError) or proc.poll() is not None):
                        self._finish_worker(proc)
                        proc = None
                        proc_key = None
                    if isinstance(exc, (TimeoutError, HandoffError)):
                        self._resume_tts_if_paused()
        finally:
            self._finish_worker(proc)
            self._resume_tts_if_paused()
            with self._lock:
                self._clear_active()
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

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._queue.clear()
            self._active = None
            self._kill_worker_locked()
            thread = self._thread
        self._wait_for_shutdown(thread)
