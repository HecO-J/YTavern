"""Reserve a turn under the message writer, then transfer ownership to the SSE task."""
from __future__ import annotations

import asyncio
import threading
import uuid
from contextlib import nullcontext
from dataclasses import dataclass
from sqlite3 import Connection
from typing import Any, Callable, Coroutine, Dict, List, Optional

from backend.core.events import PlaybackTarget, TurnCancelEvent
from backend.core.logging_setup import attach_task_exception_logger
from backend.remote.proactive import PromiseDelivery
from backend.services.runtime import AppRuntime, character_snapshot
from backend.services.turn_speech import TextCueListeners
from backend.services.vision_service import VisionFrame
from backend.storage.history import VISIBLE_SWIPE_ID
from backend.storage.repositories.playback import begin_playback, has_pending_playback, settle_disconnected
from backend.storage.repositories.primary_timeline import require_latest_round
from backend.storage.repositories.recall_turns import reserve_user_recall
from backend.storage.repositories.session_repo import ActiveBranchChanged, CheckpointReadOnly, require_active_writable_branch
from backend.storage.upload_owners import check_uploads


@dataclass(repr=False)
class TurnRequest:
    rt: AppRuntime
    session_id: str
    user_text: str = ""
    attachments: Optional[List[Dict[str, Any]]] = None
    regenerate_message_id: Optional[str] = None
    enable_tts: Optional[bool] = None
    playback_client: str = ""
    live_voice_call: bool = False
    turn_source: str = "chat"
    proactive_hint: str = ""
    vision_frames: Optional[list[VisionFrame]] = None
    expected_branch_id: Optional[str] = None
    origin_device_id: Optional[str] = None
    client_idle_timer: bool = False
    scheduled_promise: PromiseDelivery | None = None
    expected_character_id: str | None = None
    prepared_after: str = ""
    expected_song_turn: tuple[int, int] | None = None


@dataclass(repr=False)
class TurnContext:
    rt: AppRuntime
    session_id: str
    branch_id: str
    asst_msg_id: str
    asst_swipe_id: str
    swipe_index: int
    cutoff_before_seq: Optional[int]
    turn_id: int
    epoch: int
    cancel_ev: TurnCancelEvent
    enable_tts: Optional[bool]
    playback_client: str = ""
    turn_source: str = "chat"
    proactive_hint: str = ""
    vision_frames: Optional[list[VisionFrame]] = None
    user_request: str = ""
    origin_device_id: Optional[str] = None
    continuation: bool = False
    track_playback: bool = False
    restore_revision: int | None = None
    scheduled_promise: PromiseDelivery | None = None
    prepared_after: str = ""
    cue_listeners: TextCueListeners | None = None
    character_id: str = ""
    character_epoch: int | None = None

    def __post_init__(self) -> None:
        if self.character_epoch is None:
            self.character_epoch = character_snapshot(self.rt)[1]
        if self.restore_revision is None:
            with self.rt.db.maintenance.connection():
                self.restore_revision = self.rt.db.maintenance.restore_revision

    @property
    def automatic(self) -> bool:
        return self.cutoff_before_seq is None and self.turn_source in ("proactive", "screen_watch", "sing_outro")

    def character_current(self) -> bool:
        return (self.character_epoch == getattr(self.rt, "character_epoch", 0)
                and (not self.character_id or self.rt.active_pack.id == self.character_id))

    def cancelled(self) -> bool:
        return (not self.character_current() or self.cancel_ev.is_set()
                or not self.rt.guard.is_valid(self.session_id, self.turn_id, self.epoch))

    def keep_stopped_reply(self) -> bool:
        # Edits, cuts, restores and later admissions still win at commit.
        return (self.character_current() and self.cancel_ev.keep_generated
                and self.rt.guard.is_last_stop(self.session_id, self.epoch))

    def publish(self, event: dict) -> None:
        self.rt.broker.publish_threadsafe(self.session_id, event)


@dataclass
class _Reservation:
    message_id: str
    swipe_id: str
    user_message_id: str | None
    cutoff: int | None
    swipe_index: int
    cuts: list


