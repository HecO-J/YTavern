"""Schedule background consolidation and online backups without holding the chat transaction."""
from __future__ import annotations

import asyncio
from collections import Counter
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from functools import partial
import json
import threading

from backend.core.config_manager import context_limits, load_user_config
from backend.core.logging_setup import get_logger
from backend.core.model_selection import ModelSelectionError
from backend.core.security import get_profile_api_key
from backend.llm.base import ConnectionProfile, GenerationParams
from backend.llm.contracts import WindowPlan
from backend.llm.generation import resolve_generation
from backend.memory.memory_guard import GuardedClaims
from backend.memory.promise_grounding import near_term_request
from backend.memory.retriever_v2 import _plain
from backend.memory.sleep_budget import (
    SleepBudget, completed_group_costs, completed_turns, consolidation_messages, extraction_prefix,
)
from backend.memory.sleep_consolidator import SleepConsolidator
from backend.memory.window_policy import plan_window_cut
from backend.prompt.context_budget import input_limit, read_calibration, without_tools
from backend.prompt.preset_manager import PromptSources, estimate_tokens_offline
from backend.prompt.token_cost import estimate_row_cost, read_with_attachment_costs
from backend.services.connection_resolver import get_llm_adapter, resolve_connection_from_config
from backend.storage.backup import DatabaseBackups
from backend.storage.repositories.playback import has_pending_playback
from backend.storage.repositories.sleep_repo import iter_sleep_messages, progress_held


_LOG = get_logger("memory.sleep")
_PAUSED = "记忆整理连续失败，聊天记录已保留。稍后继续聊天会尝试恢复，也可在设置的「记忆」页手动重试。"


def capture_reminder(conn, session, branch, assistant_id, request, reply, config, preset):
    """Run in the background reply writer, before another turn can withdraw the request.

    Do not move the sleep cursor, call a model or deliver anything here. The normal
    scheduler retains sole ownership of quiet hours, DND, daily quota and delivery.
    """
    settings = config.get("memory_settings", {})
    if (not any(word in request for word in ("提醒我", "叫我", "叫醒我", "喊我", "通知我", "约好", "说好", "说定"))
            or settings.get("engine_version", "v2") != "v2" or not settings.get("auto_summarize", True)
            or not PromptSources(preset).memory):
        return
    source = conn.execute("""SELECT u.id,u.created_at,s.character_id FROM sessions s
        JOIN messages a ON a.session_id=s.id AND a.branch_id=s.active_branch_id
        JOIN messages u ON u.session_id=s.id AND u.branch_id=a.branch_id AND u.seq=a.seq-1
        JOIN swipes w ON w.message_id=u.id AND w.swipe_index=u.active_swipe_index
        WHERE s.id=? AND s.active_branch_id=? AND s.is_primary_companion=1 AND s.is_test_session=0
          AND a.id=? AND a.role='assistant' AND u.role='user' AND u.is_hidden=0 AND a.is_hidden=0
          AND w.display_text=?""", (session, branch, assistant_id, request.strip())).fetchone()
    if not source:
        return
    sent = _utc_stamp(source["created_at"]).astimezone()
    result = near_term_request(source["id"], request.strip(), reply, sent)
    if not result:
        return
    content, trigger = result
    expires = trigger + timedelta(hours=1)
    now = datetime.now(timezone.utc)
    if expires <= now:
        return
    row = dict(id="prom_fast_" + source["id"], character_id=source["character_id"], session_id=session,
               source_msg_id=source["id"], content=content, promise_type="scheduled_event",
               trigger_at=trigger.isoformat(), expires_at=expires.isoformat(), stamp=now.isoformat())
    if GuardedClaims(conn, source["character_id"]).allows("promise", row):
        conn.execute("""INSERT INTO open_promises
            (id,character_id,session_id,source_msg_id,content,promise_type,trigger_at,expires_at,created_at,updated_at)
            VALUES (:id,:character_id,:session_id,:source_msg_id,:content,:promise_type,:trigger_at,:expires_at,:stamp,:stamp)
            ON CONFLICT(id) DO NOTHING""", row)


def _consolidation_params(profile: ConnectionProfile) -> GenerationParams:
    # Reasoning may consume the same token allowance as the JSON. Never stop at
    # a spoken sentence boundary inside one of its values.
    effort = profile.extra_body.get("reasoning_effort")
    reasoning = profile.thinking_mode == "native_on" or (
        profile.thinking_mode == "auto" and effort and effort != "none")
    # Resolve with headroom first. A vendor thinking budget above 3072 can
    # otherwise be disabled before we know the request needs the larger size.
    params = GenerationParams(temperature=0.1, max_tokens=8192, soft_content_char_limit=0, purpose="sleep")
    params.resolved = resolve_generation(profile, params, purpose="sleep")
    if not reasoning and not params.resolved.thinking_enabled:
        params.max_tokens = 3072
        params.resolved = resolve_generation(profile, params, purpose="sleep")
    return params


