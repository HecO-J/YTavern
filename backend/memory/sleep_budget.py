"""Bound the exact text sent to a sleep model, preserving evidence and reply boundaries."""
from __future__ import annotations

from datetime import date
from itertools import accumulate
import json

from backend.memory.retriever_v2 import _plain
from backend.prompt.context_budget import ContextBudgetError, estimate_input


def completed_turns(rows):
    """Yield contiguous groups, ending only on an audible chat reply to a user."""
    pending = []
    waiting = False
    for row in rows:
        pending.append(row)
        if row["role"] == "user":
            waiting = True
        elif (waiting and row["role"] == "assistant" and row["source"] == "chat"
              and _plain(row["display_text"] or row["raw_content"])):
            yield pending
            pending = []
            waiting = False


def consolidation_messages(instructions, payload):
    return [{"role": "system", "content": instructions},
            {"role": "user", "content": json.dumps(payload, ensure_ascii=False, separators=(",", ":"))}]


def fits(instructions, payload, budget):
    return estimate_input(consolidation_messages(instructions, payload)) <= budget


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
        instructions, dict(memories=public[:1], slots=visible[:n]), budget // 3))
    memories = _longest_prefix(len(public), lambda n: fits(
        instructions, dict(memories=public[:n], slots=visible[:slot_count]), budget))
    if not memories:
        raise ContextBudgetError()
    return dict(memories=public[:memories], slots=visible[:slot_count])
