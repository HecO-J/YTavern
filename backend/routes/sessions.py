# -*- coding: utf-8 -*-
"""会话、分支/检查点、消息楼层、Swipe 切换与导出瘦路由（0 SQL，全委托领域仓储与导出服务）。"""
from __future__ import annotations

from concurrent.futures import CancelledError
from contextlib import contextmanager
import re
from threading import Event
from typing import Annotated, Any, Dict, Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response
from pydantic import BaseModel, Field

from backend.core.async_limits import disconnect_event
from backend.services.prompt_service import (
    create_session_with_greeting,
    strip_director_tags_for_display,
)
from backend.services.runtime import AppRuntime, character_snapshot
from backend.storage.audio_export import AudioExportError
from backend.storage.export_api import (
    export_audio_and_srt,
    export_session_jsonl,
    export_session_markdown,
)
from backend.storage.repositories.session_repo import ActiveBranchChanged, BranchNotFound, CheckpointReadOnly, LibraryConflict
from backend.storage.repositories.primary_timeline import PrimaryTimelineConflict

router = APIRouter(prefix="/api", tags=["sessions"])


def _rt(request: Request) -> AppRuntime:
    return request.app.state.rt


@contextmanager
def branch_write_errors():
    try:
        yield
    except BranchNotFound as exc:
        raise HTTPException(status_code=404, detail=exc.args[0]) from exc
    except (ActiveBranchChanged, CheckpointReadOnly, PrimaryTimelineConflict, LibraryConflict) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


class CreateSessionReq(BaseModel):
    title: str = ""
    character_id: str = ""
    persona_id: str = "default_user"
    preset_id: str = ""
    profile_id: str = "deepseek"


class PatchSessionReq(BaseModel):
    title: Optional[str] = None
    persona_id: Optional[str] = None
    preset_id: Optional[str] = None
    profile_id: Optional[str] = None
    author_note: Optional[str] = None
    author_note_depth: Optional[int] = Field(default=None, ge=0, le=20)
    author_note_role: Optional[str] = None
    active_branch_id: Optional[str] = None
    is_test_session: Optional[bool] = None


class CreateBranchReq(BaseModel):
    name: str = "新分支"
    source_branch_id: Optional[str] = None
    fork_from_message_id: Optional[str] = None
    is_checkpoint: bool = False
    switch_to: bool = True


class RenameBranchReq(BaseModel):
    name: str


class SwipeReq(BaseModel):
    swipe_index: Optional[int] = None
    delta: Optional[int] = None


class PatchMessageReq(BaseModel):
    raw_content: Optional[str] = None
    thought_text: Optional[str] = None
    is_hidden: Optional[bool] = None
    expected_swipe_id: Optional[str] = None
    expected_text: Optional[str] = None
    expected_thought: Optional[str] = None


@router.get("/sessions")
def list_sessions(request: Request, ensure_default: int = 1, character_id: Optional[str] = None,
                  all_characters: Optional[bool] = None) -> Dict[str, Any]:
    rt = _rt(request)
    pack, epoch = character_snapshot(rt)
    selected = pack.id if character_id is None else character_id
    # Keep the old explicit sentinel for clients without the flag. An installed
    # legacy pack called "all" must never expand its own default query.
    across = all_characters if all_characters is not None else character_id == "all" and pack.id != "all"
    rows = rt.sessions.list_sessions(None if across else selected)
    if across or selected != pack.id:
        from backend.core.character_pack import list_character_packs
        visible = {pack.id for pack in list_character_packs()}
        rows = [row for row in rows if (row.get("character_id") or pack.id) in visible]
    if not rows and ensure_default and not across and selected == pack.id:
        create_session_with_greeting(rt, character_id=selected, ensure_default=True, expected_pack=pack,
                                     expected_character_epoch=epoch)
        rows = rt.sessions.list_sessions(selected)
    return {"sessions": rows}


@router.post("/sessions")
def create_session(request: Request, body: CreateSessionReq) -> Dict[str, Any]:
    rt = _rt(request)
    pack, epoch = character_snapshot(rt)
    if body.character_id and body.character_id != pack.id:
        raise HTTPException(status_code=409, detail="请先切换到对应的角色包")
    with branch_write_errors():
        created = create_session_with_greeting(
            rt,
            title=body.title,
            character_id=body.character_id,
            persona_id=body.persona_id,
            preset_id=body.preset_id,
            profile_id=body.profile_id,
            expected_pack=pack,
            expected_character_epoch=epoch,
        )
    return get_session_detail(request, created["session_id"])


@router.get("/sessions/{session_id}")
def get_session_detail(
    request: Request, session_id: str, branch_id: Optional[str] = None,
    history_cursor: Annotated[Optional[str], Header(alias="X-History-Cursor")] = None,
) -> Dict[str, Any]:
    detail = _rt(request).sessions.get_session_detail(
        session_id, branch_id=branch_id, history_cursor=history_cursor,
    )
    if detail is None:
        raise HTTPException(status_code=404, detail="会话不存在")
    return detail


