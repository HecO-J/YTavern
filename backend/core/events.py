# -*- coding: utf-8 -*-
"""异步事件总线与按会话隔离的轮次取消。"""
from __future__ import annotations

import asyncio
import threading
import weakref
from dataclasses import dataclass, field
from typing import Any, Coroutine, Dict, Literal, Set, TypeVar

_T = TypeVar("_T")


@dataclass(frozen=True)
class PlaybackTarget:
    branch_id: str
    message_id: str
    swipe_id: str
    restore_revision: int
    client: str


class TurnCancelEvent(threading.Event):
    playback_truncated = False
    keep_generated = False

    def __init__(self) -> None:
        super().__init__()
        self._io_lock = threading.Lock()
        self._pending: asyncio.Task | None = None
        self.speech_cancel: threading.Event | None = None

    def set(self) -> None:
        super().set()
        if self.speech_cancel is not None:
            self.speech_cancel.set()
        with self._io_lock:
            pending, self._pending = self._pending, None
        if pending is not None:
            loop = pending.get_loop()
            try:
                loop.call_soon_threadsafe(pending.cancel)
            except RuntimeError:
                if not loop.is_closed():
                    raise

    async def interruptible(self, operation: Coroutine[Any, Any, _T]) -> _T | None:
        """Cancel only this turn's network I/O. Its owner still settles the database and SSE."""
        with self._io_lock:
            if self.is_set():
                operation.close()
                return None
            task = self._pending = asyncio.create_task(operation)
        try:
            # A user stop cancels the I/O only. A cancellation of the owning
            # task must still propagate after the I/O's async cleanup, even
            # when both arrive together on Python 3.10.
            try:
                await asyncio.wait({task})
            except asyncio.CancelledError:
                if not self.is_set():
                    task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                raise
            if task.cancelled() and self.is_set():
                return None
            return task.result()
        finally:
            with self._io_lock:
                if self._pending is task:
                    self._pending = None


@dataclass
class _SessionTurn:
    epoch: int = 0
    turn_id: int | None = None
    playback_target: PlaybackTarget | None = None
    deferred_message: bool = False
    require_receipt: bool = False
    last_cut: tuple | None = None
    cancel_signal: weakref.ReferenceType[TurnCancelEvent] | None = None
    speech_signal: weakref.ReferenceType[threading.Event] | None = None
    reading: bool = False


