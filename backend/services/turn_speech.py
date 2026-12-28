"""Per-turn voice dispatch and the independent text-only expression reader."""
from __future__ import annotations

import asyncio
import random
from collections import deque
from typing import TYPE_CHECKING
from weakref import WeakValueDictionary

from backend.core.events import AvatarStateEvent, PlaybackTarget
from backend.core.logging_setup import attach_task_exception_logger, get_logger
from backend.llm.stream_parser import DirectorSegment, prepare_spoken_text
from backend.prompt.regex_pipeline import RuleLimitError
from backend.voice.cosyvoice_process import resolve_cosyvoice_speed
from backend.voice.speech_events import text_avatar_event
from backend.voice.speech_pipeline import can_render_segment, resolve_voice_runtime_flags

if TYPE_CHECKING:
    from backend.services.turn_admission import TurnContext

_LOGGER = get_logger("services.turn_runner")


class TextCueListeners:
    """Event-loop-owned lifetime of one playback client or a session broadcast."""

    def __init__(self):
        self.listeners = set()
        self.tasks = set()
        self.closed = False

    @classmethod
    def for_turn(cls, rt, session, client):
        # Admission can precede EventSource. A turn with no browser needs no
        # explicit teardown and must not keep a permanent per-client entry.
        if not hasattr(rt, "text_cue_listeners"):
            rt.text_cue_listeners = WeakValueDictionary()
        return rt.text_cue_listeners.setdefault((session, client), cls())

    def track(self, task):
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    @classmethod
    def subscribe(cls, rt, session, client, queue):
        groups = {key: cls.for_turn(rt, session, key) for key in {"", client}}
        for key, group in groups.items():
            if key:  # A reconnect supersedes the old named stream.
                group.listeners.clear()
            group.listeners.add(queue)

        def disconnect():
            for key, group in groups.items():
                if queue not in group.listeners:
                    continue
                group.listeners.remove(queue)
                if not group.listeners:
                    group.closed = True
                    del rt.text_cue_listeners[session, key]
                    for task in group.tasks:
                        task.cancel()

        return disconnect


