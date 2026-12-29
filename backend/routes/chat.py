# -*- coding: utf-8 -*-
"""实时 SSE 事件流、可插拔附件上传、发送/重抽/急停、Prompt 透视检查与音频静态路由（0 SQL）。"""
from __future__ import annotations

import asyncio
import json
import mimetypes
import re
import uuid
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from backend.attachments.registry import get_attachment_registry, legacy_text_metadata
from backend.core.config_manager import load_user_config
from backend.core.config_normalize import (
    SUMMARIZER_CONTEXT_CAP, WATERMARK_CONTEXT_BOUNDS, context_strategy_bounds,
)
from backend.core.events import AvatarStateEvent, PlaybackTarget
from backend.core.logging_setup import attach_task_exception_logger
from backend.core.paths import AUDIO_CACHE_DIR, EXPORTS_DIR, UPLOADS_DIR
from backend.core.security import is_safe_upload_url, read_bounded_body
from backend.memory.recall_flow import validate_recall_flow
from backend.services.prompt_service import compile_session_prompt
from backend.services.connection_resolver import resolve_session_connection
from backend.services.runtime import AppRuntime, public_voice_state
from backend.services.turn_runner import TextCueListeners, run_chat_turn_task
from backend.prompt.preset_manager import PrefixCacheError
from backend.core.memory_profile import ProfileCapacityError
from backend.prompt.context_budget import ContextBudgetError, budget_details
from backend.prompt.regex_pipeline import RuleLimitError
from backend.services.vision_service import sanitize_vision_frame
from backend.services.voice_service import ReadingConflict, enqueue_swipe_synthesis
from backend.storage.upload_owners import STORED_NAME, check_uploads, discard_draft_upload, owns_upload, save_upload, upload_receipt
from backend.storage.repositories.session_repo import ActiveBranchChanged, CheckpointReadOnly
from backend.storage.repositories.primary_timeline import PrimaryTimelineConflict
from backend.storage.repositories.memory_trace import prompt_stamp, read_receipt

router = APIRouter(prefix="/api", tags=["chat"])


def _rt(request: Request) -> AppRuntime:
    return request.app.state.rt


def _require_active_session(rt: AppRuntime, session_id: str, *, check_model: bool = False) -> Dict[str, Any]:
    session = rt.sessions.get_session(session_id)
    if not session:
        raise HTTPException(404, "会话不存在")
    if session["character_id"] and session["character_id"] != rt.active_pack.id:
        raise HTTPException(409, "请先切换到此会话所属的角色包")
    if check_model:
        # Reject stale tabs before writing a user message or a new swipe.
        resolve_session_connection(load_user_config(), session)
    return session


class PlaybackReq(BaseModel):
    playback_client: str = Field("", max_length=64)


class ChatSendReq(PlaybackReq):
    live_voice_call: bool = False
    session_id: str
    branch_id: Optional[str] = None
    text: str = ""
    attachments: List[Dict[str, Any]] = []
    enable_tts: Optional[bool] = None
    turn_source: Literal["chat", "proactive", "screen_watch"] = "chat"
    proactive_reason: str = Field("", max_length=500)
    vision_frames: list[dict] = Field(default_factory=list, max_length=2)
    capture_screen: bool = False


class ChatRegenerateReq(PlaybackReq):
    live_voice_call: bool = False
    session_id: str
    branch_id: Optional[str] = None
    message_id: str
    enable_tts: Optional[bool] = None


class ChatAbortReq(PlaybackReq):
    session_id: str
    turn_id: Optional[int] = Field(None, ge=1)
    truncated_message_id: Optional[str] = None
    truncated_swipe_id: Optional[str] = None
    last_completed_seg_idx: Optional[int] = Field(None, ge=0)
    last_played_seg_idx: Optional[int] = Field(None, ge=0)
    active_seg_idx: Optional[int] = Field(None, ge=1)
    played_ratio: float = Field(0, ge=0, le=1)


class PlaybackProgressReq(PlaybackReq):
    session_id: str
    message_id: str
    swipe_id: str
    turn_id: int = Field(ge=1)
    last_completed_seg_idx: int = Field(ge=1)