@router.get("/sessions/{session_id}/branches/{branch_id}/preview")
def preview_branch(request: Request, session_id: str, branch_id: str) -> Dict[str, Any]:
    """在不切换当前活跃时间线的前提下预览指定分支/检查点末梢消息。"""
    preview = _rt(request).sessions.preview_branch(session_id, branch_id)
    if preview is None:
        raise HTTPException(status_code=404, detail="会话或分支不存在")
    return preview


@router.patch("/sessions/{session_id}")
def patch_session(request: Request, session_id: str, body: PatchSessionReq) -> Dict[str, Any]:
    rt = _rt(request)
    updates = body.model_dump(exclude_none=True)
    if "is_test_session" in updates:
        updates["is_test_session"] = 1 if updates["is_test_session"] else 0
    with branch_write_errors():
        if updates and not rt.sessions.update_session(session_id, updates):
            raise HTTPException(status_code=404, detail="会话不存在")
    return get_session_detail(request, session_id)


class RecycleSelection(BaseModel):
    character_id: str = Field(min_length=1)
    session_ids: list[str] = Field(min_length=1, max_length=500)


class LibraryItem(BaseModel):
    character_id: str = Field(min_length=1)
    session_id: str = Field(min_length=1)


def _change_library(request: Request, character: str, ids: list[str], action: str) -> Dict[str, Any]:
    rt = _rt(request)
    try:
        moved = rt.sessions.change_library(character, ids, action, current=lambda: rt.active_pack.id == character)
    except LibraryConflict as exc:
        raise HTTPException(409, str(exc)) from exc
    for sid in ids:
        rt.memory.invalidate_sticky_cache(sid)
    return {"ok": True, "moved": moved}


@router.delete("/sessions/test/batch")
def clear_test_sessions(request: Request, body: RecycleSelection) -> Dict[str, Any]:
    return _change_library(request, body.character_id, body.session_ids, "recycle")


@router.get("/sessions/test/trash")
def list_recycled(request: Request) -> Dict[str, Any]:
    rt = _rt(request)
    return {"sessions": rt.sessions.list_sessions(rt.active_pack.id, trash=True)}


@router.post("/sessions/test/restore")
def restore_session(request: Request, body: LibraryItem) -> Dict[str, Any]:
    return _change_library(request, body.character_id, [body.session_id], "restore")


@router.post("/sessions/test/unarchive")
def unarchive_session(request: Request, body: LibraryItem) -> Dict[str, Any]:
    return _change_library(request, body.character_id, [body.session_id], "unarchive")


@router.delete("/sessions/test/trash")
def purge_session(request: Request, body: LibraryItem) -> Dict[str, Any]:
    return _change_library(request, body.character_id, [body.session_id], "purge")


@router.delete("/sessions/{session_id}")
def delete_session(request: Request, session_id: str) -> Dict[str, Any]:
    rt = _rt(request)
    with branch_write_errors():
        if not rt.sessions.delete_session(session_id):
            raise HTTPException(status_code=404, detail="会话不存在")
    rt.memory.invalidate_sticky_cache(session_id)
    return {"ok": True}


@router.get("/sessions/{session_id}/branches")
def list_session_branches(request: Request, session_id: str) -> Dict[str, Any]:
    rt = _rt(request)
    sess = rt.sessions.get_session(session_id)
    if not sess:
        raise HTTPException(status_code=404, detail="会话不存在")
    return {
        "session_id": session_id,
        "active_branch_id": str(sess["active_branch_id"]),
        "branches": rt.sessions.list_branches_enriched(session_id),
    }


@router.post("/sessions/{session_id}/branches")
def create_branch_or_checkpoint(request: Request, session_id: str, body: CreateBranchReq) -> Dict[str, Any]:
    """从指定楼层分叉出独立平行时间线，或保存只读检查点（完整保留附件与胶囊向量）。"""
    rt = _rt(request)
    try:
        new_branch_id = rt.sessions.fork_branch(
            session_id=session_id,
            name=body.name,
            fork_from_message_id=body.fork_from_message_id,
            is_checkpoint=body.is_checkpoint,
            switch_to=body.switch_to,
            source_branch_id=body.source_branch_id,
        )
    except BranchNotFound as exc:
        raise HTTPException(status_code=404, detail=exc.args[0]) from exc
    except PrimaryTimelineConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except KeyError:
        raise HTTPException(status_code=404, detail="切分起点消息不存在")
    if new_branch_id is None:
        raise HTTPException(status_code=404, detail="会话不存在")
    return {"branch_id": new_branch_id, **get_session_detail(request, session_id)}


@router.patch("/sessions/{session_id}/branches/{branch_id}")
def rename_session_branch(request: Request, session_id: str, branch_id: str, body: RenameBranchReq) -> Dict[str, Any]:
    rt = _rt(request)
    clean_name = body.name.strip()
    if not clean_name:
        raise HTTPException(status_code=400, detail="分支名称不能为空")
    if not rt.sessions.rename_branch(session_id, branch_id, clean_name):
        raise HTTPException(status_code=404, detail="分支不存在")
    return {"ok": True, "branches": rt.sessions.list_branches_enriched(session_id)}


