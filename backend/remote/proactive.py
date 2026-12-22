# -*- coding: utf-8 -*-
"""Unified backend proactive greeting scheduler and remote notification SSE broker."""
from __future__ import annotations

import asyncio
import re
import sqlite3
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Dict, Literal, Optional, Set, Tuple

from backend.core.config_manager import load_user_config
from backend.core.logging_setup import get_logger
from backend.memory.conversation import pause_active
from backend.core.security import (
    _APP_PATHS,
    _BEARER,
    _COOKIE_KV_PATTERN,
    _CREDENTIAL,
    _ESCAPED_FIELD,
    _HEADER,
    _HOME_PATTERN,
    _SECRET_PATTERN,
    _mask_value,
    redact_text,
)
from backend.storage.db import utc_now_iso
from backend.storage.repositories.promise_delivery import due_promise, expire_promises, record_delivery, remaining_today

_LOGGER = get_logger("remote.proactive")

REMOTE_PROACTIVE_PLAYBACK_CLIENT = "remote_proactive"
REMOTE_PROACTIVE_HINT = "远程静默时段后的简短自然问候"
STREAM_CLOSE_SENTINEL: Any = object()

_HHMM_RE = re.compile(r"^\s*(\d{1,2}):(\d{2})\s*$")


def _parse_hhmm_minutes(raw: Any) -> Optional[int]:
    if not isinstance(raw, str):
        return None
    match = _HHMM_RE.fullmatch(raw)
    if not match:
        return None
    hh = int(match.group(1))
    mm = int(match.group(2))
    if not (0 <= hh <= 23 and 0 <= mm <= 59):
        return None
    return hh * 60 + mm


def is_within_quiet_hours(now: datetime, start_hhmm: str, end_hhmm: str) -> bool:
    """Return True if wall-clock time of `now` falls inside [start, end), supporting cross-midnight windows."""
    start_min = _parse_hhmm_minutes(start_hhmm)
    end_min = _parse_hhmm_minutes(end_hhmm)
    if start_min is None or end_min is None or start_min == end_min:
        return False
    cur_min = int(now.hour) * 60 + int(now.minute)
    if start_min < end_min:
        return start_min <= cur_min < end_min
    return cur_min >= start_min or cur_min < end_min


def make_notification_preview(text: str, max_len: int = 60) -> str:
    """Collapse whitespace, strip accidental secrets/paths, and trim preview to <= max_len characters."""
    cleaned = " ".join(str(text or "").split()).strip()
    if not cleaned:
        return ""
    for pattern, label in _APP_PATHS:
        cleaned = pattern.sub(label, cleaned)
    cleaned = _ESCAPED_FIELD.sub(r"\1[REDACTED]", cleaned)
    cleaned = _HEADER.sub(_mask_value, cleaned)
    cleaned = _CREDENTIAL.sub(_mask_value, cleaned)
    cleaned = _BEARER.sub(r"\1[REDACTED]", cleaned)
    cleaned = _SECRET_PATTERN.sub("[REDACTED_KEY]", cleaned)
    cleaned = _COOKIE_KV_PATTERN.sub(r"\1=[REDACTED]", cleaned)
    cleaned = _HOME_PATTERN.sub("<USER_HOME>", cleaned)
    if len(cleaned) <= max_len:
        return cleaned
    if max_len <= 1:
        return cleaned[:max_len]
    return (cleaned[: max_len - 1].rstrip() + "…")[:max_len]


def build_notification_event(
    *,
    kind: Literal["proactive", "reply"],
    character_id: str,
    character_name: str,
    session_id: str,
    message_id: str,
    preview: str,
    event_id: Optional[str] = None,
    created_at: Optional[str] = None,
) -> Dict[str, Any]:
    """Construct a sanitized remote notification event matching the SSE contract."""
    return {
        "event_id": str(event_id or f"notif_{uuid.uuid4().hex[:12]}"),
        "kind": "proactive" if kind == "proactive" else "reply",
        "character_id": str(character_id or ""),
        "character_name": str(character_name or ""),
        "session_id": str(session_id or ""),
        "message_id": str(message_id or ""),
        "preview": make_notification_preview(preview, max_len=60),
        "created_at": str(created_at or utc_now_iso()),
    }