class ContextDraft(BaseModel):
    """Only workbench controls can be overridden for a read-only preview."""
    model_config = ConfigDict(extra="forbid", strict=True)

    window_strategy: Literal["legacy_half", "watermark"] | None = None
    summarizer_max_context_tokens: int | None = Field(None, ge=2048, le=SUMMARIZER_CONTEXT_CAP)
    max_context_tokens: int | None = Field(None, ge=2048, le=WATERMARK_CONTEXT_BOUNDS[0])
    max_window_tokens: int | None = Field(None, ge=1, le=WATERMARK_CONTEXT_BOUNDS[1])
    max_window_turns: int | None = Field(None, ge=12, le=WATERMARK_CONTEXT_BOUNDS[2])
    recall_flow: dict | None = None

    @model_validator(mode="after")
    def check_window(self):
        requested = (self.max_context_tokens, self.max_window_tokens, self.max_window_turns)

        def fits(strategy):
            return all(value is None or value <= cap
                       for value, cap in zip(requested, context_strategy_bounds(strategy)))

        strategy = self.window_strategy
        if strategy is None:
            # Most partial drafts fit either strategy. Avoid a second config
            # read unless the choice would change the validation result.
            if fits("legacy_half"):
                return self
            strategy = load_user_config().get("memory_settings", {}).get("window_strategy", "legacy_half")
        if not fits(strategy):
            raise ValueError("草稿超过常规半窗上限，请选择高低水位策略。")
        return self

    @field_validator("recall_flow")
    @classmethod
    def check_flow(cls, value):
        return validate_recall_flow(value)


class PromptInspectReq(BaseModel):
    session_id: str
    include_messages: bool = True
    draft_text: str = ""
    attachments: List[Dict[str, Any]] = []
    character_id: str | None = None
    branch_id: str | None = None
    context_draft: ContextDraft | None = None

    @field_validator("context_draft")
    @classmethod
    def check_draft(cls, value):
        # Explicit null must not accidentally select regular plugin execution.
        if value is None:
            raise ValueError("试算草稿须为对象，使用现有方案时请传空对象。")
        return value


ChatInspectReq = PromptInspectReq


class VoiceSynthesizeReq(PlaybackReq):
    session_id: str
    message_id: str
    swipe_id: Optional[str] = None
    seg_idx: Optional[int] = None
    emotion_id: Optional[str] = None
    speed: Optional[float] = None
    seed: Optional[int] = Field(None, ge=0, le=2147483647,
                                description="本次重读每个语音段的合成种子。省略时沿用随机读法。")


