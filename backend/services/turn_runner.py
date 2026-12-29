# -*- coding: utf-8 -*-
"""实时对话轮次执行器：处理新发消息与指定楼层重抽（严格截断未来消息，异步任务全挂异常监控）。"""
from __future__ import annotations

import asyncio
from contextlib import aclosing
from contextvars import copy_context
from typing import Any, Dict, List, Literal, Optional

from backend.core.config_manager import load_user_config
from backend.core.logging_setup import get_logger
from backend.core.model_selection import ModelSelectionError
from backend.core.security import get_profile_api_key, is_local_model_url, redact_text
from backend.llm.base import ConnectionProfile, GenerationParams
from backend.llm.failures import model_failure, safe_finish_reason
from backend.llm.generation import resolve_generation
from backend.llm.stream_parser import DirectorStreamParser, SONG_MARKUP
from backend.llm.vendors import get_vendor_spec
from backend.prompt.composer import CompiledPromptResult
from backend.prompt.regex_pipeline import RuleLimitError, apply_regex_rules
from backend.remote.proactive import REMOTE_PROACTIVE_PLAYBACK_CLIENT, PromiseDelivery, build_notification_event
from backend.services.connection_resolver import get_llm_adapter
from backend.services.prompt_service import compile_session_prompt, load_session_bundle
from backend.services.runtime import AppRuntime
from backend.services.turn_admission import TurnAdmission, TurnContext, TurnRequest
from backend.services.turn_commit import TurnReply, commit_reply, create_observation, finish_reply, schedule_memory
from backend.services.turn_completion import ReplyText, TurnStream
from backend.services.turn_speech import TextCueListeners as TextCueListeners, TurnSpeech
from backend.services.vision_service import VisionFrame, summarize_frames_with_vision_eye
from backend.storage.repositories.memory_trace import ensure_prompt_current, prompt_stamp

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
    request = TurnRequest(
        rt, session_id, user_text=user_text, attachments=attachments, regenerate_message_id=regenerate_message_id,
        enable_tts=enable_tts, playback_client=playback_client, live_voice_call=live_voice_call,
        turn_source=turn_source, proactive_hint=proactive_hint, vision_frames=vision_frames,
        expected_branch_id=expected_branch_id, origin_device_id=origin_device_id, client_idle_timer=client_idle_timer,
        scheduled_promise=scheduled_promise, expected_character_id=expected_character_id,
        prepared_after=prepared_after, expected_song_turn=expected_song_turn,
    )
    return await TurnAdmission(request, load_user_config).run(_execute_turn_stream)


async def _prepare_prompt(stream: TurnStream) -> tuple[dict, CompiledPromptResult] | None:
    ctx = stream.ctx
    vision_frames = ctx.vision_frames
    if ctx.cancelled():
        return None
    summary = ""
    if vision_frames:
        stream.vision_bundle = load_session_bundle(ctx.rt, ctx.session_id, branch_id=ctx.branch_id)
        if not stream.vision_bundle["profile"].id:
            raise ModelSelectionError()
        if not stream.vision_bundle["profile"].supports_vision:
            eye_prefs = stream.vision_bundle["config"].get("vision_settings") or {}
            if eye_prefs.get("vision_model_id") and eye_prefs.get("vision_provider_id"):
                summary = await ctx.cancel_ev.interruptible(summarize_frames_with_vision_eye(
                    stream.vision_bundle["config"], vision_frames, ctx.proactive_hint or ctx.turn_source,
                )) or ""
            vision_frames = None
            if ctx.cancelled():
                return None
            if ctx.turn_source == "screen_watch" and not summary:
                ctx.publish({"type": "turn_skipped", "turn_id": ctx.turn_id})
                return None
    promise = ctx.scheduled_promise
    if promise is not None:
        # A reminder becomes a prompt hint before delivery is committed.
        # An intervening edit must prevent even the provider from seeing it.
        current = await asyncio.to_thread(prompt_stamp, ctx.rt.db, promise.character_id)
        if ctx.rt.active_pack.id != promise.character_id or current != promise.memory_stamp:
            ctx.publish({"type": "turn_skipped", "turn_id": ctx.turn_id})
            return None
    bundle, compiled = await asyncio.to_thread(
        compile_session_prompt,
        ctx.rt,
        ctx.session_id,
        branch_id=ctx.branch_id,
        draft_user_text="",
        read_only=False,
        turn_is_current=lambda: not ctx.cancelled(),
        defer_until_model_event=True,
        assistant_message_id=ctx.asst_msg_id,
        assistant_swipe_id=ctx.asst_swipe_id,
        continuation=ctx.continuation,
        enable_tts=ctx.enable_tts,
        cutoff_before_seq=ctx.cutoff_before_seq,
        turn_source=ctx.turn_source,
        proactive_hint=ctx.proactive_hint,
        ephemeral_vision_frames=vision_frames,
        ephemeral_vision_summary=summary,
        bundle=stream.vision_bundle,
    )
    if promise is not None and bundle.get("memory_stamp") != promise.memory_stamp:
        ctx.publish({"type": "turn_skipped", "turn_id": ctx.turn_id})
        return None
    if ctx.cancelled():
        return None
    return bundle, compiled


