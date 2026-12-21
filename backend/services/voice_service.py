# -*- coding: utf-8 -*-
"""语音按需朗读、单句重抽、单情绪试听与双句跨情绪 A/B 平滑对比试听服务。"""
from __future__ import annotations

import asyncio
import os
import random
import re
import tempfile
import threading
import uuid
from contextlib import suppress
from pathlib import Path
from typing import Any, Dict, Optional

import soundfile as sf

from backend.core.config_manager import load_user_config
from backend.core.paths import AUDIO_CACHE_DIR
from backend.llm.stream_parser import DirectorSegment, clean_for_tts, prepare_spoken_text
from backend.services.prompt_service import _load_domain_json, strip_director_tags_for_display
from backend.services.runtime import AppRuntime
from backend.storage.repositories.session_repo import require_active_writable_branch
from backend.voice.speech_pipeline import can_render_segment, resolve_voice_runtime_flags
from backend.voice.transition_matrix import resolve_transition_smoothing


class ReadingConflict(ValueError):
    """The requested speech no longer belongs to the active conversation."""


def enqueue_swipe_synthesis(
    rt: AppRuntime,
    session_id: str,
    message_id: str,
    swipe_id: Optional[str] = None,
    single_seg_idx: Optional[int] = None,
    emotion_override: Optional[str] = None,
    speed_override: Optional[float] = None,
    fixed_seed: Optional[int] = None,
    playback_client: str = "",
) -> Dict[str, Any]:
    """按需合成某条已有回复（例如 Turn-0 开场白朗读、历史朗读或单句情绪重抽）。"""
    pipeline = rt.pipeline
    pack = getattr(rt, "active_pack", None)
    if pipeline is None or not rt.tts_ready:
        raise RuntimeError(rt.tts_error or "本地语音引擎尚未就绪")

    cfg = load_user_config()
    voice_cfg = cfg.get("voice_settings", {})
    strip_actions = bool(voice_cfg.get("strip_stage_actions", True))
    transition_smoothing = float(voice_cfg.get("emotion_transition_smoothing", 0.35))
    smoothing_mode = str(voice_cfg.get("smoothing_mode", "auto"))
    is_cv3, lora_enabled, natural_breath_enabled = resolve_voice_runtime_flags(pipeline.engine, voice_cfg)
    compact_pauses = bool(voice_cfg.get("cosyvoice_compact_pauses", True))
    paralinguistic_enabled = bool(voice_cfg.get("cosyvoice_paralinguistic_enabled", True))
    instruct_enabled = bool(voice_cfg.get("cosyvoice_instruct_enabled", True))
    allow_para = bool(is_cv3 and paralinguistic_enabled)
    hw_accel_enabled = bool(voice_cfg.get("cosyvoice_hw_accel", True))
    yield_stage_gpu = bool(voice_cfg.get("tts_yield_stage_gpu", True))
    allow_soundboard = bool(voice_cfg.get("allow_soundboard", True))
    speed_mult = float(voice_cfg.get("speed_multiplier", 1.0))
    anchor_alpha_ov = voice_cfg.get("anchor_alpha_override")
    alpha_val = float(anchor_alpha_ov) if anchor_alpha_ov is not None else None

    with rt.db.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        msg = conn.execute(
            """SELECT m.branch_id, m.active_swipe_index, s.preset_id FROM messages m
               JOIN sessions s ON s.id=m.session_id WHERE m.id=? AND m.session_id=?""", (message_id, session_id),
        ).fetchone()
        if not msg:
            raise KeyError(f"消息不存在: {message_id}")
        branch_id = str(msg["branch_id"])
        require_active_writable_branch(conn, session_id, branch_id, expected_character_id=getattr(pack, "id", None))
        if swipe_id:
            sw = conn.execute("SELECT * FROM swipes WHERE id = ? AND message_id = ?", (swipe_id, message_id)).fetchone()
        else:
            sw = conn.execute(
                "SELECT * FROM swipes WHERE message_id = ? AND swipe_index = ?",
                (message_id, int(msg["active_swipe_index"])),
            ).fetchone()
        if not sw:
            raise KeyError("找不到对应的 Swipe 版本")
        if sw["swipe_index"] != msg["active_swipe_index"]:
            raise ReadingConflict("回复版本已切换，请从当前版本重新朗读。")
        sw_id = str(sw["id"])

        seg_rows = (
            conn.execute(
                "SELECT * FROM speech_segments WHERE swipe_id = ? AND seg_idx = ? ORDER BY revision DESC LIMIT 1",
                (sw_id, single_seg_idx),
            ).fetchall()
            if single_seg_idx is not None
            else []
        )

        # Chat admission holds the same SQLite writer reservation. A late read
        # must never advance the epoch of a reply that is still being written.
        if rt.guard.is_generating(session_id, include_readings=False):
            raise ReadingConflict("正在生成回复，请等回复完成后再朗读。")
        if pipeline is not rt.pipeline or not rt.tts_ready:
            raise ReadingConflict("语音引擎已切换，请重新朗读。")
        turn_id, epoch, cancel_ev = rt.guard.next_turn(session_id, kind="reading")
    try:
        if playback_client:
            # A full queue can hold the POST for seconds. The initiating page
            # needs an exact turn to stop before the first clip is available.
            rt.broker.publish_threadsafe(session_id, {
                "type": "reading_started", "turn_id": turn_id, "epoch": epoch,
                "branch_id": branch_id, "message_id": message_id, "swipe_id": sw_id,
                "playback_client": playback_client,
            })
        seed = random.randint(100, 99999) if fixed_seed is None else fixed_seed
        preset_id = str(msg["preset_id"] or cfg.get("active_preset_id") or "default_companion")
        rules = _load_domain_json("presets", preset_id, "default_companion", pack).get("regex_rules") or []

        def enqueue(**kwargs):
            if cancel_ev.is_set() or pipeline is not rt.pipeline:
                return False
            return pipeline.enqueue_segment(**kwargs)

        def original_segments():
            raw = str(sw["raw_content"] or sw["display_text"] or "").strip()
            return strip_director_tags_for_display(
                raw, strip_stage_actions=strip_actions, allow_paralinguistic=allow_para,
            )[1]

        if single_seg_idx is not None and seg_rows:
            prev = dict(seg_rows[0])
            new_rev = int(prev["revision"]) + 1
            text, spoken = prev["display_text"] or "", prev["tts_text"] or ""
            src_text = (spoken or text) if is_cv3 else (text or spoken)
            seg = DirectorSegment(
                seg_idx=int(prev["seg_idx"]),
                display_text=str(prev["display_text"]),
                tts_text=prepare_spoken_text(
                    src_text,
                    rules,
                    strip_stage_actions=strip_actions,
                    hotwords=pipeline.hotwords,
                    preserve_paralinguistic=allow_para,
                    normalize_zh_numbers=is_cv3,
                ),
                emotion=emotion_override or str(prev["emotion_id"]),
                intent=str(prev["intent"]),
                speed=float(speed_override or prev["speed"]),
                pause_after_ms=int(prev["pause_after_ms"]),
                explicit_pause=True,
            )
            if not src_text.strip():
                # Pure effects store empty text. Their cue is in the original
                # director tag, never in the persisted audio filename.
                seg.sfx = next((s.sfx for s in original_segments() if s.seg_idx == single_seg_idx and not s.tts_text), "")
            if not can_render_segment(seg, pipeline, allow_soundboard):
                return {"turn_id": turn_id, "epoch": epoch, "queued_segments": 0}
            accepted = enqueue(
                session_id=session_id,
                branch_id=branch_id,
                message_id=message_id,
                swipe_id=sw_id,
                turn_id=turn_id,
                epoch=epoch,
                cancel_event=cancel_ev,
                seg=seg,
                seed=seed,
                synthesis_seed=fixed_seed,
                explicit_speed=bool(speed_override),
                playback_client=playback_client,
                revision=new_rev,
                is_reroll=True,
                transition_smoothing=transition_smoothing,
                smoothing_mode=smoothing_mode,
                natural_breath_enabled=natural_breath_enabled,
                allow_soundboard=allow_soundboard,
                anchor_alpha_override=alpha_val,
                speed_multiplier=speed_mult,
                lora_enabled=lora_enabled,
                hw_accel=hw_accel_enabled,
                yield_stage_gpu=yield_stage_gpu,
                compact_pauses=compact_pauses,
                paralinguistic_enabled=paralinguistic_enabled,
                instruct_enabled=instruct_enabled,
            )
            if accepted is False:
                raise RuntimeError("本次朗读已取消或队列繁忙，请稍后重试。")
            # Keep the historical enqueue hint. Overlapping writers can advance it before segment_ready.
            return {"turn_id": turn_id, "epoch": epoch, "queued_segments": 1, "revision": new_rev, "revision_pending": True}

        segs = original_segments()
        if single_seg_idx is not None:
            segs = [s for s in segs if s.seg_idx == single_seg_idx]
        queued = 0
        for s in segs:
            if cancel_ev.is_set() or pipeline is not rt.pipeline:
                break
            if s.tts_text:
                s.tts_text = prepare_spoken_text(
                    s.tts_text,
                    rules,
                    strip_stage_actions=strip_actions,
                    hotwords=pipeline.hotwords,
                    preserve_paralinguistic=allow_para,
                    normalize_zh_numbers=is_cv3,
                )
            if not can_render_segment(s, pipeline, allow_soundboard):
                continue
            if emotion_override:
                s.emotion = emotion_override
            if speed_override:
                s.speed = float(speed_override)
            accepted = enqueue(
                session_id=session_id,
                branch_id=branch_id,
                message_id=message_id,
                swipe_id=sw_id,
                turn_id=turn_id,
                epoch=epoch,
                cancel_event=cancel_ev,
                seg=s,
                seed=seed,
                synthesis_seed=fixed_seed,
                explicit_speed=bool(speed_override),
                playback_client=playback_client,
                is_reroll=single_seg_idx is not None,
                transition_smoothing=transition_smoothing,
                smoothing_mode=smoothing_mode,
                natural_breath_enabled=natural_breath_enabled,
                allow_soundboard=allow_soundboard,
                anchor_alpha_override=alpha_val,
                speed_multiplier=speed_mult,
                lora_enabled=lora_enabled,
                hw_accel=hw_accel_enabled,
                yield_stage_gpu=yield_stage_gpu,
                compact_pauses=compact_pauses,
                paralinguistic_enabled=paralinguistic_enabled,
                instruct_enabled=instruct_enabled,
            )
            if accepted is False:
                if not queued:
                    raise RuntimeError("本次朗读已取消或队列繁忙，请稍后重试。")
                break
            queued += 1
        return {"turn_id": turn_id, "epoch": epoch, "queued_segments": queued}
    finally:
        rt.guard.release_turn(turn_id)


