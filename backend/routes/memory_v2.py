"""Human management of the active character's living memory."""
from __future__ import annotations

import asyncio
import json
from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StringConstraints, model_validator

from backend.core.character_pack import CharacterPack
from backend.core.memory_profile import ProfileCapacityError
from backend.memory.seed_memory import read_seed_items
from backend.services.prompt_service import session_allows_memory
from backend.storage.backup import SNAPSHOT_PATTERN
from backend.storage.repositories.memory_item_views import browse_items, item_history
from backend.storage.repositories.memory_library import Library, hidden_record_ids, library_transaction


router = APIRouter(prefix="/memory/v2", tags=["memory"])
Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]
Label = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
SlotType = Literal["hard_fact", "taboo", "long_term_trait", "reflection"]
SlotStatus = Literal["draft", "active", "superseded"]
Category = Literal["core_fact", "milestone", "one_off_event", "background_fact", "inside_joke"]
Durability = Literal["durable_trait", "temporary_state", "milestone_event"]
Scope = Literal["self", "user", "shared", "third_party"]
Confidence = Literal["confirmed", "low_confidence"]
ReminderStatus = Literal["pending", "notified", "resolved", "expired"]


def active_pack(request: Request, character_id: str | None = None):
    pack = request.app.state.rt.active_pack
    if character_id is not None and character_id != pack.id:
        raise HTTPException(409, "角色已切换，请重新打开记忆管理")
    try:
        yield pack
    except KeyError:
        raise HTTPException(404, "记录不存在")
    except FileNotFoundError:
        raise HTTPException(404, "快照不存在")
    except ProfileCapacityError as error:
        raise HTTPException(409, str(error))
    except ValueError as error:
        raise HTTPException(409, str(error))


Pack = Annotated[CharacterPack, Depends(active_pack)]
CreateToken = Annotated[str | None, Header(alias="Idempotency-Key", pattern=r"^[a-f0-9]{32}$")]


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Edits(Input):
    @model_validator(mode="after")
    def require_values(self):
        if not self.model_fields_set or any(getattr(self, field) is None for field in self.model_fields_set):
            raise ValueError("请提供要保存的内容")
        return self


class SlotEdits(Edits):
    slot_type: SlotType | None = None
    content: Text | None = None
    status: SlotStatus | None = None
    user_locked: bool | None = None


class NewSlot(SlotEdits):
    slot_type: SlotType
    content: Text


class ItemEdits(Edits):
    text_full: Text | None = None
    embed_text: Text | None = None
    category: Category | None = None
    durability: Durability | None = None
    subject_scope: Scope | None = None
    topic_cluster: Label | None = None
    cue_tags: list[Label] | None = Field(default=None, max_length=32)
    importance: int | None = Field(default=None, ge=1, le=5)
    confidence: Confidence | None = None
    user_locked: bool | None = None

    def storage_values(self):
        values = self.model_dump(exclude_unset=True)
        if "cue_tags" in values:
            values["cue_tags_json"] = json.dumps(values.pop("cue_tags"), ensure_ascii=False)
        return values


class NewItem(ItemEdits):
    text_full: Text


class NewPromise(Input):
    content: Text
    promise_type: Literal["scheduled_event", "care_followup"]
    trigger_at: AwareDatetime
    expires_at: AwareDatetime | None = None

    @model_validator(mode="after")
    def check_expiry(self):
        if self.expires_at and self.expires_at <= self.trigger_at:
            raise ValueError("到期时间需晚于提醒时间")
        return self


class Primary(Input):
    session_id: str


class Migration(Input):
    mode: Literal["import_impressions", "fresh_start"]


class Restore(Input):
    name: str = Field(pattern=SNAPSHOT_PATTERN)


Kind = Literal["live","seed","slot","summary","glow","promise","suggestion"]


class LibraryQuery(Input):
    q: str = Field(default="",max_length=300)
    kind: Kind | None = None
    scope: Scope | Literal["unknown"] | None = None
    source: Literal["auto","manual","seed","unknown"] | None = None
    state: Literal["all","current","disabled","pending","history","favorite","dormant"] = "current"
    view: Literal["list","recent","timeline"] = "list"
    activity: Literal["new","changed","disabled","automatic"] | None = None
    date_from: str = Field(default="",max_length=10)
    date_to: str = Field(default="",max_length=10)
    date_from_offset: int | None = Field(default=None,ge=-840,le=840)
    date_to_offset: int | None = Field(default=None,ge=-840,le=840)
    cursor: str = Field(default="",max_length=100)
    limit: int = Field(default=50, ge=1,le=100)


