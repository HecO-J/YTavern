# -*- coding: utf-8 -*-
"""短句流水线语音调度队列（TTSWorker）：世代锁防窜播 + 同轮与跨轮温和惯性阻尼 + Soundboard 混插。"""
from __future__ import annotations

import base64
import queue
import random
import re
import threading
import time
from pathlib import Path
from typing import Callable, Dict, Optional

import numpy as np
import soundfile as sf

from backend.voice.speech_events import segment_event, sentence_cue
from backend.core.events import AvatarStateEvent, SessionEventBroker, TurnEpochGuard
from backend.core.logging_setup import get_logger
from backend.core.paths import AUDIO_CACHE_DIR, SOUNDBOARD_DIR
from backend.llm.stream_parser import DirectorSegment
from backend.storage.db import TavernDB
from backend.voice.audio_post import normalize_lufs
from backend.voice.base import BaseTTSEngine, EmotionRecipe, SynthesizedClip
from backend.voice.breath_inserter import maybe_inject_breath
from backend.voice.emotion_registry import list_soundboard_clips
from backend.voice.synthesis_plan import (
    SynthesisPlan, _TTSTask, persist_wav_bytes, plan_sentence, publish_new_wav, segment_source,
    resolve_voice_runtime_flags as resolve_voice_runtime_flags, should_stream_task as should_stream_task,
)

_LOGGER = get_logger("voice.pipeline")


def can_render_segment(seg: DirectorSegment, pipeline: "SpeechPipeline", allow_soundboard: bool) -> bool:
    """Only count a segment if it can produce speech or a standalone sound."""
    return bool(seg.tts_text or (allow_soundboard and seg.sfx and pipeline.soundboard.get(seg.sfx)))


