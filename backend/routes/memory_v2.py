"""Human management of the active character's living memory."""
from __future__ import annotations

import asyncio
import json
from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StringConstraints, model_validator

from backend.core.character_pack import CharacterPack
from backend.core.memory_profile import ProfileCapacityError
from backend.memory.seed_memory import read_seed_items
from backend.services.prompt_service import session_allows_memory
from backend.storage.backup import SNAPSHOT_PATTERN
from backend.storage.repositories.memory_item_views import browse_items, item_history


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


@router.get("/status")
def status(request: Request, pack: Pack):
    repo = request.app.state.rt.memory_v2
    session, branch = repo.primary_scope(pack.id)
    state = repo.get("rolling_context_state", pack.id, pack.id) or {}
    return {"character_id": pack.id, "primary_session_id": session, "primary_branch_id": branch,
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
    return {"slots": request.app.state.rt.memory_v2.list_rows("core_profile_slots", pack.id, status=status)}


def save_slot(request, pack, body, slot_id=None, *, create_token=None):
    rt = request.app.state.rt
    values = body.model_dump(exclude_unset=True)
    if slot_id:
        values["id"] = slot_id
    row = rt.memory_v2.save("core_profile_slots", pack.id, values, edit_existing=bool(slot_id),
                            create_token=create_token)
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
               q: str = ""):
    seeds = [] if source == "live" else read_seed_items(pack)
    rows = browse_items(request.app.state.rt.db, pack.id, seeds, source=source, category=category, state=state, query=q)
    return {"items": [public_item(row) for row in rows]}


@router.get("/items/{item_id}/history")
def history(request: Request, pack: Pack, item_id: str):
    rows = item_history(request.app.state.rt.db, pack.id, item_id, read_seed_items(pack))
    if not rows:
        raise HTTPException(404, "记忆不存在")
    return {"items": [public_item(row) for row in rows]}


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
                                                                    create_token=token))}


@router.patch("/items/{item_id}")
def edit_item(request: Request, pack: Pack, item_id: str, body: ItemEdits):
    repo = request.app.state.rt.memory_v2
    require_live(repo, pack, item_id)
    return {"item": public_item(repo.save("memory_items", pack.id, {"id": item_id, **body.storage_values()}, edit_existing=True))}


@router.delete("/items/{item_id}")
def delete_item(request: Request, pack: Pack, item_id: str):
    repo = request.app.state.rt.memory_v2
    require_live(repo, pack, item_id)
    if not repo.delete("memory_items", pack.id, item_id, live_only=True):
        raise HTTPException(404, "记忆不存在")
    return {"ok": True}


@router.get("/promises")
def list_promises(request: Request, pack: Pack, status: ReminderStatus | None = None):
    repo = request.app.state.rt.memory_v2
    return {"promises": repo.reminder_rows(pack.id, status=status),
            "host_now": datetime.now().astimezone().isoformat()}


@router.post("/promises")
def create_promise(request: Request, pack: Pack, body: NewPromise, token: CreateToken = None):
    fields = body.model_dump()
    fields.update(trigger_at=body.trigger_at.isoformat(), expires_at=body.expires_at.isoformat() if body.expires_at else "")
    return {"promise": request.app.state.rt.memory_v2.create_primary_promise(pack.id, fields, create_token=token)}


@router.delete("/promises/{promise_id}")
def cancel_promise(request: Request, pack: Pack, promise_id: str):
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
    request.app.state.rt.restore_memory_backup(body.name)
    return {"ok": True}


@router.post("/migrate_legacy")
def migrate(request: Request, pack: Pack, body: Migration):
    return {"count": request.app.state.rt.memory_v2.migrate_legacy(pack.id, body.mode)}


@router.post("/sleep")
async def sleep(request: Request, pack: Pack):
    rt = request.app.state.rt
    session, branch = await asyncio.to_thread(rt.memory_v2.primary_scope, pack.id)
    if not session:
        raise HTTPException(409, "请先选择主陪伴会话")
    if not await asyncio.to_thread(session_allows_memory, rt, session):
        return {"ok": False, "detail": "当前预设关闭了近期对话或长期记忆，未向整理模型发送记录。"}
    ok = await rt.sleep_scheduler.run_manual(session, branch)
    detail = "记忆整理完成" if ok else (await asyncio.to_thread(status, request, pack))["last_error"] or "当前没有可整理的完整对话，或另一项整理正在进行。"
    return {"ok": ok, "detail": detail}
