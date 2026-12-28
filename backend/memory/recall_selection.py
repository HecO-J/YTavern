"""Select independently supported memories within topic, source and prompt limits."""
from __future__ import annotations

import re
from dataclasses import dataclass, field

import numpy as np

from backend.memory.conversation import joint_recollection
from backend.memory.impressions import faded_text
from backend.memory.recall_evidence import partner_assignment
from backend.memory.recall_scoring import (
    _ASK_COMPANION, _ASK_GIVER, _JOINT_CUES, _VAGUE_CUES, Ranking, passing_candidates,
)
from backend.prompt.living_memory import HISTORY_LABEL, recall_line
from backend.prompt.preset_manager import estimate_tokens_offline
from backend.storage.repositories.sleep_repo import recall_origin


_HAS_COMPANION = re.compile(
    r"(?:[你我](?:跟|和|与)|跟着)[^，。！？；、\s]{1,9}?(?:一[块起道]|去|在|看|到|逛|出发)"
    r"|[^，。！？；、\s]{1,6}(?:陪|带)[你我](?:一起|去|看|出发)|(?:跟|和|与)[你我]一[块起道]")
_HAS_GIVER = re.compile(r"(?:送|赠|给|买给)[你我]|(?:是|由)[^，。！？；、\s]{1,9}(?:送|给|买|赠)的|[替给][你我]买")


def _comparison_pairs(period, successors, eligible):
    """Both values must have independently passed the detail and relevance checks."""
    paired = {}
    for older in eligible:
        newer = successors.get(older)
        if period == "endpoints":
            visited = set()
            while newer in successors and newer not in visited:
                visited.add(newer)
                newer = successors[newer]
        if newer in eligible and newer not in successors:
            paired.setdefault(newer, older)
    return paired


def _prefer_participants(rows, passing, question):
    """Resolve competition within a topic. Do not introduce candidates or relax any gate."""
    tests = [present for ask, present in ((_ASK_COMPANION, _HAS_COMPANION), (_ASK_GIVER, _HAS_GIVER))
             if ask.search(question)]
    if not tests or len(passing) < 2:
        return passing
    positions = {}
    for i, p in enumerate(passing):
        row = rows[p]
        if row["source_type"] == "live" and row["subject_scope"] == "user":
            positions.setdefault(row["topic_cluster"], []).append(i)
    out = passing.copy()
    for group in positions.values():
        if len(group) > 1:
            ordered = sorted((passing[i] for i in group), key=lambda p:
                             -sum(bool(test.search(rows[p]["text_full"])) for test in tests))
            for i, p in zip(group, ordered):
                out[i] = p
    return out


def _focused_topics(ranking: Ranking, passing: list[int], joint: bool) -> list[int]:
    index, period = ranking.request.index, ranking.request.period
    blocked, focused = ranking.gates.blocked, ranking.gates.focused
    successors, exchange = ranking.gates.successors, ranking.matches.exchange
    # "We both..." matches many otherwise unrelated memories. Prefer a concrete subject
    # when present, keeping semantic retrieval available when the wording is all new.
    if joint:
        details = ranking.evidence.user_terms - _JOINT_CUES
        relevant = [p for p in passing if p == exchange or p in focused or details.intersection(index.tokens[p])]
        if relevant:
            for p in set(passing) - set(relevant):
                blocked[p] = "unrelated_participation"
            passing = relevant
    # Limit anecdotes to one focused subject. For an explicit time comparison,
    # both independently eligible versions of that subject form a single line.
    anecdotes = [p for p in passing if p in focused and ranking.has_detail(p)]
    if anecdotes:
        best = max(anecdotes, key=lambda p: focused[p])
        keep = {best}
        if period in ("both", "endpoints"):
            for newest, prior in _comparison_pairs(period, successors, anecdotes).items():
                if best in (newest, prior):
                    keep.update((newest, prior))
                    break
        for p in anecdotes:
            if p not in keep:
                blocked[p] = "self_topic_limit"
        passing = [p for p in passing if p not in blocked]
    return passing


