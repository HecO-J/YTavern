"""Terminal SSE events, partial reply recovery, and turn ownership."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from logging import Logger
import secrets
import time
from typing import Callable

from backend.core.events import AvatarStateEvent
from backend.core.model_selection import ModelSelectionError
from backend.llm.base import ConnectionProfile, StreamChunk
from backend.llm.contracts import StreamStatus
from backend.llm.failures import ModelFailure, model_failure
from backend.prompt.context_budget import ContextBudgetError
from backend.prompt.regex_pipeline import RuleLimitError
from backend.services.turn_admission import TurnContext
from backend.services.turn_speech import TurnSpeech
from backend.storage.repositories.playback import settle_disconnected


@dataclass(frozen=True, repr=False)
class ReplyText:
    full_thought: str
    full_raw: str
    full_disp: str


@dataclass(repr=False)
class TurnStream:
    ctx: TurnContext
    stream_open: bool = field(init=False)
    reply_committed: bool = False
    commit_failed: bool = False
    vision_bundle: dict | None = None
    profile: ConnectionProfile | None = None
    regex_rules: list = field(default_factory=list)
    ui_parts: list[str] = field(default_factory=list)
    usage_info: dict[str, int] = field(default_factory=lambda: {
        "prompt_tokens": 0, "cached_tokens": 0, "completion_tokens": 0,
    })
    usage_meta: dict[str, int] = field(default_factory=dict)
    speech: TurnSpeech | None = None
    retry_swipe_id: str | None = None
    request_id: str = field(default_factory=lambda: secrets.token_hex(12))
    started_at: float = field(default_factory=time.monotonic)
    last_status: StreamStatus | None = None
    model_started: bool = False
    usage_incomplete: bool = False
    finish_reason: str = ""
    error_phase: str = ""

    def __post_init__(self) -> None:
        # A foreground send already has an acknowledged placeholder while prompt
        # compilation is running. Its cancellation also needs a terminal event.
        self.stream_open = not self.ctx.automatic

    def start(self, estimated_tokens: int, want_tts: bool) -> None:
        ctx = self.ctx
        self.stream_open = True
        ctx.publish({
            "type": "turn_started",
            "turn_id": ctx.turn_id,
            "epoch": ctx.epoch,
            "branch_id": ctx.branch_id,
            "message_id": ctx.asst_msg_id,
            "swipe_id": ctx.asst_swipe_id,
            "swipe_index": ctx.swipe_index,
            "tts_expected": want_tts,
            "track_playback": ctx.track_playback,
            "playback_client": ctx.playback_client,
            "source": ctx.turn_source,
            "estimated_tokens": estimated_tokens,
        })
        ctx.publish({
            "type": "avatar_state",
            "data": AvatarStateEvent(state="thinking", emotion="default_warm", turn_id=ctx.turn_id,
                                     gaze_target="thinking_away", motion_cue="head_tilt",
                                     extras={"playback_client": ctx.playback_client}).to_dict(),
        })

    def on_status(self, status: StreamStatus) -> None:
        """UI-only observer. No model acceptance, persistence or speech on a heartbeat."""
        ctx = self.ctx
        if not self.stream_open or self.model_started or ctx.cancelled():
            return
        if (status.phase not in ("waiting_headers", "waiting_first_token", "queued", "reasoning")
                or type(status.elapsed_ms) is not int or status.elapsed_ms < 0):
            return
        previous = self.last_status
        if previous and previous.phase == status.phase and status.elapsed_ms - previous.elapsed_ms < 5000:
            return
        self.last_status = status
        ctx.publish({
            "type": "turn_status", "turn_id": ctx.turn_id, "epoch": ctx.epoch, "branch_id": ctx.branch_id,
            "message_id": ctx.asst_msg_id, "swipe_id": ctx.asst_swipe_id,
            "phase": status.phase, "elapsed_ms": status.elapsed_ms,
        })

    def publish_delta(self, delta: str) -> None:
        ctx = self.ctx
        ctx.publish({"type": "content_delta", "turn_id": ctx.turn_id, "message_id": ctx.asst_msg_id,
                     "swipe_id": ctx.asst_swipe_id, "delta": delta})

    def record_usage(self, chunk: StreamChunk) -> None:
        # Only the three persisted columns may be unpacked into update_swipe_result.
        self.usage_info.update(prompt_tokens=chunk.prompt_tokens, cached_tokens=chunk.cached_tokens,
                               completion_tokens=chunk.completion_tokens)
        self.usage_meta.update(cache_write_tokens=chunk.cache_write_tokens, reasoning_tokens=chunk.reasoning_tokens)
        self.usage_incomplete = chunk.usage_incomplete
        ctx = self.ctx
        ctx.publish({
            "type": "usage", "turn_id": ctx.turn_id, "epoch": ctx.epoch, "branch_id": ctx.branch_id,
            "message_id": ctx.asst_msg_id, "swipe_id": ctx.asst_swipe_id,
            "usage": {**self.usage_info, **self.usage_meta}, "usage_incomplete": self.usage_incomplete,
        })

    def publish_cancelled(self) -> None:
        ctx = self.ctx
        self.stream_open = False
        ctx.publish({
            "type": "turn_completed", "turn_id": ctx.turn_id, "epoch": ctx.epoch,
            "message_id": ctx.asst_msg_id, "swipe_id": ctx.asst_swipe_id, "cancelled": True, "tts_expected": False,
            "thought_text": "", "raw_content": "", "display_text": "", "usage": {},
        })

    def restored(self) -> bool:
        ctx = self.ctx
        # Check under maintenance admission, before publishing work into the current database.
        if ctx.rt.db.maintenance.restore_revision == ctx.restore_revision:
            return False
        self.publish_cancelled()
        return True

    def skip_automatic(self) -> None:
        ctx = self.ctx
        self.stream_open = False
        ctx.publish({"type": "turn_skipped", "turn_id": ctx.turn_id})
        ctx.publish({"type": "avatar_state", "data":
            AvatarStateEvent(state="idle", turn_id=ctx.turn_id).to_dict()})

    def complete(self, text: ReplyText, speech: TurnSpeech, cue: dict | None, singing_notice: str) -> None:
        ctx = self.ctx
        self.stream_open = False
        if speech.speech_cancel.is_set():
            speech.want_tts = False
            speech.speech_plan = []
        ctx.publish({
            "type": "turn_completed",
            **({"singing_notice": singing_notice, "playback_client": ctx.playback_client} if singing_notice else {}),
            "turn_id": ctx.turn_id,
            "epoch": ctx.epoch,
            "message_id": ctx.asst_msg_id,
            "swipe_id": ctx.asst_swipe_id,
            "thought_text": text.full_thought,
            "raw_content": text.full_raw,
            "display_text": text.full_disp,
            "usage": {**self.usage_info, **self.usage_meta},
            "usage_incomplete": self.usage_incomplete,
            **({"finish_reason": self.finish_reason} if self.finish_reason else {}),
            "tts_expected": speech.want_tts,
            "last_voice_seg_idx": max(speech.speech_plan, default=0),
            "speech_plan": speech.speech_plan,
            "cancelled": bool(ctx.cancel_ev.is_set()),
        })
        speech.finish(cue)

    def _save_interrupted_reply(
        self, failure: ModelFailure, rule_failed: bool, apply_regex_rules: Callable,
    ) -> tuple[str | None, list]:
        ctx = self.ctx
        # Voice calls retain only acknowledged sentences. Ordinary chat keeps
        # exactly what was visible, never a partial tag or an unsent observation.
        partial = "".join(self.ui_parts).strip() if not ctx.track_playback else ""
        if partial and self.regex_rules and not rule_failed:
            try:
                partial = apply_regex_rules(partial, self.regex_rules, "ui")
            except RuleLimitError:
                # The original stream failure remains the actionable error.
                # Preserve the visible stream without retrying a slow rule.
                pass
        with ctx.rt.messages.write_transaction() as conn:
            if ctx.rt.db.maintenance.restore_revision != ctx.restore_revision or ctx.cancelled():
                return None, []
            cuts = []
            if ctx.track_playback:
                cuts = settle_disconnected(conn, session=ctx.session_id, swipe_id=ctx.asst_swipe_id,
                                           cancel=ctx.rt.cancel_disconnected_playback)
            elif partial and ctx.rt.messages.update_swipe_result(
                ctx.asst_swipe_id, connection=conn, thought_text="", raw_content=partial, display_text=partial,
                reply_status="interrupted", **self.usage_info,
            ):
                conn.execute("UPDATE swipes SET model_id = ? WHERE id = ?", (self.profile.model_id, ctx.asst_swipe_id))
            if not ctx.automatic:
                self.retry_swipe_id = ctx.rt.messages.record_reply_failure(conn, ctx.asst_swipe_id, failure.code)
            return partial, cuts

    async def fail(self, e: Exception, logger: Logger, apply_regex_rules: Callable) -> None:
        ctx = self.ctx
        stopped_commit = self.commit_failed and ctx.keep_stopped_reply()
        if ctx.cancelled() and not stopped_commit:
            if self.commit_failed:
                logger.error("已取消的回复提交失败 (turn=%s): %s", ctx.turn_id, type(e).__name__)
            return
        # Never send upstream error bodies to the browser, diagnostics or device logs.
        rule_failed = isinstance(e, RuleLimitError)
        vision_failed = self.vision_bundle and not rule_failed and not isinstance(e, (ModelSelectionError, ContextBudgetError))
        failure = model_failure("storage" if stopped_commit else "vision" if vision_failed else e)
        if self.reply_committed and not self.stream_open:
            logger.warning("回复已保存，后续任务未完成 (turn=%s): %s", ctx.turn_id, type(e).__name__)
            return
        # Report the actual failure before an interrupted-reply writer can block or fail.
        logger.error("对话生成流异常 (req_id=%s, turn=%s, type=%s, code=%s, phase=%s, elapsed_ms=%s)",
                     self.request_id, ctx.turn_id, type(e).__name__, failure.code, self.error_phase,
                     int((time.monotonic() - self.started_at) * 1000))
        partial = ""
        if not stopped_commit and not self.reply_committed and (ctx.track_playback or not ctx.automatic):
            try:
                partial, cuts = await asyncio.to_thread(
                    self._save_interrupted_reply, failure, rule_failed, apply_regex_rules,
                )
                if partial is None:
                    return
                for cut in cuts:
                    ctx.publish(cut)
            except Exception as save_error:
                logger.error("未能保存部分回复 (turn=%s): %s", ctx.turn_id, type(save_error).__name__)
                failure = model_failure("storage")
        # A failing stream can already have queued speech. Revoke only this producer.
        ctx.cancel_ev.set()
        self.stream_open = False
        ctx.publish({
            "type": "turn_error", "turn_id": ctx.turn_id, "epoch": ctx.epoch, "branch_id": ctx.branch_id,
            "message_id": ctx.asst_msg_id, "swipe_id": ctx.asst_swipe_id, "error": failure.detail,
            "retry_swipe_id": self.retry_swipe_id, "notice": failure.notice, "code": failure.code,
            "retryable": failure.code in ("limit", "timeout", "reasoning_timeout", "connection", "interrupted",
                                         "empty", "storage_busy", "memory_updated"),
            **({"phase": self.error_phase} if self.error_phase else {}),
            **({"finish_reason": self.finish_reason} if self.finish_reason else {}),
            **({"display_text": partial} if partial else {}),
        })
        ctx.publish({
            "type": "avatar_state",
            "data": AvatarStateEvent(state="idle", emotion="default_warm", turn_id=ctx.turn_id).to_dict(),
        })

    def close(self) -> None:
        ctx = self.ctx
        if self.speech is not None:
            self.speech.close()
        ctx.rt.guard.release_turn(ctx.turn_id)
        if self.stream_open:
            # A cancelled observation has no saved assistant message. It must close
            # the live view without announcing a successful delivery to consumers.
            ctx.publish({
                "type": "turn_aborted", "turn_id": ctx.turn_id, "epoch": ctx.epoch,
                "message_id": ctx.asst_msg_id, "swipe_id": ctx.asst_swipe_id,
            })