@router.get("/events/{session_id}")
async def stream_session_events(request: Request, session_id: str, playback_client: str = "") -> StreamingResponse:
    """浏览器 EventSource 订阅单会话全部流式增量、语音分段与形象状态协议。"""
    rt = _rt(request)
    key = (session_id, playback_client)

    async def event_gen():
        if getattr(rt, "shutting_down", False):
            return
        sub_q = rt.broker.subscribe(session_id)
        disconnect_cues = TextCueListeners.subscribe(rt, session_id, playback_client, sub_q)
        if playback_client:
            rt.playback_subscribers[key] = sub_q
        try:
            generating = rt.guard.is_generating(session_id, include_readings=False)
            reply = rt.broker.current_reply(session_id) if generating else None
            if reply and not rt.guard.is_valid(session_id, reply["turn_id"], reply["epoch"]):
                reply = None
            hello = json.dumps(
                {
                    "type": "connected",
                    "server_id": rt.song_runtime_id,
                    "session_id": session_id,
                    "tts_ready": rt.tts_ready,
                    "asr_enabled": getattr(rt, "asr_enabled", True),
                    "asr_epoch": getattr(rt, "asr_epoch", 0),
                    "voice_state": public_voice_state(rt),
                    "generating": generating,
                    "reply": reply,
                    "memory_sleep_notice": await asyncio.to_thread(rt.sleep_scheduler.paused_notice, session_id),
                },
                ensure_ascii=False,
            )
            yield f"data: {hello}\n\n"
            while not getattr(rt, "shutting_down", False):
                if await request.is_disconnected():
                    break
                try:
                    evt = await asyncio.wait_for(sub_q.get(), timeout=15.0)
                    sub_q.task_done()
                    if getattr(rt, "shutting_down", False):
                        break
                    payload = json.dumps(evt, ensure_ascii=False)
                    yield f"data: {payload}\n\n"
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
        finally:
            disconnect_cues()
            rt.broker.unsubscribe(session_id, sub_q)
            if playback_client and rt.playback_subscribers.get(key) is sub_q:
                del rt.playback_subscribers[key]
                # Serialize connection close with turn admission and the final audio writer.
                rt.guard.disconnect_deferred(session_id, playback_client)
                async def finish_playback():
                    cuts = await asyncio.to_thread(
                        rt.messages.close_listener, session_id, playback_client, rt.cancel_disconnected_playback,
                        still_disconnected=lambda: key not in rt.playback_subscribers,
                    )
                    for cut in cuts:
                        rt.broker.publish_threadsafe(session_id, cut)
                # The hosting ASGI task can be cancelled while disconnecting.
                cleanup = asyncio.create_task(finish_playback())
                rt.track_task(cleanup)
                attach_task_exception_logger(cleanup, "close_playback_listener")
                await asyncio.shield(cleanup)

    return StreamingResponse(
        event_gen(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


_SAFE_INLINE_UPLOAD_SUFFIXES = frozenset({".png", ".jpg", ".jpeg", ".webp", ".gif"})
_SCRIPT_CAPABLE_UPLOAD_SUFFIXES = frozenset({".html", ".htm", ".xml", ".xhtml", ".svg", ".js", ".mjs"})


@router.post("/chat/upload")
async def upload_chat_attachment(request: Request, filename: str = "attachment.txt", pack: str = "",
                                 draft: bool = False) -> Dict[str, Any]:
    """通过开放附件解析注册表校验并保存图片/文本/.docx 文件至隔离目录。"""
    rt = _rt(request)
    target = rt.active_pack
    character = target.id
    if pack and pack != character:
        raise HTTPException(409, "角色已切换，请向当前角色重新上传。")
    raw = await read_bounded_body(request, 15 * 1024 * 1024, "文件为空或超过 15MB 限制", status_code=400)
    if not raw:
        raise HTTPException(status_code=400, detail="文件为空或超过 15MB 限制")

    reg = get_attachment_registry()
    try:
        parser, parsed = await asyncio.to_thread(reg.parse_upload, filename, raw)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    clean_stem = re.sub(r"[^a-zA-Z0-9_\u4e00-\u9fff-]+", "_", Path(filename).stem).strip("_") or "file"
    if rt.active_pack is not target:
        raise HTTPException(409, "角色已切换，请向当前角色重新上传")
    att_id = f"att_{uuid.uuid4().hex}"
    stored_name = f"{att_id}_{clean_stem[:40]}{parsed.suffix}"
    token = uuid.uuid4().hex if draft and pack else ""
    device = _remote_device_id(request)
    try:
        await asyncio.to_thread(save_upload, rt.db, UPLOADS_DIR / stored_name, character, raw,
                                draft_token=token, device=device)
        if token and await request.is_disconnected():
            await asyncio.to_thread(discard_draft_upload, rt.db, UPLOADS_DIR, stored_name, character, token, device)
            raise HTTPException(409, "上传已取消。")
    except OSError:
        raise HTTPException(503, "附件未能保存，请检查磁盘空间和写入权限。") from None
    descriptor = parser.to_descriptor(att_id, filename, stored_name, parsed, len(raw))
    if token:
        descriptor["draft_token"] = token
    if not pack:
        descriptor["upload_receipt"] = upload_receipt(stored_name, character, _remote_device_id(request))
    return descriptor


class DiscardDraftReq(BaseModel):
    stored_name: str = Field(max_length=256)
    draft_token: str = Field(pattern=r"^[0-9a-f]{32}$")
    character_id: str = Field(min_length=1, max_length=150)


@router.post("/chat/discard-draft-upload")
def discard_chat_attachment(request: Request, body: DiscardDraftReq):
    rt = _rt(request)
    if rt.active_pack.id != body.character_id:
        raise HTTPException(409, "角色已切换，已保留原附件。")
    try:
        removed = discard_draft_upload(rt.db, UPLOADS_DIR, body.stored_name, body.character_id,
                                       body.draft_token, _remote_device_id(request))
    except OSError:
        raise HTTPException(503, "本地副本暂时无法清理。") from None
    return {"removed": removed}


@router.get("/uploads/{filename}")
def get_uploaded_attachment(request: Request, filename: str) -> FileResponse:
    rt = _rt(request)
    pack = rt.active_pack
    with rt.db.connect() as conn:
        if not owns_upload(conn, filename, pack.id, legacy=pack.legacy_data_fallback):
            raise HTTPException(404, "附件不存在")
    target = _resolve_safe_file(UPLOADS_DIR, filename)
    suffix = target.suffix.lower()
    headers = {"X-Content-Type-Options": "nosniff", "Cache-Control": "private, no-store"}
    if suffix in _SAFE_INLINE_UPLOAD_SUFFIXES:
        mt = mimetypes.guess_type(str(target))[0] or "application/octet-stream"
        return FileResponse(path=str(target), media_type=mt, headers=headers)
    headers["Content-Security-Policy"] = "default-src 'none'; sandbox"
    mt = "application/octet-stream" if suffix in _SCRIPT_CAPABLE_UPLOAD_SUFFIXES else (
        mimetypes.guess_type(str(target))[0] or "application/octet-stream"
    )
    return FileResponse(
        path=str(target),
        media_type=mt,
        filename=target.name,
        content_disposition_type="attachment",
        headers=headers,
    )


_ATTACHMENT_COST_FIELDS = frozenset({
    "expanded_token_cost", "text_token_cost", "expanded_token_stats", "expanded_text_sha256",
})


def _sanitize_attachments(items: List[Dict[str, Any]], *, db, pack, device, for_send=False) -> List[Dict[str, Any]]:
    cleaned: List[Dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            raise ValueError("附件格式无效")
        item = {key: value for key, value in item.items() if key not in _ATTACHMENT_COST_FIELDS}
        url = str(item.get("url") or "").strip()
        if url.startswith("/uploads/"):
            url = "/api" + url
        name = str(item.get("stored_name") or "")
        if url:
            if not is_safe_upload_url(url):
                raise ValueError("附件地址仅允许本站已上传的本地文件")
            from_url = url.removeprefix("/api/uploads/")
            if name and from_url != name:
                raise ValueError("附件信息不一致，请移除后重新上传。")
            name = from_url
        if not name:
            cleaned.append(item)  # Older inline previews do not read a local file.
            continue
        if not STORED_NAME.fullmatch(name) or ".." in name:
            raise ValueError("附件文件名无效，请重新上传。")
        cleaned.append({**item, "url": f"/api/uploads/{name}", "stored_name": name})
    # Authorize the entire batch before accessing any files. Turn admission
    # still needs the original receipts to check and bind uploads atomically.
    with db.connect() as conn:
        checked = check_uploads(conn, cleaned, pack.id, legacy=pack.legacy_data_fallback, device=device)
    if not for_send:
        return checked
    for item in cleaned:
        stored = item.get("stored_name")
        if stored and item.get("kind") != "image":
            metadata = legacy_text_metadata(stored, str(item.get("name") or stored), str(item.get("parser_id") or ""))
            if metadata:
                item.update(metadata)
    return cleaned


def _remote_device_id(request: Request) -> Optional[str]:
    dev = request.scope.get("tavern_remote_device")
    if dev is None:
        return None
    dev_id = dev.get("id") if isinstance(dev, dict) else getattr(dev, "id", None)
    clean = str(dev_id or "").strip()
    return clean or None


def _record_local_chat_activity(request: Request, origin_device_id: Optional[str]) -> None:
    if request.scope.get("tavern_remote_listener") or origin_device_id is not None:
        return
    remote_mgr = getattr(request.app.state, "remote_manager", None)
    if remote_mgr is not None:
        remote_mgr.record_local_activity()


@router.post("/chat/send")
async def chat_send(request: Request, body: ChatSendReq) -> Dict[str, Any]:
    rt = _rt(request)
    session = await asyncio.to_thread(_require_active_session, rt, body.session_id,
                                      check_model=not body.text.lstrip().startswith("/"))
    if body.capture_screen:
        raise HTTPException(400, "请先通过 /api/vision/frame 取得已授权的画面")
    origin_device_id = _remote_device_id(request)
    try:
        pack = rt.active_pack
        safe_attachments = (await asyncio.to_thread(
            _sanitize_attachments, body.attachments, db=rt.db, pack=pack, device=origin_device_id, for_send=True,
        ) if body.attachments else [])
        frames = (await asyncio.to_thread(lambda: [sanitize_vision_frame(frame) for frame in body.vision_frames])
                  if body.vision_frames else [])
        if len({frame.source for frame in frames}) != len(frames):
            raise ValueError("每轮最多使用一张屏幕画面和一张摄像头画面")
        if body.turn_source == "chat":
            _record_local_chat_activity(request, origin_device_id)
        return await run_chat_turn_task(
            rt,
            session_id=body.session_id,
            expected_character_id=session.get("character_id") or pack.id,
            expected_branch_id=body.branch_id if body.branch_id is not None else session["active_branch_id"],
            user_text=body.text,
            attachments=safe_attachments,
            enable_tts=body.enable_tts,
            playback_client=body.playback_client,
            live_voice_call=body.live_voice_call,
            turn_source=body.turn_source,
            # Older browser timers send a playback client without a reason. Direct API callers
            # and explicitly requested call events also use the proactive message source.
            client_idle_timer=(body.turn_source == "proactive" and bool(body.playback_client)
                               and not body.live_voice_call and not body.proactive_reason.strip()),
            proactive_hint=body.proactive_reason,
            vision_frames=frames,
            origin_device_id=origin_device_id,
        )
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except (ActiveBranchChanged, CheckpointReadOnly) as e:
        raise HTTPException(status_code=409, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/chat/regenerate")
async def chat_regenerate(request: Request, body: ChatRegenerateReq) -> Dict[str, Any]:
    rt = _rt(request)
    session = await asyncio.to_thread(_require_active_session, rt, body.session_id, check_model=True)
    origin_device_id = _remote_device_id(request)
    _record_local_chat_activity(request, origin_device_id)
    try:
        return await run_chat_turn_task(
            rt,
            session_id=body.session_id,
            expected_character_id=session.get("character_id") or rt.active_pack.id,
            expected_branch_id=body.branch_id if body.branch_id is not None else session["active_branch_id"],
            regenerate_message_id=body.message_id,
            enable_tts=body.enable_tts,
            playback_client=body.playback_client,
            live_voice_call=body.live_voice_call,
            origin_device_id=origin_device_id,
        )
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except (ActiveBranchChanged, CheckpointReadOnly, PrimaryTimelineConflict) as e:
        raise HTTPException(status_code=409, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/chat/playback-progress")
def playback_progress(request: Request, body: PlaybackProgressReq):
    rt = _rt(request)
    _require_active_session(rt, body.session_id)
    try:
        rt.messages.confirm_playback(body.session_id, body.message_id, body.swipe_id, body.turn_id,
                                     body.playback_client, body.last_completed_seg_idx)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    return {"ok": True}


@router.post("/chat/abort")
def chat_abort(request: Request, body: ChatAbortReq) -> Dict[str, Any]:
    rt = _rt(request)
    _require_active_session(rt, body.session_id)
    identity = {}
    if body.model_fields_set - {"session_id", "playback_client", "turn_id"}:
        completed = body.last_completed_seg_idx if body.last_completed_seg_idx is not None else body.last_played_seg_idx
        if not body.truncated_message_id or not body.truncated_swipe_id or completed is None:
            raise HTTPException(422, "播放进度缺少楼层、版本或已播段号")
        active = body.active_seg_idx
        if (body.last_completed_seg_idx is None and active is None and completed > 0
                and "played_ratio" in body.model_fields_set and body.played_ratio < 1):
            active, completed = completed, completed - 1

        if active is not None and active > completed and body.played_ratio == 1:
            completed, active = active, None
        receipt = (rt.db.maintenance.restore_revision, body.playback_client, body.turn_id, body.truncated_message_id,
                   body.truncated_swipe_id, completed, active, body.played_ratio)
        previous = rt.guard.previous_cut_epoch(body.session_id, receipt)
        if previous is not None:
            return {"ok": True, "epoch": previous}

        def cancel(branch, pending, unwritten):
            target = PlaybackTarget(branch, body.truncated_message_id, body.truncated_swipe_id,
                                    rt.db.maintenance.restore_revision, body.playback_client)
            return rt.guard.abort_playback(body.session_id, target, body.turn_id, pending=pending, unwritten=unwritten)
        try:
            turn, new_epoch, text = rt.messages.truncate_playback(
                body.session_id, body.truncated_message_id, body.truncated_swipe_id, completed,
                active, body.played_ratio, cancel,
            )
        except (ValueError, CheckpointReadOnly) as exc:
            raise HTTPException(409, str(exc)) from exc
        rt.guard.remember_cut(body.session_id, new_epoch, receipt)
        identity = {"turn_id": turn, "message_id": body.truncated_message_id, "swipe_id": body.truncated_swipe_id}
        rt.broker.publish_threadsafe(body.session_id, {"type": "message_truncated", **identity,
            "last_completed_seg_idx": completed, "display_text": text, "raw_content": text})
    else:
        try:
            turn, new_epoch = rt.messages.stop_without_cut(
                body.session_id, lambda sid: rt.guard.stop_turn(sid, body.turn_id), rt.broker.current_reply,
            )
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        if turn is not None:
            identity = {"turn_id": turn, "keep_generated": True}
    rt.broker.publish_threadsafe(body.session_id, {"type": "turn_aborted", "epoch": new_epoch, **identity})
    rt.broker.publish_threadsafe(
        body.session_id,
        {"type": "avatar_state", "epoch": new_epoch,
         "data": AvatarStateEvent(state="idle", emotion="default_warm", turn_id=turn or 0).to_dict()},
    )
    return {"ok": True, "epoch": new_epoch}


class MemoryTraceRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    character_id: str = Field(min_length=1, max_length=160)
    session_id: str = Field(min_length=1, max_length=160)
    branch_id: str = Field(min_length=1, max_length=160)
    message_id: str = Field(min_length=1, max_length=160)
    swipe_id: str = Field(min_length=1, max_length=160)


@router.post("/chat/memory-trace")
def memory_trace(request: Request, response: Response, body: MemoryTraceRequest) -> Dict[str, Any]:
    response.headers["Cache-Control"] = "private, no-store"
    device = request.scope.get("tavern_remote_device")
    if (device is not None or request.scope.get("tavern_remote_listener")) and getattr(device, "permission", "") != "full_control":
        raise HTTPException(403, "当前设备无法查看回复带入的记忆。")
    rt = _rt(request)
    pack = rt.active_pack
    revision = rt.db.maintenance.restore_revision
    if body.character_id != pack.id:
        raise HTTPException(409, "角色已切换，请重新选择回复。")
    trace = read_receipt(rt.db, pack, body.session_id, body.branch_id, body.message_id, body.swipe_id)
    if rt.active_pack.id != pack.id or revision != rt.db.maintenance.restore_revision:
        raise HTTPException(409, "记忆已切换，请重新选择回复。")
    if trace is None:
        raise HTTPException(404, "当前主陪伴对话中找不到这条可见回复。")
    return trace


def _inspect_budget(bundle, draft):
    report = bundle.get("context_budget")
    if not report or "safety_margin_tokens" in report:
        return report
    settings = bundle["config"].get("memory_settings", {})
    strategy = (draft and draft.window_strategy) or settings.get("window_strategy", "legacy_half")
    output = bundle.get("resolved_generation") or int(bundle["preset"].get("max_tokens", 2048))
    # Older compiler results contain only the fitted counts and used the
    # default margin. Mirror those inputs when adding the missing details.
    details = budget_details(bundle["profile"], output, report["target"], window_strategy=strategy)
    return {**details, **report}


def _preview_counts(bundle, compiled, budget):
    """A chat device can try a budget without receiving private text or candidate identities."""
    def numbers(data, keys):
        return {key: data[key] for key in keys if type(data.get(key)) in (bool, int)}

    wb = bundle["workbench"]
    retrieval = bundle.get("retrieval") or {}
    meta = numbers(wb, ("model_configured", "plugins_skipped", "window_enabled", "consolidation_enabled",
                        "window_due", "completed_turns", "history_truncated", "retained_history_turns",
                        "removed_for_budget", "world_constant_count", "world_dynamic_count"))
    meta.update(character_id=wb["character_id"], branch_id=wb["branch_id"], redacted=True,
                selected_count=len(retrieval.get("selected", ())),
                candidate_count=len(retrieval.get("candidates", ())))
    budget = numbers(budget or {}, (
        "input_limit", "target", "estimated_input", "removed_for_capacity", "retained_user_messages",
        "summary_pending", "removed_for_window", "plugin_omitted", "song_reduced",
        "model_context_window", "model_input_limit", "reserved_output_tokens", "safety_margin_tokens",
        "max_allowed_context_tokens", "max_allowed_window_tokens", "max_allowed_window_turns"))
    layers = numbers(compiled.token_breakdown, (
        "l1", "l2", "l3", "l4", "author_and_director", "plugin_context", "song_context",
        "static_base", "world_info_blue", "persona", "history"))
    return dict(workbench=meta, context_budget=budget or None, token_breakdown=layers,
                static_prefix_tokens=compiled.static_prefix_tokens,
                total_estimated_tokens=compiled.total_estimated_tokens)


@router.post("/chat/inspect")
def inspect_prompt(request: Request, response: Response, body: ChatInspectReq) -> Dict[str, Any]:
    """实时透视本次发送的完整 Prompt（含草稿与待发附件、只读不扣减记忆粘性及世界书冷却）。"""
    response.headers["Cache-Control"] = "private, no-store"
    device = request.scope.get("tavern_remote_device")
    restricted = bool((device is not None or request.scope.get("tavern_remote_listener"))
                      and getattr(device, "permission", "") != "full_control")
    if restricted and body.context_draft is None:
        raise HTTPException(403, "只读设备可以在上下文工作台试算用量，无法查看提示原文。")
    rt = _rt(request)
    character = rt.active_pack.id
    stamp = prompt_stamp(rt.db, character)
    # Even an empty draft selects offline preview. Existing prompt inspection
    # still reflects the configured model and active before-prompt callbacks.
    draft = body.context_draft
    if draft is not None:
        revision = rt.db.maintenance.restore_revision
        branch = _require_active_session(rt, body.session_id)["active_branch_id"]
        if body.character_id not in (None, character) or body.branch_id not in (None, branch):
            raise HTTPException(409, "角色或对话分支已切换，请刷新后重新试算。")
    if body.attachments:
        pack = rt.active_pack
        _require_active_session(rt, body.session_id)
        try:
            attachments = _sanitize_attachments(body.attachments, db=rt.db, pack=pack,
                                                device=_remote_device_id(request))
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
    else:
        attachments = []
    try:
        bundle, compiled = compile_session_prompt(
            rt,
            body.session_id,
            draft_user_text=body.draft_text,
            pending_attachments=attachments,
            commit_wi_state=False,
            read_only=True,
            context_draft=draft.model_dump(exclude_none=True) if draft is not None else None,
        )
    except PrefixCacheError as e:
        if restricted:
            raise HTTPException(422, "当前预设无法试算，请在本机检查设置。") from e
        raise HTTPException(status_code=422, detail=e.result) from e
    except (ProfileCapacityError, RuleLimitError, ContextBudgetError) as e:
        if restricted:
            raise HTTPException(422, "当前设置超出可用容量，请调整后重试。") from e
        raise HTTPException(status_code=422, detail=str(e)) from e
    except KeyError as e:
        raise HTTPException(status_code=404, detail="找不到试算所需资料。" if restricted else str(e)) from e

    if rt.active_pack.id != character or prompt_stamp(rt.db, character) != stamp:
        raise HTTPException(409, "角色或记忆已更新，请刷新后重新试算。")
    if draft is not None:
        active = _require_active_session(rt, body.session_id)
        if (rt.db.maintenance.restore_revision != revision or rt.active_pack.id != character
                or bundle["pack"].id != character or active["active_branch_id"] != branch
                or bundle["branch_id"] != branch):
            raise HTTPException(409, "试算期间对话已切换，请刷新后重试。")
    budget = _inspect_budget(bundle, draft)
    if restricted:
        return _preview_counts(bundle, compiled, budget)
    previous_prefix = bundle.get("previous_static_prefix_sha256")
    result = {
        "token_scale": round(float(bundle.get("token_scale", 1.0)), 4),
        "total_estimated_tokens": compiled.total_estimated_tokens,
        "context_budget": budget,
        **({"workbench": bundle["workbench"]} if draft is not None else {}),
        "static_prefix_tokens": compiled.static_prefix_tokens,
        "static_prefix_message_count": compiled.static_prefix_message_count,
        "static_prefix_sha256": compiled.static_prefix_sha256,
        "previous_static_prefix_sha256": previous_prefix,
        "static_prefix_matches_previous": (compiled.static_prefix_sha256 == previous_prefix
                                           if previous_prefix is not None else None),
        "cache_lint": compiled.cache_lint,
        "token_breakdown": compiled.token_breakdown,
        "cache_lint_warnings": compiled.cache_lint_warnings,
    }
    if not body.include_messages:
        if draft is not None:
            result["workbench"] = dict(bundle["workbench"],
                                       selected_count=len(bundle["retrieval"].get("selected", ())),
                                       candidate_count=len(bundle["retrieval"].get("candidates", ())))
        return result
    readable_msgs = []
    for m in compiled.messages:
        c = m.get("content", "")
        if isinstance(c, list):
            parts = []
            for p in c:
                if isinstance(p, dict) and p.get("type") == "text":
                    parts.append(str(p.get("text") or ""))
                elif isinstance(p, dict) and p.get("type") == "image_url":
                    parts.append("[多模态图片附件]")
            c = "\n".join(parts)
        readable_msgs.append({"role": m.get("role", "user"), "content": str(c)})
    return {
        **result,
        "model_id": bundle["profile"].model_id,
        "provider_type": bundle["profile"].provider_type,
        "retrieval": bundle["retrieval"],
        "activated_world_info": compiled.activated_world_info,
        "activated_world_info_details": compiled.activated_world_info_details,
        "activated_capsules": compiled.activated_capsules,
        "activated_capsule_details": compiled.activated_capsule_details,
        "messages": readable_msgs,
    }


@router.post("/voice/synthesize")
async def synthesize_existing_message(request: Request, body: VoiceSynthesizeReq) -> Dict[str, Any]:
    rt = _rt(request)
    # Wait for an ongoing switch, but don't hold it up while a full queue drains.
    async with rt.tts_switch_lock:
        await asyncio.to_thread(_require_active_session, rt, body.session_id)
    return await asyncio.to_thread(_enqueue_message, rt, body)


def _enqueue_message(rt: AppRuntime, body: VoiceSynthesizeReq) -> Dict[str, Any]:
    try:
        return enqueue_swipe_synthesis(
            rt,
            session_id=body.session_id,
            message_id=body.message_id,
            swipe_id=body.swipe_id,
            single_seg_idx=body.seg_idx,
            emotion_override=body.emotion_id,
            speed_override=body.speed,
            fixed_seed=body.seed,
            playback_client=body.playback_client,
        )
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except (ActiveBranchChanged, CheckpointReadOnly, ReadingConflict) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except RuleLimitError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except RuntimeError as e:
        raise HTTPException(status_code=503, detail=str(e))


def _resolve_safe_file(base_dir: Path, filename: str) -> Path:
    clean_name = Path(filename).name
    if not clean_name or clean_name in (".", ".."):
        raise HTTPException(status_code=400, detail="非法文件名")
    target = (base_dir / clean_name).resolve()
    if target.parent != base_dir.resolve() or not target.is_file():
        raise HTTPException(status_code=404, detail="文件不存在")
    return target


@router.get("/audio/{filename}")
def get_audio_file(filename: str) -> FileResponse:
    target = _resolve_safe_file(AUDIO_CACHE_DIR, filename)
    return FileResponse(path=str(target), media_type="audio/wav")


@router.get("/exports/{filename}")
def get_export_file(filename: str) -> FileResponse:
    target = _resolve_safe_file(EXPORTS_DIR, filename)
    suffix = target.suffix.lower()
    mt = "audio/wav" if suffix == ".wav" else ("text/plain; charset=utf-8" if suffix == ".srt" else "application/octet-stream")
    return FileResponse(path=str(target), media_type=mt, filename=target.name)