class TurnSpeech:
    def __init__(self, ctx: TurnContext, voice_cfg: dict, preset: dict, regex_rules: list):
        self.ctx = ctx
        self.regex_rules = regex_rules
        self.reading: asyncio.Task | None = None
        self.finish_reading = False
        # Only a live call ties the saved text to playback receipts. Retiring
        # a speech worker must leave the model request intact for regular chat.
        self.speech_cancel = ctx.cancel_ev.speech_cancel or ctx.cancel_ev
        self.want_tts = (bool(voice_cfg.get("auto_play", True)) if ctx.enable_tts is None else bool(ctx.enable_tts)) and (
            ctx.rt.pipeline is not None and ctx.rt.tts_ready and not self.speech_cancel.is_set()
        )
        if self.want_tts:
            target = PlaybackTarget(
                ctx.branch_id, ctx.asst_msg_id, ctx.asst_swipe_id, ctx.restore_revision, ctx.playback_client,
            )
            ctx.rt.guard.bind_playback(ctx.session_id, ctx.turn_id, target, require_receipt=ctx.track_playback,
                                       deferred_message=ctx.automatic)
        self.strip_actions = bool(voice_cfg.get("strip_stage_actions", preset.get("strip_stage_actions_for_tts", True)))
        self.speed_mult = float(voice_cfg.get("speed_multiplier", 1.0))
        self.transition_smoothing = float(voice_cfg.get("emotion_transition_smoothing", 0.35))
        self.smoothing_mode = str(voice_cfg.get("smoothing_mode", "auto"))
        self.is_cv3, self.lora_enabled, self.natural_breath_enabled = resolve_voice_runtime_flags(ctx.rt.tts_engine, voice_cfg)
        self.stream_first_enabled = bool(voice_cfg.get("cosyvoice_stream_first_sentence", False))
        self.fast_first_clause = bool(voice_cfg.get("cosyvoice_fast_first_clause", True))
        self.compact_pauses = bool(voice_cfg.get("cosyvoice_compact_pauses", True))
        self.paralinguistic_enabled = bool(voice_cfg.get("cosyvoice_paralinguistic_enabled", True))
        self.instruct_enabled = bool(voice_cfg.get("cosyvoice_instruct_enabled", True))
        self.hw_accel_enabled = bool(voice_cfg.get("cosyvoice_hw_accel", True))
        self.yield_stage_gpu = bool(voice_cfg.get("tts_yield_stage_gpu", True))
        self.allow_soundboard = bool(voice_cfg.get("allow_soundboard", True))
        self.anchor_alpha_ov = voice_cfg.get("anchor_alpha_override")
        self.allow_para = bool(self.is_cv3 and self.paralinguistic_enabled)

    def parser_options(self) -> dict:
        try:
            unit_speed = resolve_cosyvoice_speed(self.speed_mult) == 1.0
        except (TypeError, ValueError):
            unit_speed = False
        if self.want_tts and self.is_cv3 and self.stream_first_enabled and unit_speed:
            first_clause_max = 10
        elif self.want_tts and self.is_cv3 and self.fast_first_clause:
            first_clause_max = 16
        else:
            first_clause_max = None
        return {
            "strip_stage_actions": self.strip_actions,
            "first_clause_max_chars": first_clause_max,
            "allow_paralinguistic": self.allow_para,
        }

    def start(self) -> None:
        self.seed_base = random.randint(100, 99999)
        self.speech_plan: list[int] = []
        self.pipeline = self.ctx.rt.pipeline
        self.voice_rule_failed = False
        self.last_emotion = ""
        self.text_segments: deque[DirectorSegment] = deque()
        self.text_profile = getattr(self.ctx.rt, "active_expression_profile", None)

    def _dispatch_segments(self, segs: list[DirectorSegment]) -> None:
        ctx, pipeline = self.ctx, self.pipeline
        for seg in segs:
            if self.speech_cancel.is_set() or ctx.cancelled() or pipeline is None or pipeline is not ctx.rt.pipeline:
                break
            if not seg.tts_text and not seg.sfx:
                continue
            if seg.tts_text:
                seg.tts_text = prepare_spoken_text(
                    seg.tts_text,
                    self.regex_rules,
                    strip_stage_actions=self.strip_actions,
                    hotwords=pipeline.hotwords,
                    preserve_paralinguistic=self.allow_para,
                    normalize_zh_numbers=self.is_cv3,
                )
            if not can_render_segment(seg, pipeline, self.allow_soundboard):
                continue
            ctx.publish({"type": "speech_plan", "turn_id": ctx.turn_id,
                "swipe_id": ctx.asst_swipe_id, "segments": [*self.speech_plan, seg.seg_idx]})
            enqueued = pipeline.enqueue_segment(
                session_id=ctx.session_id,
                branch_id=ctx.branch_id,
                message_id=ctx.asst_msg_id,
                swipe_id=ctx.asst_swipe_id,
                turn_id=ctx.turn_id,
                epoch=ctx.epoch,
                cancel_event=self.speech_cancel,
                seg=seg,
                seed=self.seed_base,
                transition_smoothing=self.transition_smoothing,
                smoothing_mode=self.smoothing_mode,
                natural_breath_enabled=self.natural_breath_enabled,
                allow_soundboard=self.allow_soundboard,
                anchor_alpha_override=float(self.anchor_alpha_ov) if self.anchor_alpha_ov is not None else None,
                speed_multiplier=self.speed_mult,
                playback_client=ctx.playback_client,
                lora_enabled=self.lora_enabled,
                stream_first_sentence=self.stream_first_enabled,
                hw_accel=self.hw_accel_enabled,
                yield_stage_gpu=self.yield_stage_gpu,
                compact_pauses=self.compact_pauses,
                paralinguistic_enabled=self.paralinguistic_enabled,
                instruct_enabled=self.instruct_enabled,
            )
            if self.speech_cancel.is_set() or ctx.cancelled():
                break
            if enqueued is not False:
                self.speech_plan.append(seg.seg_idx)
            else:
                ctx.publish({"type": "tts_error", "turn_id": ctx.turn_id,
                    "seg_idx": seg.seg_idx, "playback_client": ctx.playback_client, "error": "朗读队列繁忙，请稍后重读。"})

    def idle(self) -> None:
        ctx = self.ctx
        if not ctx.cancelled():
            ctx.publish({"type": "avatar_state", "data": AvatarStateEvent(
                state="idle", turn_id=ctx.turn_id,
                extras={"playback_client": ctx.playback_client, "voice_queued": bool(self.speech_plan)},
            ).to_dict()})

    async def read_expressions(self) -> None:
        ctx = self.ctx
        # Never hold up model I/O, the committed reply or admission of the next turn.
        while self.text_segments and not ctx.cancelled() and not (ctx.cue_listeners and ctx.cue_listeners.closed):
            seg = self.text_segments.popleft()
            event = text_avatar_event(seg, ctx.turn_id, ctx.epoch, ctx.playback_client, self.text_profile)
            if ctx.cancelled():
                return
            ctx.publish(event)
            await asyncio.sleep(min(3.0, max(0.55, len(seg.display_text) / 9)))
        if self.finish_reading:
            self.idle()

    async def dispatch(self, segs: list[DirectorSegment]) -> None:
        ctx = self.ctx
        if segs:
            self.last_emotion = segs[-1].emotion
        if not segs or ctx.cancelled():
            return
        if not self.want_tts:
            # A disconnected stream must not spawn a second reader on a late delta.
            if ctx.cue_listeners is not None and ctx.cue_listeners.closed:
                return
            self.text_segments.extend(s for s in segs if s.display_text.strip())
            if self.text_segments and (self.reading is None or self.reading.done()):
                self.reading = asyncio.create_task(self.read_expressions())
                if ctx.cue_listeners is not None:
                    ctx.cue_listeners.track(self.reading)
                ctx.rt.track_task(self.reading)
                attach_task_exception_logger(self.reading, f"text_avatar_{ctx.turn_id}")
            return
        if self.voice_rule_failed or self.speech_cancel.is_set():
            return
        # Text normalization and a full GPU queue can both block. Preserve sentence order
        # while keeping the server free to deliver SSE and accept the stop request.
        try:
            await asyncio.to_thread(self._dispatch_segments, segs)
        except Exception as exc:
            if not self.speech_cancel.is_set() and not ctx.cancelled():
                _LOGGER.warning("朗读任务提交失败 (turn=%s): %s", ctx.turn_id, type(exc).__name__)
                self.voice_rule_failed = isinstance(exc, RuleLimitError)
                ctx.publish({"type": "tts_error", "turn_id": ctx.turn_id,
                    "playback_client": ctx.playback_client, "error": "朗读任务提交失败，可以稍后重读。",
                    **({"code": exc.code} if self.voice_rule_failed else {})})

    def finish(self, cue: dict | None) -> None:
        self.finish_reading = True
        if self.reading is None or self.reading.done() or cue:
            self.idle()

    def close(self) -> None:
        if self.reading and not self.finish_reading:
            self.reading.cancel()
