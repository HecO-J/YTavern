"""Persist a reply and perform the guarded singing, plugin and memory work after it."""
from __future__ import annotations

import asyncio
import sqlite3
from contextlib import nullcontext
from dataclasses import dataclass, field
from sqlite3 import Connection
from typing import Literal

from backend.core.logging_setup import attach_task_exception_logger, get_logger
from backend.llm.base import ConnectionProfile
from backend.llm.capabilities import calibration_key
from backend.llm.stream_parser import DirectorSegment, DirectorStreamParser
from backend.memory.summarizer import summarize_block_async
from backend.prompt.composer import CompiledPromptResult
from backend.services.connection_resolver import resolve_connection_from_config
from backend.services.sleep_scheduler import capture_reminder
from backend.services.singing_director import (
    DEFAULT_COOLDOWN_MIN, add_instrumental_aside, issue_song_cue, resolve_turn_cue, unavailable_song_notice,
)
from backend.services.turn_admission import TurnContext
from backend.services.turn_completion import ReplyText, TurnStream
from backend.services.turn_speech import TurnSpeech
from backend.storage.repositories.memory_trace import prompt_stamp, save_receipt
from backend.storage.repositories.playback import begin_playback
from backend.storage.repositories.recall_turns import discard_pending_recall

_LOGGER = get_logger("services.turn_runner")


@dataclass(repr=False)
class TurnReply:
    stream: TurnStream
    speech: TurnSpeech
    bundle: dict
    compiled: CompiledPromptResult
    profile: ConnectionProfile
    parser: DirectorStreamParser
    slash_reply: str | None
    raw_est: int
    memory_stamp: tuple | None = field(init=False)
    memory_receipt: tuple[list[tuple[str, str, str]], bool] | None = field(init=False)
    memory_character: str | None = field(init=False)
    thought_parts: list[str] = field(default_factory=list)
    raw_parts: list[str] = field(default_factory=list)
    deferred: list[DirectorSegment] = field(default_factory=list)

    def __post_init__(self) -> None:
        # Snapshot the memory inputs before on_model_accept can mutate the bundle.
        self.memory_stamp = self.bundle.get("memory_stamp")
        self.memory_receipt = self.bundle.get("memory_receipt")
        self.memory_character = (self.bundle.get("session") or {}).get("character_id")

    @property
    def ctx(self) -> TurnContext:
        return self.stream.ctx


def create_observation(reply: TurnReply) -> bool:
    ctx = reply.ctx
    with ctx.rt.db.maintenance.connection():
        if reply.stream.restored():
            return False
        with ctx.rt.messages.write_transaction() as conn:
            if ctx.cancelled():
                return False
            ctx.rt.messages.create_proactive_assistant_message(
                ctx.session_id, ctx.branch_id, ctx.turn_source, ctx.asst_msg_id, ctx.asst_swipe_id, connection=conn,
            )
            if ctx.track_playback:
                begin_playback(conn, ctx.asst_swipe_id, ctx.turn_id, ctx.playback_client)
            with getattr(ctx.rt, "character_lock", nullcontext()):
                if ctx.cancelled():
                    conn.rollback()
                    return False
                conn.commit()
    return True


def _record_memory(conn: Connection, reply: TurnReply, text: ReplyText, *, first_reply: bool) -> None:
    ctx = reply.ctx
    cfg, preset = reply.bundle["config"], reply.bundle["preset"]
    if (reply.memory_receipt is not None and reply.memory_stamp is not None and text.full_disp.strip()
            and not ctx.cancelled() and not reply.slash_reply and not ctx.prepared_after
            and prompt_stamp(ctx.rt.db, reply.memory_character, conn) == reply.memory_stamp):
        save_receipt(conn, reply.memory_character, ctx.session_id, ctx.branch_id, ctx.asst_msg_id, ctx.asst_swipe_id,
                     text.full_disp, reply.memory_receipt)
    if reply.slash_reply and not ctx.cancelled():
        discard_pending_recall(conn, ctx.session_id, ctx.branch_id, ctx.asst_msg_id, ctx.asst_swipe_id)
    if (first_reply and ctx.turn_source == "chat" and not ctx.continuation
            and not reply.slash_reply and text.full_disp and ctx.user_request and not ctx.cancelled()):
        conn.execute("SAVEPOINT reminder")
        try:
            capture_reminder(
                conn, ctx.session_id, ctx.branch_id, ctx.asst_msg_id, ctx.user_request, text.full_disp, cfg, preset,
            )
        except Exception as exc:
            # SQLite may have rolled back the entire reply (e.g. SQLITE_FULL).
            # Only recover application errors and local constraint violations.
            if not conn.in_transaction or (
                isinstance(exc, sqlite3.Error) and not isinstance(exc, sqlite3.IntegrityError)
            ):
                raise
            conn.execute("ROLLBACK TO reminder")
            _LOGGER.warning("即时提醒提取失败 (turn=%s): %s", ctx.turn_id, type(exc).__name__)
        conn.execute("RELEASE reminder")


