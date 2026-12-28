"""Per-query evidence, eligibility and hybrid candidate scoring for living memory."""
from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from datetime import datetime
from itertools import islice
from typing import TYPE_CHECKING

import numpy as np

from backend.core.config_defaults import RETRIEVAL_WEIGHTS
from backend.memory.recall_evidence import (
    asks_about_avoided_name, mentions_name_boundary, requested_values,
)
from backend.memory.retrieval_index import CharacterIndex
from backend.memory.retriever import _tokenize_zh
from backend.prompt.living_memory import parse_time
from backend.storage.repositories.sleep_repo import recall_origin

if TYPE_CHECKING:
    from backend.memory.recall_snapshot import _RetrySelection
    from backend.storage.db import TavernDB


_VAGUE_CUES = frozenset("这次 上次 那次 那个 那场 这场 那家 那件 那种 上回 原来 最近 以前 后来 现在 之前 当时 到底 过去 大概 事情 情况 多少 名字 "
                        "一起 哪个 具体 可以 记得 时候 来着 还有 知道 自己 朋友 家里 周末 晚上 那天 每周 "
                        "旁边 附近 前面 后面 里面 外面 路过 看到 看见 刚才 上面 下面 左边 右边 我家 我们家".split())
_JOINT_CUES = _VAGUE_CUES | frozenset("我们 你们 咱俩 咱们 一块 共同 一同 两个 参加 不会 忘记 是不是 故事 记不记得".split())
_COUNT = re.compile(r"[一二三四五六七八九十百千万两几多半这那]+(?:小时|[张件个次台双条份本位瓶杯把只枚包盒支辆趟间座家场罐颗首块种样套段根句])")
_NAME_VERB = re.compile(r"[阿小老][\u4e00-\u9fff][送给寄用借买带做]")
_ASK_COMPLETION = re.compile(r"([\u4e00-\u9fff])(?:好|完|成|上|掉|齐|妥)了(?:吗|没|没有|[？?])")
_PENDING = re.compile(r"打算|计划|还没|尚未|准备去|准备把")
_ASK_COMPANION = re.compile(r"(?:与|跟|和)谁|谁(?:跟|和|陪|一起|一块|带)[你我]?")
_ASK_GIVER = re.compile(r"谁(?:给|送|赠|请|买)|谁.{0,5}给[我你]")


@dataclass(frozen=True, kw_only=True)
class RecallQuery:
    terms: list[str]
    latest_user: str
    evidence_text: str
    query_vector: np.ndarray | None
    evidence_vector: np.ndarray | None


@dataclass(frozen=True, kw_only=True)
class RecallRequest:
    index: CharacterIndex
    db: TavernDB
    query: RecallQuery
    now: datetime
    turn: int
    period: str
    low_mood: bool
    settings: dict | None
    scale: float
    retry: _RetrySelection | None
    followup: int | None

    @property
    def historical(self) -> bool:
        return self.period != "current"


@dataclass(frozen=True, kw_only=True)
class Evidence:
    text: str
    user_terms: set[str]
    specific_terms: set[str]
    anchors: set[str]
    values: tuple[re.Pattern, ...]
    completion: re.Match | None
    subjects: set[str]
    titles: list[str]
    joint_title: bool
    ask_participant: bool