class RemoteNotificationBroker:
    """Bounded per-device asyncio queue broker for remote SSE notification delivery."""

    def __init__(self, *, max_queue_size: int = 64) -> None:
        self._max_queue_size = max(1, int(max_queue_size))
        self._lock = threading.RLock()
        self._subs: Dict[str, Set[asyncio.Queue[Dict[str, Any]]]] = {}
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._loop_thread_id: Optional[int] = None

    def bind_loop(self, loop: Optional[asyncio.AbstractEventLoop]) -> None:
        with self._lock:
            self._loop = loop
            if loop is None:
                self._loop_thread_id = None
                return
            try:
                if asyncio.get_running_loop() is loop:
                    self._loop_thread_id = threading.get_ident()
                    return
            except RuntimeError:
                pass
            self._loop_thread_id = None

    def subscribe(self, device_id: str) -> asyncio.Queue[Dict[str, Any]]:
        dev_id = str(device_id or "").strip()
        q: asyncio.Queue[Dict[str, Any]] = asyncio.Queue(maxsize=self._max_queue_size)
        with self._lock:
            try:
                loop = asyncio.get_running_loop()
                self._loop = loop
                self._loop_thread_id = threading.get_ident()
            except RuntimeError:
                pass
            self._subs.setdefault(dev_id, set()).add(q)
        return q

    def unsubscribe(self, device_id: str, queue: asyncio.Queue[Dict[str, Any]]) -> None:
        dev_id = str(device_id or "").strip()
        with self._lock:
            subs = self._subs.get(dev_id)
            if subs is None:
                return
            subs.discard(queue)
            if not subs:
                self._subs.pop(dev_id, None)

    def connected_device_ids(self) -> Set[str]:
        with self._lock:
            return {dev_id for dev_id, qs in self._subs.items() if qs}

    def _target_queues_unlocked(self, target_device_id: Optional[str]) -> list[asyncio.Queue[Dict[str, Any]]]:
        if target_device_id is None:
            return [q for qs in self._subs.values() for q in qs]
        return list(self._subs.get(str(target_device_id).strip(), ()))

    def _deliver_sync(self, payload: Dict[str, Any], target_device_id: Optional[str]) -> int:
        with self._lock:
            queues = self._target_queues_unlocked(target_device_id)
        delivered = 0
        for q in queues:
            try:
                q.put_nowait(dict(payload))
                delivered += 1
            except asyncio.QueueFull:
                try:
                    _ = q.get_nowait()
                except asyncio.QueueEmpty:
                    pass
                try:
                    q.put_nowait(dict(payload))
                    delivered += 1
                except asyncio.QueueFull:
                    pass
        return delivered

    def publish(self, event: Dict[str, Any], target_device_id: Optional[str] = None) -> int:
        """Deliver `event` to `target_device_id` or broadcast to all connected remote devices."""
        payload = dict(event)
        if isinstance(payload.get("preview"), str):
            payload["preview"] = make_notification_preview(payload["preview"], max_len=60)

        with self._lock:
            queues = self._target_queues_unlocked(target_device_id)
            if not queues:
                return 0
            loop = self._loop
            loop_tid = self._loop_thread_id
            cross_thread = (
                loop is not None
                and not loop.is_closed()
                and loop_tid is not None
                and threading.get_ident() != loop_tid
            )
            if cross_thread:
                try:
                    loop.call_soon_threadsafe(self._deliver_sync, payload, target_device_id)
                    return len(queues)
                except RuntimeError:
                    return 0

        return self._deliver_sync(payload, target_device_id)

    def disconnect_device(self, device_id: str) -> int:
        """Signal all active SSE stream subscribers for `device_id` to close promptly."""
        clean_id = str(device_id or "").strip()
        if not clean_id:
            return 0
        return self._disconnect_target(clean_id)

    def disconnect_all(self) -> int:
        """Signal all active SSE stream subscribers to close promptly on listener shutdown."""
        return self._disconnect_target(None)

    def _disconnect_target(self, target_device_id: Optional[str]) -> int:
        with self._lock:
            queues = self._target_queues_unlocked(target_device_id)
            if not queues:
                return 0
            loop = self._loop
            loop_tid = self._loop_thread_id
            cross_thread = (
                loop is not None
                and not loop.is_closed()
                and loop_tid is not None
                and threading.get_ident() != loop_tid
            )
            if cross_thread:
                try:
                    loop.call_soon_threadsafe(self._send_close_sync, target_device_id)
                    return len(queues)
                except RuntimeError:
                    return 0
        return self._send_close_sync(target_device_id)

    def _send_close_sync(self, target_device_id: Optional[str] = None) -> int:
        with self._lock:
            queues = self._target_queues_unlocked(target_device_id)
        sent = 0
        for q in queues:
            while not q.empty():
                try:
                    _ = q.get_nowait()
                except asyncio.QueueEmpty:
                    break
            try:
                q.put_nowait(STREAM_CLOSE_SENTINEL)
                sent += 1
            except asyncio.QueueFull:
                pass
        return sent