class LibraryKey(Input):
    kind: Kind
    id: str = Field(max_length=256)


class LibraryWrite(LibraryKey):
    version: str = Field(min_length=1,max_length=128)
    action: Literal["create","edit","correct","evolve","disable","enable","lock","unlock","favorite",
                    "unfavorite","restore","reset","delete","complete","accept","reject","confirm","promote"]
    request_id: str = Field(pattern="^[a-f0-9]{32}$")
    history_id: str | None = Field(default=None,max_length=128)
    text: Text | None = None
    scope: Scope | None = None
    event_date: str | None = Field(default=None,max_length=10)
    trigger_at: str | None = Field(default=None,max_length=64)
    expires_at: str | None = Field(default=None,max_length=64)
    locked: bool | None = None
    category: Category | None = None
    slot_type: SlotType | None = None
    promise_type: Literal["scheduled_event","care_followup"] | None = None
    cue_tags: list[Label] | None = Field(default=None,max_length=32)
    importance: int | None = Field(default=None,ge=1,le=5)
    confidence: Confidence | None = None
    durability: Durability | None = None
    topic_cluster: Label | None = None
    embed_text: Text | None = None
    message_id: str | None = Field(default=None,max_length=256)
    swipe_id: str | None = Field(default=None,max_length=256)


class ItemSearch(Input):
    q: str = Field(default="",max_length=300)
    source: Literal["live","seed"] | None = None
    category: Category | None = None
    state: Literal["current","superseded","dormant"] | None = None
    limit: int | None = Field(default=50,ge=1,le=100)


def _access(request):
    device = request.scope.get("tavern_remote_device")
    if device is None and not request.scope.get("tavern_remote_listener"):
        return "local"
    return "full_control" if getattr(device,"permission","")=="full_control" else "chat_only"


def _local(request):
    if _access(request)!="local":
        raise HTTPException(403,"此操作只能在本机进行")


def _library(request, response, pack, payload):
    from backend.storage.repositories.library_edits import change
    response.headers["Cache-Control"]="private, no-store"
    rt=request.app.state.rt
    db=rt.db
    revision=db.maintenance.restore_revision
    access=_access(request)
    write=isinstance(payload,LibraryWrite)
    if write:
        if access=="chat_only":
            raise HTTPException(403,"当前设备只可查看")
        if payload.action in ("delete","reset"):
            _local(request)
    if request.query_params.get("character_id")!=pack.id:
        raise HTTPException(409,"请刷新后重新选择角色")
    def check():
        if rt.active_pack.id!=pack.id or db.maintenance.restore_revision!=revision:
            raise HTTPException(409,"角色或备份已切换，请刷新后重试")
    with db.maintenance.connection():
        with library_transaction(db,write=write) as conn:
            check()
            lib=Library(conn,db,pack,access)
            if write:
                result,changed=change(lib,payload.model_dump(exclude_none=True))
            elif isinstance(payload,LibraryQuery):
                result=lib.search(payload.model_dump(exclude_none=True))
            else:
                result=lib.detail(payload.kind,payload.id)
            check()
        if write and changed:
            db.maintenance.invalidate_memory(pack.id)
        if isinstance(payload,LibraryQuery):
            result["primary_memory_enabled"]=bool(lib.sid and session_allows_memory(rt,lib.sid))
        check()
        return result


@router.post("/library")
def library(request: Request, response: Response, pack: Pack, body: LibraryQuery):
    return _library(request,response,pack,body)


@router.post("/library/detail")
def library_detail(request: Request, response: Response, pack: Pack, body: LibraryKey):
    return _library(request,response,pack,body)


@router.post("/library/change")
def library_change(request: Request, response: Response, pack: Pack, body: LibraryWrite):
    return _library(request,response,pack,body)


@router.post("/items/search")
def search_items(request: Request,response: Response,pack: Pack,body: ItemSearch):
    response.headers["Cache-Control"]="private, no-store"
    return list_items(request,pack,**body.model_dump())


@router.get("/status")
def status(request: Request, pack: Pack):
    repo = request.app.state.rt.memory_v2
    session, branch = repo.primary_scope(pack.id)
    state = repo.get("rolling_context_state", pack.id, pack.id) or {}
    if _access(request)=="chat_only":
        state.pop("last_error",None)
        state.pop("recent_summary",None)
    return {"character_id": pack.id, "primary_session_id": session, "primary_branch_id": branch, "library_version":1,
            "primary_memory_enabled": bool(session and session_allows_memory(request.app.state.rt, session)),
            **{key: state.get(key, -1) for key in ("last_settled_seq", "last_extracted_seq")},
            "pending_retry_count": state.get("pending_retry_count", 0),
            **{key: state.get(key, "") for key in ("next_retry_after", "last_error", "last_reflection_date", "recent_summary")}}