def _analyze(request: RecallRequest) -> Evidence:
    query, index = request.query, request.index
    latest_user = query.latest_user
    # A descriptive word in the user's question can corroborate a weaker vector match.
    # Common words in the assistant's recap must not independently qualify a memory.
    evidence_text = query.evidence_text.casefold()
    user_terms = {t.casefold() for t in query.terms if t.casefold() in evidence_text}
    specific_terms = {t for t in user_terms if index.term_frequency[t] <= max(3, len(index.rows) // 20)}
    anchors = {t for t in user_terms - _JOINT_CUES if not _COUNT.fullmatch(t)}
    values = requested_values(latest_user, user_terms)
    completion = None if request.historical or values else _ASK_COMPLETION.search(latest_user)
    subjects = anchors - {"已经", "没有", "好了吗", "后来", "现在", "到底", "做完", "完成", "好了", "还是"}
    titles = [title.strip().casefold() for title in re.findall(r"《([^《》]+)》", latest_user) if title.strip()]
    joint_title = bool(titles and (re.search(r"咱|我们|一起|共同|一块", latest_user)
                                  or ("我" in latest_user and "你" in latest_user)))
    ask_participant = bool(_ASK_COMPANION.search(latest_user) or _ASK_GIVER.search(latest_user))
    return Evidence(
        text=evidence_text, user_terms=user_terms, specific_terms=specific_terms, anchors=anchors,
        values=values, completion=completion, subjects=subjects, titles=titles,
        joint_title=joint_title, ask_participant=ask_participant,
    )


def _filter_versions(period, successors, blocked):
    """Choose the requested portion of each same-topic chain without relaxing existing gates."""
    for older, newer in successors.items():
        if period in ("first", "endpoints"):
            if period == "first" or newer in successors:
                blocked.setdefault(newer, "requested_history")
        elif newer in successors:
            blocked.setdefault(older, "earlier_version")
        elif period == "previous":
            blocked.setdefault(newer, "requested_history")


def _blocked(row, usage, turn, historical, now, low_mood):
    if row["confidence"] != "confirmed":
        return "low_confidence"
    if row["is_archived_dormant"]:
        return "dormant"
    if (row["superseded_by"] or row.get("historical")) and not historical:
        return "superseded"
    if usage["cooldown_until_turn"] > turn:
        return "cooldown"
    if row["category"] == "inside_joke":
        if low_mood:
            return "low_mood"
        recalled = parse_time(usage["last_recalled_at"], now)
        if recalled and (now - recalled).total_seconds() < 86400:
            return "joke_daily_limit"
    return ""


def _weights(settings):
    overrides = (settings or {}).get("retrieval_weights")
    weights = dict(RETRIEVAL_WEIGHTS)
    if isinstance(overrides, dict):
        for name, value in overrides.items():
            if name in weights and isinstance(value, (float, int)) and math.isfinite(value) and value >= 0:
                weights[name] = value
    return weights


def _score(row, usage, sem, pos, now, live_count, weights):
    has_vector = math.isfinite(sem)
    sem = max(0., min(1., sem)) if has_vector else 0.
    fts = pos / (pos + 2.)
    recency = 1.
    if row["category"] != "milestone":
        stamp = next((s for s in (usage["last_recalled_at"], row.get("event_date"), row.get("source_date"),
                                  row.get("created_at")) if s), "")
        when = parse_time(stamp, now)
        age = max(0., (now - when).total_seconds() / 86400) if when else 0.
        recency = math.exp(-age / max(7., usage["stability_days"]))
    importance = (row["importance"] - 1) / 4.
    share = min(1., max(0., (live_count-20) / 30))
    bias = weights["seed_bias"] * (1-share) if row["source_type"] == "seed" else weights["live_bias"] * share
    if has_vector:
        score = (weights["hybrid_semantic"]*sem + weights["hybrid_fts"]*fts +
                 weights["hybrid_recency"]*recency + weights["hybrid_importance"]*importance + bias)
    else:
        score = weights["fts_only_fts"]*fts + weights["fts_only_recency"]*recency + weights["fts_only_importance"]*importance + bias
    return {"id": row["id"], "source_type": row["source_type"], "topic_cluster": row["topic_cluster"],
            "text_preview": row["text_full"][:120], "category": row["category"],
            "sem_norm": sem, "fts_pos": pos, "fts_norm": fts, "recency_factor": recency,
            "importance_norm": importance, "source_bias": bias, "final_score": score,
            "threshold": .42 if has_vector else .30, "via": "direct"}


def _diverse_matches(index, dense, sims, blocked):
    """Avoid spending all semantic slots on repeated near-copies of a single activity."""
    head = list(islice((p for p in dense if p not in blocked), 20))
    topics = {index.rows[p]["topic_cluster"] for p in head}
    if len(head) < 20 or len(topics) >= 3:
        return head
    for p in dense[20:100]:
        if sims[p] < max(.50, sims[head[0]] - .12):
            break
        topic = index.rows[p]["topic_cluster"]
        if p not in blocked and topic not in topics:
            # Retain the strongest examples of each topic, replacing a redundant slot.
            seen = set()
            last_duplicate = None
            for i, slot in enumerate(head):
                cluster = index.rows[slot]["topic_cluster"]
                if cluster in seen:
                    last_duplicate = i
                seen.add(cluster)
            if last_duplicate is None:
                break
            head[last_duplicate] = p
            topics.add(topic)
            if len(topics) >= 3:
                break
    return head


def _current_revision(index, order, evidence, sims, blocked, turn, now, low_mood, retry):
    """An old phrasing can point at a revision. The old fact itself stays blocked."""
    if not len(order):
        return None, None
    old = order[0]
    if evidence[old] < .50 or blocked.get(old) != "superseded":
        return None, None
    row = index.rows[old]
    if (not row["superseded_by"] or row["topic_cluster"] in ("", "general")
            or (retry and row["storage_id"] not in retry.candidates)
            or _blocked(row, index.usage[row["storage_id"]], turn, True, now, low_mood)):
        return None, None
    current = index.by_storage_id.get(row["storage_id"].removesuffix(row["id"]) + row["superseded_by"])
    if (current is None or current in blocked or not (evidence[current] >= .40 and sims[current] >= .40)
            or any(index.rows[current][k] != row[k] for k in ("topic_cluster", "subject_scope", "source_type"))):
        return None, None
    return old, current


def _subject_cues(text, matches, question=""):
    """Only echo short words used by the questioner and present in the actual memory."""
    matches = {term for term in matches - _VAGUE_CUES if 2 <= len(term) <= 10 and term.isalpha()
               and not _COUNT.fullmatch(term) and term in text.casefold()}
    if not matches:
        return []
    words = []
    for word in _tokenize_zh(text):
        if word.casefold() not in matches:
            continue
        # Chinese segmentation occasionally attaches a verb to a short form of address.
        if _NAME_VERB.fullmatch(word) and word+"的" in text and word+"的" in question:
            word = word[:-1]
        extended = next((word+end for end in "员师手馆照赛车店壶卡" if word+end in text and word+end in question), word)
        if extended not in words:
            words.append(extended)
    return words[:2]


_EXCHANGE_REQUEST = re.compile(r"暗号|下(?:一|半)句|怎么接|接什么|接哪句|回答什么")
_OPENING = re.compile(r'你(?:先)?(?:说|喊|问|念|出)[了道]?[：: ]*[“「‘"]([^”」’"\n]{2,20})[”」’"]'
                      r'[，,、。；\s]*我(?:就|来)?(?:答|回|接|说|应|喊)')


def _exchange_match(index, question, blocked, db):
    """An explicit request for a known call-and-response can outlive ordinary recency."""
    if not _EXCHANGE_REQUEST.search(question):
        return None
    phrases = set()
    for part in re.split(r"[。？！，；,;!?\n]", question):
        phrase = re.sub(r"^我(?:先)?(?:说|喊|问|出)[：: ]*", "", part.strip()).strip('“”「」‘’" ')
        if 2 <= len(phrase) <= 20:
            phrases.add(phrase)
    if not phrases:
        return None
    result = None
    for p, row in enumerate(index.rows):
        if p in blocked or row["subject_scope"] != "shared" or row["source_type"] != "live":
            continue
        if not any(m[1].rstrip("？?！!。") in phrases for m in _OPENING.finditer(row["text_full"])):
            continue
        if recall_origin(db, row) != "shared":
            continue
        if result is not None:
            return None
        result = p
    return result


def _avoided_name(index, question, blocked, db):
    """A direct question about a disallowed form of address can be phrased in many ways."""
    if not asks_about_avoided_name(question):
        return None
    result = None
    for p, row in enumerate(index.rows):
        if (p in blocked or row["source_type"] != "live" or row["subject_scope"] != "user"
                or not mentions_name_boundary(row["text_full"]) or recall_origin(db, row) not in ("user", "user_quote")):
            continue
        if result is not None:
            return None
        result = p
    return result


def _cue_match(cues, text, titles, body):
    """Reviewed anecdotes are optional. Mere similarity, a generic verb or the assistant's words don't suffice."""
    if titles and not any(title in body.casefold() for title in titles):
        return 0
    strength = 0
    for item in cues:
        cue = item.strip().casefold()
        if cue in text:
            strength += len(cue)
        elif len(cue) == 2 and cue[0] in text and cue[1] in text and any(
                cue[0]+part+cue[1] in text for part in ("个", "了个", "一下", "一会儿", "点", "点儿")):
            strength += 1
    return strength


@dataclass
class Eligibility:
    blocked: dict[int, str] = field(default_factory=dict)
    focused: dict[int, int] = field(default_factory=dict)
    successors: dict[int, int] = field(default_factory=dict)
    revisions: set[int] = field(default_factory=set)


def _eligibility(request: RecallRequest, evidence: Evidence) -> Eligibility:
    index, retry = request.index, request.retry
    gates = Eligibility()
    blocked, focused = gates.blocked, gates.focused
    successors, revisions = gates.successors, gates.revisions
    for p, row in enumerate(index.rows):
        if row["superseded_by"]:
            # Preserve the per-character namespace for factory IDs.
            prefix = row["storage_id"].removesuffix(row["id"])
            newer = index.by_storage_id.get(prefix + row["superseded_by"])
            if newer is not None and all(row[k] == index.rows[newer][k]
                                         for k in ("topic_cluster", "subject_scope", "source_type")):
                successors[p] = newer
                revisions.add(newer)
        reason = _blocked(row, index.usage[row["storage_id"]], request.turn,
                          request.historical, request.now, request.low_mood)
        if reason == "cooldown" and p == request.followup:
            reason = ""
        if reason:
            blocked[p] = reason
        elif retry is not None and row["storage_id"] not in retry.candidates:
            blocked[p] = "outside_retry_selection"
        elif row.get("cue_policy") == "focused":
            strength = _cue_match(index.cues[p], evidence.text, evidence.titles, row["text_full"])
            if strength:
                focused[p] = strength
            else:
                blocked[p] = "missing_topic_cue"
    if request.historical:
        _filter_versions(request.period, successors, blocked)
    return gates


def _leading_topic(index, evidence_order, evidence_sims, blocked):
    # A paraphrase with no shared words can still identify a single topic distinctly.
    first = next((p for p in evidence_order if blocked.get(p) in (None, "outside_retry_selection")), None)
    leading_topic = None
    if first is not None and .44 <= evidence_sims[first] < .50:
        topic = index.rows[first]["topic_cluster"]
        runner_up = next((evidence_sims[p] for p in evidence_order if blocked.get(p) in (None, "outside_retry_selection")
                          and index.rows[p]["topic_cluster"] != topic), 0.)
        if evidence_sims[first] - runner_up >= .05:
            leading_topic = topic
    return leading_topic


@dataclass(kw_only=True)
class Matches:
    lexical: dict[int, float]
    sims: np.ndarray
    evidence_sims: np.ndarray
    leading_topic: str | None
    exchange: int | None
    avoided: int | None
    previous_match: int | None
    revision_match: int | None
    pool: set[int]


def _matches(request: RecallRequest, evidence: Evidence, gates: Eligibility, diagnostics: dict) -> Matches:
    index, query, retry = request.index, request.query, request.retry
    query_vector, evidence_vector = query.query_vector, query.evidence_vector
    blocked = gates.blocked
    lexical = index.lexical(query.terms, blocked)
    sims = index.semantic(query_vector)
    positions = index.positions if query_vector is not None else index.positions[:0]
    dense = positions[np.argsort(-sims[positions], kind="stable")]
    evidence_sims = sims
    evidence_order = dense
    if evidence_vector is not query_vector:
        evidence_sims = index.semantic(evidence_vector)
        evidence_order = (positions[np.argsort(-evidence_sims[positions], kind="stable")]
                          if evidence_vector is not None else ())
    leading_topic = _leading_topic(index, evidence_order, evidence_sims, blocked)
    # Keep leading blocked matches for the inspector without losing slots for eligible memories.
    pool = set(lexical)
    explicit = not request.historical and not evidence.values
    exchange = _exchange_match(index, query.latest_user, blocked, request.db) if explicit else None
    if exchange is not None:
        pool.add(exchange)
    avoided = _avoided_name(index, query.latest_user, blocked, request.db) if explicit else None
    if avoided is not None:
        pool.add(avoided)
    pool.update(gates.focused)
    pool.update(p for p in dense[:20] if p in blocked)
    if retry and retry.similarities:
        # Exact document vectors and the unchanged query prove these previous dot products.
        # No offline comparison can establish a fresh lead over the rest of the corpus.
        evidence_sims = evidence_sims.copy()
        for p, (semantic, cached_evidence) in retry.similarities.items():
            sims[p], evidence_sims[p] = semantic, cached_evidence
        pool.update(retry.similarities)
        diagnostics["mode"] = "hybrid"
        evidence_order = sorted(retry.similarities, key=lambda p: -evidence_sims[p])
    pool.update(_diverse_matches(index, dense, sims, blocked))
    previous_match = revision_match = None
    if not request.historical:
        previous_match, revision_match = _current_revision(
            index, evidence_order, evidence_sims, sims, blocked, request.turn, request.now, request.low_mood, retry)
        if revision_match is not None:
            pool.update((previous_match, revision_match))
    return Matches(
        lexical=lexical, sims=sims, evidence_sims=evidence_sims, leading_topic=leading_topic,
        exchange=exchange, avoided=avoided, previous_match=previous_match, revision_match=revision_match, pool=pool,
    )


@dataclass
class Ranking:
    """A single request's scores and gates, also used for one-hop neighbors."""
    request: RecallRequest
    evidence: Evidence
    gates: Eligibility
    matches: Matches
    weights: dict[str, float]
    scores: dict[int, dict] = field(default_factory=dict)

    def score(self, p: int) -> dict:
        index, sims = self.request.index, self.matches.sims
        blocked, focused, successors = self.gates.blocked, self.gates.focused, self.gates.successors
        specific_terms, evidence_text, values = self.evidence.specific_terms, self.evidence.text, self.evidence.values
        row = index.rows[p]
        pos = self.matches.lexical.get(p, 0.)
        # SQLite floors IDF near zero in tiny corpora, including a unique hit in two rows.
        if (not np.isfinite(sims[p]) and 0 < pos < .001 and len(index.rows) <= 6 and p not in blocked):
            matches = {t for t in specific_terms & index.tokens[p]
                       if index.term_frequency[t] == 1 or
                       (index.term_frequency[t] == 2 and any(t in index.tokens[old] and t in index.tokens[new]
                        and p in (old, new) for old, new in successors.items()))}
            cues = _subject_cues(row["text_full"], matches, evidence_text)
            # Focused seeds can have an exact, authored alias that Jieba splits
            # into short tokens. Still require a lexical hit and the topic gate.
            if sum(map(len, cues)) >= 3 or focused.get(p, 0) >= 3:
                pos = 1.
            elif values:
                # A small set can be entirely about one subject. Require a complete
                # subject/value span, not a matching word somewhere on the same row.
                subject_words = _subject_cues(row["text_full"], specific_terms & index.tokens[p], evidence_text)
                if sum(map(len, subject_words)) >= 3 and any(
                        term in hit[0] for value in values for hit in value.finditer(row["text_full"])
                        for term in subject_words):
                    pos = 1.
        return _score(row, index.usage[row["storage_id"]], float(sims[p]), pos, self.request.now,
                      index.confirmed_live, self.weights)

    def order(self, p: int) -> tuple:
        row = self.request.index.rows[p]
        priority = p in (self.matches.exchange, self.matches.avoided)
        return not priority, -self.scores[p]["final_score"], row["source_type"], row["id"]

    def has_detail(self, p: int) -> bool:
        return not self.evidence.values or any(
            value.search(self.request.index.rows[p]["text_full"]) for value in self.evidence.values)

    def has_evidence(self, p: int) -> bool:
        index, evidence = self.request.index, self.evidence
        anchors, user_terms, specific_terms = evidence.anchors, evidence.user_terms, evidence.specific_terms
        titles, joint_title, ask_participant = evidence.titles, evidence.joint_title, evidence.ask_participant
        # A different joint activity cannot corroborate work on a named title.
        row = index.rows[p]
        if p in self.gates.focused:
            return True
        if (titles and (joint_title or ask_participant or row.get("subject_scope") == "shared")
                and row["source_type"] == "live"):
            if not any(title in row["text_full"].casefold() for title in titles):
                return False
        matches = (anchors or user_terms).intersection(index.tokens[p])
        if matches and (specific_terms.intersection(matches) or matches == (anchors or user_terms)):
            return True
        sem = self.matches.evidence_sims[p]
        if not np.isfinite(sem):
            return bool(matches and p in self.matches.lexical)
        return p == self.matches.revision_match or sem >= .50 or (
            sem >= .44 and row["topic_cluster"] == self.matches.leading_topic)


def score_candidates(request: RecallRequest, diagnostics: dict) -> Ranking:
    weights = _weights(request.settings)
    evidence = _analyze(request)
    gates = _eligibility(request, evidence)
    matches = _matches(request, evidence, gates, diagnostics)
    ranking = Ranking(request, evidence, gates, matches, weights)
    ranking.scores = {p: ranking.score(p) for p in matches.pool}
    return ranking


def passing_candidates(ranking: Ranking) -> list[int]:
    index, db = ranking.request.index, ranking.request.db
    completion, subjects = ranking.evidence.completion, ranking.evidence.subjects
    scores, blocked = ranking.scores, ranking.gates.blocked
    exchange, avoided = ranking.matches.exchange, ranking.matches.avoided
    ranked = sorted(ranking.matches.pool, key=ranking.order)
    plans = set()
    if completion and subjects:
        for p in ranked:
            row = index.rows[p]
            if (p not in blocked and row["source_type"] == "live" and row["subject_scope"] == "user"
                    and completion[1] in row["text_full"] and _PENDING.search(row["text_full"])
                    and any(t in row["text_full"] for t in subjects & index.tokens[p])
                    and recall_origin(db, row) in {"user", "user_quote"}):
                plans.add(p)
    for p in ranked:
        if p in blocked:
            continue
        if p == exchange:
            scores[p]["via"] = "exchange"
        elif p == avoided:
            scores[p]["via"] = "address_preference"
        elif p in plans:
            scores[p]["via"] = "plan"
        elif plans and not subjects.intersection(index.tokens[p]):
            blocked[p] = "unrelated_completion"
        elif scores[p]["final_score"] < scores[p]["threshold"]:
            blocked[p] = "below_threshold"
        elif not ranking.has_evidence(p):
            blocked[p] = "insufficient_evidence"
    return [p for p in ranked if p not in blocked]