def _utc_stamp(value):
    stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)


def _visible_text(row):
    return _plain(row.get("display_text") or row.get("raw_content") or row.get("content"))


def _window_tokens(row):
    text = _visible_text(row)
    attachments = row.get("attachments")
    if attachments is None:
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
    limits = context_limits(settings)
    return limits["min_keep_turns_v2"], limits["max_window_turns"], limits["max_window_tokens"]


def _window_cost(settings, legacy_lookup=None):
    # Watermarks track the prompt envelope, including role separators and dense
    # emoji. Preserve the original spoken-text/preview accounting for half windows.
    if settings.get("window_strategy") == "watermark":
        return partial(estimate_row_cost, legacy_lookup=legacy_lookup)
    return _window_tokens


def recent_prompt_window(rows, settings):
    """Bound the model's view independently of how far the durable summary has advanced."""
    keep, limit, budget = _window_limits(settings)
    if len(rows) <= 2 * keep:
        return rows
    # Group everything after a user message with that message. Never send a
    # dangling answer at the start or evict the current (unanswered) request.
    measure = _window_cost(settings)
    first, turns, cost, pending = len(rows), 0, 0, 0
    for i in range(len(rows) - 1, -1, -1):
        row = rows[i]
        pending += measure(row)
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
    if reason == "window":
        eligible = [row for row in rows if row["role"] in ("user", "assistant")]
        return eligible[:preview_window_status(eligible, settings).seal_row_count]
    sizes = list(map(len, completed_turns(rows)))
    minimum = 1 if reason in ("startup", "manual") else 2
    return rows[:sum(sizes)] if len(sizes) >= minimum else []


def _window_plan(groups, ends, limits) -> WindowPlan:
    keep = limits["min_keep_turns_v2"]
    plan = plan_window_cut(groups, min_keep_turns=keep, max_window_turns=limits["max_window_turns"],
                           max_window_tokens=limits["max_window_tokens"], strategy=limits["window_strategy"])
    cut = plan.seal_group_count
    if not cut or ends[cut - 1] is not None:
        return plan
    # Same-seq assistant tails are already in the group. Only a sequence
    # spanning a new user turn needs a preceding cut or a larger whole group.
    while cut and ends[cut - 1] is None:
        cut -= 1
    if not cut:
        cut = next((i + 1 for i in range(plan.seal_group_count, len(groups) - keep)
                    if ends[i] is not None), 0)
    return replace(plan, should_seal=bool(cut), seal_group_count=cut,
                   seal_row_count=sum(n for n, _ in groups[:cut]))


def preview_window_status(rows, settings) -> WindowPlan:
    """Describe completed turns before a draft or prompt cut, without scheduling work."""
    limits = context_limits(settings)
    eligible = (row for row in rows if row["role"] in ("user", "assistant"))
    return _scan_window(eligible, limits)[0]


def summary_target(limits):
    return limits["summarizer_max_context_tokens"]


def _scan_window(rows, limits, *, legacy_lookup=None, target=None, check_window=True):
    """Keep only group sizes, costs and safe end positions while scanning the evidence."""
    measure = _window_cost(limits, legacy_lookup)
    groups, ends = [], []
    first_safe = None
    for group, end_seq in completed_group_costs(rows, measure):
        groups.append(group)
        ends.append(end_seq)
        if target is None:
            continue
        if first_safe is None and end_seq is not None:
            first_safe = len(groups)
        if (len(groups) > limits["max_window_turns"] and first_safe is not None
                and len(groups) >= first_safe + limits["min_keep_turns_v2"]):
            break
        # An older backlog need not be scanned past an already full first batch.
        if check_window and first_safe is not None and (len(groups) == 12 or len(groups) % 32 == 0):
            plan = _window_plan(groups, ends, limits)
            if plan.should_seal and (plan.strategy == "legacy_half" or
                                     sum(cost for _, cost in groups[:plan.seal_group_count]) >= target):
                break
    return _window_plan(groups, ends, limits), ends


def preview_stored_window(db, session, branch, start, limits) -> WindowPlan:
    """Use the scheduler's first eligible window if the chat suffix was truncated."""
    def read_snapshot(lookup):
        with db.connect() as conn:
            rows = iter_sleep_messages(conn, session, branch, start)
            return _scan_window(rows, limits, legacy_lookup=lookup, target=summary_target(limits))[0]

    return read_with_attachment_costs(read_snapshot)