def commit_reply(reply: TurnReply, text: ReplyText) -> Literal["saved", "cancelled", "skipped", "discarded"]:
    ctx, profile = reply.ctx, reply.profile
    with ctx.rt.db.maintenance.connection():
        if ctx.rt.db.maintenance.restore_revision != ctx.restore_revision or not ctx.character_current():
            return "cancelled"
        with ctx.rt.messages.write_transaction() as conn:
            # A manual stop preserves what was seen. Editing, truncating, switching or
            # starting another turn revokes the old writer, even if it woke up late.
            if ctx.cancelled() and not ctx.keep_stopped_reply():
                return "cancelled"
            if ctx.scheduled_promise is not None:
                if ctx.cancelled():
                    return "discarded"
                if not text.full_disp.strip() or not ctx.scheduled_promise.commit(conn):
                    return "skipped"
                ctx.rt.messages.create_proactive_assistant_message(
                    ctx.session_id, ctx.branch_id, ctx.turn_source, ctx.asst_msg_id, ctx.asst_swipe_id, connection=conn,
                )
            # A first saved reply consumes the command in update_swipe_result.
            # Check inside this writer, after any deletion during the stream.
            first_reply = bool(ctx.user_request and conn.execute(
                "SELECT 1 FROM pending_reminder_capture WHERE assistant_id=?", (ctx.asst_msg_id,),
            ).fetchone())
            saved = ctx.rt.messages.update_swipe_result(
                ctx.asst_swipe_id, connection=conn,
                last_voice_segment=max(reply.speech.speech_plan, default=0),
                should_save=lambda pending: not getattr(ctx.cancel_ev, "playback_truncated", False) and
                    (not ctx.track_playback or pending or getattr(ctx.cancel_ev, "keep_generated", False)),
                thought_text=text.full_thought,
                raw_content=text.full_raw,
                display_text=text.full_disp,
                prompt_tokens=reply.stream.usage_info["prompt_tokens"],
                cached_tokens=reply.stream.usage_info["cached_tokens"],
                completion_tokens=reply.stream.usage_info["completion_tokens"],
                reply_status="stopped" if ctx.keep_stopped_reply() else "",
            )
            if saved is False:
                if ctx.scheduled_promise is not None:
                    conn.rollback()
                return "discarded"
            conn.execute("UPDATE swipes SET model_id = ? WHERE id = ?", (profile.model_id, ctx.asst_swipe_id))
            _record_memory(conn, reply, text, first_reply=first_reply)
            ctx.rt.sessions.touch_interaction(ctx.session_id, connection=conn)
            if not conn.in_transaction:
                raise sqlite3.OperationalError("Reply transaction ended before commit")
            # Commit explicitly: the connection context would otherwise commit
            # after the lock was released. An edit invalidates under this same
            # lock, so it cannot slip between the guard and WorldInfo publication.
            with getattr(ctx.rt, "character_lock", nullcontext()):
                if not ctx.character_current() or (ctx.cancelled() and not ctx.keep_stopped_reply()):
                    conn.rollback()
                    return "cancelled"
                conn.commit()
                if not ctx.cancelled():
                    if ctx.cutoff_before_seq is None:
                        ctx.rt.wi_states[ctx.branch_id] = reply.compiled.next_wi_state
                    else:
                        ctx.rt.wi_states.pop(ctx.branch_id, None)
    return "saved"


