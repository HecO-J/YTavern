"""Bound the exact text sent to a sleep model, preserving evidence and reply boundaries."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from itertools import accumulate
import json

from backend.memory.retriever_v2 import _plain
from backend.prompt.context_budget import ContextBudgetError, estimate_input
from backend.prompt.token_cost import estimate_row_cost


def _turn_boundaries(rows):
    """Count every answered turn, but mark only ends representable by a seq cursor."""
    waiting = answered = False
    rows = iter(rows)
    row = next(rows, None)
    while row is not None:
        following = next(rows, None)
        if row["role"] == "user":
            waiting = True
        elif (waiting and row["role"] == "assistant" and row["source"] == "chat"
              and _plain(row["display_text"] or row["raw_content"])):
            waiting = False
            answered = True
        # Carry a reply through all same-seq assistant continuations. A user
        # within that sequence starts another turn but leaves this cut unsafe.
        separated = following is None or "seq" not in row or row["seq"] < following["seq"]
        complete = answered and (separated or following["role"] == "user")
        yield row, complete, separated
        if complete:
            answered = False
        row = following


def completed_turns(rows):
    """Coalesce turns if either projection or exact JSON fitting would split a sequence."""
    pending = []
    for row, complete, separated in _turn_boundaries(rows):
        pending.append(row)
        if complete and separated:
            yield pending
            pending = []


def completed_group_costs(rows, measure):
    """Plan with counts alone, even for a long sequence of unanswered or automatic messages."""
    size = cost = 0
    for index, (row, complete, separated) in enumerate(_turn_boundaries(rows)):
        size += 1
        cost += measure(row)
        if complete:
            yield (size, cost), row.get("seq", index) if separated else None
            size = cost = 0


def extraction_prefix(rows, budget):
    """Bound the source snapshot before attachment hydration, including the crossing turn.

    The projection is only a read limit. extraction_batch still decides which
    complete turns fit the serialized request, including dates, IDs and hints.
    """
    prefix = []
    for group in completed_turns(rows):
        prefix.extend(group)
        budget -= sum(estimate_row_cost(row, preview_only=True) for row in group)
        if budget <= 0:
            break
    return prefix


def consolidation_messages(instructions, payload):
    return [{"role": "system", "content": instructions},
            {"role": "user", "content": json.dumps(payload, ensure_ascii=False, separators=(",", ":"))}]


@dataclass(frozen=True)
class SleepBudget:
    """Share one model's post-schema allowance and scale across every consolidation stage."""
    limit: int
    ema_ratio: float

    def __le__(self, tokens: int):
        # SleepConsolidator also accepts a plain token count and rejects exhausted budgets up front.
        return self.limit <= tokens


def fits(instructions, payload, budget: int | SleepBudget, *, divisor=1):
    if isinstance(budget, SleepBudget):
        scale, limit = max(1.0, budget.ema_ratio), budget.limit
    else:
        scale, limit = 1.0, budget
    return estimate_input(consolidation_messages(instructions, payload), scale) <= limit // divisor


def _longest_prefix(size, acceptable):
    lo, hi = 0, size
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if acceptable(mid):
            lo = mid
        else:
            hi = mid - 1
    return lo


def extraction_batch(snap, instructions, now, prior_summary, lines, known, terms, budget):
    """Return an exact source prefix and its request. Never split a line or skip evidence."""
    positions = {row["id"]: i for i, row in enumerate(snap.messages)}

    def payload(count):
        subset = [line for line in lines if positions[line["id"]] < count]
        ids = [line["id"] for line in subset if line["id"] in known]
        return dict(now=now, messages=subset, extract_ids=ids, summary_only=not ids,
                    world_terms=[], recent_summary=prior_summary, open_promises=[])

    size = len(snap.messages)
    batch = payload(size)
    if not fits(instructions, batch, budget):
        ends = list(accumulate(map(len, completed_turns(snap.messages))))
        turns = _longest_prefix(len(ends), lambda n: fits(instructions, payload(ends[n-1]), budget))
        if not turns:
            raise ContextBudgetError()
        size = ends[turns - 1]
        batch = payload(size)

    def include(field, items):
        if not items:
            return
        batch[field] = items
        if not fits(instructions, batch, budget):
            n = _longest_prefix(len(items), lambda n: fits(instructions, {**batch, field: items[:n]}, budget))
            batch[field] = items[:n]

    # Pending reminders and glossary terms are hints. Neither can displace the dialogue.
    if batch["extract_ids"] and snap.promises:
        priority = sorted(snap.promises, key=lambda p: (p["status"] == "pending", p["updated_at"]), reverse=True)
        include("open_promises", [{k: row[k] for k in ("id", "content", "promise_type", "trigger_at", "expires_at")}
                                  for row in priority])
    include("world_terms", list(terms))
    return size, batch


def reflection_batch(instructions, candidates, slots, budget, cutoff=""):
    """Keep recent evidence first. Local integrity receipts never leave storage."""
    public = []
    for row in candidates:
        dates = set()
        for ref in json.loads(row["evidence_refs_json"]):
            if isinstance(ref, dict) and isinstance(ref.get("date"), str):
                try:
                    dates.add(date.fromisoformat(ref["date"]).isoformat())
                except ValueError:
                    continue
        if dates and max(dates) >= cutoff:
            public.append(dict(id=row["id"], subject_scope=row["subject_scope"], text_full=row["text_full"],
                               dates=sorted(dates)[-7:]))
    if not public:
        return dict(memories=[], slots=[])
    public.sort(key=lambda r: r["dates"][-1], reverse=True)
    visible = [{key: slot[key] for key in ("id", "slot_type", "content", "status")} for slot in slots]
    full = dict(memories=public, slots=visible)
    if fits(instructions, full, budget):
        return full
    # Reserve most of the space for the observations and at least one cited memory.
    slot_count = _longest_prefix(len(visible), lambda n: fits(
        instructions, dict(memories=public[:1], slots=visible[:n]), budget, divisor=3))
    memories = _longest_prefix(len(public), lambda n: fits(
        instructions, dict(memories=public[:n], slots=visible[:slot_count]), budget))
    if not memories:
        raise ContextBudgetError()
    return dict(memories=public[:memories], slots=visible[:slot_count])
