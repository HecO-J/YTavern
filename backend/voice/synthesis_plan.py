"""Sentence planning and atomic WAV persistence, independent of worker lifetime."""
from __future__ import annotations

import errno
import os
import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, Literal, Optional

import soundfile as sf

from backend.avatar.expression_profile import StageExpressionProfile
from backend.llm.stream_parser import DirectorSegment
from backend.storage.db import TavernDB, utc_now_iso
from backend.voice.base import BaseTTSEngine, EmotionRecipe
from backend.voice.cosyvoice_process import resolve_cosyvoice_speed, short_empathy_style
from backend.voice.transition_matrix import resolve_cross_emotion_pause_bonus_ms, resolve_transition_smoothing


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


def segment_source(task: _TTSTask, soundboard: dict[str, list[Path]]) -> Literal["sound", "speech"]:
    seg = task.seg
    if task.allow_soundboard and seg.sfx and not seg.tts_text and seg.sfx in soundboard:
        return "sound"
    if not seg.tts_text:
        # A sound may have been removed after admission. A queued segment
        # still needs a terminal event so the listener can finish waiting.
        raise RuntimeError("这一段没有可用的语音或音效。")
    return "speech"


def _target_speed(task: _TTSTask, rec: EmotionRecipe | None, is_cv3: bool) -> float | None:
    seg = task.seg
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
    return target_speed


@dataclass(frozen=True)
class SynthesisPlan:
    emotion: str
    recipe: EmotionRecipe | None
    is_cv3: bool
    prev_emotion: str | None
    prev_speed: float | None
    smoothing: float
    target_speed: float | None
    effective_speed: float
    style: str
    use_stream: bool

    def engine_options(self, engine: BaseTTSEngine, task: _TTSTask) -> dict:
        hw_kwargs = {"hw_accel": task.hw_accel} if getattr(engine, "supports_hw_accel", False) else {}
        refactor_kwargs = (
            {
                "compact_pauses": task.compact_pauses,
                "paralinguistic_enabled": task.paralinguistic_enabled,
                "instruct_enabled": task.instruct_enabled,
                "instruct_override": self.style,
            }
            if getattr(engine, "supports_cv3_refactor_options", False)
            else {}
        )
        if self.is_cv3 or self.use_stream:
            return {"lora_enabled": task.lora_enabled, **hw_kwargs, **refactor_kwargs}
        return {}

    def pause_ms(self, task: _TTSTask) -> int:
        seg, rec = task.seg, self.recipe
        effective_pause_ms = int(seg.pause_after_ms)
        if self.is_cv3 and not getattr(seg, "explicit_pause", False) and rec is not None:
            base_pause = (
                int(rec.cosyvoice_pause_ms)
                if (task.compact_pauses and getattr(rec, "cosyvoice_pause_ms", None) is not None)
                else int(rec.default_pause_ms)
            )
            effective_pause_ms = base_pause + resolve_cross_emotion_pause_bonus_ms(self.prev_emotion, self.emotion, self.smoothing)
        return effective_pause_ms


def plan_sentence(
    engine: BaseTTSEngine, task: _TTSTask, rec: EmotionRecipe | None, emo_id: str,
    is_cv3: bool, profile: StageExpressionProfile | None,
    turn_states: dict[tuple[str, int], tuple[str, float]], session_states: dict[str, tuple[str, float]],
) -> SynthesisPlan:
    seg = task.seg
    turn_key = (task.session_id, task.turn_id)
    is_cross_turn = False
    if task.is_reroll:
        prev_emo, prev_spd = None, None
    elif turn_key in turn_states:
        prev_emo, prev_spd = turn_states[turn_key]
    elif task.session_id in session_states:
        prev_emo, prev_spd = session_states[task.session_id]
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
    target_speed = _target_speed(task, rec, is_cv3)
    effective_speed = float(target_speed if target_speed is not None else (rec.default_speed if rec else 1.0))
    seg_style = str(getattr(seg, "style", "") or "").strip()
    has_instruct = bool(
        is_cv3
        and task.instruct_enabled
        and ((rec is not None and getattr(rec, "instruct_text", "").strip()) or seg_style
             or short_empathy_style(rec, seg.tts_text))
    )
    use_stream = should_stream_task(
        engine,
        stream_enabled=task.stream_first_sentence,
        seg_idx=seg.seg_idx,
        is_reroll=task.is_reroll,
        effective_speed=effective_speed,
        has_instruct=has_instruct,
    )
    return SynthesisPlan(
        emotion=emo_id, recipe=rec, is_cv3=is_cv3, prev_emotion=prev_emo, prev_speed=prev_spd,
        smoothing=eff_smooth, target_speed=target_speed, effective_speed=effective_speed,
        style=seg_style, use_stream=use_stream,
    )


def persist_wav_bytes(
    db: TavernDB, cache_dir: Path, publish: Callable[[Path, Path], None],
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
    staged = tempfile.NamedTemporaryFile(mode="w+b", dir=cache_dir, prefix=".tts-", suffix=".part", delete=False)
    pending = Path(staged.name)
    published = None
    try:
        with staged:
            sf.write(staged, audio, sr, format="WAV", subtype="PCM_16")
            staged.flush()
            os.fsync(staged.fileno())
        with db.connect() as conn:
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
                destination = cache_dir / name
                # A branch of an older database can retain an alias even after its file has gone missing.
                shared = conn.execute(
                    "SELECT 1 FROM speech_segments WHERE audio_rel_path=? LIMIT 1", (relative,),
                ).fetchone()
                if not shared:
                    try:
                        publish(pending, destination)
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


def publish_new_wav(pending: Path, destination: Path) -> None:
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