@dataclass(frozen=True)
class PromiseDelivery:
    commit: Callable[[sqlite3.Connection], bool]
    remote_enabled: Callable[[], bool]
    character_id: str
    memory_stamp: tuple


class ProactiveScheduler:
    """Schedule companion reminders and the legacy remote idle greeting."""

    def __init__(
        self,
        rt: Any,
        broker: RemoteNotificationBroker,
        is_remote_enabled_fn: Callable[[], bool],
        *,
        turn_runner: Optional[Callable[..., Awaitable[Dict[str, Any]]]] = None,
        config_loader: Optional[Callable[[], Dict[str, Any]]] = None,
        poll_interval_sec: float = 30.0,
        local_active_grace_sec: float = 180.0,
    ) -> None:
        self._rt = rt
        self._broker = broker
        self._is_remote_enabled_fn = is_remote_enabled_fn
        self._turn_runner = turn_runner
        self._config_loader = config_loader or load_user_config
        self._poll_interval_sec = max(0.05, float(poll_interval_sec))
        self._local_active_grace_sec = max(0.0, float(local_active_grace_sec))
        self._last_local_activity: Optional[float] = None
        self._occupied_until: dict[str, float] = {}
        self._presence_lock = threading.Lock()
        self._task: Optional[asyncio.Task[None]] = None
        self._stop_event: Optional[asyncio.Event] = None
        self._tick_lock = asyncio.Lock()

    def _resolve_rt(self) -> Any:
        return self._rt() if callable(self._rt) else self._rt

    @property
    def is_running(self) -> bool:
        return self._task is not None and not self._task.done()

    def record_local_activity(self, now: Optional[float] = None) -> None:
        self._last_local_activity = time.monotonic() if now is None else float(now)

    def set_window_occupied(self, window: str, occupied: bool) -> None:
        """Each desktop tab renews independently. A crash must not disable future reminders."""
        with self._presence_lock:
            now = time.monotonic()
            self._occupied_until = {k: t for k, t in self._occupied_until.items() if t > now}
            if occupied:
                self._occupied_until[window] = now + 65
            else:
                self._occupied_until.pop(window, None)

    def _occupied(self) -> bool:
        with self._presence_lock:
            now = time.monotonic()
            return any(t > now for t in self._occupied_until.values())

    def is_managing(self) -> bool:
        if not self.is_running:
            return False
        try:
            cfg = self._config_loader()
        except Exception:
            return False
        lvs = cfg.get("live_voice_settings") if isinstance(cfg, dict) else None
        return bool(isinstance(lvs, dict) and lvs.get("proactive_enabled", False)
                    and (cfg.get("memory_settings", {}).get("engine_version", "v2") == "v2"
                         or self._is_remote_enabled_fn()))

    @staticmethod
    def _quiet(lvs, now):
        return bool(lvs.get("proactive_quiet_enabled", True) and is_within_quiet_hours(
            now, str(lvs.get("proactive_quiet_start") or "23:00"), str(lvs.get("proactive_quiet_end") or "08:00")))

    async def _submit(self, rt, session_id, **options):
        turn_runner = self._turn_runner
        if turn_runner is None:
            from backend.services.turn_runner import run_chat_turn_task
            turn_runner = run_chat_turn_task
        result = await turn_runner(rt, session_id, user_text="", enable_tts=False, turn_source="proactive", **options)
        return "skipped" if isinstance(result, dict) and result.get("skipped") else "triggered"

    @staticmethod
    def _paused(conn, session_id, branch_id, wall, promise):
        if promise["promise_type"] != "care_followup":
            return False
        rows = conn.execute("""
            SELECT w.display_text AS text, m.created_at FROM messages m JOIN swipes w
              ON m.id=w.message_id AND w.swipe_index=m.active_swipe_index
            WHERE m.session_id=? AND m.branch_id=? AND m.is_hidden=0 AND m.role='user'
            ORDER BY m.seq DESC LIMIT 3
        """, (session_id, branch_id))
        return pause_active((dict(r) for r in rows), wall)

    async def _tick_promise(self, lvs, now):
        rt = self._resolve_rt()
        if rt is None:
            return "no_session"
        character_id = rt.active_pack.id
        session_id, branch_id = rt.memory_v2.primary_scope(character_id)
        if not session_id:
            return "no_session" if lvs.get("proactive_enabled") else "disabled"

        def wall_time():
            if now is None:
                return datetime.now().astimezone()
            return now.astimezone() if now.tzinfo is None else now

        wall = wall_time()
        with rt.db.connect() as conn:
            expire_promises(conn, character_id, session_id, branch_id, wall)
            if not lvs.get("proactive_enabled"):
                return "disabled"
            if self._quiet(lvs, wall):
                return "quiet_hours"
            if rt.guard.is_generating(session_id):
                return "busy"
            if rt.messages.awaiting_proactive_reply(conn, session_id, branch_id):
                return "unanswered_cap"
            if not remaining_today(conn, wall, lvs.get("proactive_daily_limit", 2)):
                return "daily_cap"
            promise = due_promise(conn, character_id, session_id, branch_id, wall)
            if promise is None:
                return "no_due_promise"
            occupied = promise["promise_type"] == "care_followup" and self._occupied()
            if occupied or self._paused(conn, session_id, branch_id, wall, promise):
                promise = due_promise(conn, character_id, session_id, branch_id, wall, scheduled_only=True)
                if promise is None:
                    return "busy" if occupied else "user_pause"
            stamp = (rt.db.maintenance.memory_revision(character_id), promise["library_version"])

        from backend.services.prompt_service import session_allows_memory
        if not await asyncio.to_thread(session_allows_memory, rt, session_id):
            return "disabled"
        scheduler_task = self._task

        def commit_delivery(conn):
            # A turn may span midnight, a config change or a switch of character/timeline.
            current = self._config_loader()
            prefs = current.get("live_voice_settings") or {}
            wall = wall_time()
            if (self._task is not scheduler_task or rt.active_pack.id != character_id
                    or current.get("memory_settings", {}).get("engine_version", "v2") != "v2"
                    or not prefs.get("proactive_enabled") or self._quiet(prefs, wall)
                    or (promise["promise_type"] == "care_followup" and self._occupied())
                    or self._paused(conn, session_id, branch_id, wall, promise)
                    or not session_allows_memory(rt, session_id)
                    or rt.messages.awaiting_proactive_reply(conn, session_id, branch_id)):
                return False
            return record_delivery(conn, promise, character_id, session_id, branch_id, wall,
                                   prefs.get("proactive_daily_limit", 2))

        delivery = PromiseDelivery(commit_delivery, self._is_remote_enabled_fn, character_id, stamp)
        return await self._submit(rt, session_id, expected_branch_id=branch_id, proactive_hint=promise["content"],
                                  playback_client="", scheduled_promise=delivery)

    def _latest_message_timestamp(self, rt: Any, session: Dict[str, Any]) -> Optional[Tuple[datetime, bool]]:
        session_id = str(session["id"])
        branch_id = str(session["active_branch_id"])
        raw_ts = ""
        with rt.db.connect() as conn:
            row = conn.execute(
                """
                SELECT created_at, updated_at
                FROM messages
                WHERE session_id = ? AND branch_id = ?
                ORDER BY seq DESC
                LIMIT 1
                """,
                (session_id, branch_id),
            ).fetchone()
            if row is not None:
                raw_ts = str(row["created_at"] or row["updated_at"] or "").strip()
        if not raw_ts:
            raw_ts = str(
                session.get("last_interaction_at")
                or session.get("updated_at")
                or session.get("created_at")
                or ""
            ).strip()
        if not raw_ts:
            return None
        try:
            parsed = datetime.fromisoformat(raw_ts)
        except ValueError:
            return None
        was_naive = parsed.tzinfo is None
        if was_naive:
            return parsed.replace(tzinfo=timezone.utc), True
        return parsed.astimezone(timezone.utc), False

    async def tick_once(
        self,
        now: Optional[datetime] = None,
        mono_now: Optional[float] = None,
    ) -> str:
        async with self._tick_lock:
            cfg = self._config_loader()
            lvs = cfg.get("live_voice_settings") or {}
            if cfg.get("memory_settings", {}).get("engine_version", "v2") == "v2":
                return await self._tick_promise(lvs, now)
            if not bool(self._is_remote_enabled_fn()):
                return "disabled"

            if not isinstance(lvs, dict) or not bool(lvs.get("proactive_enabled", False)):
                return "disabled"

            wall_now = now if now is not None else datetime.now()
            if self._quiet(lvs, wall_now):
                return "quiet_hours"

            mono = time.monotonic() if mono_now is None else float(mono_now)
            if (
                self._last_local_activity is not None
                and (mono - self._last_local_activity) < self._local_active_grace_sec
            ):
                return "local_active"

            rt = self._resolve_rt()
            if rt is None:
                return "no_session"

            active_char_id = str(
                getattr(getattr(rt, "active_pack", None), "id", "")
                or (cfg.get("active_character_id") if isinstance(cfg, dict) else "")
                or ""
            )
            sessions = rt.sessions.list_sessions(character_id=active_char_id or None)
            candidates = [s for s in sessions if not int(s.get("is_test_session") or 0)]
            if not candidates:
                return "no_session"

            session = candidates[0]
            session_id = str(session["id"])
            branch_id = str(session["active_branch_id"])

            if rt.guard.is_generating(session_id):
                return "busy"

            try:
                max_unanswered = int(lvs.get("proactive_max_unanswered", 2))
            except (TypeError, ValueError):
                max_unanswered = 2
            if rt.messages.unanswered_count(session_id, branch_id) >= max_unanswered:
                return "unanswered_cap"

            try:
                interval_min = max(0.0, float(lvs.get("proactive_interval_min", 5)))
            except (TypeError, ValueError):
                interval_min = 5.0

            ts_info = self._latest_message_timestamp(rt, session)
            if ts_info is None:
                return "interval_not_due"
            latest_utc, ts_was_naive = ts_info

            if now is None:
                now_utc = datetime.now(timezone.utc)
            elif now.tzinfo is not None:
                now_utc = now.astimezone(timezone.utc)
            elif ts_was_naive:
                now_utc = now.replace(tzinfo=timezone.utc)
            else:
                now_utc = now.astimezone(timezone.utc)

            if (now_utc - latest_utc).total_seconds() < interval_min * 60.0:
                return "interval_not_due"

            return await self._submit(rt, session_id, playback_client=REMOTE_PROACTIVE_PLAYBACK_CLIENT,
                                      proactive_hint=REMOTE_PROACTIVE_HINT)

    def start(self) -> None:
        if self.is_running:
            return
        loop = asyncio.get_running_loop()
        self._stop_event = asyncio.Event()
        self._task = loop.create_task(self._run_loop())

    async def stop(self) -> None:
        stop_ev = self._stop_event
        if stop_ev is not None:
            stop_ev.set()
        task = self._task
        self._task = None
        self._stop_event = None
        if task is not None:
            if not task.done():
                task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception:
                pass

    async def _run_loop(self) -> None:
        stop_ev = self._stop_event
        try:
            while stop_ev is None or not stop_ev.is_set():
                if stop_ev is not None:
                    try:
                        await asyncio.wait_for(stop_ev.wait(), timeout=self._poll_interval_sec)
                        break
                    except asyncio.TimeoutError:
                        pass
                else:
                    await asyncio.sleep(self._poll_interval_sec)
                try:
                    await self.tick_once()
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    _LOGGER.warning("后台主动问候调度异常: %s", redact_text(repr(exc)))
        except asyncio.CancelledError:
            return
