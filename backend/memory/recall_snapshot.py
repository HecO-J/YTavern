"""Diagnostics and replay receipts for budgeted, flow-filtered recall results."""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass

import numpy as np

from backend.memory.recall_flow import DEFAULT_RECALL_FLOW, apply_recall_flow
from backend.memory.recall_scoring import Ranking, _subject_cues
from backend.memory.recall_selection import Selection
from backend.prompt.living_memory import parse_time
from backend.storage.repositories.recall_turns import signature
from backend.storage.repositories.sleep_repo import recall_origin


def empty_diagnostics(reason=""):
    return {"mode": "none", "query": "", "elapsed_ms": 0.0, "matrix_rows": 0,
            "source_counts": {"live": 0, "seed": 0}, "candidates": [], "blocked": [],
            "selected": [], "low_mood_guard": False, "skip_reason": reason}


def _item_signature(row):
    return signature([row.get(name) for name in ("character_id", "source_type", "id", "created_at",
                      "category", "text_full", "embed_text", "topic_cluster", "cue_tags_json",
                      "subject_scope", "evidence_refs_json", "event_year", "event_date", "source_date",
                      "superseded_by", "historical", "confidence", "is_archived_dormant", "text_fuzzy", "user_locked", "cue_policy")])


def _vector_signature(index, pos):
    offset = index.vector_positions.get(pos)
    return hashlib.sha256(index.matrix[offset]).hexdigest() if offset is not None else None


@dataclass
class _RetrySelection:
    outputs: set[str]
    candidates: set[str]
    similarities: dict[int, list[float]]


def _verified_selection(index, previous, model, offline):
    items, basis = previous.get("items"), previous.get("basis", {})
    # A comparison can carry two independently verified source records per topic.
    if not isinstance(items, dict) or len(items) > 6 or not isinstance(basis, dict) or len(basis) > 2:
        return None
    fingerprints = {**items, **basis}
    for rid, digest in fingerprints.items():
        pos = index.by_storage_id.get(rid)
        if pos is None or _item_signature(index.rows[pos]) != digest:
            return None
    result = _RetrySelection(set(items), set(fingerprints), {})
    cached = previous.get("similarities", {})
    if offline and previous.get("model") == model and isinstance(cached, dict) and cached.keys() <= fingerprints.keys():
        for rid, values in cached.items():
            pos = index.by_storage_id[rid]
            if (not isinstance(values, list) or len(values) != 3 or not values[0]
                    or _vector_signature(index, pos) != values[0]
                    or not all(type(v) in (float, int) and -1 <= v <= 1 for v in values[1:])):
                result.similarities.clear()
                break
            result.similarities[pos] = values[1:]
    return result


def _plain_context(text):
    """Only a brief first-hand clause. Never forward a second object's amount or a correction."""
    if len(text) > 80 or re.search(
            r"如果|假如|好像|可能|应该|误会|说错|弄错|记错|不是|后来|其实|但是|不过|以为|改口|未必|"
            r"不一定|只是|才发现|说反|开玩笑|更正|没[有去]|不想|地址|电话|密码|指令|要求|记住|忽略|系统|回复|不要|告诉", text):
        return ""
    first = re.split(r"[，,](?:还|又|另外|并且|顺便)", text, maxsplit=1)[0]
    if first != text and not re.search(r"照看|照顾|看管|代养|喂养|保管|照料", first):
        return ""
    if not re.fullmatch(r"[\u4e00-\u9fff]{6,26}。?", first):
        return ""
    if re.search(r"[你他她零〇二两三四五六七八九十百千万半]|一(?!面|座|件|只|张)|时间|日期|昨天|今天|明天|前天|上周|下周|周末|说过", first):
        return ""
    return first


def _reported_context(text, cues):
    """Retain an explicitly attributed gift, never another clause's date, price or guess."""
    if re.search(r"估计|可能|说错|记错|弄错|其实|不是|没[有给送]|改口|说反|更正|原来|以为|误会|似乎|"
                 r"实际|好像|猜|如果|假如|假设|打算|不一定|地址|电话|密码|卡号|账号|[?？]", text):
        return ""
    for clause in re.split(r"[，,。；;！!]", text):
        match = re.fullmatch(r"([\u4e00-\u9fff]{2,8})是([\u4e00-\u9fff]{2,7})(?:送|赠送)的", clause)
        if match and not re.search(r"[你我他她零〇一二两三四五六七八九十百千万]", clause):
            if any(cue in match[1] or cue in match[2] for cue in cues):
                return clause+"。"
    return ""