class PreviewSaveError(RuntimeError):
    """The worker rendered audio but could not publish a complete set of files."""


def _check_preview(cancel: threading.Event) -> None:
    if cancel.is_set():
        raise RuntimeError("试听已取消")


_MAX_PREVIEW_SETS = 64
_MAX_PREVIEW_BYTES = 128 * 1024 * 1024
_PREVIEW_NAME = re.compile(r"preview_([0-9a-f]{32})_(?:sample|first|second_raw|second_smoothed)\.wav")
_PREVIEW_LOCK = threading.Lock()


def _prune_previews(current: str) -> None:
    """Only manage new, disposable previews. Chat audio and legacy names may be referenced."""
    groups = {}
    with os.scandir(AUDIO_CACHE_DIR) as entries:
        for entry in entries:
            match = _PREVIEW_NAME.fullmatch(entry.name)
            if not match or not entry.is_file(follow_symlinks=False):
                continue
            stat = entry.stat(follow_symlinks=False)
            groups.setdefault(match[1], []).append((stat.st_mtime_ns, stat.st_size, Path(entry.path)))

    count = len(groups)
    size = sum(n for group in groups.values() for _, n, _ in group)
    for tag in sorted(groups, key=lambda key: max(t for t, _, _ in groups[key])):
        if count <= _MAX_PREVIEW_SETS and size <= _MAX_PREVIEW_BYTES:
            break
        if tag == current:
            continue
        for _, n, path in groups[tag]:
            path.unlink(missing_ok=True)
            size -= n
        count -= 1