class TurnAdmission:
    def __init__(self, req: TurnRequest, load_config: Callable[[], dict]):
        self.request = req
        self.load_config = load_config
        self.expected_pack, self.character_epoch = character_snapshot(req.rt)
        self.expected_revision = req.rt.db.maintenance.restore_revision
        self.cue_listeners = TextCueListeners.for_turn(req.rt, req.session_id, req.playback_client)
        self.abandoned = threading.Event()

    def _branch(self, conn: Connection, restore_revision: int, automatic: bool, v2: bool,
                prefs: dict | None) -> str | None:
        req = self.request
        rt, session_id = req.rt, req.session_id
        if self.abandoned.is_set() or getattr(rt, "shutting_down", False):
            return None
        if (self.expected_revision != restore_revision or self.character_epoch != getattr(rt, "character_epoch", 0)
                or getattr(rt, "active_pack", None) is not self.expected_pack
                or (req.expected_character_id and self.expected_pack.id != req.expected_character_id)):
            raise ActiveBranchChanged("角色或对话已切换，请刷新后重试。")
        try:
            branch_id = require_active_writable_branch(conn, session_id, req.expected_branch_id,
                                                       expected_character_id=getattr(self.expected_pack, "id", None))
        except CheckpointReadOnly:
            if automatic:
                return None
            raise
        if req.client_idle_timer and v2:
            return None
        if req.expected_song_turn is not None and not rt.guard.is_valid(session_id, *req.expected_song_turn):
            return None
        if automatic and (rt.guard.is_generating(session_id) or has_pending_playback(conn, session_id, branch_id)):
            return None
        if prefs is not None and (
            (req.turn_source == "proactive" and not prefs["proactive_enabled"])
            or (req.turn_source == "screen_watch" and not req.vision_frames)
            or rt.messages.unanswered_count(session_id, branch_id) >= int(prefs["proactive_max_unanswered"])
        ):
            return None
        return branch_id

    def _messages(self, conn: Connection, branch_id: str, automatic: bool, new_question: bool,
                  reserve_recall: bool) -> _Reservation:
        req = self.request
        rt, session_id = req.rt, req.session_id
        att_list = req.attachments or []
        user_msg_id: Optional[str] = None
        cutoff_before_seq: Optional[int] = None
        new_swipe_idx = 0
        if req.regenerate_message_id:
            target_msg = rt.messages.get_message(req.regenerate_message_id)
            if (not target_msg or target_msg["session_id"] != session_id or target_msg["branch_id"] != branch_id
                    or target_msg["role"] != "assistant"):
                raise ValueError("只能对当前分支的助手楼层重抽生成")
            asst_msg_id = req.regenerate_message_id
            cutoff_before_seq = int(target_msg["seq"])
            if target_msg.get("source") in ("proactive", "screen_watch", "sing_outro"):
                req.turn_source = target_msg["source"]
                if req.turn_source == "screen_watch":
                    req.proactive_hint = str(target_msg.get("active_text") or "")
            else:
                previous = conn.execute(f"""SELECT m.role,s.display_text FROM messages m JOIN swipes s
                    ON s.id={VISIBLE_SWIPE_ID} WHERE m.branch_id=? AND m.seq<?
                    ORDER BY m.seq DESC LIMIT 1""", (branch_id, cutoff_before_seq)).fetchone()
                req.user_text = previous["display_text"] if previous and previous["role"] == "user" else ""
            # Reject a locked turn before cancelling the current listener.
            require_latest_round(conn, target_msg)
        elif automatic:
            # A silent, failed or cancelled observation creates no DB row.
            asst_msg_id = f"msg_{uuid.uuid4().hex[:10]}"
            asst_swipe_id = f"swp_{uuid.uuid4().hex[:10]}"
        elif new_question:
            checked = check_uploads(conn, att_list, self.expected_pack.id, legacy=self.expected_pack.legacy_data_fallback,
                                    device=req.origin_device_id, bind=True) if att_list else []
            user_msg_id, asst_msg_id, asst_swipe_id = rt.messages.create_turn_messages(
                session_id, branch_id, req.user_text.strip(), checked, model_id="", connection=conn,
            )
            if reserve_recall:
                reserve_user_recall(conn, session_id, branch_id, asst_msg_id)
        else:
            asst_msg_id, asst_swipe_id = rt.messages.create_proactive_assistant_message(
                session_id, branch_id, "chat", connection=conn,
            )
        previous_cuts = settle_disconnected(conn, session=session_id, cancel=rt.cancel_disconnected_playback)
        if req.regenerate_message_id:
            # Settle an older voice retry first. An unheard attempt must
            # not consume an index in the list of selectable replies.
            asst_swipe_id, new_swipe_idx = rt.messages.add_swipe_placeholder(
                asst_msg_id, "", stage=True, connection=conn,
            )
        return _Reservation(asst_msg_id, asst_swipe_id, user_msg_id, cutoff_before_seq, new_swipe_idx, previous_cuts)

    def reserve(self) -> tuple[dict, TurnContext | None]:
        req = self.request
        rt, session_id = req.rt, req.session_id
        automatic = req.turn_source in ("proactive", "screen_watch", "sing_outro")
        new_question = not req.regenerate_message_id and not automatic and bool(req.user_text.strip() or req.attachments)
        companion_turn = req.turn_source in ("proactive", "screen_watch")
        config = self.load_config() if new_question or companion_turn else {}
        v2 = config.get("memory_settings", {}).get("engine_version", "v2") == "v2"
        reserve_recall = new_question and v2
        prefs = config.get("live_voice_settings") if companion_turn else None
        turn_id: Optional[int] = None
        try:
            # A branch switch must fall entirely before or after a turn's reservation.
            with rt.messages.write_transaction() as conn:
                restore_revision = rt.db.maintenance.restore_revision
                branch_id = self._branch(conn, restore_revision, automatic, v2, prefs)
                if branch_id is None:
                    return {"skipped": True}, None
                row = self._messages(conn, branch_id, automatic, new_question, reserve_recall)
                asst_msg_id, asst_swipe_id = row.message_id, row.swipe_id
                track_playback = bool(
                    req.live_voice_call and req.playback_client and rt.tts_ready and rt.pipeline
                    and (req.enable_tts if req.enable_tts is not None
                         else self.load_config()["voice_settings"].get("auto_play", True))
                )
                turn_id, epoch, cancel_ev = rt.guard.next_turn(session_id, kind="voice" if track_playback else "chat")
                if track_playback:
                    target = PlaybackTarget(branch_id, asst_msg_id, asst_swipe_id, restore_revision, req.playback_client)
                    rt.guard.bind_playback(session_id, turn_id, target, require_receipt=True, deferred_message=automatic)
                if track_playback and not automatic:
                    begin_playback(conn, asst_swipe_id, turn_id, req.playback_client)
                with getattr(rt, "character_lock", nullcontext()):
                    if (self.character_epoch != getattr(rt, "character_epoch", 0)
                            or getattr(rt, "active_pack", None) is not self.expected_pack):
                        conn.rollback()
                        raise ActiveBranchChanged("角色或对话已切换，请刷新后重试。")
                    conn.commit()

            for cut in row.cuts:
                rt.broker.publish_threadsafe(session_id, cut)
            ctx = TurnContext(
                rt=rt,
                session_id=session_id,
                branch_id=branch_id,
                asst_msg_id=asst_msg_id,
                asst_swipe_id=asst_swipe_id,
                swipe_index=row.swipe_index,
                cutoff_before_seq=row.cutoff,
                turn_id=turn_id,
                epoch=epoch,
                cancel_ev=cancel_ev,
                enable_tts=req.enable_tts,
                playback_client=req.playback_client,
                cue_listeners=self.cue_listeners,
                character_id=getattr(self.expected_pack, "id", ""),
                character_epoch=self.character_epoch,
                track_playback=track_playback,
                turn_source=req.turn_source,
                proactive_hint=req.proactive_hint,
                vision_frames=req.vision_frames,
                user_request=req.user_text,
                origin_device_id=req.origin_device_id,
                continuation=not req.regenerate_message_id and not automatic and not new_question,
                restore_revision=restore_revision,
                scheduled_promise=req.scheduled_promise,
                prepared_after=req.prepared_after if req.turn_source == "sing_outro" and not req.regenerate_message_id else "",
            )
        except BaseException:
            if turn_id is not None:
                rt.guard.release_turn(turn_id)
            raise

        return {
            "turn_id": turn_id,
            "epoch": epoch,
            "branch_id": branch_id,
            "user_message_id": row.user_message_id,
            "assistant_message_id": asst_msg_id,
            "swipe_id": asst_swipe_id,
            "swipe_index": row.swipe_index,
        }, ctx

    async def admit(self, execute: Callable[[TurnContext], Coroutine[Any, Any, None]]) -> dict:
        rt, session_id = self.request.rt, self.request.session_id
        # Serialize admission in arrival order, without blocking the SSE loop or
        # occupying one pool thread per waiter behind SQLite's single writer.
        async with getattr(rt, "turn_admission", nullcontext()):
            result, ctx = await asyncio.to_thread(self.reserve)
            if ctx is not None:
                turn_id = result["turn_id"]
                try:
                    task = asyncio.create_task(execute(ctx))
                except BaseException:
                    rt.guard.release_turn(turn_id)
                    raise
                rt.track_task(task)
                attach_task_exception_logger(task, f"chat_turn_{session_id}_{turn_id}")
            return result

    async def run(self, execute: Callable[[TurnContext], Coroutine[Any, Any, None]]) -> dict:
        rt = self.request.rt
        admission = asyncio.create_task(self.admit(execute))
        try:
            return await asyncio.shield(admission)
        except asyncio.CancelledError:
            # Before admission a disconnected client may withdraw. Once committed,
            # always launch the owner of the reserved turn, even if the HTTP task left.
            self.abandoned.set()
            rt.track_task(admission)
            attach_task_exception_logger(admission, "chat_admission")
            raise