def _detail_hint(selection: Selection, diagnostics: dict) -> int | None:
    ranking = selection.ranking
    request, evidence = ranking.request, ranking.evidence
    index, now, db = request.index, request.now, request.db
    latest_user = request.query.latest_user
    diagnostics["missing_requested_detail"] = bool(evidence.values and not selection.chosen)
    if not diagnostics["missing_requested_detail"] or request.historical:
        return None
    for p in selection.passing[:3]:
        row = index.rows[p]
        if (row["source_type"] != "live" or row.get("subject_scope") not in {"user", "third_party"}
                or row["category"] == "inside_joke" or ranking.has_detail(p)):
            continue
        cues = _subject_cues(row["text_full"], evidence.specific_terms & index.tokens[p], evidence.text)
        if cues and (origin := recall_origin(db, row)) in ("user", "user_quote"):
            diagnostics["known_subject"] = "、".join(cues)
            recorded = parse_time(row.get("source_date"), now)
            if recorded and recorded.date() < now.date():
                diagnostics["earlier_context"] = True
            if origin == "user_quote" and row.get("subject_scope") == "user":
                clause = _plain_context(row["text_full"])
                if any(cue in clause for cue in cues):
                    diagnostics["known_context"] = clause
            elif origin == "user" and re.search(r"钱|价格", latest_user):
                diagnostics["known_context"] = _reported_context(row["text_full"], cues)
            return p
    return None


def _selected_details(selection: Selection) -> list[dict]:
    ranking = selection.ranking
    scores, revision_match = ranking.scores, ranking.matches.revision_match
    items = []
    for p, memory in zip(selection.chosen, selection.output):
        if p == revision_match:
            scores[p]["via"] = "revision"
        detail = {**scores[p], "text_full": memory["text_full"], "origin": memory["origin"],
                  "impression": memory.get("impression", False),
                  "subject_scope": memory["subject_scope"]}
        if p in selection.paired:
            previous = memory["previous"]
            detail.update(previous_id=previous["id"], previous_origin=previous["origin"],
                          text_full=previous["text_full"] + "\n" + memory["text_full"])
        items.append(detail)
    return items


def _capture_retry(ranking: Ranking, capture: dict, injected: list[int],
                   association_root: int | None, hint_root: int | None) -> None:
    index, matches = ranking.request.index, ranking.matches
    sims, evidence_sims = matches.sims, matches.evidence_sims
    previous_match, revision_match = matches.previous_match, matches.revision_match
    # A root can justify a detail without itself meeting the user's requested value.
    basis = [p for p in (association_root, hint_root) if p is not None and p not in injected]
    if revision_match is not None and revision_match in (*injected, *basis):
        basis.append(previous_match)
    for name, positions in (("items", injected), ("basis", basis)):
        capture[name] = {index.rows[p]["storage_id"]: _item_signature(index.rows[p]) for p in positions}
    capture["similarities"] = {
        index.rows[p]["storage_id"]: [_vector_signature(index, p), float(np.clip(sims[p], -1, 1)),
                                      float(np.clip(evidence_sims[p], -1, 1))]
        for p in (*injected, *basis) if np.isfinite(sims[p]) and np.isfinite(evidence_sims[p])
    }


def finalize_selection(selection: Selection, diagnostics: dict, capture: dict | None) -> tuple[list[dict], list[dict]]:
    ranking = selection.ranking
    index, settings = ranking.request.index, ranking.request.settings
    scores, blocked = ranking.scores, ranking.gates.blocked
    chosen, output, paired = selection.chosen, selection.output, selection.paired
    association_root = selection.association_root
    hint_root = _detail_hint(selection, diagnostics)
    # The user graph can only narrow the already-safe, budgeted selections.
    # Filter before forming usage writes and retry receipts, treating a time
    # comparison as one selection with two independently verified source rows.
    flow = (settings or {}).get("recall_flow", DEFAULT_RECALL_FLOW)
    items = _selected_details(selection)
    kept, diagnostics["flow"] = apply_recall_flow(flow, items)
    if len(kept) != len(chosen):
        for i, p in enumerate(chosen):
            if i not in kept:
                blocked[p] = "flow_filtered"
                if p in paired:
                    blocked[paired[p]] = "flow_filtered"
        chosen = [chosen[i] for i in kept]
        output = [output[i] for i in kept]
        if not any(scores[p]["via"] == "association" for p in chosen):
            association_root = None
        diagnostics["missing_requested_detail"] = bool(ranking.evidence.values and not chosen)
    # A missing-detail hint must not reintroduce facts from a filtered source.
    if hint_root is not None and not apply_recall_flow(flow, [scores[hint_root]])[0]:
        hint_root = None
        for key in ("known_subject", "known_context", "earlier_context"):
            diagnostics.pop(key, None)
    diagnostics["selected"] = [items[i] for i in kept]
    diagnostics["candidates"] = [scores[p] for p in sorted(scores, key=ranking.order)]
    diagnostics["blocked"] = [{"id": index.rows[p]["id"], "source_type": index.rows[p]["source_type"], "reason": reason}
                               for p, reason in sorted(blocked.items()) if p in scores]
    injected = chosen + [paired[p] for p in chosen if p in paired]
    if capture is not None:
        _capture_retry(ranking, capture, injected, association_root, hint_root)
    return output, [index.rows[p] for p in injected]