def _publish_previews(clips, cancel: threading.Event):
    """Stage every WAV before returning any URL. A failed A/B set leaves no partial download."""
    _check_preview(cancel)
    tag = uuid.uuid4().hex
    published = []
    result = {}
    try:
        AUDIO_CACHE_DIR.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=AUDIO_CACHE_DIR) as directory:
            staged = []
            for key, clip in clips.items():
                _check_preview(cancel)
                name = f"preview_{tag}_{key}.wav"
                tmp = Path(directory) / name
                sf.write(str(tmp), clip.audio, clip.sample_rate, subtype="PCM_16")
                staged.append((tmp, AUDIO_CACHE_DIR / name))
                result[key] = {"audio_url": f"/api/audio/{name}", "duration_ms": clip.duration_ms,
                               "emotion_id": clip.emotion_id}
            with _PREVIEW_LOCK:
                for tmp, target in staged:
                    _check_preview(cancel)
                    if target.exists():
                        raise FileExistsError()
                    tmp.replace(target)
                    published.append(target)
                _check_preview(cancel)
                # An older preview may still be open on Windows. Retry on the next audition.
                with suppress(OSError):
                    _prune_previews(tag)
    except (OSError, RuntimeError) as exc:
        for path in published:
            with suppress(OSError):
                path.unlink(missing_ok=True)
        _check_preview(cancel)
        raise PreviewSaveError("试听文件保存失败，请检查磁盘空间和写入权限。") from exc
    return result


