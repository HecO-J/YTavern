# -*- coding: utf-8 -*-
"""实时对话轮次执行器：处理新发消息与指定楼层重抽（严格截断未来消息，异步任务全挂异常监控）。"""
from __future__ import annotations

import asyncio
import random
import threading
import uuid
from contextlib import aclosing, nullcontext
from functools import partial
from typing import Any, Dict, List, Literal, Optional

from backend.storage.repositories.playback import begin_playback, has_pending_playback, settle_disconnected
from backend.storage.upload_owners import check_uploads
from backend.core.events import AvatarStateEvent, PlaybackTarget, TurnCancelEvent
from backend.core.config_manager import load_user_config
from backend.core.logging_setup import attach_task_exception_logger, get_logger
from backend.core.security import get_profile_api_key, is_local_model_url, redact_text
from backend.llm.base import ConnectionProfile, GenerationParams
from backend.core.model_selection import ModelSelectionError
from backend.llm.failures import model_failure
from backend.llm.stream_parser import DirectorSegment, DirectorStreamParser, SONG_MARKUP, prepare_spoken_text
from backend.memory.summarizer import summarize_block_async
from backend.prompt.regex_pipeline import RuleLimitError, apply_regex_rules
from backend.prompt.context_budget import ContextBudgetError
from backend.remote.proactive import REMOTE_PROACTIVE_PLAYBACK_CLIENT, PromiseDelivery, build_notification_event
from backend.services.connection_resolver import get_llm_adapter, resolve_connection_from_config
from backend.services.prompt_service import compile_session_prompt, load_session_bundle
from backend.services.runtime import AppRuntime
from backend.services.singing_director import (
    DEFAULT_COOLDOWN_MIN, add_instrumental_aside, issue_song_cue, resolve_turn_cue, unavailable_song_notice,
)
from backend.services.vision_service import VisionFrame, summarize_frames_with_vision_eye
from backend.storage.repositories.primary_timeline import require_latest_round
from backend.storage.repositories.memory_trace import ensure_prompt_current, prompt_stamp, save_receipt
from backend.storage.repositories.recall_turns import discard_pending_recall, reserve_user_recall
from backend.storage.repositories.session_repo import ActiveBranchChanged, CheckpointReadOnly, require_active_writable_branch
from backend.voice.cosyvoice_process import resolve_cosyvoice_speed
from backend.voice.speech_pipeline import can_render_segment, resolve_voice_runtime_flags

_LOGGER = get_logger("services.turn_runner")


def _notify_phone(rt: AppRuntime, bundle: dict, session_id: str, message_id: str, preview: str,
                  kind: Literal["proactive", "reply"], device_id: str | None = None) -> None:
    broker = rt.remote_notifications
    if broker is None or not preview.strip():
        return
    session = bundle.get("session") or {}
    pack = rt.pack_for_session(session) if session else rt.active_pack
    character_id = str(session.get("character_id") or pack.id)
    card = (bundle.get("card") or {}).get("data") or {}
    try:
        event = build_notification_event(kind=kind, character_id=character_id,
                                         character_name=str(card.get("name") or pack.display_name or character_id),
                                         session_id=session_id, message_id=message_id, preview=preview)
        broker.publish(event, target_device_id=device_id)
    except Exception as exc:
        _LOGGER.warning("发布远程通知事件失败: %s", redact_text(repr(exc)))


