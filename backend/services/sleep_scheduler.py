"""Schedule background consolidation and online backups without holding the chat transaction."""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json

from backend.core.config_manager import load_user_config
from backend.core.logging_setup import get_logger
from backend.core.security import get_profile_api_key, is_local_model_url
from backend.llm.base import ConnectionProfile, GenerationParams
from backend.core.model_selection import ModelSelectionError
from backend.memory.retriever_v2 import _plain
from backend.memory.sleep_consolidator import SleepConsolidator
from backend.prompt.preset_manager import PromptSources, estimate_tokens_offline
from backend.services.connection_resolver import get_llm_adapter, resolve_connection_from_config
from backend.storage.backup import DatabaseBackups


_LOG = get_logger("memory.sleep")
_PAUSED = "记忆整理连续失败，聊天记录已保留。稍后继续聊天会尝试恢复，也可在设置的「记忆」页手动重试。"


def _consolidation_params(profile: ConnectionProfile) -> GenerationParams:
    # Reasoning may consume the same token allowance as the JSON. Never stop at
    # a spoken sentence boundary inside one of its values.
    effort = profile.extra_body.get("reasoning_effort")
    reasoning = profile.thinking_mode == "native_on" or (
        profile.thinking_mode == "auto" and effort and effort != "none")
    return GenerationParams(temperature=0.1, max_tokens=8192 if reasoning else 3072,
                            soft_content_char_limit=0)


def _utc_stamp(value):
    stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)


def _visible_text(row):
    return _plain(row["display_text"] or row["raw_content"])


def _turn_ends(rows):
    ends = []
    waiting_for_reply = False
    for index, row in enumerate(rows):
        if row["role"] == "user":
            waiting_for_reply = True
        elif (waiting_for_reply and row["role"] == "assistant" and row["source"] == "chat"
              and _visible_text(row)):
            ends.append(index)
            waiting_for_reply = False
    return ends


def _window_tokens(row):
    text = _visible_text(row)
    try:
        attachments = json.loads(row.get("attachments_json") or "[]")
    except (ValueError, TypeError):
        attachments = []
    if isinstance(attachments, list):
        for item in attachments:
            if isinstance(item, dict):
                text += str(item.get("preview_text") or item.get("name") or "")[:800]
    return estimate_tokens_offline(text)


def _window_limits(settings):
    def value(key, default):
        try:
            return int(settings.get(key, default))
        except (TypeError, ValueError, OverflowError):
            return default

    keep = max(6, value("min_keep_turns_v2", 6))
    turns = max(12, keep + 1, value("max_window_turns", 40))
    return keep, turns, max(1, value("max_window_tokens", 10000))


def recent_prompt_window(rows, settings):
    """Bound the model's view independently of how far the durable summary has advanced."""
    keep, limit, budget = _window_limits(settings)
    if len(rows) <= 2 * keep:
        return rows
    # Group everything after a user message with that message. Never send a
    # dangling answer at the start or evict the current (unanswered) request.
    first, turns, cost, pending = len(rows), 0, 0, 0
    for i in range(len(rows) - 1, -1, -1):
        row = rows[i]
        pending += _window_tokens(row)
        if row["role"] != "user" and i:
            continue
        if turns >= limit or (turns >= keep and cost + pending > budget):
            return rows[first:]
        first = i
        turns += int(i < len(rows) - 1 and row["role"] == "user")
        cost += pending
        pending = 0
    return rows