async def audition_single_emotion(
    rt: AppRuntime,
    *,
    emotion_id: str,
    text: str,
    speed: Optional[float] = None,
    anchor_alpha: Optional[float] = None,
    cancel: threading.Event | None = None,
) -> Dict[str, Any]:
    if rt.tts_engine is None or not rt.tts_ready:
        raise RuntimeError(rt.tts_error or "TTS 引擎未就绪")

    cancel = cancel or threading.Event()
    cfg = load_user_config()
    voice_cfg = cfg.get("voice_settings", {})
    eff_alpha = anchor_alpha if anchor_alpha is not None else voice_cfg.get("anchor_alpha_override")
    is_cv3, lora_enabled, _ = resolve_voice_runtime_flags(rt.tts_engine, voice_cfg)
    compact_pauses = bool(voice_cfg.get("cosyvoice_compact_pauses", True))
    paralinguistic_enabled = bool(voice_cfg.get("cosyvoice_paralinguistic_enabled", True))
    instruct_enabled = bool(voice_cfg.get("cosyvoice_instruct_enabled", True))
    hw_accel_enabled = bool(voice_cfg.get("cosyvoice_hw_accel", True))
    yield_stage_gpu = bool(voice_cfg.get("tts_yield_stage_gpu", True))
    speed_mult = float(voice_cfg.get("speed_multiplier", 1.0))
    eff_speed = speed
    if is_cv3:
        if eff_speed is None and abs(speed_mult - 1.0) >= 0.015:
            eff_speed = max(0.75, min(1.30, speed_mult))
        elif eff_speed is not None and abs(float(eff_speed) - 1.0) < 0.015:
            eff_speed = None

    def _run():
        _check_preview(cancel)
        extra_kwargs: Dict[str, Any] = {}
        if is_cv3:
            extra_kwargs["lora_enabled"] = lora_enabled
            if getattr(rt.tts_engine, "supports_hw_accel", False):
                extra_kwargs["hw_accel"] = hw_accel_enabled
            if getattr(rt.tts_engine, "supports_cv3_refactor_options", False):
                extra_kwargs["compact_pauses"] = compact_pauses
                extra_kwargs["paralinguistic_enabled"] = paralinguistic_enabled
                extra_kwargs["instruct_enabled"] = instruct_enabled
        yield_cb = getattr(rt, "on_tts_yield_gpu", None)
        if yield_stage_gpu and callable(yield_cb):
            try:
                yield_cb(True)
            except Exception:
                pass
        try:
            spoken = clean_for_tts(
                text,
                hotwords=rt.hotwords,
                preserve_paralinguistic=bool(is_cv3 and paralinguistic_enabled),
            )
            return rt.tts_engine.synthesize_sentence(  # type: ignore[union-attr]
                text=spoken,
                emotion_id=emotion_id,
                speed=eff_speed,
                anchor_alpha=float(eff_alpha) if eff_alpha is not None else None,
                seed=42,
                cancel_event=cancel,
                **extra_kwargs,
            )
        finally:
            if yield_stage_gpu and callable(yield_cb):
                try:
                    yield_cb(False)
                except Exception:
                    pass

    clip = await asyncio.to_thread(_run)
    result = await asyncio.to_thread(_publish_previews, {"sample": clip}, cancel)
    return result["sample"]