class SpeechPipeline:
    """严格串行消费 GPU 任务，与流式 LLM 并行接力，支持同轮与跨轮轻度声线惯性平滑。"""

    def __init__(
        self,
        engine: BaseTTSEngine,
        recipes: Dict[str, EmotionRecipe],
        db: TavernDB,
        broker: SessionEventBroker,
        guard: TurnEpochGuard,
        hotwords: list[tuple[re.Pattern[str], str]] | None = None,
        soundboard: dict[str, list[Path]] | None = None,
        soundboard_dir: Path = SOUNDBOARD_DIR,
        on_tts_yield_gpu: Optional[Callable[[bool], None]] = None,
    ) -> None:
        self.engine = engine
        self.recipes = recipes
        self.db = db
        self.broker = broker
        self.guard = guard
        self.hotwords = list(hotwords or ())
        self.soundboard = list_soundboard_clips(soundboard_dir) if soundboard is None else soundboard
        self.breaths_dir = soundboard_dir / "breaths"
        self._on_tts_yield_gpu = on_tts_yield_gpu
        self._q: queue.Queue[Optional[_TTSTask]] = queue.Queue(maxsize=128)
        self._worker = threading.Thread(target=self._run_loop, name="TTSWorker", daemon=True)
        self._lifecycle_lock = threading.Lock()
        self._stopped = threading.Event()
        self._started = False
        self._running_signal: threading.Event | None = None
        self._turn_prev_state: Dict[tuple[str, int], tuple[str, float]] = {}
        self._turn_prev_pause: Dict[tuple[str, int], int] = {}
        self._session_last_state: Dict[str, tuple[str, float]] = {}

    @property
    def busy(self) -> bool:
        # A worker can already have taken the last sentence out of the queue.
        with self._q.all_tasks_done:
            return self._q.unfinished_tasks > 0

    def reload_recipes(self, recipes: Dict[str, EmotionRecipe]) -> None:
        self.recipes = recipes

    def start(self) -> None:
        with self._lifecycle_lock:
            if not self._started and not self._stopped.is_set():
                AUDIO_CACHE_DIR.mkdir(parents=True, exist_ok=True)
                self._worker.start()
                self._started = True

    def stop(self) -> None:
        with self._lifecycle_lock:
            if not self._stopped.is_set():
                self._stopped.set()
                if not self._started:
                    return
                if self._running_signal is not None:
                    self._running_signal.set()
                while True:
                    try:
                        pending = self._q.get_nowait()
                    except queue.Empty:
                        break
                    if pending is not None:
                        pending.cancel_event.set()
                    self._q.task_done()
                self._q.put_nowait(None)
        if self._started and threading.current_thread() is not self._worker:
            self._worker.join()

    def enqueue_segment(
        self,
        session_id: str,
        branch_id: str,
        message_id: str,
        swipe_id: str,
        turn_id: int,
        epoch: int,
        cancel_event: threading.Event,
        seg: DirectorSegment,
        seed: int = 42,
        revision: int = 0,
        is_reroll: bool = False,
        transition_smoothing: float = 0.35,
        smoothing_mode: str = "manual",
        natural_breath_enabled: bool = False,
        allow_soundboard: bool = True,
        anchor_alpha_override: Optional[float] = None,
        speed_multiplier: float = 1.0,
        synthesis_seed: Optional[int] = None,
        explicit_speed: bool = False,
        playback_client: str = "",
        lora_enabled: bool = True,
        stream_first_sentence: bool = False,
        hw_accel: bool = True,
        yield_stage_gpu: bool = True,
        compact_pauses: bool = True,
        paralinguistic_enabled: bool = True,
        instruct_enabled: bool = True,
    ) -> bool:
        self.start()
        task = _TTSTask(
            session_id=session_id,
            branch_id=branch_id,
            message_id=message_id,
            swipe_id=swipe_id,
            turn_id=turn_id,
            epoch=epoch,
            cancel_event=cancel_event,
            seg=seg,
            seed=seed + seg.seg_idx if synthesis_seed is None else synthesis_seed,
            explicit_speed=explicit_speed,
            playback_client=playback_client,
            revision=revision,
            is_reroll=is_reroll,
            transition_smoothing=transition_smoothing,
            smoothing_mode=smoothing_mode,
            natural_breath_enabled=natural_breath_enabled,
            allow_soundboard=allow_soundboard,
            anchor_alpha_override=anchor_alpha_override,
            speed_multiplier=speed_multiplier,
            lora_enabled=lora_enabled,
            stream_first_sentence=stream_first_sentence,
            hw_accel=hw_accel,
            yield_stage_gpu=yield_stage_gpu,
            compact_pauses=compact_pauses,
            paralinguistic_enabled=paralinguistic_enabled,
            instruct_enabled=instruct_enabled,
        )
        deadline = time.monotonic() + 5.0
        while not self._stopped.is_set() and not cancel_event.is_set():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                _LOGGER.warning("TTS 队列已满，放弃入队 (turn=%s seg=%s)", turn_id, seg.seg_idx)
                return False
            with self._lifecycle_lock:
                if self._stopped.is_set() or cancel_event.is_set():
                    return False
                try:
                    self._q.put_nowait(task)
                    return True
                except queue.Full:
                    pass
            self._stopped.wait(min(0.05, remaining))
        return False

    def _run_loop(self) -> None:
        while True:
            task = self._q.get()
            try:
                if task is None:
                    return
                with self._lifecycle_lock:
                    if self._stopped.is_set():
                        task.cancel_event.set()
                        continue
                    self._running_signal = task.cancel_event
                self._process_one(task)
            except Exception as e:
                if task.cancel_event.is_set() or not self.guard.is_valid(task.session_id, task.turn_id, task.epoch):
                    continue
                _LOGGER.error("TTS 队列任务执行失败 (turn=%s seg=%s): %s", task.turn_id, task.seg.seg_idx, type(e).__name__)
                self.broker.publish_threadsafe(
                    task.session_id,
                    {"type": "tts_error", "turn_id": task.turn_id, "seg_idx": task.seg.seg_idx,
                     "branch_id": task.branch_id, "playback_client": task.playback_client,
                     "error": "这句语音合成失败，可以稍后重读。"},
                )
                if self.guard.is_valid(task.session_id, task.turn_id, task.epoch):
                    self.broker.publish_threadsafe(task.session_id, {
                        "type": "avatar_state", "data": AvatarStateEvent(
                            state="idle", turn_id=task.turn_id,
                            extras={"voice_failed": True, "playback_client": task.playback_client},
                        ).to_dict(),
                    })
            finally:
                with self._lifecycle_lock:
                    self._running_signal = None
                self._q.task_done()
                del task  # Do not retain the last sentence while the worker is idle.

    def _process_one(self, task: _TTSTask) -> None:
        if task.cancel_event.is_set() or not self.guard.is_valid(task.session_id, task.turn_id, task.epoch):
            return
        seg = task.seg
        rec = self.recipes.get(seg.emotion) or self.recipes.get("default_warm")
        emo_id = rec.id if rec else "default_warm"

        is_cv3 = getattr(self.engine, "engine_id", "") == "cosyvoice3"
        profile = getattr(self, "expression_profile", None)
        cue = sentence_cue(seg, emo_id, profile)
        if segment_source(task, self.soundboard) == "sound":
            self._play_sound(task, emo_id, cue, is_cv3)
            return

        self._emit_preparing(task, emo_id, cue)
        plan = plan_sentence(
            self.engine, task, rec, emo_id, is_cv3, profile,
            self._turn_prev_state, self._session_last_state,
        )
        clip, streamed_chunks, synthesis_ms = self._synthesize(task, plan, cue)
        if task.cancel_event.is_set() or not self.guard.is_valid(task.session_id, task.turn_id, task.epoch):
            return
        if clip.cancelled:
            raise RuntimeError("语音引擎中断了这一段的合成。")
        self._finish_sentence(task, plan, clip, cue, streamed_chunks, synthesis_ms)

    def _play_sound(self, task: _TTSTask, emo_id: str, cue: dict, is_cv3: bool) -> None:
        sfx_path = random.choice(self.soundboard[task.seg.sfx])
        w, sr = sf.read(str(sfx_path), dtype="float32")
        if w.ndim > 1:
            w = w.mean(axis=1).astype(np.float32)
        if is_cv3:
            w = normalize_lufs(w, sr, target_lufs=-20.0)
        dur_ms = int(round(len(w) / sr * 1000))
        rel = self._persist_wav_bytes(task, w, sr, dur_ms, emo_id)
        self._emit_ready(task, emo_id, rel, dur_ms, cue)

    def _emit_preparing(self, task: _TTSTask, emo_id: str, cue: dict) -> None:
        self.broker.publish_threadsafe(
            task.session_id,
            {
                "type": "avatar_state",
                "data": AvatarStateEvent(
                    state="preparing_voice",
                    emotion=emo_id,
                    turn_id=task.turn_id,
                    seg_idx=task.seg.seg_idx,
                    gaze_target=str(cue.get("gaze_target") or "user"),
                    blink_suppress=bool(cue.get("blink_suppress", False)),
                    motion_cue=str(cue.get("motion_cue") or "idle_breath"),
                    mouth_form=float(cue.get("mouth_form", 0.2)),
                    extras={**(cue.get("extras") or {}), "playback_client": task.playback_client},
                ).to_dict(),
            },
        )

    def _synthesize(self, task: _TTSTask, plan: SynthesisPlan, cue: dict) -> tuple[SynthesizedClip, int, int]:
        seg = task.seg
        started = time.perf_counter()
        streamed_chunks = 0
        yield_active = False

        def _set_stage_yield(active: bool) -> None:
            nonlocal yield_active
            if self._on_tts_yield_gpu is None or yield_active == active:
                return
            yield_active = active
            try:
                self._on_tts_yield_gpu(active)
            except Exception as exc:
                _LOGGER.warning("舞台 GPU 让渡切换失败 (active=%s turn=%s seg=%s): %s",
                                active, task.turn_id, seg.seg_idx, type(exc).__name__)

        options = plan.engine_options(self.engine, task)
        if task.yield_stage_gpu:
            _set_stage_yield(True)
        try:
            kwargs = dict(
                text=seg.tts_text, emotion_id=plan.emotion, speed=plan.target_speed,
                anchor_alpha=task.anchor_alpha_override, seed=task.seed, cancel_event=task.cancel_event,
                prev_emotion_id=plan.prev_emotion, prev_speed=plan.prev_speed,
                transition_smoothing=plan.smoothing, **options,
            )
            if plan.use_stream:
                def _on_chunk(pcm: np.ndarray, sr: int, seq: int) -> None:
                    nonlocal streamed_chunks
                    if task.cancel_event.is_set() or not self.guard.is_valid(task.session_id, task.turn_id, task.epoch):
                        return
                    if streamed_chunks == 0:
                        _set_stage_yield(False)
                    streamed_chunks += 1
                    self._emit_chunk(task, plan.emotion, cue, pcm, sr, seq)

                clip = self.engine.synthesize_sentence_stream(on_chunk=_on_chunk, **kwargs)  # type: ignore[attr-defined]
            else:
                clip = self.engine.synthesize_sentence(**kwargs)
        finally:
            _set_stage_yield(False)
        synthesis_ms = round((time.perf_counter() - started) * 1000)
        return clip, streamed_chunks, synthesis_ms

    def _emit_chunk(self, task: _TTSTask, emo_id: str, cue: dict, pcm: np.ndarray, sr: int, seq: int) -> None:
        seg = task.seg
        self.broker.publish_threadsafe(
            task.session_id,
            {
                "type": "segment_stream_chunk",
                "turn_id": task.turn_id,
                "branch_id": task.branch_id,
                "message_id": task.message_id,
                "swipe_id": task.swipe_id,
                "seg_idx": seg.seg_idx,
                "seq": int(seq),
                "sample_rate": int(sr),
                "pcm_b64": base64.b64encode(np.asarray(pcm, dtype="<f4").tobytes()).decode("ascii"),
                "emotion": emo_id,
                "intent": seg.intent,
                "avatar_cue": cue,
                "playback_client": task.playback_client,
            },
        )

    def _finish_sentence(
        self, task: _TTSTask, plan: SynthesisPlan, clip: SynthesizedClip, cue: dict,
        streamed_chunks: int, synthesis_ms: int,
    ) -> None:
        turn_key = (task.session_id, task.turn_id)
        emo_id, effective_speed = plan.emotion, plan.effective_speed
        seg, rec = task.seg, plan.recipe
        self._turn_prev_state[turn_key] = (emo_id, effective_speed)
        self._session_last_state[task.session_id] = (emo_id, effective_speed)
        if len(self._turn_prev_state) > 32:
            self._turn_prev_state.pop(next(iter(self._turn_prev_state)))
        if len(self._session_last_state) > 32:
            self._session_last_state.pop(next(iter(self._session_last_state)))

        prev_pause = self._turn_prev_pause.get(turn_key, 320)
        audio_out = clip.audio
        if task.natural_breath_enabled and not task.is_reroll and streamed_chunks == 0:
            audio_out = maybe_inject_breath(
                audio_out,
                clip.sample_rate,
                seg_idx=seg.seg_idx,
                text=seg.display_text,
                emotion_id=emo_id,
                prev_pause_ms=prev_pause,
                allow_breath=True,
                breaths_dir=self.breaths_dir,
                # Keep the historical breath variation after resolving the segment seed at enqueue time.
                seed=task.seed + seg.seg_idx * 16,
            )
        dur_ms = (
            clip.duration_ms
            if len(audio_out) == len(clip.audio)
            else int(round(len(audio_out) / max(1, clip.sample_rate) * 1000))
        )

        effective_pause_ms = plan.pause_ms(task)
        target_dbfs = float(rec.target_dbfs) if rec is not None else -20.0
        self._turn_prev_pause[turn_key] = effective_pause_ms
        if len(self._turn_prev_pause) > 32:
            self._turn_prev_pause.pop(next(iter(self._turn_prev_pause)))

        audio_url = self._persist_wav_bytes(
            task, audio_out, clip.sample_rate, dur_ms, emo_id,
            pause_after_ms=effective_pause_ms, target_dbfs=target_dbfs,
        )
        if streamed_chunks > 0:
            self._emit_stream_end(task, emo_id, audio_url, dur_ms, cue, synthesis_ms,
                                  chunk_count=streamed_chunks, pause_after_ms=effective_pause_ms)
        else:
            self._emit_ready(task, emo_id, audio_url, dur_ms, cue, synthesis_ms, pause_after_ms=effective_pause_ms)

    def _persist_wav_bytes(
        self,
        task: _TTSTask,
        audio,
        sr: int,
        dur_ms: int,
        emo_id: str,
        *,
        pause_after_ms: Optional[int] = None,
        target_dbfs: float = -20.0,
    ) -> str:
        return persist_wav_bytes(
            self.db, AUDIO_CACHE_DIR, lambda src, dst: self._publish_new_wav(src, dst),
            task, audio, sr, dur_ms, emo_id,
            pause_after_ms=pause_after_ms, target_dbfs=target_dbfs,
        )

    _publish_new_wav = staticmethod(publish_new_wav)

    def _emit_stream_end(
        self,
        task: _TTSTask,
        emo_id: str,
        audio_url: str,
        dur_ms: int,
        avatar_cue: Optional[Dict[str, object]] = None,
        synthesis_ms: Optional[int] = None,
        *,
        chunk_count: int,
        pause_after_ms: Optional[int] = None,
    ) -> None:
        if not audio_url or task.cancel_event.is_set() or not self.guard.is_valid(task.session_id, task.turn_id, task.epoch):
            return
        self.broker.publish_threadsafe(task.session_id, segment_event(
            task, emo_id, audio_url, dur_ms, avatar_cue, synthesis_ms, pause_after_ms, chunk_count=chunk_count))

    def _emit_ready(self, task: _TTSTask, emo_id: str, audio_url: str, dur_ms: int,
                    avatar_cue: Optional[Dict[str, object]] = None, synthesis_ms: Optional[int] = None,
                    *, pause_after_ms: Optional[int] = None) -> None:
        if not audio_url or task.cancel_event.is_set() or not self.guard.is_valid(task.session_id, task.turn_id, task.epoch):
            return
        self.broker.publish_threadsafe(task.session_id, segment_event(
            task, emo_id, audio_url, dur_ms, avatar_cue, synthesis_ms, pause_after_ms))