async def _singing(reply: TurnReply, text: ReplyText) -> tuple[dict | None, str] | None:
    ctx, bundle, parser = reply.ctx, reply.bundle, reply.parser
    cfg = bundle["config"]
    songs = bundle.get("songbook", [])
    if parser.unparsed_song_tags:
        _LOGGER.warning("忽略无法解析的演唱标签 (turn=%s, count=%s)", ctx.turn_id, len(parser.unparsed_song_tags))

    song_turn = bundle.get("song_turn")
    cue = None
    if (song_turn and song_turn.allowed and not ctx.cancelled() and not reply.slash_reply
            and ctx.scheduled_promise is None and not parser.unparsed_song_tags):
        # Song selection may read synchronized lyrics. Do not stall audio events.
        selected = await asyncio.to_thread(resolve_turn_cue, song_turn, songs, parser.song_request,
                                           text.full_disp, text.full_thought, ctx.turn_source)
        if selected and not ctx.cancelled():
            if reply.speech.want_tts and parser.song_aside:
                add_instrumental_aside(selected, parser.song_aside, ctx.user_request)
            prefs = cfg.get("singing_settings") or {}
            with ctx.rt.db.maintenance.connection():
                if reply.stream.restored():
                    return None
                cue = issue_song_cue(
                    ctx.rt, selected, character_id=bundle["session"].get("character_id") or ctx.rt.active_pack.id,
                    session_id=ctx.session_id, branch_id=ctx.branch_id, playback_client=ctx.playback_client,
                    turn_id=ctx.turn_id, epoch=ctx.epoch, intro_seg_indices=reply.speech.speech_plan,
                    spontaneous=song_turn.spontaneous,
                    cooldown_min=prefs.get("spontaneous_cooldown_min", DEFAULT_COOLDOWN_MIN),
                    request_text=ctx.user_request, after_line=parser.song_after,
                )
            if cue:
                if reply.speech.reading:
                    reply.speech.reading.cancel()
                _LOGGER.info("派发演唱指令 (turn=%s, mode=%s, spontaneous=%s, intro_segs=%s)",
                             ctx.turn_id, cue["mode"], cue["spontaneous"], reply.speech.speech_plan)
                ctx.publish({"type": "song_cue", **cue, "emotion": reply.speech.last_emotion})
            else:
                _LOGGER.info("已达到本角色的自发演唱间隔或次数上限 (turn=%s)", ctx.turn_id)

    singing_notice = ""
    if not cue and ctx.turn_source == "chat" and not ctx.cancelled() and not reply.slash_reply:
        singing_notice = unavailable_song_notice(
            song_turn, text.full_disp, bool(parser.song_request or parser.unparsed_song_tags),
        )
    return cue, singing_notice


def _calibrate(reply: TurnReply) -> bool:
    ctx, profile = reply.ctx, reply.profile
    with ctx.rt.db.maintenance.connection():
        if reply.stream.restored():
            return False
        usage = reply.stream.usage_info
        # A partial usage report can still be displayed with a saved reply.
        if (usage["prompt_tokens"] > 0 and not usage.get("usage_incomplete")
                and not getattr(reply.stream, "usage_incomplete", False) and not ctx.cancelled()):
            ctx.rt.memory_repo.record_token_calibration(
                calibration_key(profile), reply.raw_est, usage["prompt_tokens"],
            )
        return True


async def finish_reply(reply: TurnReply, text: ReplyText) -> bool:
    ctx, bundle = reply.ctx, reply.bundle
    singing = await _singing(reply, text)
    if singing is None:
        return False
    manager = getattr(ctx.rt, "plugin_manager", None)
    if manager and manager.hosts and not ctx.cancelled():
        await manager.run_after_reply(bundle["session"]["character_id"], text.full_disp, ctx.session_id, ctx.playback_client)
        if ctx.cancelled():
            return False
    if reply.stream.usage_info["prompt_tokens"] > 0:
        if not await asyncio.to_thread(_calibrate, reply):
            return False
    cue, singing_notice = singing
    reply.stream.complete(text, reply.speech, cue, singing_notice)
    return True


def schedule_memory(reply: TurnReply) -> None:
    ctx, bundle, profile = reply.ctx, reply.bundle, reply.profile
    cfg = bundle["config"]
    to_sum = bundle.get("to_summarize") or []
    mem_cfg = cfg.get("memory_settings", {})
    if (mem_cfg.get("engine_version", "v2") == "v2" and mem_cfg.get("auto_summarize", True)
            and bundle.get("window_may_seal")
            and ctx.cutoff_before_seq is None and not ctx.cancelled() and not ctx.continuation):
        ctx.rt.sleep_scheduler.enqueue_window(ctx.session_id, ctx.branch_id)
    if to_sum and mem_cfg.get("auto_summarize", True) and not ctx.cancelled():
        sum_prof_dict, _ = resolve_connection_from_config(
            cfg,
            provider_id=cfg.get("summarizer_provider_id") or profile.id,
            model_id=cfg.get("summarizer_model_id") or profile.model_id,
        )
        sum_task = asyncio.create_task(
            summarize_block_async(
                ctx.rt.memory,
                sum_prof_dict,
                ctx.session_id,
                ctx.branch_id,
                to_sum,
                custom_prompt=mem_cfg.get("summarizer_prompt"),
            )
        )
        ctx.rt.track_task(sum_task, summary=True)
        attach_task_exception_logger(sum_task, f"auto_summarize_{ctx.session_id}")