def _requires_key(profile: ConnectionProfile, bundle: dict) -> bool:
    if not profile.requires_key or is_local_model_url(profile.base_url):
        return False
    provider = next((p for p in bundle["config"].get("providers", ()) if p.get("id") == profile.id), {})
    for policy in (provider, bundle.get("profile_dict") or {}):
        if type(policy.get("requires_key")) is bool:
            return policy["requires_key"]
    vendor = get_vendor_spec(profile.vendor)
    return vendor.requires_key if vendor else True


def _start_reply(
    stream: TurnStream, bundle: dict, compiled: CompiledPromptResult,
) -> tuple[TurnReply, str, GenerationParams]:
    ctx = stream.ctx
    cfg = bundle["config"]
    preset = bundle["preset"]
    profile: ConnectionProfile = bundle["profile"]
    stream.profile = profile
    stream.regex_rules = preset.get("regex_rules") or []
    speech = TurnSpeech(ctx, cfg.get("voice_settings", {}), preset, stream.regex_rules)
    stream.speech = speech
    raw_est = max(1, int(round(compiled.total_estimated_tokens / max(0.2, float(bundle.get("token_scale", 1.0))))))
    # The fitted report includes message envelopes, images and the conservative text estimate.
    estimated_input = (bundle.get("context_budget") or {}).get("estimated_input", compiled.total_estimated_tokens)
    stream.start(estimated_input, speech.want_tts)

    slash_reply = bundle.get("plugin_slash_reply") if ctx.turn_source == "chat" else ""
    api_key = "" if slash_reply else get_profile_api_key(profile.id, base_url=profile.base_url)
    if not ctx.prepared_after and not slash_reply and not api_key and _requires_key(profile, bundle):
        raise RuntimeError("key_missing")

    params = GenerationParams(
        temperature=float(preset.get("temperature", 0.85)),
        top_p=float(preset.get("top_p", 0.95)),
        max_tokens=int(preset.get("max_tokens", 2048)),
        presence_penalty=preset.get("presence_penalty"),
        frequency_penalty=preset.get("frequency_penalty"),
        stop=preset.get("stop"),
        soft_content_char_limit=int(preset.get("soft_content_char_limit", 340)),
        request_id=stream.request_id,
        on_status=stream.on_status,
    )
    params.resolved = resolve_generation(
        profile, params, purpose="chat", messages=compiled.messages,
        estimated_input_tokens=estimated_input,
    )
    parser = DirectorStreamParser(**speech.parser_options())
    speech.start()
    reply = TurnReply(
        stream=stream, speech=speech, bundle=bundle, compiled=compiled, profile=profile,
        parser=parser, slash_reply=slash_reply, raw_est=raw_est,
    )
    return reply, api_key, params


async def _feed_content(reply: TurnReply, text: str | None = None) -> None:
    delta, segments = reply.parser.flush() if text is None else reply.parser.feed(text)
    if delta:
        reply.stream.ui_parts.append(delta)
        reply.stream.publish_delta(delta)
    await reply.speech.dispatch(segments)