async def audition_emotion_transition_ab(
    rt: AppRuntime,
    *,
    first_emotion_id: str,
    second_emotion_id: str,
    first_text: str,
    second_text: str,
    smoothing: Optional[float] = None,
    cancel: threading.Event | None = None,
) -> Dict[str, Any]:
    """生成跨情绪双句过渡 A/B 对比试听组：前句 A + 无平滑原生 B0 + 当前平滑度 B1。"""
    if rt.tts_engine is None or not rt.tts_ready:
        raise RuntimeError(rt.tts_error or "TTS 引擎未就绪")

    cfg = load_user_config()
    voice_cfg = cfg.get("voice_settings", {})
    smoothing_mode = str(voice_cfg.get("smoothing_mode", "auto"))
    manual_smooth = float(voice_cfg.get("emotion_transition_smoothing", 0.35))
    if smoothing is None:
        eff_smooth = resolve_transition_smoothing(
            prev_emotion_id=first_emotion_id,
            cur_emotion_id=second_emotion_id,
            smoothing_mode=smoothing_mode,
            manual_smoothing=manual_smooth,
        )
    else:
        eff_smooth = float(smoothing)
    alpha_ov = voice_cfg.get("anchor_alpha_override")
    alpha_val = float(alpha_ov) if alpha_ov is not None else None
    speed_mult = float(voice_cfg.get("speed_multiplier", 1.0))

    rec_a = rt.recipes.get(first_emotion_id) or rt.recipes.get("default_warm")
    rec_b = rt.recipes.get(second_emotion_id) or rt.recipes.get("default_warm")
    spd_a = max(0.75, min(1.30, (rec_a.default_speed if rec_a else 1.0) * speed_mult))
    spd_b_raw = max(0.75, min(1.30, (rec_b.default_speed if rec_b else 1.0) * speed_mult))

    ev = cancel or threading.Event()

    def _run():
        _check_preview(ev)
        clip_a = rt.tts_engine.synthesize_sentence(  # type: ignore[union-attr]
            text=clean_for_tts(first_text, hotwords=rt.hotwords),
            emotion_id=first_emotion_id,
            speed=spd_a if speed_mult != 1.0 else None,
            anchor_alpha=alpha_val,
            seed=108,
            cancel_event=ev,
            transition_smoothing=0.0,
        )
        _check_preview(ev)
        clip_b_raw = rt.tts_engine.synthesize_sentence(  # type: ignore[union-attr]
            text=clean_for_tts(second_text, hotwords=rt.hotwords),
            emotion_id=second_emotion_id,
            speed=spd_b_raw if speed_mult != 1.0 else None,
            anchor_alpha=alpha_val,
            seed=209,
            cancel_event=ev,
            prev_emotion_id=None,
            prev_speed=None,
            transition_smoothing=0.0,
        )
        _check_preview(ev)
        clip_b_smooth = rt.tts_engine.synthesize_sentence(  # type: ignore[union-attr]
            text=clean_for_tts(second_text, hotwords=rt.hotwords),
            emotion_id=second_emotion_id,
            speed=None if speed_mult == 1.0 else spd_b_raw,
            anchor_alpha=alpha_val,
            seed=209,
            cancel_event=ev,
            prev_emotion_id=first_emotion_id,
            prev_speed=spd_a,
            transition_smoothing=eff_smooth,
        )
        return _publish_previews({"first": clip_a, "second_raw": clip_b_raw, "second_smoothed": clip_b_smooth}, ev)

    urls = await asyncio.to_thread(_run)
    return {"smoothing": round(eff_smooth, 3), **urls}