class TurnEpochGuard:
    """轮次编号全局递增。急停、重抽和切分支只取消对应会话。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._turn_seq = 0
        self._sessions: dict[str, _SessionTurn] = {}
        self._producer_signals: dict[int, threading.Event] = {}

    def _advance_session(self, session_id: str) -> _SessionTurn:
        # Callers hold the lock. A synth can outlive its text producer.
        current = self._sessions.setdefault(session_id, _SessionTurn())
        if current.speech_signal is not None:
            speech = current.speech_signal()
            if speech is not None:
                speech.set()
            current.speech_signal = None
        if current.cancel_signal is not None:
            signal = current.cancel_signal()
            if signal is not None:
                signal.set()
        if current.turn_id is not None:
            self._producer_signals.pop(current.turn_id, None)
        current.epoch += 1
        current.turn_id = None
        current.reading = False
        current.cancel_signal = None
        current.playback_target = None
        current.require_receipt = False
        current.deferred_message = False
        current.last_cut = None
        return current

    def next_turn(self, session_id: str, *, kind: Literal["chat", "reading", "voice"] = "voice") -> tuple[int, int, TurnCancelEvent]:
        with self._lock:
            current = self._advance_session(session_id)
            self._turn_seq += 1
            signal = TurnCancelEvent()
            current.reading = kind == "reading"
            if kind == "chat":
                signal.speech_cancel = threading.Event()
                current.speech_signal = weakref.ref(signal.speech_cancel)
            current.turn_id = self._turn_seq
            current.cancel_signal = weakref.ref(signal)
            self._producer_signals[self._turn_seq] = signal
            return self._turn_seq, current.epoch, signal

    def stop_voice(self) -> list[tuple[str, PlaybackTarget]]:
        """Retire a voice engine without interrupting unrelated chat streams."""
        listeners = []
        with self._lock:
            for sid, current in self._sessions.items():
                if current.turn_id is None:
                    continue
                if current.speech_signal is not None:
                    speech = current.speech_signal()
                    if speech is not None:
                        speech.set()
                    current.playback_target = None
                    continue
                if current.require_receipt and current.playback_target:
                    listeners.append((sid, current.playback_target))
                self._advance_session(sid)
        return listeners

    @property
    def has_producers(self) -> bool:
        with self._lock:
            return bool(self._producer_signals)

    def is_generating(self, session_id: str, *, include_readings: bool = True) -> bool:
        with self._lock:
            current = self._sessions.get(session_id)
            return (current is not None and current.turn_id in self._producer_signals
                    and (include_readings or not current.reading))

    def abort_all(self, *, keep_generated: bool = False) -> None:
        with self._lock:
            for session_id, current in self._sessions.items():
                if keep_generated:
                    # Shutdown can run on either side of a pending admission. Don't
                    # revoke a stop that is still settling its last visible text.
                    if current.turn_id is None:
                        continue
                    if not current.require_receipt and not current.deferred_message and current.cancel_signal:
                        signal = current.cancel_signal()
                        if signal is not None:
                            signal.keep_generated = True
                self._advance_session(session_id)

    def forget_session(self, session_id: str) -> None:
        """Session deletion also retires pending audio and drops its playback receipts."""
        with self._lock:
            if session_id in self._sessions:
                self._advance_session(session_id)
                del self._sessions[session_id]

    def abort_session(self, session_id: str, *, keep_generated: bool = False) -> int:
        return self.stop_turn(session_id, keep_generated=keep_generated)[1]

    def stop_turn(self, session_id: str, expected_turn: int | None = None, *,
                  keep_generated: bool = True) -> tuple[int | None, int]:
        with self._lock:
            current = self._sessions.get(session_id)
            turn = current.turn_id if current else None
            if expected_turn is not None and expected_turn != turn:
                raise ValueError("这条回复已结束，当前回复未受影响。")
            if keep_generated and current and current.cancel_signal:
                signal = current.cancel_signal()
                if signal:
                    signal.keep_generated = True
            return turn, self._advance_session(session_id).epoch

    def bind_playback(self, session_id: str, turn_id: int, target: PlaybackTarget, *, require_receipt: bool = False, deferred_message: bool = False) -> None:
        with self._lock:
            current = self._sessions.get(session_id)
            if current is not None and current.turn_id == turn_id:
                current.playback_target = target
                current.require_receipt = require_receipt
                current.deferred_message = deferred_message

    def disconnect_deferred(self, session: str, client: str) -> None:
        with self._lock:
            current = self._sessions.get(session)
            if (current and current.require_receipt and current.deferred_message and current.playback_target
                    and current.playback_target.client == client):
                self._advance_session(session)

    def remember_cut(self, session_id: str, epoch: int, receipt: tuple) -> None:
        with self._lock:
            current = self._sessions.get(session_id)
            if current and current.epoch == epoch:
                current.last_cut = receipt

    def previous_cut_epoch(self, session_id: str, receipt: tuple) -> int | None:
        with self._lock:
            current = self._sessions.get(session_id)
            return current.epoch if current and current.last_cut == receipt else None

    def abort_playback(self, session_id: str, target: PlaybackTarget, turn_id: int | None, *, pending: bool = True, unwritten: bool = False) -> tuple[int, int]:
        with self._lock:
            current = self._sessions.get(session_id)
            if (current is None or current.turn_id is None or current.playback_target != target or
                    (unwritten and not current.deferred_message) or
                    (current.require_receipt and not pending and not unwritten) or
                    (turn_id is not None and current.turn_id != turn_id)):
                raise ValueError("播放进度已过期")
            signal = current.cancel_signal() if current.cancel_signal else None
            if signal is not None:
                signal.playback_truncated = True
            turn = current.turn_id
            return turn, self._advance_session(session_id).epoch

    def is_valid(self, session_id: str, turn_id: int, epoch: int) -> bool:
        with self._lock:
            current = self._sessions.get(session_id)
            if current is None or current.turn_id != turn_id or current.epoch != epoch or current.cancel_signal is None:
                return False
            signal = current.cancel_signal()
            return signal is None or not signal.is_set()

    def is_last_stop(self, session_id: str, epoch: int) -> bool:
        """A stopped stream may save its partial reply until the next edit or reservation."""
        with self._lock:
            current = self._sessions.get(session_id)
            return current is not None and current.turn_id is None and current.epoch == epoch + 1

    def release_turn(self, turn_id: int) -> None:
        """生成任务放下自己的引用。排队或运行中的语音仍持有对应的取消信号。"""
        with self._lock:
            self._producer_signals.pop(turn_id, None)


@dataclass
class AvatarStateEvent:
    """统一 VTuber / 立绘形象状态协议事件。"""

    state: str  # "idle" | "thinking" | "preparing_voice" | "speaking"
    emotion: str = "default_warm"
    turn_id: int = 0
    seg_idx: int = 0
    gaze_target: str = "user"  # "user" | "thinking_away" | "shy_down"
    blink_suppress: bool = False
    motion_cue: str = "idle_breath"  # "idle_breath" | "nod" | "head_tilt" | "laugh" | "sigh"
    mouth_form: float = 0.0  # -1.0 (sad/pout) ~ +1.0 (happy/smile)
    extras: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "state": self.state,
            "emotion": self.emotion,
            "turn_id": self.turn_id,
            "seg_idx": self.seg_idx,
            "gaze_target": self.gaze_target,
            "blink_suppress": self.blink_suppress,
            "motion_cue": self.motion_cue,
            "mouth_form": self.mouth_form,
            "extras": self.extras,
        }


_DELTAS = {"thought_delta", "content_delta"}


class _SubscriberQueue(asyncio.Queue):
    """Merge adjacent text waiting for this reader, never an event already handed out."""
    _tail: dict | None = None

    def put_nowait(self, item: dict) -> None:
        if item.get("type") in _DELTAS:
            tail = self._tail
            if (tail is not None and not self.empty() and len(tail["delta"]) < 8192
                    and all(tail.get(k) == item.get(k) for k in ("type", "turn_id", "message_id", "swipe_id"))):
                tail["delta"] += item["delta"]
                return
            item = dict(item)
        super().put_nowait(item)
        self._tail = item if item.get("type") in _DELTAS else None

    def get_nowait(self) -> dict:
        item = super().get_nowait()
        if item is self._tail:
            self._tail = None
        return item


@dataclass
class _LiveReply:
    start: dict
    thought: list[str] = field(default_factory=list)
    content: list[str] = field(default_factory=list)
    waiting_phase: str = ""
    waiting_elapsed_ms: int = 0
    usage: dict[str, int] | None = None
    usage_incomplete: bool = False

    def snapshot(self) -> dict:
        state = {**self.start, "thought_text": "".join(self.thought), "display_text": "".join(self.content)}
        if self.waiting_phase:
            state.update(waiting_phase=self.waiting_phase, waiting_elapsed_ms=self.waiting_elapsed_ms)
        if self.usage is not None:
            state.update(usage=dict(self.usage), usage_incomplete=self.usage_incomplete)
        return state


class SessionEventBroker:
    """将后台线程推送的状态/音频包可靠广播给订阅的前端 SSE/WebSocket。"""

    def __init__(self) -> None:
        self._subs: Dict[str, Set[asyncio.Queue[Dict[str, Any]]]] = {}
        self._loop: asyncio.AbstractEventLoop | None = None
        self._live: dict[str, _LiveReply] = {}
        self._live_lock = threading.Lock()

    def bind_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop

    def subscribe(self, session_id: str) -> asyncio.Queue[Dict[str, Any]]:
        q = _SubscriberQueue(maxsize=256)
        self._subs.setdefault(session_id, set()).add(q)
        return q

    def current_reply(self, session_id: str) -> dict | None:
        """Also read by the stop transaction, which runs off the subscriber loop."""
        with self._live_lock:
            reply = self._live.get(session_id)
            return reply.snapshot() if reply is not None else None

    def unsubscribe(self, session_id: str, q: asyncio.Queue[Dict[str, Any]]) -> None:
        subs = self._subs.get(session_id)
        if subs:
            subs.discard(q)
            if not subs:
                self._subs.pop(session_id, None)

    def publish_threadsafe(self, session_id: str, payload: Dict[str, Any]) -> None:
        loop = self._loop
        if loop is None or loop.is_closed():
            return
        try:
            loop.call_soon_threadsafe(self._enqueue_nowait, session_id, payload)
        except RuntimeError:
            if not loop.is_closed():
                raise

    def broadcast(self, payload: Dict[str, Any]) -> None:
        """Notify every connected session from the bound event loop."""
        for session_id in tuple(self._subs):
            self._enqueue_nowait(session_id, payload)

    def _update_live(self, session_id: str, payload: Dict[str, Any]) -> None:
        kind = payload.get("type")
        live = self._live.get(session_id)
        if kind == "turn_started":
            self._live[session_id] = _LiveReply(payload)
        elif live and payload.get("turn_id") == live.start.get("turn_id"):
            if kind == "turn_status" and not live.thought and not live.content:
                live.waiting_phase = payload["phase"]
                live.waiting_elapsed_ms = payload.get("elapsed_ms", 0)
            elif kind == "usage" and isinstance(payload.get("usage"), dict):
                live.usage = dict(payload["usage"])
                live.usage_incomplete = payload.get("usage_incomplete", False)
            elif kind in _DELTAS:
                live.waiting_phase = ""
                live.waiting_elapsed_ms = 0
                parts = live.thought if kind == "thought_delta" else live.content
                parts.append(payload["delta"])
            elif kind in {"turn_completed", "turn_error", "turn_skipped", "turn_aborted", "message_truncated"}:
                self._live.pop(session_id, None)
        elif live and kind == "turn_aborted" and payload.get("epoch", 0) > live.start.get("epoch", 0):
            self._live.pop(session_id, None)

    def _enqueue_nowait(self, session_id: str, payload: Dict[str, Any]) -> None:
        kind = payload.get("type")
        with self._live_lock:
            self._update_live(session_id, payload)
        for q in list(self._subs.get(session_id, ())):
            try:
                q.put_nowait(payload)
            except asyncio.QueueFull:
                # A stalled tab must not silently append a suffix to incomplete text.
                while not q.empty():
                    q.get_nowait()
                    q.task_done()
                q.put_nowait({"type": "stream_resync", "reply": self.current_reply(session_id)})
                if kind not in _DELTAS:
                    q.put_nowait(payload)