async def run_chat_turn_task(
    rt: AppRuntime,
    session_id: str,
    user_text: str = "",
    attachments: Optional[List[Dict[str, Any]]] = None,
    regenerate_message_id: Optional[str] = None,
    enable_tts: Optional[bool] = None,
    playback_client: str = "",
    live_voice_call: bool = False,
    turn_source: str = "chat",
    proactive_hint: str = "",
    vision_frames: Optional[list[VisionFrame]] = None,
    expected_branch_id: Optional[str] = None,
    origin_device_id: Optional[str] = None,
    client_idle_timer: bool = False,
    scheduled_promise: PromiseDelivery | None = None,
    expected_character_id: str | None = None,
    prepared_after: str = "",
    expected_song_turn: tuple[int, int] | None = None,
) -> Dict[str, Any]:
    """提交用户消息/新建重抽 Swipe，并在后台挂载带异常捕获的 SSE+TTS 协同任务。"""
    expected_pack = getattr(rt, "active_pack", None)
    expected_revision = rt.db.maintenance.restore_revision
    abandoned = threading.Event()

    def reserve():
        nonlocal user_text, turn_source, proactive_hint
        att_list = attachments or []
        automatic = turn_source in ("proactive", "screen_watch", "sing_outro")
        new_question = not regenerate_message_id and not automatic and bool(user_text.strip() or att_list)
        companion_turn = turn_source in ("proactive", "screen_watch")
        config = load_user_config() if new_question or companion_turn else {}
        v2 = config.get("memory_settings", {}).get("engine_version", "v2") == "v2"
        reserve_recall = new_question and v2
        prefs = config.get("live_voice_settings") if companion_turn else None
        turn_id: Optional[int] = None
        user_msg_id: Optional[str] = None
        cutoff_before_seq: Optional[int] = None
        new_swipe_idx = 0

        try:
            # A branch switch must fall entirely before or after a turn's reservation.
            with rt.messages.write_transaction() as conn:
                restore_revision = rt.db.maintenance.restore_revision
                if abandoned.is_set() or getattr(rt, "shutting_down", False):
                    return {"skipped": True}, None
                if (expected_revision != restore_revision
                        or getattr(rt, "active_pack", None) is not expected_pack
                        or (expected_character_id and expected_pack.id != expected_character_id)):
                    raise ActiveBranchChanged("角色或对话已切换，请刷新后重试。")
                try:
                    branch_id = require_active_writable_branch(conn, session_id, expected_branch_id,
                                                               expected_character_id=expected_character_id)
                except CheckpointReadOnly:
                    if automatic:
                        return {"skipped": True}, None
                    raise
                if client_idle_timer and v2:
                    return {"skipped": True}, None
                if expected_song_turn is not None and not rt.guard.is_valid(session_id, *expected_song_turn):
                    return {"skipped": True}, None
                if automatic and (rt.guard.is_generating(session_id) or has_pending_playback(conn, session_id, branch_id)):
                    return {"skipped": True}, None
                if prefs is not None and (
                    (turn_source == "proactive" and not prefs["proactive_enabled"])
                    or (turn_source == "screen_watch" and not vision_frames)
                    or rt.messages.unanswered_count(session_id, branch_id) >= int(prefs["proactive_max_unanswered"])
                ):
                    return {"skipped": True}, None

                if regenerate_message_id:
                    target_msg = rt.messages.get_message(regenerate_message_id)
                    if (not target_msg or target_msg["session_id"] != session_id or target_msg["branch_id"] != branch_id
                            or target_msg["role"] != "assistant"):
                        raise ValueError("只能对当前分支的助手楼层重抽生成")
                    asst_msg_id = regenerate_message_id
                    cutoff_before_seq = int(target_msg["seq"])
                    if target_msg.get("source") in ("proactive", "screen_watch", "sing_outro"):
                        turn_source = target_msg["source"]
                        if turn_source == "screen_watch":
                            proactive_hint = str(target_msg.get("active_text") or "")
                    else:
                        previous = conn.execute("""SELECT m.role,s.display_text FROM messages m JOIN swipes s
                            ON s.message_id=m.id AND s.swipe_index=m.active_swipe_index WHERE m.branch_id=? AND m.seq<?
                            ORDER BY m.seq DESC LIMIT 1""", (branch_id, cutoff_before_seq)).fetchone()
                        user_text = previous["display_text"] if previous and previous["role"] == "user" else ""
                    # Reject a locked turn before cancelling the current listener.
                    require_latest_round(conn, target_msg)
                elif automatic:
                    # A silent, failed or cancelled observation creates no DB row.
                    asst_msg_id = f"msg_{uuid.uuid4().hex[:10]}"
                    asst_swipe_id = f"swp_{uuid.uuid4().hex[:10]}"
                elif new_question:
                    checked = check_uploads(conn, att_list, expected_pack.id, legacy=expected_pack.legacy_data_fallback,
                                            device=origin_device_id, bind=True) if att_list else []
                    user_msg_id, asst_msg_id, asst_swipe_id = rt.messages.create_turn_messages(
                        session_id, branch_id, user_text.strip(), checked, model_id="", connection=conn,
                    )
                    if reserve_recall:
                        reserve_user_recall(conn, session_id, branch_id, asst_msg_id)
                else:
                    asst_msg_id, asst_swipe_id = rt.messages.create_proactive_assistant_message(
                        session_id, branch_id, "chat", connection=conn,
                    )
                previous_cuts = settle_disconnected(conn, session=session_id, cancel=rt.cancel_disconnected_playback)
                if regenerate_message_id:
                    # Settle an older voice retry first. An unheard attempt must
                    # not consume an index in the list of selectable replies.
                    asst_swipe_id, new_swipe_idx = rt.messages.add_swipe_placeholder(
                        asst_msg_id, "", stage=True, connection=conn,
                    )
                track_playback = bool(live_voice_call and playback_client and rt.tts_ready and rt.pipeline and
                                      (enable_tts if enable_tts is not None else load_user_config()["voice_settings"].get("auto_play", True)))
                turn_id, epoch, cancel_ev = rt.guard.next_turn(session_id, kind="voice" if track_playback else "chat")
                if track_playback:
                    rt.guard.bind_playback(session_id, turn_id, PlaybackTarget(branch_id, asst_msg_id, asst_swipe_id,
                                                                              restore_revision, playback_client), require_receipt=True,
                                           deferred_message=automatic)
                if track_playback and not automatic:
                    begin_playback(conn, asst_swipe_id, turn_id, playback_client)

            for cut in previous_cuts:
                rt.broker.publish_threadsafe(session_id, cut)
            launch = partial(
                _execute_turn_stream,
                rt=rt,
                session_id=session_id,
                branch_id=branch_id,
                asst_msg_id=asst_msg_id,
                asst_swipe_id=asst_swipe_id,
                swipe_index=new_swipe_idx,
                cutoff_before_seq=cutoff_before_seq,
                turn_id=turn_id,
                epoch=epoch,
                cancel_ev=cancel_ev,
                enable_tts=enable_tts,
                playback_client=playback_client,
                track_playback=track_playback,
                turn_source=turn_source,
                proactive_hint=proactive_hint,
                vision_frames=vision_frames,
                user_request=user_text,
                origin_device_id=origin_device_id,
                continuation=not regenerate_message_id and not automatic and not new_question,
                restore_revision=restore_revision,
                scheduled_promise=scheduled_promise,
                prepared_after=prepared_after if turn_source == "sing_outro" and not regenerate_message_id else "",
            )
        except BaseException:
            if turn_id is not None:
                rt.guard.release_turn(turn_id)
            raise

        return {
            "turn_id": turn_id,
            "epoch": epoch,
            "branch_id": branch_id,
            "user_message_id": user_msg_id,
            "assistant_message_id": asst_msg_id,
            "swipe_id": asst_swipe_id,
            "swipe_index": new_swipe_idx,
        }, launch

    async def admit():
        # Serialize admission in arrival order, without blocking the SSE loop or
        # occupying one pool thread per waiter behind SQLite's single writer.
        async with getattr(rt, "turn_admission", nullcontext()):
            result, launch = await asyncio.to_thread(reserve)
            if launch is not None:
                turn_id = result["turn_id"]
                try:
                    task = asyncio.create_task(launch())
                except BaseException:
                    rt.guard.release_turn(turn_id)
                    raise
                rt.track_task(task)
                attach_task_exception_logger(task, f"chat_turn_{session_id}_{turn_id}")
            return result

    admission = asyncio.create_task(admit())
    try:
        return await asyncio.shield(admission)
    except asyncio.CancelledError:
        # Before admission a disconnected client may withdraw. Once committed,
        # always launch the owner of the reserved turn, even if the HTTP task left.
        abandoned.set()
        rt.track_task(admission)
        attach_task_exception_logger(admission, "chat_admission")
        raise