@router.post("/primary")
def select_primary(request: Request, pack: Pack, body: Primary):
    request.app.state.rt.memory_v2.switch_primary(pack.id, body.session_id)
    return status(request, pack)


@router.get("/profile")
def list_slots(request: Request, pack: Pack, status: SlotStatus | None = None):
    rows = request.app.state.rt.memory_v2.list_rows("core_profile_slots", pack.id, status=status)
    return {"slots": _legacy_visible(request,pack,"slot",rows)}


def _legacy_visible(request,pack,kind,rows):
    if _access(request)!="chat_only":
        return rows
    blocked=hidden_record_ids(request.app.state.rt.db,pack.id,kind)
    private={"evidence_refs_json","evidence_dates_json","source_msg_id"}
    return [{k:v for k,v in dict(row).items() if k not in private} for row in rows if row["id"] not in blocked]


def save_slot(request, pack, body, slot_id=None, *, create_token=None):
    rt = request.app.state.rt
    values = body.model_dump(exclude_unset=True)
    if slot_id:
        values["id"] = slot_id
    row = rt.memory_v2.save("core_profile_slots", pack.id, values, edit_existing=bool(slot_id),
                            create_token=create_token,manual=True)
    rt.prompt_snapshots.refresh_profile(rt.memory_v2, pack.id)
    return {"slot": row}


@router.post("/profile")
def create_slot(request: Request, pack: Pack, body: NewSlot, token: CreateToken = None):
    return save_slot(request, pack, body, create_token=token)


@router.patch("/profile/{slot_id}")
def edit_slot(request: Request, pack: Pack, slot_id: str, body: SlotEdits):
    return save_slot(request, pack, body, slot_id)


@router.delete("/profile/{slot_id}")
def delete_slot(request: Request, pack: Pack, slot_id: str):
    _local(request)
    rt = request.app.state.rt
    if not rt.memory_v2.delete("core_profile_slots", pack.id, slot_id):
        raise HTTPException(404, "档案不存在")
    rt.prompt_snapshots.refresh_profile(rt.memory_v2, pack.id)
    return {"ok": True}


def public_item(row):
    fields = ("id", "source_type", "text_full", "embed_text", "category", "durability", "subject_scope", "topic_cluster",
              "importance", "confidence", "user_locked", "is_archived_dormant", "superseded_by", "evidence_count",
              "recall_count", "last_recalled_at", "event_date", "event_year", "created_at", "updated_at")
    return {**{key: row[key] for key in fields}, "cue_tags": json.loads(row["cue_tags_json"])}


@router.get("/items")
def list_items(request: Request, pack: Pack, source: Literal["seed", "live"] | None = None,
               category: Category | None = None, state: Literal["current", "superseded", "dormant"] | None = None,
               q: str = "", limit: Annotated[int | None, Query(ge=1, le=100)] = None):
    seeds = [] if source == "live" else read_seed_items(pack)
    rows = browse_items(request.app.state.rt.db, pack.id, seeds, source=source, category=category, state=state,
                        query=q, limit=limit, personal=_access(request)!="chat_only")
    return {"items": [public_item(row) for row in rows]}


@router.get("/items/{item_id}/history")
def history(request: Request, response: Response, pack: Pack, item_id: str,
            session_id: str | None = None, branch_id: str | None = None):
    response.headers["Cache-Control"] = "private, no-store"
    rt = request.app.state.rt
    revision = rt.db.maintenance.restore_revision
    device = request.scope.get("tavern_remote_device")
    local = device is None and not request.scope.get("tavern_remote_listener")
    can_quote = local or getattr(device, "permission", "") == "full_control"
    rows = item_history(rt.db, pack.id, item_id, read_seed_items(pack),
                        session_id=session_id if can_quote else None, branch_id=branch_id,personal=can_quote)
    if not rows:
        raise HTTPException(404, "记忆不存在")
    if rt.active_pack.id != pack.id or revision != rt.db.maintenance.restore_revision:
        raise HTTPException(409, "角色或记忆已切换，请重新打开记忆管理")
    result = {"items": [public_item(row) for row in rows]}
    if session_id is not None and branch_id is not None:
        result["evidence"] = next((row["evidence"] for row in rows if row["id"] == item_id
                                   and row["source_type"] == "live" and "evidence" in row.keys()), [])
    return result