def _fragment(rows, settings, reason):
    ends = _turn_ends(rows)
    if reason != "window":
        minimum = 1 if reason in ("startup", "manual") else 2
        return rows[:ends[-1]+1] if len(ends) >= minimum else []
    keep, limit, budget = _window_limits(settings)
    if len(ends) < max(12, keep + 1):
        return []
    # Retry the oldest complete window, not half an ever-growing backlog.
    # The next successful commit will move the cursor up to this cut only.
    tokens = offset = 0
    for count, end in enumerate(ends, 1):
        tokens += sum(_window_tokens(row) for row in rows[offset:end+1])
        offset = end + 1
        if count >= max(12, keep + 1) and (count >= limit or tokens >= budget):
            rows, ends = rows[:offset], ends[:count]
            break
    else:
        return []
    # Cut on a reply boundary. Keep at least six complete rounds and twelve visible rows.
    halfway = min(len(rows)//2, len(rows)-12)
    cut = next((i for i in reversed(ends[:-keep]) if i+1 <= halfway), None)
    return rows[:cut+1] if cut is not None else []


def _world_terms(world):
    terms = {}
    for entry in world.entries:
        if not isinstance(entry, dict) or entry.get("disable") or entry.get("disabled"):
            continue
        keys = entry.get("key") or entry.get("keys") or []
        for term in ([keys] if isinstance(keys, str) else keys):
            if isinstance(term, str) and 0 < len(term.strip()) <= 64 and not term.startswith("/"):
                terms[term.strip()] = None
    return list(terms)[:200]


class SleepScheduler:
    def __init__(self, rt):
        self.rt = rt
        self.backups = DatabaseBackups(rt.db)
        self._last_backup = None
        self._backup_task = None
        self._jobs = {}
        self._watch = None
        self._loop = None

    @property
    def busy(self) -> bool:
        return bool(self._jobs) or (self._backup_task is not None and not self._backup_task.done())

    def start(self):
        self._loop = asyncio.get_running_loop()
        self._watch = self._loop.create_task(self._watch_idle())

    def _queue_backup(self, day):
        if day == self._last_backup or (self._backup_task is not None and not self._backup_task.done()):
            return

        async def backup():
            try:
                await asyncio.to_thread(self.backups.ensure_daily, day)
                self._last_backup = day
            except Exception:
                _LOG.exception("创建每日快照失败")

        self._backup_task = asyncio.create_task(backup())

    async def _watch_idle(self):
        self._queue_backup(datetime.now().astimezone().date())
        await asyncio.sleep(10)
        reason = "startup"
        while True:
            try:
                await self.inspect_once(reason)
            except Exception:
                _LOG.exception("后台记忆巡检失败")
            reason = "idle"
            await asyncio.sleep(60)

    async def inspect_once(self, reason, *, now=None):
        now = now or datetime.now().astimezone()
        self._queue_backup(now.astimezone().date())
        cfg = load_user_config()
        settings = cfg.get("memory_settings", {})
        if settings.get("engine_version", "v2") != "v2" or not settings.get("auto_summarize", True):
            return
        for session in await asyncio.to_thread(self.rt.sessions.primary_sessions):
            if not self.rt.guard.is_generating(session["id"]):
                self._enqueue(session["id"], session["active_branch_id"], reason, now)

    def _enqueue(self, session_id, branch_id, reason, now=None):
        restore_revision = self.rt.db.maintenance.restore_revision
        scope = (session_id, branch_id, reason, restore_revision)
        if scope in self._jobs:
            return self._jobs[scope]
        self._loop = asyncio.get_running_loop()

        async def work():
            try:
                return await self.run_due(session_id, branch_id, reason, now=now, restore_revision=restore_revision)
            except ModelSelectionError:
                if reason == "manual":
                    raise
                return False
            except Exception:
                _LOG.exception("检查待整理对话失败")
                return False

        self._jobs[scope] = self._loop.create_task(work())
        self._jobs[scope].add_done_callback(lambda _: self._jobs.pop(scope, None))
        return self._jobs[scope]

    async def run_manual(self, session_id, branch_id):
        job = self._enqueue(session_id, branch_id, "manual")
        try:
            return await asyncio.shield(job)
        except asyncio.CancelledError:
            if job.cancelled():
                return False
            raise

    def enqueue_window(self, session_id, branch_id):
        self._enqueue(session_id, branch_id, "window")

    def paused_notice(self, session_id):
        session = self.rt.sessions.get_session(session_id)
        if not session or not session["is_primary_companion"] or session["is_test_session"]:
            return ""
        char = session["character_id"]
        state = self.rt.memory_v2.get("rolling_context_state", char, char) or {}
        return _PAUSED if state.get("pending_retry_count", 0) >= 3 else ""

    def _prepare(self, session_id, branch_id, reason, now, revision):
        from backend.services.prompt_service import load_session_bundle

        cfg = load_user_config()
        settings = cfg.get("memory_settings", {})
        manual = reason == "manual"
        if settings.get("engine_version", "v2") != "v2" or (not manual and not settings.get("auto_summarize", True)):
            return None
        with self.rt.db.maintenance.connection():
            session = self.rt.sessions.get_session(session_id)
            if (not session or not session["is_primary_companion"] or session["is_test_session"]
                    or session["active_branch_id"] != branch_id):
                return None
            char = session["character_id"]
            versions = self.rt.db.maintenance.memory_revision(char)
            if revision is not None and revision != versions[0]:
                return None
            state = self.rt.memory_v2.get("rolling_context_state", char, char) or {}
            if state.get("primary_session_id") not in (None, "", session_id) or state.get("primary_branch_id") not in (None, "", branch_id):
                state = {}
            retry_at = state.get("next_retry_after")
            if not manual and retry_at and _utc_stamp(retry_at) > now:
                return None
            recovering = not manual and state.get("pending_retry_count", 0) >= 3
            if recovering:
                # No periodic model calls while the user is away. A new user
                # turn after the cooldown permits one probe, even for a short
                # history that never reached the normal window threshold.
                last_user = session.get("last_user_interaction_at")
                if (reason == "startup" or not retry_at or not last_user
                        or _utc_stamp(last_user) < _utc_stamp(retry_at)
                        or self.rt.guard.is_generating(session_id)):
                    return None
            allow_short = reason != "window"
            if allow_short:
                if self.rt.guard.is_generating(session_id):
                    return None
                latest = max(_utc_stamp(session[f]) for f in ("last_interaction_at","last_user_interaction_at")
                             if session.get(f))
                idle_seconds = 60 * max(45, min(60, int(settings.get("idle_sleep_minutes", 45))))
                allow_short = manual or recovering or (now-latest).total_seconds() >= idle_seconds
                # A failed full window can be retried before the usual idle period.
                if not allow_short and not (reason == "idle" and state.get("pending_retry_count", 0)):
                    return None
            start = state.get("last_settled_seq", -1)
            rows = self.rt.memory.get_active_branch_messages(session_id, branch_id, after_seq=start)
            visible = [r for r in rows if not r["is_hidden"]]
            # Ordinary idle/startup extraction must validate the latest reply
            # (including playback) before committing. Only seal the older half
            # for a window request, explicit repair, retry or an oversized backlog.
            window_due = (reason == "window" or manual or bool(state.get("pending_retry_count"))
                          or len(_turn_ends(visible)) > _window_limits(settings)[1])
            selected = _fragment(visible, settings, "window") if window_due else []
            seal = bool(selected)
            if not selected and allow_short:
                extracted = state.get("last_extracted_seq", -1)
                selected = _fragment([r for r in visible if r["seq"] > extracted], settings, reason)
        if not selected:
            return None
        bundle = load_session_bundle(self.rt, session_id, branch_id=branch_id)
        if bundle["pack"].id != char or not PromptSources(bundle["preset"]).memory:
            return None
        active = bundle["profile"]
        if not active.id and not (cfg.get("summarizer_provider_id") and cfg.get("summarizer_model_id")):
            raise ModelSelectionError()
        _, profile = resolve_connection_from_config(cfg, cfg.get("summarizer_provider_id") or active.id,
                                                     cfg.get("summarizer_model_id") or active.model_id)
        return selected, versions, profile, _world_terms(bundle["world_info"]), seal, recovering

    async def run_due(self, session_id, branch_id, reason, *, now=None, restore_revision=None):
        selected = await asyncio.to_thread(self._prepare, session_id, branch_id, reason,
                                           now or datetime.now().astimezone(), restore_revision)
        if not selected:
            return False
        messages, versions, profile, terms, seal, recovering = selected

        async def complete(stage, instructions, payload):
            credential = get_profile_api_key(profile.id, base_url=profile.base_url)
            if not credential and not is_local_model_url(profile.base_url):
                raise ValueError("后台睡眠整理模型尚未配置凭据")
            parts = [{"role": "system", "content": instructions},
                     {"role": "user", "content": json.dumps(payload, ensure_ascii=False)}]
            result = await get_llm_adapter(profile.provider_type).complete_once(
                profile, credential, parts, _consolidation_params(profile))
            return result.get("content", "")

        engine = SleepConsolidator(self.rt.memory_v2, self.rt.memory.embedder, now=(lambda: now) if now else None)
        committed = await engine.consolidate(session_id, branch_id, messages, seal=seal,
                                             complete_json=complete, world_terms=terms, revision=versions,
                                             manual=reason == "manual", recovering=recovering)
        if not committed:
            notice = await asyncio.to_thread(self.paused_notice, session_id)
            if notice:
                self.rt.broker.publish_threadsafe(session_id, {"type": "memory_sleep_paused", "notice": notice})
        return committed

    def cancel_for_restore(self):
        if self._loop and not self._loop.is_closed():
            self._loop.call_soon_threadsafe(self._cancel_before, self.rt.db.maintenance.restore_revision)

    def _cancel_before(self, revision):
        for scope, job in tuple(self._jobs.items()):
            if scope[-1] <= revision:
                job.cancel()

    async def drain(self):
        while self._jobs:
            await asyncio.gather(*tuple(self._jobs.values()), return_exceptions=True)
        if self._backup_task is not None:
            await self._backup_task

    async def close(self):
        tasks = list(self._jobs.values())
        if self._watch is not None:
            tasks.append(self._watch)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if self._backup_task is not None:
            await self._backup_task
        self._jobs.clear()