async def _receive_reply(reply: TurnReply, api_key: str, params: GenerationParams) -> None:
    ctx, bundle, profile = reply.ctx, reply.bundle, reply.profile
    # Reuse the line written in the original chat turn. Automatic text only becomes
    # visible after the normal cancellation, branch and playback checks below.
    if ctx.prepared_after and ctx.automatic and ctx.turn_source == "sing_outro":
        reply.raw_parts.append(ctx.prepared_after)
        return
    if reply.slash_reply:
        reply.raw_parts.append(reply.slash_reply)
        await _feed_content(reply, reply.slash_reply)
        return
    adapter = get_llm_adapter(profile.provider_type)
    on_model_accept = bundle.pop("on_model_accept", None)
    first_chunk = True
    if reply.memory_stamp is not None:
        await asyncio.to_thread(ensure_prompt_current, ctx.rt.db, reply.memory_character, reply.memory_stamp)
        if ctx.cancelled():
            return
    async with aclosing(adapter.stream_chat(profile, api_key, reply.compiled.messages, params)) as stream:
        async for ch in stream:
            if ctx.cancelled():
                break
            if ch.kind != "usage":
                reply.stream.usage_incomplete |= ch.usage_incomplete
            if ch.finish_reason:
                reply.stream.finish_reason = safe_finish_reason(ch.finish_reason)
            if ch.kind == "error":
                if ch.error_phase in ("headers", "first_token", "stream"):
                    reply.stream.error_phase = ch.error_phase
                failure = model_failure(ch.error_message)
                if ch.error_code and failure.code != ch.error_code:
                    failure = model_failure(ch.error_code)
                raise RuntimeError(failure.detail)
            # A nonblank model delta accepts the prompt, even if a later frame fails.
            # Older plugins can instead acknowledge with a single done and no prior chunks.
            accepted = (first_chunk and ch.kind == "done") or (
                ch.kind in ("thought_delta", "content_delta") and bool(ch.text.strip()))
            first_chunk = False
            if accepted:
                reply.stream.model_started = True
            if accepted and on_model_accept is not None:
                await asyncio.to_thread(on_model_accept)
                on_model_accept = None
                if ctx.cancelled():
                    break
            if ch.kind == "thought_delta":
                reply.thought_parts.append(ch.text)
                if not ctx.automatic:
                    ctx.publish({
                        "type": "thought_delta", "turn_id": ctx.turn_id, "message_id": ctx.asst_msg_id,
                        "swipe_id": ctx.asst_swipe_id, "delta": ch.text,
                    })
            elif ch.kind == "content_delta":
                reply.raw_parts.append(ch.text)
                if not ctx.automatic:
                    await _feed_content(reply, ch.text)
            elif ch.kind == "usage":
                reply.stream.record_usage(ch)


async def _generate(reply: TurnReply, api_key: str, params: GenerationParams) -> bool:
    ctx = reply.ctx
    try:
        await ctx.cancel_ev.interruptible(_receive_reply(reply, api_key, params))
    except Exception as exc:
        # Closing an HTTP stream can raise in its async generator's finally
        # block. This must not discard the text already shown before Stop.
        if not ctx.keep_stopped_reply():
            raise
        _LOGGER.warning("停止回复后关闭连接失败 (turn=%s): %s", ctx.turn_id, type(exc).__name__)

    if ctx.automatic:
        if ctx.cancelled():
            return False
        response = "".join(reply.raw_parts).strip()
        if not response or ((ctx.turn_source == "screen_watch" or ctx.scheduled_promise) and response == "[SILENT_SKIP]"):
            reply.stream.skip_automatic()
            return False
        if ctx.scheduled_promise is not None:
            # Scheduled reminders are text-only. Hold all output until the visible swipe and receipt commit.
            delta, deferred = reply.parser.feed(response)
            tail, final = reply.parser.flush()
            reply.stream.ui_parts.extend((delta, tail))
            reply.deferred = deferred + final
        else:
            if not await asyncio.to_thread(create_observation, reply):
                return False
            await _feed_content(reply, response)

    if ctx.scheduled_promise is None and not ctx.cancelled():
        await _feed_content(reply)
    return True