def require_live(repo, pack, item_id):
    item = repo.get("memory_items", pack.id, item_id)
    if (item and item["source_type"] == "seed") or (
            item_id.startswith("seed_") and any(r["id"] == item_id for r in read_seed_items(pack))):
        raise HTTPException(409, "出厂记忆只读")
    if not item:
        raise HTTPException(404, "记忆不存在")


@router.post("/items")
def create_item(request: Request, pack: Pack, body: NewItem, token: CreateToken = None):
    fields = {"category": "background_fact", "durability": "durable_trait", **body.storage_values()}
    return {"item": public_item(request.app.state.rt.memory_v2.save("memory_items", pack.id, fields,
                                                                    create_token=token,manual=True))}


@router.patch("/items/{item_id}")
def edit_item(request: Request, pack: Pack, item_id: str, body: ItemEdits):
    repo = request.app.state.rt.memory_v2
    require_live(repo, pack, item_id)
    return {"item": public_item(repo.save("memory_items", pack.id, {"id": item_id, **body.storage_values()},
                                           edit_existing=True,manual=True))}


@router.delete("/items/{item_id}")
def delete_item(request: Request, pack: Pack, item_id: str):
    _local(request)
    repo = request.app.state.rt.memory_v2
    require_live(repo, pack, item_id)
    if not repo.delete("memory_items", pack.id, item_id, live_only=True):
        raise HTTPException(404, "记忆不存在")
    return {"ok": True}


@router.get("/promises")
def list_promises(request: Request, pack: Pack, status: ReminderStatus | None = None):
    repo = request.app.state.rt.memory_v2
    return {"promises": _legacy_visible(request,pack,"promise",repo.reminder_rows(pack.id,status=status)),
            "host_now": datetime.now().astimezone().isoformat()}


@router.post("/promises")
def create_promise(request: Request, pack: Pack, body: NewPromise, token: CreateToken = None):
    fields = body.model_dump()
    fields.update(trigger_at=body.trigger_at.isoformat(), expires_at=body.expires_at.isoformat() if body.expires_at else "")
    return {"promise": request.app.state.rt.memory_v2.create_primary_promise(pack.id, fields, create_token=token)}


@router.delete("/promises/{promise_id}")
def cancel_promise(request: Request, pack: Pack, promise_id: str):
    _local(request)
    if not request.app.state.rt.memory_v2.delete("open_promises", pack.id, promise_id):
        raise HTTPException(404, "挂念不存在")
    return {"ok": True}


@router.get("/backups")
def list_backups(request: Request, pack: Pack):
    return request.app.state.rt.sleep_scheduler.backups.describe()


@router.post("/backups")
def manual_backup(request: Request, pack: Pack):
    saved = request.app.state.rt.sleep_scheduler.backups.create_manual()
    return {**list_backups(request, pack), "created": saved.name}


@router.post("/backups/restore")
def restore(request: Request, pack: Pack, body: Restore):
    result = request.app.state.rt.restore_memory_backup(body.name) or {}
    warnings = result.get("cleanup_warnings")
    if warnings is None:
        warnings = [result["cleanup_warning"]] if result.get("cleanup_warning") else []
    return {"ok": True, "cleanup_warnings": warnings}


@router.post("/migrate_legacy")
def migrate(request: Request, pack: Pack, body: Migration):
    if body.mode=="fresh_start":
        _local(request)
    return {"count": request.app.state.rt.memory_v2.migrate_legacy(pack.id, body.mode)}


@router.post("/sleep")
async def sleep(request: Request, pack: Pack):
    rt = request.app.state.rt
    from backend.storage.repositories.sleep_repo import progress_held
    if await asyncio.to_thread(progress_held, rt.db,pack.id):
        raise HTTPException(409,"请在记忆中核对已停用的整理底稿，修改或启用后再整理。")
    session, branch = await asyncio.to_thread(rt.memory_v2.primary_scope, pack.id)
    if not session:
        raise HTTPException(409, "请先选择主陪伴会话")
    if not await asyncio.to_thread(session_allows_memory, rt, session):
        return {"ok": False, "detail": "当前预设关闭了近期对话或长期记忆，未向整理模型发送记录。"}
    ok = await rt.sleep_scheduler.run_manual(session, branch)
    detail = "记忆整理完成" if ok else (await asyncio.to_thread(status, request, pack))["last_error"] or "当前没有可整理的完整对话，或另一项整理正在进行。"
    return {"ok": ok, "detail": detail}