def _prefer_stronger_subjects(ranking: Ranking, passing: list[int], joint: bool) -> list[int]:
    index, latest_user = ranking.request.index, ranking.request.query.latest_user
    anchors, revision_match = ranking.evidence.anchors, ranking.matches.revision_match
    successors, revisions = ranking.gates.successors, ranking.gates.revisions
    blocked = ranking.gates.blocked
    # A precise question can have more than one object. Keep both when each has
    # independent evidence, but avoid e.g. another weekly appointment or a word
    # game containing just one word of the actual place name.
    if len(passing) > 1 and anchors and re.search(r"几|哪|什么|多少|谁|何时|啥", latest_user):
        coverage = {p: anchors.intersection(index.tokens[p]) for p in passing
                    if index.rows[p]["source_type"] == "live" and ranking.has_detail(p)}
        for p, matched in coverage.items():
            if p == revision_match or len(matched) > 1:
                continue
            for q, stronger in coverage.items():
                if (matched < stronger and index.rows[p]["topic_cluster"] != index.rows[q]["topic_cluster"]
                        and (p in successors or p in revisions or index.rows[p]["subject_scope"] == "shared"
                             or (joint and index.rows[q]["subject_scope"] == "shared"))):
                    blocked[p] = "weaker_subject"
                    break
        passing = [p for p in passing if p not in blocked]
    return passing


def _pair_versions(ranking: Ranking, passing: list[int]) -> tuple[list[int], dict[int, int]]:
    request = ranking.request
    index, period, latest_user = request.index, request.period, request.query.latest_user
    paired = {}
    if ranking.evidence.ask_participant and not request.historical and not ranking.evidence.values:
        passing = _prefer_participants(index.rows, passing, latest_user)
    if period in ("both", "endpoints"):
        paired = _comparison_pairs(period, ranking.gates.successors, [p for p in passing if ranking.has_detail(p)])
        joined = {old: new for new, old in paired.items()}
        passing = list(dict.fromkeys(joined.get(p, p) for p in passing))
    return passing, paired