async def _final_text(reply: TurnReply) -> ReplyText:
    ctx = reply.ctx
    full_thought = "".join(reply.thought_parts).strip()
    full_raw = SONG_MARKUP.sub("", "".join(reply.raw_parts)).strip()
    full_disp = "".join(reply.stream.ui_parts).strip()
    if reply.stream.regex_rules:
        try:
            full_disp = await asyncio.to_thread(apply_regex_rules, full_disp, reply.stream.regex_rules, "ui")
        except RuleLimitError:
            if not ctx.keep_stopped_reply():
                raise
            _LOGGER.warning("停止时显示规则超限，已保留原有文字 (turn=%s)", ctx.turn_id)

    if not full_disp.strip() and not ctx.automatic and not ctx.cancelled() and (
            ctx.cutoff_before_seq is not None or not reply.parser.song_request):
        raise RuntimeError("empty")
    return ReplyText(full_thought, full_raw, full_disp)


async def _save_and_finish(reply: TurnReply, text: ReplyText) -> None:
    ctx, stream, bundle = reply.ctx, reply.stream, reply.bundle
    # A terminal event is a promise that the writer has closed. Publish from
    # the loop only after commit, so an immediate retry cannot race that lock.
    writer = asyncio.get_running_loop().run_in_executor(None, copy_context().run, commit_reply, reply, text)
    cancelled = None
    while not writer.done():
        try:
            await asyncio.shield(writer)
        except asyncio.CancelledError as exc:
            cancelled = exc
        except Exception:
            break  # Retrieve the writer exception below, including after cancellation.
    try:
        outcome = writer.result()
    except Exception as exc:
        if cancelled is not None:
            _LOGGER.error("取消时回复提交失败 (turn=%s): %s", ctx.turn_id, type(exc).__name__)
            raise cancelled from None
        stream.commit_failed = True
        raise
    if cancelled is not None:
        raise cancelled
    if outcome != "saved":
        if outcome == "skipped":
            stream.skip_automatic()
        elif outcome == "cancelled":
            stream.publish_cancelled()
        return
    stream.reply_committed = True
    if ctx.scheduled_promise is not None:
        stream.publish_delta(text.full_disp)
        if not reply.speech.want_tts:
            await reply.speech.dispatch(reply.deferred)
        if ctx.scheduled_promise.remote_enabled():
            _notify_phone(ctx.rt, bundle, ctx.session_id, ctx.asst_msg_id, text.full_disp, "proactive")

    if not await finish_reply(reply, text):
        return
    if ctx.scheduled_promise is None and not ctx.cancel_ev.is_set():
        if ctx.turn_source == "proactive" and ctx.playback_client == REMOTE_PROACTIVE_PLAYBACK_CLIENT:
            _notify_phone(ctx.rt, bundle, ctx.session_id, ctx.asst_msg_id, text.full_disp, "proactive")
        elif ctx.turn_source == "chat" and ctx.origin_device_id:
            _notify_phone(ctx.rt, bundle, ctx.session_id, ctx.asst_msg_id, text.full_disp, "reply", ctx.origin_device_id)
    schedule_memory(reply)


async def _execute_turn_stream(ctx: TurnContext | AppRuntime | None = None, *args: Any, **kwargs: Any) -> None:
    # Older integrations call this private entry point with the individual turn fields.
    if not isinstance(ctx, TurnContext):
        ctx = TurnContext(*args, **kwargs) if ctx is None else TurnContext(ctx, *args, **kwargs)
    stream = TurnStream(ctx)
    try:
        prompt = await _prepare_prompt(stream)
        if prompt is None:
            return
        reply, api_key, params = _start_reply(stream, *prompt)
        if await _generate(reply, api_key, params):
            text = await _final_text(reply)
            await _save_and_finish(reply, text)
    except Exception as exc:
        await stream.fail(exc, _LOGGER, apply_regex_rules)
    finally:
        stream.close()