@router.delete("/sessions/{session_id}/branches/{branch_id}")
def delete_session_branch(request: Request, session_id: str, branch_id: str) -> Dict[str, Any]:
    rt = _rt(request)
    with branch_write_errors():
        fallback = rt.sessions.delete_branch(session_id, branch_id)
    if fallback is None:
        raise HTTPException(status_code=400, detail="分支不存在，或删除后没有可继续对话的分支")
    rt.memory.invalidate_sticky_cache(session_id, branch_id)
    return {"ok": True, "active_branch_id": fallback, "branches": rt.sessions.list_branches_enriched(session_id)}


@router.post("/messages/{message_id}/swipe")
def switch_message_swipe(request: Request, message_id: str, body: SwipeReq) -> Dict[str, Any]:
    rt = _rt(request)
    try:
        with branch_write_errors():
            res = rt.messages.switch_swipe(message_id, swipe_index=body.swipe_index, delta=body.delta)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    if res is None:
        raise HTTPException(status_code=404, detail="消息不存在")
    rt.memory.invalidate_sticky_cache(res["session_id"], res["branch_id"])
    return {"ok": True, "active_swipe_index": res["active_swipe_index"], "total_swipes": res["total_swipes"]}


@router.patch("/messages/{message_id}")
def edit_message(request: Request, message_id: str, body: PatchMessageReq) -> Dict[str, Any]:
    rt = _rt(request)
    with branch_write_errors():
        sid = rt.messages.patch_message(
            message_id,
            raw_content=body.raw_content,
            thought_text=body.thought_text,
            is_hidden=body.is_hidden,
            expected_swipe_id=body.expected_swipe_id,
            expected_text=body.expected_text,
            expected_thought=body.expected_thought,
            strip_fn=lambda t: strip_director_tags_for_display(t, strip_stage_actions=False)[0],
        )
    if sid is None:
        raise HTTPException(status_code=404, detail="消息不存在")
    if any(value is not None for value in (body.raw_content, body.thought_text, body.is_hidden)):
        rt.memory.invalidate_sticky_cache(sid)
    return {"ok": True}


@router.delete("/messages/{message_id}")
def delete_message(request: Request, message_id: str, truncate_after: int = 0) -> Dict[str, Any]:
    rt = _rt(request)
    with branch_write_errors():
        res = rt.messages.delete_message(message_id, truncate_after=bool(truncate_after))
    if res is None:
        raise HTTPException(status_code=404, detail="消息不存在")
    sid, bid = res
    rt.memory.invalidate_sticky_cache(sid, bid)
    return {"ok": True}


_AUDIO_FORMATS = ("wav", "wav_srt", "audio")


async def _export_lifetime(request: Request):
    """Pass disconnection to the synchronous audio worker, including during cleanup."""
    if request.query_params.get("format", "").strip().lower() not in _AUDIO_FORMATS:
        yield None
        return
    async with disconnect_event(request) as cancel:
        yield cancel


@router.get("/sessions/{session_id}/export")
def export_session_route(
    request: Request,
    session_id: str,
    format: str = "jsonl",
    branch_id: Optional[str] = None,
    message_id: Optional[str] = None,
    cancel: Annotated[Optional[Event], Depends(_export_lifetime)] = None,
):
    rt = _rt(request)
    sess = rt.sessions.get_session(session_id)
    if not sess:
        raise HTTPException(status_code=404, detail="会话不存在")
    target_br = branch_id or str(sess["active_branch_id"])

    fmt = format.lower().strip()
    name = re.sub(r"[^a-zA-Z0-9_.-]+", "_", session_id)[:96]
    if fmt == "jsonl":
        with branch_write_errors():
            content = export_session_jsonl(rt.db, session_id, target_br)
        return Response(
            content=content.encode("utf-8"),
            media_type="application/x-ndjson; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="YTavern_{name}.jsonl"'},
        )
    if fmt in ("md", "markdown"):
        with branch_write_errors():
            content = export_session_markdown(rt.db, session_id, target_br)
        return Response(
            content=content.encode("utf-8"),
            media_type="text/markdown; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="YTavern_{name}.md"'},
        )
    if fmt in _AUDIO_FORMATS:
        try:
            with branch_write_errors():
                result = export_audio_and_srt(rt.db, session_id, target_br, message_id=message_id, cancel=cancel)
            if request.scope.get("tavern_remote_listener") or request.scope.get("tavern_remote_device") is not None:
                result.pop("wav_path", None)
                result.pop("srt_path", None)
            return result
        except CancelledError:
            return Response(status_code=204)
        except AudioExportError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except (TypeError, ValueError, OverflowError) as exc:
            raise HTTPException(status_code=422, detail="语音记录无法读取，请重新合成后再导出。") from exc
        except (OSError, RuntimeError) as exc:
            raise HTTPException(status_code=503, detail="语音文件保存失败，请检查磁盘空间和写入权限后重试。") from exc
    raise HTTPException(status_code=400, detail=f"不支持的导出格式: {format}")
