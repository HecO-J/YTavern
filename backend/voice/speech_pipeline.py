# -*- coding: utf-8 -*-
"""短句流水线语音调度队列（TTSWorker）：世代锁防窜播 + 同轮与跨轮温和惯性阻尼 + Soundboard 混插。"""
from __future__ import annotations

import base64
import errno
import os
import queue
import random
import re
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, Optional

import numpy as np
import soundfile as sf

from backend.avatar.cue_extractor import resolve_avatar_cue
from backend.core.events import AvatarStateEvent, SessionEventBroker, TurnEpochGuard
from backend.core.logging_setup import get_logger
from backend.core.paths import AUDIO_CACHE_DIR, SOUNDBOARD_DIR
from backend.llm.stream_parser import DirectorSegment
from backend.storage.db import TavernDB, utc_now_iso
from backend.voice.audio_post import normalize_lufs
from backend.voice.base import BaseTTSEngine, EmotionRecipe
from backend.voice.breath_inserter import maybe_inject_breath
from backend.voice.cosyvoice_process import resolve_cosyvoice_speed, short_empathy_style
from backend.voice.emotion_registry import list_soundboard_clips
from backend.voice.transition_matrix import resolve_cross_emotion_pause_bonus_ms, resolve_transition_smoothing

_LOGGER = get_logger("voice.pipeline")


def resolve_voice_runtime_flags(engine: Optional[BaseTTSEngine], voice_cfg: Dict[str, object]) -> tuple[bool, bool, bool]:
    """根据当前引擎返回 (is_cosyvoice3, lora_enabled, breath_enabled)。"""
    is_cv3 = getattr(engine, "engine_id", "") == "cosyvoice3"
    lora_enabled = bool(voice_cfg.get("cosyvoice_lora_enabled", True))
    breath_enabled = (
        bool(voice_cfg.get("cosyvoice_breath_enabled", False))
        if is_cv3
        else bool(voice_cfg.get("natural_breath_enabled", True))
    )
    return is_cv3, lora_enabled, breath_enabled


def can_render_segment(seg: DirectorSegment, pipeline: "SpeechPipeline", allow_soundboard: bool) -> bool:
    """Only count a segment if it can produce speech or a standalone sound."""
    return bool(seg.tts_text or (allow_soundboard and seg.sfx and pipeline.soundboard.get(seg.sfx)))


def should_stream_task(
    engine: Optional[BaseTTSEngine],
    *,
    stream_enabled: bool,
    seg_idx: int,
    is_reroll: bool,
    effective_speed: float,
    has_instruct: bool = False,
) -> bool:
    """判断当前语音分段任务是否启用 CosyVoice 3 首句流式合成。"""
    if not stream_enabled or engine is None or is_reroll or has_instruct or int(seg_idx) != 1:
        return False
    if getattr(engine, "engine_id", "") != "cosyvoice3":
        return False
    if not callable(getattr(engine, "synthesize_sentence_stream", None)):
        return False
    try:
        return resolve_cosyvoice_speed(effective_speed) == 1.0
    except (TypeError, ValueError):
        return False