def _sleep_source(conn, session, branch, state, limits, reason, allow_short, target, *, legacy_lookup=None):
    """Scan complete groups, then materialize only one candidate batch in the same snapshot."""
    start = state.get("last_settled_seq", -1)
    check_window = reason in ("window", "manual") or bool(state.get("pending_retry_count"))
    rows = iter_sleep_messages(conn, session, branch, start)
    plan, ends = _scan_window(rows, limits, legacy_lookup=legacy_lookup, target=target, check_window=check_window)
    if not ends:
        return [], False
    # Ordinary idle/startup jobs still validate playback through the latest
    # complete reply. Only a seal can operate on an older prefix while playing.
    seal = (check_window or len(ends) > limits["max_window_turns"]) and plan.should_seal
    if seal:
        end = ends[plan.seal_group_count - 1]
    elif allow_short:
        start = max(start, state.get("last_extracted_seq", -1))
        while ends and ends[-1] is None:
            ends.pop()
        if not ends:
            return [], False
        end = ends[-1]
        minimum = 1 if reason in ("startup", "manual") else 2
        previous = max((i for i, seq in enumerate(ends, 1) if seq is not None and seq <= start), default=0)
        if (len(ends) - previous < minimum
                or has_pending_playback(conn, session, branch, through_seq=end)):
            return [], False
    else:
        return [], False
    return extraction_prefix(iter_sleep_messages(conn, session, branch, start, end), target), seal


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
        self._sealing = Counter()
        self._sealing_lock = threading.Lock()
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

    def window_pending(self, session_id, branch_id):
        """Both queued and directly started window cuts can be seen by prompt workers."""
        revision = self.rt.db.maintenance.restore_revision
        key = (session_id, branch_id, revision)
        job = self._jobs.get((session_id, branch_id, "window", revision))
        with self._sealing_lock:
            return (job is not None and not job.done()) or self._sealing[key] > 0

    def paused_notice(self, session_id):
        session = self.rt.sessions.get_session(session_id)
        if not session or not session["is_primary_companion"] or session["is_test_session"]:
            return ""
        char = session["character_id"]
        if progress_held(self.rt.db, char):
            return "已有小结需要核对。请到「记忆」处理后再整理。"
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
            if progress_held(self.rt.db, char):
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
            limits = context_limits(settings)
            target = summary_target(limits)

            def read_snapshot(lookup):
                with self.rt.db.connect() as conn:
                    conn.execute("BEGIN")
                    return _sleep_source(conn, session_id, branch_id, state, limits, reason, allow_short, target,
                                         legacy_lookup=lookup)

            selected, seal = read_with_attachment_costs(read_snapshot)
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
        profile = replace(profile, extra_body=without_tools(profile.extra_body))
        return selected, versions, profile, _world_terms(bundle["world_info"]), seal, recovering, target

    async def run_due(self, session_id, branch_id, reason, *, now=None, restore_revision=None):
        selected = await asyncio.to_thread(self._prepare, session_id, branch_id, reason,
                                           now or datetime.now().astimezone(), restore_revision)
        if not selected:
            return False
        messages, versions, profile, terms, seal, recovering, target = selected
        params = _consolidation_params(profile)
        ratio, samples = await asyncio.to_thread(read_calibration, self.rt.db, profile)
        scale = max(1.0, ratio)
        limit = input_limit(profile, params.resolved, target, calibration_samples=samples, ema_ratio=scale)
        budget = SleepBudget(limit, scale)

        async def complete(stage, instructions, payload):
            credential = get_profile_api_key(profile.id, base_url=profile.base_url)
            if profile.requires_key and not credential:
                raise ValueError("后台睡眠整理模型尚未配置凭据")
            parts = consolidation_messages(instructions, payload)
            result = await get_llm_adapter(profile.provider_type).complete_once(
                profile, credential, parts, params)
            return result.get("content", "")

        engine = SleepConsolidator(self.rt.memory_v2, self.rt.memory.embedder, now=(lambda: now) if now else None,
                                   input_budget=budget)
        key = (session_id, branch_id, versions[0])
        if seal:
            with self._sealing_lock:
                self._sealing[key] += 1
        try:
            committed = await engine.consolidate(session_id, branch_id, messages, seal=seal,
                                                 complete_json=complete, world_terms=terms, revision=versions,
                                                 manual=reason == "manual", recovering=recovering)
        finally:
            if seal:
                with self._sealing_lock:
                    self._sealing[key] -= 1
                    if not self._sealing[key]:
                        del self._sealing[key]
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