@dataclass
class Selection:
    """The accepted lines and their source positions stay in lockstep."""
    ranking: Ranking
    passing: list[int]
    paired: dict[int, int]
    joint: bool
    sources: set[str]
    chosen: list[int] = field(default_factory=list)
    output: list[dict] = field(default_factory=list)
    lines: list[str] = field(default_factory=list)
    topics: set[str] = field(default_factory=set)
    source_counts: dict[str, int] = field(default_factory=lambda: {"live": 0, "seed": 0})
    association_root: int | None = None

    def build_memory(self, row: dict, *, expand=False) -> dict:
        request, evidence = self.ranking.request, self.ranking.evidence
        memory = {k: row.get(k) for k in ("id", "source_type", "category", "text_full", "event_date",
                                          "event_year", "source_date", "created_at", "topic_cluster", "subject_scope")}
        memory["origin"] = recall_origin(request.db, row)
        if (not expand and not evidence.values and not request.historical
                and memory["origin"] in ("user", "user_quote", "shared")
                and (impression := faded_text(row, usage=request.index.usage[row["storage_id"]], now=request.now,
                                              matched_terms=evidence.specific_terms - _VAGUE_CUES,
                                              question=request.query.latest_user))):
            memory.update(text_full=impression, impression=True, event_date=None, event_year=None,
                          source_date="", created_at="")
        if row["superseded_by"] or row.get("historical"):
            memory["historical"] = True
            memory["text_full"] = HISTORY_LABEL + memory["text_full"]
        return memory

    def fits(self, line: str) -> bool:
        return bool(line and estimate_tokens_offline("\n".join([*self.lines, line]), self.ranking.request.scale) <= 350)

    def take(self, p: int, *, assignment=False) -> bool:
        ranking, paired = self.ranking, self.paired
        request, blocked = ranking.request, ranking.gates.blocked
        index, retry, followup = request.index, request.retry, request.followup
        row = index.rows[p]
        source = row["source_type"]
        if retry is not None and row["storage_id"] not in retry.outputs:
            blocked[p] = "retry_association_root"
            return False
        if not assignment and not ranking.has_detail(p):
            blocked[p] = "missing_requested_detail"
            return False
        if row["topic_cluster"] in self.topics:
            blocked[p] = "topic_limit"
            return False
        if len(self.sources) > 1 and self.source_counts[source] >= 2:
            blocked[p] = "source_limit"
            return False
        memory = self.build_memory(row, expand=p == followup)
        if p == followup:
            if not memory["origin"]:
                blocked[p] = "cooldown"
                return False
            ranking.scores[p]["via"] = "impression_followup"
        if (p in ranking.gates.revisions and not request.historical and row["subject_scope"] == "user"
                and memory["origin"] in ("user", "user_quote") and not memory.get("impression")):
            memory["latest_revision"] = True
        if p in paired:
            memory["previous"] = self.build_memory(index.rows[paired[p]])
        line = recall_line(memory, request.now)
        if not self.fits(line):
            if p in paired:
                blocked[paired.pop(p)] = "memory_budget"
                del memory["previous"]
                line = recall_line(memory, request.now)
            if not self.fits(line):
                blocked[p] = "memory_budget"
                return False
        self.lines.append(line)
        self.topics.add(row["topic_cluster"])
        self.source_counts[source] += 1
        self.chosen.append(p)
        self.output.append(memory)
        blocked.pop(p, None)
        return True

    def take_direct(self) -> None:
        request = self.ranking.request
        index, db, latest_user = request.index, request.db, request.query.latest_user
        passing, chosen, output = self.passing, self.chosen, self.output
        for p in passing:
            if p in chosen:
                continue
            if (self.take(p) and self.ranking.evidence.values and self.joint and not request.historical
                    and output[-1]["origin"] == "shared"
                    and len(chosen) < 3 and (pattern := partner_assignment(latest_user, output[-1]["text_full"]))
                    and not pattern.search(output[-1]["text_full"])):
                # The user asked for a name AND a role. The second note must mention
                # the same name and requested assignment. A suggestion quoted from
                # the user keeps that origin and cannot establish mutual agreement.
                related = [q for q in passing if q not in chosen and index.rows[q]["source_type"] == "live"
                           and index.rows[q]["subject_scope"] == "shared" and pattern.search(index.rows[q]["text_full"])
                           and recall_origin(db, index.rows[q]) in ("shared", "user")]
                if len(related) == 1 and self.take(related[0], assignment=True):
                    self.ranking.scores[related[0]]["via"] = "assignment"
            if len(chosen) == 3:
                break

    def take_association(self) -> None:
        ranking = self.ranking
        chosen, blocked, scores = self.chosen, ranking.gates.blocked, ranking.scores
        root = next((p for p in self.passing if p in chosen or blocked.get(p) in
                     ("missing_requested_detail", "retry_association_root")), None)
        if root is None or self.joint or len(chosen) >= 3 or not scores[root]["final_score"] >= .65:
            return
        for p in sorted(self._neighbors(root), key=ranking.order):
            if self.take(p):
                scores[p]["via"] = "association"
                self.association_root = root
                break

    def _neighbors(self, root: int) -> list[int]:
        ranking = self.ranking
        index, evidence = ranking.request.index, ranking.evidence
        blocked, scores = ranking.gates.blocked, ranking.scores
        sims, evidence_sims = ranking.matches.sims, ranking.matches.evidence_sims
        neighbors = []
        event_cues = {cue for cue in index.cues[root] if index.cue_frequency[cue] <= max(3, len(index.rows) // 100)}
        independent_terms = (evidence.specific_terms & evidence.anchors) - index.tokens[root]
        for p in index.neighbors(root):
            if p in self.chosen or blocked.get(p) not in (None, "below_threshold", "insufficient_evidence"):
                continue
            if index.rows[p].get("cue_policy") == "focused" or (evidence.titles and not ranking.has_evidence(p)):
                continue
            row = index.rows[p]
            if row["superseded_by"] or row.get("historical") or row["topic_cluster"] in self.topics:
                continue
            if not (event_cues.intersection(index.cues[p]) or independent_terms.intersection(index.tokens[p])):
                continue
            related = (min(sims[p], evidence_sims[p]) >= .38 if np.isfinite(sims[p])
                       else bool(index.tokens[p].intersection(evidence.user_terms)))
            if related:
                if p not in scores:
                    scores[p] = ranking.score(p)
                neighbors.append(p)
        return neighbors


def select_memories(ranking: Ranking) -> Selection:
    passing = passing_candidates(ranking)
    joint = joint_recollection(ranking.request.query.latest_user)
    passing = _focused_topics(ranking, passing, joint)
    passing = _prefer_stronger_subjects(ranking, passing, joint)
    passing, paired = _pair_versions(ranking, passing)
    sources = {ranking.request.index.rows[p]["source_type"] for p in passing}
    selection = Selection(ranking, passing, paired, joint, sources)
    selection.take_direct()
    selection.take_association()
    return selection