@dataclass
class _TTSTask:
    session_id: str
    branch_id: str
    message_id: str
    swipe_id: str
    turn_id: int
    epoch: int
    cancel_event: threading.Event
    seg: DirectorSegment
    seed: int = 42
    revision: int = 0
    is_reroll: bool = False
    explicit_speed: bool = False
    playback_client: str = ""
    transition_smoothing: float = 0.35
    smoothing_mode: str = "manual"
    natural_breath_enabled: bool = False
    allow_soundboard: bool = True
    anchor_alpha_override: Optional[float] = None
    speed_multiplier: float = 1.0
    lora_enabled: bool = True
    stream_first_sentence: bool = False
    hw_accel: bool = True
    yield_stage_gpu: bool = True
    compact_pauses: bool = True
    paralinguistic_enabled: bool = True
    instruct_enabled: bool = True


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
        cue = resolve_avatar_cue(emo_id, seg.display_text or seg.tts_text, f"[expr:{seg.expr}]", extra_profile=profile)
        if task.allow_soundboard and seg.sfx and not seg.tts_text and seg.sfx in self.soundboard:
            sfx_path = random.choice(self.soundboard[seg.sfx])
            w, sr = sf.read(str(sfx_path), dtype="float32")
            if w.ndim > 1:
                w = w.mean(axis=1).astype(np.float32)
            if is_cv3:
                w = normalize_lufs(w, sr, target_lufs=-20.0)
            dur_ms = int(round(len(w) / sr * 1000))
            rel = self._persist_wav_bytes(task, w, sr, dur_ms, emo_id)
            self._emit_ready(task, emo_id, rel, dur_ms, cue)
            return

        if not seg.tts_text:
            # A sound may have been removed after admission. A queued segment
            # still needs a terminal event so the listener can finish waiting.
            raise RuntimeError("这一段没有可用的语音或音效。")

        self.broker.publish_threadsafe(
            task.session_id,
            {
                "type": "avatar_state",
                "data": AvatarStateEvent(
                    state="preparing_voice",
                    emotion=emo_id,
                    turn_id=task.turn_id,
                    seg_idx=seg.seg_idx,
                    gaze_target=str(cue.get("gaze_target") or "user"),
                    blink_suppress=bool(cue.get("blink_suppress", False)),
                    motion_cue=str(cue.get("motion_cue") or "idle_breath"),
                    mouth_form=float(cue.get("mouth_form", 0.2)),
                    extras={**(cue.get("extras") or {}), "playback_client": task.playback_client},
                ).to_dict(),
            },
        )

        turn_key = (task.session_id, task.turn_id)
        is_cross_turn = False
        if task.is_reroll:
            prev_emo, prev_spd = None, None
        elif turn_key in self._turn_prev_state:
            prev_emo, prev_spd = self._turn_prev_state[turn_key]
        elif task.session_id in self._session_last_state:
            prev_emo, prev_spd = self._session_last_state[task.session_id]
            is_cross_turn = True
        else:
            prev_emo, prev_spd = None, None

        eff_smooth = resolve_transition_smoothing(
            prev_emotion_id=prev_emo,
            cur_emotion_id=emo_id,
            smoothing_mode=task.smoothing_mode,
            manual_smoothing=task.transition_smoothing,
            ai_override=seg.transition_smoothing,
            is_cross_turn=is_cross_turn,
            custom_groups=profile.transition_groups if profile else None,
        )

        if is_cv3:
            mult = float(task.speed_multiplier or 1.0)
            if task.explicit_speed:
                target_speed = max(0.75, min(1.30, float(seg.speed) * mult))
            elif getattr(seg, "explicit_speed", False) or abs(float(seg.speed) - 1.0) >= 0.015:
                # 对话 AI 动态语速锁在 0.92~1.08 保音质安全区，再叠乘用户全局语速基准
                ai_spd = max(0.92, min(1.08, float(seg.speed)))
                combined = ai_spd * mult
                target_speed = max(0.75, min(1.30, combined)) if abs(combined - 1.0) >= 0.015 else None
            elif abs(mult - 1.0) >= 0.015:
                target_speed = max(0.75, min(1.30, mult))
            else:
                target_speed = None
        else:
            use_segment_speed = task.explicit_speed or seg.speed != 1.0
            base_speed = seg.speed if use_segment_speed else (rec.default_speed if rec else 1.0)
            target_speed = None
            if use_segment_speed or task.speed_multiplier != 1.0:
                target_speed = max(0.75, min(1.30, base_speed * float(task.speed_multiplier or 1.0)))

        effective_speed = float(target_speed if target_speed is not None else (rec.default_speed if rec else 1.0))
        seg_style = str(getattr(seg, "style", "") or "").strip()
        has_instruct = bool(
            is_cv3
            and task.instruct_enabled
            and ((rec is not None and getattr(rec, "instruct_text", "").strip()) or seg_style
                 or short_empathy_style(rec, seg.tts_text))
        )
        use_stream = should_stream_task(
            self.engine,
            stream_enabled=task.stream_first_sentence,
            seg_idx=seg.seg_idx,
            is_reroll=task.is_reroll,
            effective_speed=effective_speed,
            has_instruct=has_instruct,
        )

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
            except Exception:
                pass

        hw_kwargs = {"hw_accel": task.hw_accel} if getattr(self.engine, "supports_hw_accel", False) else {}
        refactor_kwargs = (
            {
                "compact_pauses": task.compact_pauses,
                "paralinguistic_enabled": task.paralinguistic_enabled,
                "instruct_enabled": task.instruct_enabled,
                "instruct_override": seg_style,
            }
            if getattr(self.engine, "supports_cv3_refactor_options", False)
            else {}
        )
        if task.yield_stage_gpu:
            _set_stage_yield(True)
        try:
            if use_stream:
                def _on_chunk(pcm: np.ndarray, sr: int, seq: int) -> None:
                    nonlocal streamed_chunks
                    if task.cancel_event.is_set() or not self.guard.is_valid(task.session_id, task.turn_id, task.epoch):
                        return
                    if streamed_chunks == 0:
                        _set_stage_yield(False)
                    streamed_chunks += 1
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

                clip = self.engine.synthesize_sentence_stream(  # type: ignore[attr-defined]
                    text=seg.tts_text,
                    emotion_id=emo_id,
                    speed=target_speed,
                    anchor_alpha=task.anchor_alpha_override,
                    seed=task.seed,
                    cancel_event=task.cancel_event,
                    on_chunk=_on_chunk,
                    lora_enabled=task.lora_enabled,
                    prev_emotion_id=prev_emo,
                    prev_speed=prev_spd,
                    transition_smoothing=eff_smooth,
                    **hw_kwargs,
                    **refactor_kwargs,
                )
            else:
                extra_kwargs = {"lora_enabled": task.lora_enabled, **hw_kwargs, **refactor_kwargs} if is_cv3 else {}
                clip = self.engine.synthesize_sentence(
                    text=seg.tts_text,
                    emotion_id=emo_id,
                    speed=target_speed,
                    anchor_alpha=task.anchor_alpha_override,
                    seed=task.seed,
                    cancel_event=task.cancel_event,
                    prev_emotion_id=prev_emo,
                    prev_speed=prev_spd,
                    transition_smoothing=eff_smooth,
                    **extra_kwargs,
                )
        finally:
            _set_stage_yield(False)
        synthesis_ms = round((time.perf_counter() - started) * 1000)
        if task.cancel_event.is_set() or not self.guard.is_valid(task.session_id, task.turn_id, task.epoch):
            return
        if clip.cancelled:
            raise RuntimeError("语音引擎中断了这一段的合成。")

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

        effective_pause_ms = int(seg.pause_after_ms)
        if is_cv3 and not getattr(seg, "explicit_pause", False) and rec is not None:
            base_pause = (
                int(rec.cosyvoice_pause_ms)
                if (task.compact_pauses and getattr(rec, "cosyvoice_pause_ms", None) is not None)
                else int(rec.default_pause_ms)
            )
            effective_pause_ms = base_pause + resolve_cross_emotion_pause_bonus_ms(prev_emo, emo_id, eff_smooth)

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
        # Encode fully before taking SQLite's writer lock. Branches may still use any published URL.
        staged = tempfile.NamedTemporaryFile(mode="w+b", dir=AUDIO_CACHE_DIR, prefix=".tts-", suffix=".part", delete=False)
        pending = Path(staged.name)
        published = None
        try:
            with staged:
                sf.write(staged, audio, sr, format="WAV", subtype="PCM_16")
                staged.flush()
                os.fsync(staged.fileno())
            with self.db.connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                if task.cancel_event.is_set():
                    return ""
                next_revision = conn.execute(
                    "SELECT COALESCE(MAX(revision) + 1, 0) FROM speech_segments WHERE swipe_id=? AND seg_idx=?",
                    (task.swipe_id, task.seg.seg_idx),
                ).fetchone()[0]
                revision = max(task.revision, next_revision)
                while True:
                    name = f"{task.swipe_id}_seg{task.seg.seg_idx:03d}_r{revision}.wav"
                    relative = f"audio_cache/{name}"
                    destination = AUDIO_CACHE_DIR / name
                    # A branch of an older database can retain an alias even after its file has gone missing.
                    shared = conn.execute(
                        "SELECT 1 FROM speech_segments WHERE audio_rel_path=? LIMIT 1", (relative,),
                    ).fetchone()
                    if not shared:
                        try:
                            self._publish_new_wav(pending, destination)
                        except FileExistsError:
                            pass
                        else:
                            published = destination
                            break
                    revision += 1
                conn.execute(
                    """
                    INSERT INTO speech_segments
                    (id, swipe_id, seg_idx, revision, display_text, tts_text, emotion_id, intent, speed, pause_after_ms, target_dbfs, audio_rel_path, duration_ms, seed, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (f"seg_{task.swipe_id}_{task.seg.seg_idx}_{revision}", task.swipe_id, task.seg.seg_idx,
                     revision, task.seg.display_text, task.seg.tts_text, emo_id, task.seg.intent, task.seg.speed,
                     int(task.seg.pause_after_ms if pause_after_ms is None else pause_after_ms),
                     float(target_dbfs), relative, dur_ms, task.seed, utc_now_iso()),
                )
        except BaseException:
            if published is not None:
                published.unlink(missing_ok=True)
            raise
        else:
            # Only a committed revision is sent to the browser by _emit_ready.
            task.revision = revision
            return f"/api/audio/{name}"
        finally:
            pending.unlink(missing_ok=True)

    @staticmethod
    def _publish_new_wav(pending: Path, destination: Path) -> None:
        """Make the closed WAV available without replacing an existing file, including an orphan."""
        if os.name == "nt":
            os.rename(pending, destination)  # Windows rename is atomic and rejects an existing name.
            return
        try:
            os.link(pending, destination)  # POSIX rename would overwrite an existing name.
        except OSError as error:
            if error.errno not in (errno.EPERM, errno.EOPNOTSUPP, errno.ENOSYS):
                raise
            # Some removable or network volumes cannot hard-link. Own the new name before renaming.
            with destination.open("xb"):
                pass
            try:
                os.replace(pending, destination)
            except BaseException:
                destination.unlink(missing_ok=True)
                raise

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
        cue = avatar_cue or resolve_avatar_cue(emo_id, task.seg.display_text or task.seg.tts_text)
        self.broker.publish_threadsafe(
            task.session_id,
            {
                "type": "segment_stream_end",
                "branch_id": task.branch_id,
                "chunk_count": chunk_count,
                "turn_id": task.turn_id,
                "message_id": task.message_id,
                "swipe_id": task.swipe_id,
                "seg_idx": task.seg.seg_idx,
                "revision": task.revision,
                "display_text": task.seg.display_text,
                "tts_text": task.seg.tts_text,
                "emotion": emo_id,
                "intent": task.seg.intent,
                "pause_after_ms": int(task.seg.pause_after_ms if pause_after_ms is None else pause_after_ms),
                "duration_ms": dur_ms,
                "synthesis_ms": synthesis_ms,
                "audio_url": audio_url,
                "avatar_cue": cue,
                "playback_client": task.playback_client,
            },
        )

    def _emit_ready(self, task: _TTSTask, emo_id: str, audio_url: str, dur_ms: int,
                    avatar_cue: Optional[Dict[str, object]] = None, synthesis_ms: Optional[int] = None,
                    *, pause_after_ms: Optional[int] = None) -> None:
        if not audio_url or task.cancel_event.is_set() or not self.guard.is_valid(task.session_id, task.turn_id, task.epoch):
            return
        cue = avatar_cue or resolve_avatar_cue(emo_id, task.seg.display_text or task.seg.tts_text)
        self.broker.publish_threadsafe(
            task.session_id,
            {
                "type": "segment_ready",
                "playback_client": task.playback_client,
                "turn_id": task.turn_id,
                "branch_id": task.branch_id,
                "message_id": task.message_id,
                "swipe_id": task.swipe_id,
                "seg_idx": task.seg.seg_idx,
                "revision": task.revision,
                "is_reroll": task.is_reroll,
                "display_text": task.seg.display_text,
                "tts_text": task.seg.tts_text,
                "emotion": emo_id,
                "intent": task.seg.intent,
                "pause_after_ms": int(task.seg.pause_after_ms if pause_after_ms is None else pause_after_ms),
                "duration_ms": dur_ms,
                "synthesis_ms": synthesis_ms,
                "audio_url": audio_url,
                "avatar_cue": cue,
            },
        )