async def _execute_turn_stream(
    rt: AppRuntime,
    session_id: str,
    branch_id: str,
    asst_msg_id: str,
    asst_swipe_id: str,
    swipe_index: int,
    cutoff_before_seq: Optional[int],
    turn_id: int,
    epoch: int,
    cancel_ev: TurnCancelEvent,
    enable_tts: Optional[bool],
    playback_client: str = "",
    turn_source: str = "chat",
    proactive_hint: str = "",
    vision_frames: Optional[list[VisionFrame]] = None,
    user_request: str = "",
    origin_device_id: Optional[str] = None,
    continuation: bool = False,
    track_playback: bool = False,
    restore_revision: int | None = None,
    scheduled_promise: PromiseDelivery | None = None,
    prepared_after: str = "",
) -> None:
    maintenance = rt.db.maintenance
    if restore_revision is None:
        with maintenance.connection():
            restore_revision = maintenance.restore_revision

    def cancelled():
        return cancel_ev.is_set() or not rt.guard.is_valid(session_id, turn_id, epoch)

    def keep_stopped_reply():
        # Explicit stop may finish the same swipe. A cut, edit, database restore
        # or later admission always wins when commit_reply checks again.
        return cancel_ev.keep_generated and rt.guard.is_last_stop(session_id, epoch)

    stream_open = False
    reply_committed = False
    ui_parts: List[str] = []
    vision_bundle = None

    def publish_cancelled():
        nonlocal stream_open
        stream_open = False
        rt.broker.publish_threadsafe(session_id, {"type": "turn_completed", "turn_id": turn_id, "epoch": epoch,
            "message_id": asst_msg_id, "swipe_id": asst_swipe_id, "cancelled": True, "tts_expected": False,
            "thought_text": "", "raw_content": "", "display_text": "", "usage": {}})

    def restored():
        # Check under maintenance admission, before publishing work into the current database.
        if maintenance.restore_revision == restore_revision:
            return False
        publish_cancelled()
        return True

    automatic = cutoff_before_seq is None and turn_source in ("proactive", "screen_watch", "sing_outro")
    # A foreground send already has an acknowledged placeholder while prompt
    # compilation is running. Its cancellation also needs a terminal event.
    stream_open = not automatic
    try:
        if cancelled():
            return
        summary = ""
        if vision_frames:
            vision_bundle = load_session_bundle(rt, session_id, branch_id=branch_id)
            if not vision_bundle["profile"].id:
                raise ModelSelectionError()
            if not vision_bundle["profile"].supports_vision:
                eye_prefs = vision_bundle["config"].get("vision_settings") or {}
                if eye_prefs.get("vision_model_id") and eye_prefs.get("vision_provider_id"):
                    summary = await cancel_ev.interruptible(summarize_frames_with_vision_eye(
                        vision_bundle["config"], vision_frames, proactive_hint or turn_source,
                    )) or ""
                vision_frames = None
                if cancelled():
                    return
                if turn_source == "screen_watch" and not summary:
                    rt.broker.publish_threadsafe(session_id, {"type": "turn_skipped", "turn_id": turn_id})
                    return
        if scheduled_promise is not None:
            # A reminder becomes a prompt hint before delivery is committed.
            # An intervening edit must prevent even the provider from seeing it.
            current = await asyncio.to_thread(prompt_stamp, rt.db, scheduled_promise.character_id)
            if rt.active_pack.id != scheduled_promise.character_id or current != scheduled_promise.memory_stamp:
                rt.broker.publish_threadsafe(session_id, {"type": "turn_skipped", "turn_id": turn_id})
                return
        bundle, compiled = await asyncio.to_thread(compile_session_prompt,
            rt,
            session_id,
            branch_id=branch_id,
            draft_user_text="",
            read_only=False,
            turn_is_current=lambda: not cancelled(),
            defer_until_model_event=True,
            assistant_message_id=asst_msg_id,
            assistant_swipe_id=asst_swipe_id,
            continuation=continuation,
            enable_tts=enable_tts,
            cutoff_before_seq=cutoff_before_seq,
            turn_source=turn_source,
            proactive_hint=proactive_hint,
            ephemeral_vision_frames=vision_frames,
            ephemeral_vision_summary=summary,
            bundle=vision_bundle,
        )
        if scheduled_promise is not None and bundle.get("memory_stamp") != scheduled_promise.memory_stamp:
            rt.broker.publish_threadsafe(session_id, {"type": "turn_skipped", "turn_id": turn_id})
            return
        if cancelled():
            return
        cfg = bundle["config"]
        preset = bundle["preset"]
        profile: ConnectionProfile = bundle["profile"]
        regex_rules = preset.get("regex_rules") or []
        voice_cfg = cfg.get("voice_settings", {})
        # Only a live call ties the saved text to playback receipts. Retiring
        # a speech worker must leave the model request intact for regular chat.
        speech_cancel = cancel_ev.speech_cancel or cancel_ev
        want_tts = (bool(voice_cfg.get("auto_play", True)) if enable_tts is None else bool(enable_tts)) and (
            rt.pipeline is not None and rt.tts_ready and not speech_cancel.is_set()
        )
        if want_tts:
            rt.guard.bind_playback(session_id, turn_id,
                                   PlaybackTarget(branch_id, asst_msg_id, asst_swipe_id, restore_revision, playback_client),
                                   require_receipt=track_playback, deferred_message=automatic)
        strip_actions = bool(voice_cfg.get("strip_stage_actions", preset.get("strip_stage_actions_for_tts", True)))
        speed_mult = float(voice_cfg.get("speed_multiplier", 1.0))
        transition_smoothing = float(voice_cfg.get("emotion_transition_smoothing", 0.35))
        smoothing_mode = str(voice_cfg.get("smoothing_mode", "auto"))
        is_cv3, lora_enabled, natural_breath_enabled = resolve_voice_runtime_flags(rt.tts_engine, voice_cfg)
        stream_first_enabled = bool(voice_cfg.get("cosyvoice_stream_first_sentence", False))
        fast_first_clause = bool(voice_cfg.get("cosyvoice_fast_first_clause", True))
        compact_pauses = bool(voice_cfg.get("cosyvoice_compact_pauses", True))
        paralinguistic_enabled = bool(voice_cfg.get("cosyvoice_paralinguistic_enabled", True))
        instruct_enabled = bool(voice_cfg.get("cosyvoice_instruct_enabled", True))
        hw_accel_enabled = bool(voice_cfg.get("cosyvoice_hw_accel", True))
        yield_stage_gpu = bool(voice_cfg.get("tts_yield_stage_gpu", True))
        allow_soundboard = bool(voice_cfg.get("allow_soundboard", True))
        anchor_alpha_ov = voice_cfg.get("anchor_alpha_override")

        compiled_msgs = compiled.messages
        raw_est = max(1, int(round(compiled.total_estimated_tokens / max(0.2, float(bundle.get("token_scale", 1.0))))))

        stream_open = True
        rt.broker.publish_threadsafe(
            session_id,
            {
                "type": "turn_started",
                "turn_id": turn_id,
                "epoch": epoch,
                "branch_id": branch_id,
                "message_id": asst_msg_id,
                "swipe_id": asst_swipe_id,
                "swipe_index": swipe_index,
                "tts_expected": want_tts,
                "track_playback": track_playback,
                "playback_client": playback_client,
                "source": turn_source,
                "estimated_tokens": compiled.total_estimated_tokens,
            },
        )
        rt.broker.publish_threadsafe(
            session_id,
            {
                "type": "avatar_state",
                "data": AvatarStateEvent(state="thinking", emotion="default_warm", turn_id=turn_id,
                                         gaze_target="thinking_away", motion_cue="head_tilt",
                                         extras={"playback_client": playback_client}).to_dict(),
            },
        )

        slash_reply = bundle.get("plugin_slash_reply") if turn_source == "chat" else ""
        api_key = "" if slash_reply else get_profile_api_key(profile.id, base_url=profile.base_url)
        if not prepared_after and not slash_reply and not api_key and not is_local_model_url(profile.base_url):
            raise RuntimeError("key_missing")

        params = GenerationParams(
            temperature=float(preset.get("temperature", 0.85)),
            top_p=float(preset.get("top_p", 0.95)),
            max_tokens=int(preset.get("max_tokens", 2048)),
            presence_penalty=preset.get("presence_penalty"),
            frequency_penalty=preset.get("frequency_penalty"),
            soft_content_char_limit=int(preset.get("soft_content_char_limit", 340)),
        )

        try:
            unit_speed = resolve_cosyvoice_speed(speed_mult) == 1.0
        except (TypeError, ValueError):
            unit_speed = False
        if want_tts and is_cv3 and stream_first_enabled and unit_speed:
            first_clause_max = 10
        elif want_tts and is_cv3 and fast_first_clause:
            first_clause_max = 16
        else:
            first_clause_max = None
        allow_para = bool(is_cv3 and paralinguistic_enabled)
        parser = DirectorStreamParser(
            strip_stage_actions=strip_actions,
            first_clause_max_chars=first_clause_max,
            allow_paralinguistic=allow_para,
        )
        thought_parts: List[str] = []
        raw_parts: List[str] = []
        usage_info = {"prompt_tokens": 0, "cached_tokens": 0, "completion_tokens": 0}
        seed_base = random.randint(100, 99999)
        speech_plan = []
        pipeline = rt.pipeline

        def _dispatch_segments(segs: List[DirectorSegment]) -> None:
            for seg in segs:
                if speech_cancel.is_set() or cancelled() or pipeline is None or pipeline is not rt.pipeline:
                    break
                if not seg.tts_text and not seg.sfx:
                    continue
                if seg.tts_text:
                    seg.tts_text = prepare_spoken_text(
                        seg.tts_text,
                        regex_rules,
                        strip_stage_actions=strip_actions,
                        hotwords=pipeline.hotwords,
                        preserve_paralinguistic=allow_para,
                        normalize_zh_numbers=is_cv3,
                    )
                if not can_render_segment(seg, pipeline, allow_soundboard):
                    continue
                rt.broker.publish_threadsafe(session_id, {"type": "speech_plan", "turn_id": turn_id,
                    "swipe_id": asst_swipe_id, "segments": [*speech_plan, seg.seg_idx]})
                enqueued = pipeline.enqueue_segment(
                    session_id=session_id,
                    branch_id=branch_id,
                    message_id=asst_msg_id,
                    swipe_id=asst_swipe_id,
                    turn_id=turn_id,
                    epoch=epoch,
                    cancel_event=speech_cancel,
                    seg=seg,
                    seed=seed_base,
                    transition_smoothing=transition_smoothing,
                    smoothing_mode=smoothing_mode,
                    natural_breath_enabled=natural_breath_enabled,
                    allow_soundboard=allow_soundboard,
                    anchor_alpha_override=float(anchor_alpha_ov) if anchor_alpha_ov is not None else None,
                    speed_multiplier=speed_mult,
                    playback_client=playback_client,
                    lora_enabled=lora_enabled,
                    stream_first_sentence=stream_first_enabled,
                    hw_accel=hw_accel_enabled,
                    yield_stage_gpu=yield_stage_gpu,
                    compact_pauses=compact_pauses,
                    paralinguistic_enabled=paralinguistic_enabled,
                    instruct_enabled=instruct_enabled,
                )
                if speech_cancel.is_set() or cancelled():
                    break
                if enqueued is not False:
                    speech_plan.append(seg.seg_idx)
                else:
                    rt.broker.publish_threadsafe(session_id, {"type": "tts_error", "turn_id": turn_id,
                        "seg_idx": seg.seg_idx, "playback_client": playback_client, "error": "朗读队列繁忙，请稍后重读。"})

        voice_rule_failed = False
        last_emotion = ""

        async def dispatch(segs: List[DirectorSegment]) -> None:
            nonlocal voice_rule_failed, last_emotion
            if segs:
                last_emotion = segs[-1].emotion
            if not want_tts or voice_rule_failed or not segs or speech_cancel.is_set() or cancelled():
                return
            # Text normalization and a full GPU queue can both block. Preserve sentence order
            # while keeping the server free to deliver SSE and accept the stop request.
            try:
                await asyncio.to_thread(_dispatch_segments, segs)
            except Exception as exc:
                if not speech_cancel.is_set() and not cancelled():
                    _LOGGER.warning("朗读任务提交失败 (turn=%s): %s", turn_id, type(exc).__name__)
                    voice_rule_failed = isinstance(exc, RuleLimitError)
                    rt.broker.publish_threadsafe(session_id, {"type": "tts_error", "turn_id": turn_id,
                        "playback_client": playback_client, "error": "朗读任务提交失败，可以稍后重读。",
                        **({"code": exc.code} if voice_rule_failed else {})})

        async def feed_content(text: str) -> None:
            ui_delta, ready_segs = parser.feed(text)
            if ui_delta:
                ui_parts.append(ui_delta)
                rt.broker.publish_threadsafe(
                    session_id,
                    {"type": "content_delta", "turn_id": turn_id, "message_id": asst_msg_id,
                     "swipe_id": asst_swipe_id, "delta": ui_delta},
                )
            await dispatch(ready_segs)

        memory_stamp = bundle.get("memory_stamp")
        memory_receipt = bundle.get("memory_receipt")
        memory_character = (bundle.get("session") or {}).get("character_id")
        async def receive_reply():
            # Reuse the line written in the original chat turn. Automatic text only becomes
            # visible after the normal cancellation, branch and playback checks below.
            if prepared_after and automatic and turn_source == "sing_outro":
                raw_parts.append(prepared_after)
                return
            if slash_reply:
                raw_parts.append(slash_reply)
                await feed_content(slash_reply)
                return
            adapter = get_llm_adapter(profile.provider_type)
            on_model_accept = bundle.pop("on_model_accept", None)
            if memory_stamp is not None:
                await asyncio.to_thread(ensure_prompt_current, rt.db, memory_character, memory_stamp)
                if cancelled():
                    return
            async with aclosing(adapter.stream_chat(profile, api_key, compiled_msgs, params)) as stream:
                async for ch in stream:
                    if cancelled():
                        break
                    if ch.kind == "error":
                        raise RuntimeError(ch.error_message)
                    if on_model_accept is not None:
                        await asyncio.to_thread(on_model_accept)
                        on_model_accept = None
                        if cancelled():
                            break
                    if ch.kind == "thought_delta":
                        thought_parts.append(ch.text)
                        if not automatic:
                            rt.broker.publish_threadsafe(session_id, {
                                "type": "thought_delta", "turn_id": turn_id, "message_id": asst_msg_id,
                                "swipe_id": asst_swipe_id, "delta": ch.text,
                            })
                    elif ch.kind == "content_delta":
                        raw_parts.append(ch.text)
                        if not automatic:
                            await feed_content(ch.text)
                    elif ch.kind == "usage":
                        usage_info.update(prompt_tokens=ch.prompt_tokens, cached_tokens=ch.cached_tokens,
                                          completion_tokens=ch.completion_tokens)

        try:
            await cancel_ev.interruptible(receive_reply())
        except Exception as exc:
            # Closing an HTTP stream can raise in its async generator's finally
            # block. This must not discard the text already shown before Stop.
            if not keep_stopped_reply():
                raise
            _LOGGER.warning("停止回复后关闭连接失败 (turn=%s): %s", turn_id, type(exc).__name__)

        def skip_automatic():
            nonlocal stream_open
            stream_open = False
            rt.broker.publish_threadsafe(session_id, {"type": "turn_skipped", "turn_id": turn_id})
            rt.broker.publish_threadsafe(session_id, {"type": "avatar_state", "data":
                AvatarStateEvent(state="idle", turn_id=turn_id).to_dict()})

        if automatic:
            if cancelled():
                return
            response = "".join(raw_parts).strip()
            if not response or ((turn_source == "screen_watch" or scheduled_promise) and response == "[SILENT_SKIP]"):
                skip_automatic()
                return
            if scheduled_promise is not None:
                # Scheduled reminders are text-only. Hold all output until the visible swipe and receipt commit.
                delta, _ = parser.feed(response)
                tail, _ = parser.flush()
                ui_parts.extend((delta, tail))
            else:
                def create_observation():
                    with maintenance.connection():
                        if restored():
                            return
                        with rt.messages.write_transaction() as conn:
                            if cancelled():
                                return
                            rt.messages.create_proactive_assistant_message(session_id, branch_id, turn_source, asst_msg_id, asst_swipe_id, connection=conn)
                            if track_playback:
                                begin_playback(conn, asst_swipe_id, turn_id, playback_client)
                    return True
                if not await asyncio.to_thread(create_observation):
                    return
                await feed_content(response)

        if scheduled_promise is None and not cancelled():
            tail_ui, tail_segs = parser.flush()
            if tail_ui:
                ui_parts.append(tail_ui)
                rt.broker.publish_threadsafe(
                    session_id,
                    {"type": "content_delta", "turn_id": turn_id, "message_id": asst_msg_id, "swipe_id": asst_swipe_id, "delta": tail_ui},
                )
            await dispatch(tail_segs)

        full_thought = "".join(thought_parts).strip()
        full_raw = SONG_MARKUP.sub("", "".join(raw_parts)).strip()
        full_disp = "".join(ui_parts).strip()
        if regex_rules:
            try:
                full_disp = await asyncio.to_thread(apply_regex_rules, full_disp, regex_rules, "ui")
            except RuleLimitError:
                if not keep_stopped_reply():
                    raise
                _LOGGER.warning("停止时显示规则超限，已保留原有文字 (turn=%s)", turn_id)

        if not full_disp.strip() and not automatic and not cancelled() and (
                cutoff_before_seq is not None or not parser.song_request):
            raise RuntimeError("empty")

        def commit_reply() -> Literal["saved", "cancelled", "skipped", "discarded"]:
            with maintenance.connection():
                if maintenance.restore_revision != restore_revision:
                    return "cancelled"
                with rt.messages.write_transaction() as conn:
                    # A manual stop preserves what was seen. Editing, truncating, switching or
                    # starting another turn revokes the old writer, even if it woke up late.
                    if cancelled() and not keep_stopped_reply():
                        return "cancelled"
                    if scheduled_promise is not None:
                        if cancelled():
                            return "discarded"
                        if not full_disp.strip() or not scheduled_promise.commit(conn):
                            return "skipped"
                        rt.messages.create_proactive_assistant_message(session_id, branch_id, turn_source, asst_msg_id,
                                                                      asst_swipe_id, connection=conn)
                    saved = rt.messages.update_swipe_result(
                        asst_swipe_id, connection=conn,
                        last_voice_segment=max(speech_plan, default=0),
                        should_save=lambda pending: not getattr(cancel_ev, "playback_truncated", False) and
                            (not track_playback or pending or getattr(cancel_ev, "keep_generated", False)),
                        thought_text=full_thought,
                        raw_content=full_raw,
                        display_text=full_disp,
                        prompt_tokens=usage_info["prompt_tokens"],
                        cached_tokens=usage_info["cached_tokens"],
                        completion_tokens=usage_info["completion_tokens"],
                        reply_status="stopped" if keep_stopped_reply() else "",
                    )
                    if saved is False:
                        if scheduled_promise is not None:
                            conn.rollback()
                        return "discarded"
                    conn.execute("UPDATE swipes SET model_id = ? WHERE id = ?", (profile.model_id, asst_swipe_id))
                    if (memory_receipt is not None and memory_stamp is not None and full_disp.strip()
                            and not cancelled() and not slash_reply and not prepared_after
                            and prompt_stamp(rt.db, memory_character, conn) == memory_stamp):
                        save_receipt(conn, memory_character, session_id, branch_id, asst_msg_id, asst_swipe_id,
                                     full_disp, memory_receipt)
                    if slash_reply and not cancelled():
                        discard_pending_recall(conn, session_id, branch_id, asst_msg_id, asst_swipe_id)
                    rt.sessions.touch_interaction(session_id, connection=conn)
                if not cancelled() and cutoff_before_seq is None:
                    rt.wi_states[branch_id] = compiled.next_wi_state
            return "saved"

        # A terminal event is a promise that the writer has closed. Publish from
        # the loop only after commit, so an immediate retry cannot race that lock.
        outcome = await asyncio.to_thread(commit_reply)
        if outcome != "saved":
            if outcome == "skipped":
                skip_automatic()
            elif outcome == "cancelled":
                publish_cancelled()
            return
        reply_committed = True
        if scheduled_promise is not None:
            rt.broker.publish_threadsafe(session_id, {"type": "content_delta", "turn_id": turn_id,
                                        "message_id": asst_msg_id, "swipe_id": asst_swipe_id, "delta": full_disp})
            if scheduled_promise.remote_enabled():
                _notify_phone(rt, bundle, session_id, asst_msg_id, full_disp, "proactive")

        songs = bundle.get("songbook", [])
        if parser.unparsed_song_tags:
            _LOGGER.warning("忽略无法解析的演唱标签 (turn=%s, count=%s)", turn_id, len(parser.unparsed_song_tags))

        song_turn = bundle.get("song_turn")
        cue = None
        if (song_turn and song_turn.allowed and not cancelled() and not slash_reply
                and scheduled_promise is None and not parser.unparsed_song_tags):
            # Song selection may read synchronized lyrics. Do not stall audio events.
            selected = await asyncio.to_thread(resolve_turn_cue, song_turn, songs, parser.song_request,
                                               full_disp, full_thought, turn_source)
            if selected and not cancelled():
                if want_tts and parser.song_aside:
                    add_instrumental_aside(selected, parser.song_aside, user_request)
                prefs = cfg.get("singing_settings") or {}
                with maintenance.connection():
                    if restored():
                        return
                    cue = issue_song_cue(
                        rt, selected, character_id=bundle["session"].get("character_id") or rt.active_pack.id,
                        session_id=session_id, branch_id=branch_id, playback_client=playback_client, turn_id=turn_id,
                        epoch=epoch, intro_seg_indices=speech_plan, spontaneous=song_turn.spontaneous,
                        cooldown_min=prefs.get("spontaneous_cooldown_min", DEFAULT_COOLDOWN_MIN),
                        request_text=user_request, after_line=parser.song_after,
                    )
                if cue:
                    _LOGGER.info("派发演唱指令 (turn=%s, mode=%s, spontaneous=%s, intro_segs=%s)",
                                 turn_id, cue["mode"], cue["spontaneous"], speech_plan)
                    rt.broker.publish_threadsafe(session_id, {"type": "song_cue", **cue, "emotion": last_emotion})
                else:
                    _LOGGER.info("已达到本角色的自发演唱间隔或次数上限 (turn=%s)", turn_id)

        singing_notice = ""
        if not cue and turn_source == "chat" and not cancelled() and not slash_reply:
            singing_notice = unavailable_song_notice(
                song_turn, full_disp, bool(parser.song_request or parser.unparsed_song_tags),
            )

        manager = getattr(rt, "plugin_manager", None)
        if manager and manager.hosts and not cancelled():
            await manager.run_after_reply(bundle["session"]["character_id"], full_disp, session_id, playback_client)
            if cancelled():
                return
        if usage_info["prompt_tokens"] > 0:
            def calibrate():
                with maintenance.connection():
                    if restored():
                        return False
                    rt.memory_repo.record_token_calibration(f"{profile.provider_type}:{profile.model_id}", raw_est, usage_info["prompt_tokens"])
                    return True
            if not await asyncio.to_thread(calibrate):
                return

        stream_open = False
        if speech_cancel.is_set():
            want_tts = False
            speech_plan = []
        rt.broker.publish_threadsafe(
            session_id,
            {
                "type": "turn_completed",
                **({"singing_notice": singing_notice, "playback_client": playback_client} if singing_notice else {}),
                "turn_id": turn_id,
                "epoch": epoch,
                "message_id": asst_msg_id,
                "swipe_id": asst_swipe_id,
                "thought_text": full_thought,
                "raw_content": full_raw,
                "display_text": full_disp,
                "usage": usage_info,
                "tts_expected": want_tts,
                "last_voice_seg_idx": max(speech_plan, default=0),
                "speech_plan": speech_plan,
                "cancelled": bool(cancel_ev.is_set()),
            },
        )
        rt.broker.publish_threadsafe(
            session_id,
            {"type": "avatar_state", "data": AvatarStateEvent(
                state="idle", turn_id=turn_id,
                extras={"playback_client": playback_client, "voice_queued": bool(speech_plan) and not cancel_ev.is_set()},
            ).to_dict()},
        )

        if scheduled_promise is None and not cancel_ev.is_set():
            if turn_source == "proactive" and playback_client == REMOTE_PROACTIVE_PLAYBACK_CLIENT:
                _notify_phone(rt, bundle, session_id, asst_msg_id, full_disp, "proactive")
            elif turn_source == "chat" and origin_device_id:
                _notify_phone(rt, bundle, session_id, asst_msg_id, full_disp, "reply", origin_device_id)

        to_sum = bundle.get("to_summarize") or []
        mem_cfg = cfg.get("memory_settings", {})
        if (mem_cfg.get("engine_version", "v2") == "v2" and mem_cfg.get("auto_summarize", True)
                and bundle.get("window_may_seal")
                and cutoff_before_seq is None and not cancelled() and not continuation):
            rt.sleep_scheduler.enqueue_window(session_id, branch_id)
        if to_sum and mem_cfg.get("auto_summarize", True) and not cancelled():
            sum_prof_dict, _ = resolve_connection_from_config(
                cfg,
                provider_id=cfg.get("summarizer_provider_id") or profile.id,
                model_id=cfg.get("summarizer_model_id") or profile.model_id,
            )
            sum_task = asyncio.create_task(
                summarize_block_async(
                    rt.memory,
                    sum_prof_dict,
                    session_id,
                    branch_id,
                    to_sum,
                    custom_prompt=mem_cfg.get("summarizer_prompt"),
                )
            )
            rt.track_task(sum_task, summary=True)
            attach_task_exception_logger(sum_task, f"auto_summarize_{session_id}")

    except Exception as e:
        if cancelled():
            return
        # Never send upstream error bodies to the browser, diagnostics or device logs.
        rule_failed = isinstance(e, RuleLimitError)
        vision_failed = vision_bundle and not rule_failed and not isinstance(e, (ModelSelectionError, ContextBudgetError))
        failure = model_failure("vision" if vision_failed else e)
        if reply_committed and not stream_open:
            _LOGGER.warning("回复已保存，后续任务未完成 (turn=%s): %s", turn_id, type(e).__name__)
            return
        retry_swipe_id = None

        def save_interrupted_reply():
            nonlocal retry_swipe_id
            # Voice calls retain only acknowledged sentences. Ordinary chat keeps
            # exactly what was visible, never a partial tag or an unsent observation.
            partial = "".join(ui_parts).strip() if not track_playback else ""
            if partial and regex_rules and not rule_failed:
                try:
                    partial = apply_regex_rules(partial, regex_rules, "ui")
                except RuleLimitError:
                    # The original stream failure remains the actionable error.
                    # Preserve the visible stream without retrying a slow rule.
                    pass
            with rt.messages.write_transaction() as conn:
                if maintenance.restore_revision != restore_revision or cancelled():
                    return None, []
                cuts = []
                if track_playback:
                    cuts = settle_disconnected(conn, session=session_id, swipe_id=asst_swipe_id,
                                               cancel=rt.cancel_disconnected_playback)
                elif partial and rt.messages.update_swipe_result(asst_swipe_id, connection=conn, thought_text="",
                                                                 raw_content=partial, display_text=partial,
                                                                 reply_status="interrupted", **usage_info):
                    conn.execute("UPDATE swipes SET model_id = ? WHERE id = ?", (profile.model_id, asst_swipe_id))
                if not automatic:
                    retry_swipe_id = rt.messages.record_reply_failure(conn, asst_swipe_id, failure.code)
                return partial, cuts

        partial = ""
        if not reply_committed and (track_playback or not automatic):
            try:
                partial, cuts = await asyncio.to_thread(save_interrupted_reply)
                if partial is None:
                    return
                for cut in cuts:
                    rt.broker.publish_threadsafe(session_id, cut)
            except Exception as save_error:
                _LOGGER.error("未能保存部分回复 (turn=%s): %s", turn_id, type(save_error).__name__)
                failure = model_failure("storage")
        # A failing stream can already have queued speech. Revoke only this producer.
        cancel_ev.set()
        _LOGGER.error("对话生成流异常 (session=%s, turn=%s, type=%s): %s",
                      session_id, turn_id, type(e).__name__, failure.detail)
        stream_open = False
        rt.broker.publish_threadsafe(
            session_id,
            {"type": "turn_error", "turn_id": turn_id, "epoch": epoch, "branch_id": branch_id,
             "message_id": asst_msg_id, "swipe_id": asst_swipe_id, "error": failure.detail,
             "retry_swipe_id": retry_swipe_id,
             "notice": failure.notice, "code": failure.code, **({"display_text": partial} if partial else {})},
        )
        rt.broker.publish_threadsafe(
            session_id,
            {"type": "avatar_state", "data": AvatarStateEvent(state="idle", emotion="default_warm", turn_id=turn_id).to_dict()},
        )
    finally:
        rt.guard.release_turn(turn_id)
        if stream_open:
            # A cancelled observation has no saved assistant message. It must close
            # the live view without announcing a successful delivery to consumers.
            rt.broker.publish_threadsafe(session_id, {
                "type": "turn_aborted", "turn_id": turn_id, "epoch": epoch,
                "message_id": asst_msg_id, "swipe_id": asst_swipe_id,
            })
