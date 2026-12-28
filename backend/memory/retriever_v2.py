"""Local living-memory retrieval from the current user conversation."""
from __future__ import annotations

import hashlib
import json
import math
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from itertools import islice
from time import perf_counter

import numpy as np

from backend.core.config_defaults import RETRIEVAL_WEIGHTS
from backend.core.logging_setup import get_logger
from backend.llm.stream_parser import clean_for_tts
from backend.memory import recall_scoring as _scoring
from backend.memory import recall_selection as _selection
from backend.memory import recall_snapshot as _snapshot
from backend.memory.impressions import faded_text
from backend.memory.conversation import conversational_mode, invites_personal_update, joint_recollection
from backend.memory.living_corpus import LOW_MOOD_ANCHORS, LivingCorpora
from backend.memory.mood_context import mood_observation
from backend.memory.recall_flow import DEFAULT_RECALL_FLOW, apply_recall_flow
from backend.memory.recall_evidence import (
    asks_about_avoided_name, mentions_name_boundary, partner_assignment, requested_values,
)
from backend.memory.retrieval_index import unit_vector
from backend.memory.retriever import _tokenize_zh
from backend.prompt.living_memory import HISTORY_LABEL, parse_time, recall_line
from backend.prompt.preset_manager import estimate_tokens_offline
from backend.storage.repositories.recall_turns import signature
from backend.storage.repositories.sleep_repo import recall_origin

# Keep the original module's import surface for diagnostics, callers and regression tests.
from backend.memory.recall_scoring import (
    _ASK_COMPANION, _ASK_COMPLETION, _ASK_GIVER, _COUNT, _EXCHANGE_REQUEST, _JOINT_CUES,
    _NAME_VERB, _OPENING, _PENDING, _VAGUE_CUES, _avoided_name, _blocked, _cue_match,
    _current_revision, _diverse_matches, _exchange_match, _filter_versions, _score,
    _subject_cues, _weights,
)
from backend.memory.recall_selection import (
    _HAS_COMPANION, _HAS_GIVER, _comparison_pairs, _prefer_participants,
)
from backend.memory.recall_snapshot import (
    _RetrySelection, _item_signature, _plain_context, _reported_context, _vector_signature,
    _verified_selection, empty_diagnostics,
)


QUERY_PREFIX = "为这个句子生成表示以用于检索相关文章："
_FILLERS = frozenset("嗯 嗯嗯 啊 哦 哦哦 对 对对 好 好的 好好 哈哈 喂 听得清吗 听得到吗 在吗".split())
_CHANGE = r"(?:搬家|改期|改时间|调整|变更|变动|改动|更换|搬迁|更新|改版|改名|换班|改|换)"
_FIRST = r"最早|最初|起初|一开始"
_PAST = re.compile(rf"以前|之前|从前|那时候?|原来|原先|原本|过去|还没(?:改|换)|{_FIRST}|{_CHANGE}前")
_CURRENT = re.compile(rf"现在|目前|如今|后来|之后|{_CHANGE}后")
_TIME_FOLLOWUP = re.compile(rf"(?:那么?|它)?(?:{_PAST.pattern}|现在|目前|如今|改期后)"
                            r"(?:呢|是?(?:周几|星期几|礼拜几|哪天|几点|什么|多少|哪里|哪儿))?")
# A subjectless request may borrow the preceding user's subject. Reject new nouns and named people.
_SCHEDULE_FOLLOWUP = re.compile(
    r"(?:那(?:么)?[，, ]?)?(?:咱们|我们|我)?(?:应该|该|得|需要|要|打算|本来|到底)?"
    r"(?:(?:给|帮|为|把)?(?:这个|那个|它|这件事|那件事))?"
    r"(?:约好|约|安排|排|确定|定好|定|留出|空出|腾出)?(?:了|在|的是|是|到)?"
    r"(?:每?周几|礼拜几|星期几|(?:[每一]?(?:周|星期|礼拜)(?:里|中)?的?)?哪一?天|几号|几点)"
    r"(?:来着|呢|啊|呀|出发|开始|结束|见面)?")
_FOLLOWUP = re.compile(r"(?:你)?(?:还|可)?(?:记得|记不记得)(?:吗|么)|(?:后来|然后|接下来|那之后|那件事)呢|"
                       r"(?:再|接着)(?:说说|讲讲)|(?:还是|仍然)(?:这样|那样)")
_LOG = get_logger("memory.retriever_v2")


def _requested_period(text):
    """A past reference can set up a question about the present, or vice versa."""
    past = list(_PAST.finditer(text))
    if not past:
        return "current"
    if re.search(rf"{_CHANGE}前后", text):
        return "both"
    original = re.fullmatch(_FIRST, past[-1].group())
    present = list(_CURRENT.finditer(text))
    if present:
        first, last = sorted((past[-1], present[-1]), key=lambda m: m.start())
        between = text[first.end():last.start()]
        if (between.strip() in ("和", "与", "跟", "、")
                or re.search(r"分别|各是|各在|对比|区别|变化", text)
                or re.search(r"[?？]|几|哪|多少|什么|怎样|怎么", between)):
            return "endpoints" if original else "both"
        if last is present[-1]:
            return "current"
    return "first" if original else "previous"


def _plain(text):
    text = re.sub(r"<(thought|think)\b[^>]*>.*?(?:</\1>|$)", " ", str(text or ""), flags=re.I | re.S)
    text = re.sub(r"\[(?:emo|pause|sfx|sing|song|intent|spd|smooth|expr|style)\s*:[^\]]*]", " ", text, flags=re.I)
    return clean_for_tts(text, strip_stage_actions=False, hotwords=[])


def _user_parts(row):
    spoken = _plain(row.get("display_text") or row.get("raw_content") or row.get("content"))
    attachments = row.get("attachments")
    if not attachments and row.get("attachments_json"):
        try:
            attachments = json.loads(row["attachments_json"])
        except (TypeError, ValueError):
            attachments = []
    parts = [spoken] + [_plain(a["preview_text"]) for a in attachments or [] if isinstance(a, dict) and a.get("preview_text")]
    text = " ".join(filter(None, parts))
    compact = re.sub(r"[\W_]", "", text.casefold())
    return (text, spoken) if compact and compact not in _FILLERS else ("", "")


def _query_parts(draft_list, turn_source, proactive_hint):
    if turn_source in ("screen_watch", "sing_outro") or (
            turn_source == "chat" and (conversational_mode(draft_list) in {"pause", "agreed", "continue"}
                                       or invites_personal_update(draft_list))):
        return "", "", "", ""
    proactive = turn_source == "proactive"
    if proactive and (hint := _plain(proactive_hint)):
        return hint[:260], hint[:260], mood_observation([hint]), hint[:260]
    recent = []
    utterances = []
    assistant = ""
    for row in reversed(draft_list):
        if row.get("is_hidden"):
            continue
        if row.get("role") == "user" and len(recent) < 3:
            text, spoken = _user_parts(row)
            if text:
                if proactive:
                    return text[:260], text[:260], mood_observation([spoken]), text[:260]
                recent.append(text)
                utterances.append(spoken)
        elif row.get("role") == "assistant" and not proactive and not assistant:
            assistant = _plain(row.get("display_text") or row.get("raw_content") or row.get("content"))[-40:]
        if len(recent) == 3 and assistant:
            break
    if not recent:
        return "", "", "", ""
    room = 260 - (len(assistant) + 1 if assistant else 0)
    selected = []
    for text in recent:
        if room <= 0:
            break
        selected.append(text[:room])
        room -= len(selected[-1]) + 1
    query = "\n".join([*reversed(selected), *([assistant] if assistant else [])])
    latest = recent[0].strip(" ？?。！!")
    if _TIME_FOLLOWUP.fullmatch(latest) or _SCHEDULE_FOLLOWUP.fullmatch(latest):
        evidence = "\n".join(reversed(selected[:2]))
    else:
        evidence = "\n".join(reversed(selected)) if _FOLLOWUP.fullmatch(latest) else recent[0][:260]
    return query, recent[0], mood_observation(utterances), evidence


def build_query(draft_list, *, turn_source="chat", proactive_hint=""):
    return _query_parts(draft_list, turn_source, proactive_hint)[0]


@dataclass
class RetrievalResult:
    memories: list[dict] = field(default_factory=list)
    low_mood_guard: bool = False
    diagnostics: dict = field(default_factory=empty_diagnostics)
    _write: tuple | None = field(default=None, repr=False)
    retry_selection: dict | None = field(default=None, repr=False)


@dataclass(frozen=True)
class _ImpressionReceipt:
    """One in-process opportunity to expand a just-mentioned impression."""
    scope: tuple
    revision: tuple
    message: str
    swipe: str
    question_digest: str
    stamp: str
    storage_id: str
    item_digest: str
    origin: str


def _asks_for_detail(index, pos, reply, question):
    """Require a visible link to the gist and a new clue or explicit request."""
    row = index.rows[pos]
    gist = row["text_fuzzy"].casefold()
    full = row["text_full"].casefold()
    words = {word for word in index.tokens[pos] - _JOINT_CUES if 2 <= len(word) <= 10 and word.isalpha()
             and not _COUNT.fullmatch(word) and not word.endswith(("过", "着", "了"))}
    subject = {word for word in words if word in gist}
    seen = _plain(reply).casefold()
    if not any(word in seen for word in subject):
        return False
    text = question.casefold()
    if re.search(r"不想|别提|不要|不用|算了|换个话题|没|不是|记错|说错|不对|现在|明天|下次|准备|打算|假如|如果", text):
        return False
    matched = words.intersection(t.casefold() for t in _tokenize_zh(text))
    asking = re.search(r"[？?]|吗|呢|什么|怎么|哪|谁|多少|几|啥|记不记得", text)
    if asking and matched & subject and re.search(r"记得|想得起|想起来|有印象|具体|细节|当时|那[次天回]|上次", text):
        return True
    # A detail must be directly linked to the event or singled out by the user.
    for clue in matched - subject:
        if clue not in full:
            continue
        if any(word + "的" + clue in text for word in matched & subject):
            return True
        if ((asking or text.startswith(("对", "就是"))) and index.term_frequency[clue] == 1
                and re.search(r"那一?[\u3400-\u9fff]?" + re.escape(clue), text)):
            return True
    return False


def _impression_followup(receipt, db, index, revision, scope, history):
    if (receipt.scope != scope or receipt.revision != revision[:3] or len(history) < 3
            or history[-1].get("role") != "user" or history[-1].get("is_hidden")):
        return None
    previous = history[-2]
    if (previous.get("role") != "assistant" or previous.get("id") != receipt.message
            or previous.get("swipe_id") != receipt.swipe or previous.get("is_hidden")
            or history[-3].get("role") != "user" or history[-3].get("is_hidden")):
        return None
    pos = index.by_storage_id.get(receipt.storage_id)
    if pos is None or index.usage[receipt.storage_id]["last_recalled_at"] != receipt.stamp:
        return None
    row = index.rows[pos]
    if row["superseded_by"] or _item_signature(row) != receipt.item_digest:
        return None
    question = _plain(history[-1].get("display_text") or history[-1].get("raw_content"))
    if not question or not _asks_for_detail(index, pos, previous.get("display_text") or "", question):
        return None
    # The supplied window can predate a hide, swipe, deletion or overnight seal.
    # Recheck the accepted pair and the original citation before lifting cooldown.
    with db.connect() as conn:
        pair = conn.execute("""
            SELECT q.id AS question,u.id AS question_swipe,u.raw_content,u.display_text,u.attachments_json,
                   a.seq AS reply_seq,w.display_text AS reply
            FROM sessions s JOIN rolling_context_state r ON r.character_id=s.character_id
            JOIN messages a ON a.session_id=s.id AND a.branch_id=s.active_branch_id
            JOIN swipes w ON w.message_id=a.id AND w.swipe_index=a.active_swipe_index
            JOIN messages q ON q.session_id=s.id AND q.branch_id=a.branch_id AND q.seq=a.seq-1
            JOIN swipes u ON u.message_id=q.id AND u.swipe_index=q.active_swipe_index
            WHERE s.character_id=? AND s.id=? AND s.active_branch_id=? AND r.recall_turn=?
              AND s.is_primary_companion=1 AND s.is_test_session=0 AND q.seq>r.last_settled_seq
              AND r.primary_session_id IN ('',s.id) AND r.primary_branch_id IN ('',s.active_branch_id)
              AND a.id=? AND w.id=? AND a.is_hidden=0 AND q.is_hidden=0
              AND a.role='assistant' AND a.source='chat' AND q.role='user'
            """, (*scope, receipt.message, receipt.swipe)).fetchone()
    if (not pair or signature(pair[:5]) != receipt.question_digest or pair["question"] != history[-3].get("id")
            or pair["reply"] != previous.get("display_text")
            or history[-1].get("seq", pair["reply_seq"] + 1) != pair["reply_seq"] + 1
            or recall_origin(db, row) != receipt.origin):
        return None
    return pos


def _rank(request: _scoring.RecallRequest, diagnostics: dict, capture: dict | None) -> tuple[list[dict], list[dict]]:
    ranking = _scoring.score_candidates(request, diagnostics)
    selection = _selection.select_memories(ranking)
    return _snapshot.finalize_selection(selection, diagnostics, capture)


class LivingMemoryRetriever:
    def __init__(self, repo, embedder):
        self.repo, self.embedder = repo, embedder
        self.corpora = LivingCorpora(repo, embedder)
        self._impression = None

    def activate(self, pack, *, seed_enabled=True):
        with self.corpora.open(pack, seed_enabled):
            pass

    def wait_ready(self, timeout=60):
        return self.corpora.wait_ready(timeout)

    def close(self):
        self._impression = None
        self.corpora.close()

    def clear(self):
        self._impression = None
        self.corpora.clear()

    def _low_mood(self, pack, qvec, now, seed_only, session_id, branch_id):
        anchors = self.corpora.anchors
        if anchors is not None and qvec is not None and float(np.max(anchors @ qvec)) >= .62:
            return True
        if seed_only:
            return False
        stamp = self.corpora.reader.negative_until(pack.id, session_id, branch_id)
        expires = parse_time(stamp, now) if stamp else None
        return expires is not None and expires > now

    def retrieve(self, pack, draft_list, *, current_turn, now=None, read_only=True, seed_only=False,
                 turn_source="chat", proactive_hint="", seed_enabled=True, token_scale=1.0,
                 session_id="", branch_id="", defer_write=False, settings=None, track_request=False,
                 retry_selection=None, prepare_vectors=True):
        started = perf_counter()
        now = (now or datetime.now().astimezone()).astimezone()
        query, latest_user, observation, evidence_text = _query_parts(draft_list, turn_source, proactive_hint)
        if not query:
            skipped = turn_source in ("screen_watch", "sing_outro")
            diagnostic = empty_diagnostics(turn_source if skipped else "no_user_query")
            guard = not skipped and self._low_mood(pack, None, now, seed_only, session_id, branch_id)
            diagnostic.update(low_mood_guard=guard, elapsed_ms=round((perf_counter() - started) * 1000, 3))
            return RetrievalResult(low_mood_guard=guard, diagnostics=diagnostic)
        period = _requested_period(latest_user)
        with self.repo.db.maintenance.connection():
            qvec, mood_vector, evidence_vector = self._query_vectors(query, observation, evidence_text)
            terms = _tokenize_zh(query)
            # Keep the original token too, for older rows with the same merged segmentation.
            terms += [word[:-1] for word in terms if _NAME_VERB.fullmatch(word) and word+"的" in evidence_text]
            with self.corpora.open(pack, seed_enabled, seed_only=seed_only,
                                   prepare_vectors=prepare_vectors) as (index, revision):
                diagnostics = empty_diagnostics()
                diagnostics.update(query=query, source_counts=dict(index.source_counts), matrix_rows=len(index.positions))
                hybrid = qvec is not None and diagnostics["matrix_rows"] > 0
                diagnostics["mode"] = "hybrid" if hybrid else "fts5"
                low_mood = self._low_mood(pack, mood_vector, now, seed_only, session_id, branch_id)
                retry = capture = None
                if track_request:
                    inputs = [QUERY_PREFIX, query, latest_user, observation, evidence_text,
                              turn_source, seed_enabled, _weights(settings)]
                    policy = (settings or {}).get("recall_flow", DEFAULT_RECALL_FLOW)
                    if policy != DEFAULT_RECALL_FLOW:
                        inputs.append(policy)
                    query_digest = signature(inputs)
                    model = self.embedder.model_name
                    if isinstance(retry_selection, dict) and retry_selection.get("query") == query_digest:
                        retry = _verified_selection(index, retry_selection, model, qvec is None and evidence_vector is None)
                        if mood_vector is None and retry_selection.get("low_mood") is True:
                            low_mood = True
                    capture = {"query": query_digest, "model": model, "low_mood": low_mood}
                diagnostics["low_mood_guard"] = low_mood
                followup = None
                receipt = self._impression
                if turn_source == "chat" and not seed_only and receipt:
                    scope = (pack.id, session_id, branch_id, current_turn - 1)
                    followup = _impression_followup(receipt, self.repo.db, index, revision, scope, draft_list)
                query_input = _scoring.RecallQuery(
                    terms=terms, latest_user=latest_user, evidence_text=evidence_text,
                    query_vector=qvec, evidence_vector=evidence_vector,
                )
                request = _scoring.RecallRequest(
                    index=index, db=self.repo.db, query=query_input, now=now, turn=current_turn,
                    period=period, low_mood=low_mood, settings=settings, scale=token_scale,
                    retry=retry, followup=followup,
                )
                selected, source_rows = _rank(request, diagnostics, capture)
                result = RetrievalResult(selected, low_mood, diagnostics, retry_selection=capture)
                if selected and not read_only and not seed_only:
                    result._write = (pack.id, source_rows, current_turn, now.astimezone(timezone.utc).isoformat(),
                                     revision, session_id, branch_id, period != "current")
        if not defer_write:
            self.commit(result)
        result.diagnostics["elapsed_ms"] = round((perf_counter() - started) * 1000, 3)
        return result

    def _query_vectors(self, query, observation, evidence):
        if not self.embedder.is_ready():
            return None, None, None
        texts = list(dict.fromkeys(text for text in (query, observation, evidence) if text))
        try:
            vectors = self.embedder.embed([QUERY_PREFIX + text for text in texts])
        except Exception as exc:
            _LOG.warning("本轮查询向量计算失败，使用全文检索：%s", exc)
            vectors = None
        encoded = {text: unit_vector(vec) for text, vec in zip(texts, vectors)} if vectors is not None else {}
        return encoded.get(query), encoded.get(observation), encoded.get(evidence)

    def commit(self, result, *, request=None, is_current=None, stamp=None):
        if result is not None and result._write is not None:
            self.repo.record_recalls(*result._write, request=request, is_current=is_current)
            # A second look does not lift the repository's write cooldown: it
            # neither strengthens the item twice nor extends its deadline.
            if (request and request.receipt and request.source == "chat" and len(result.memories) == 1
                    and result.memories[0].get("impression")):
                character, rows, turn, recalled, revision, session, branch, _ = result._write
                self._impression = _ImpressionReceipt(
                    (character, session, branch, turn), revision[:3], request.message, request.swipe,
                    request.input_digest, recalled, rows[0]["storage_id"], _item_signature(rows[0]),
                    result.memories[0]["origin"])
            result._write = None
        elif request is not None:
            self.repo.record_recalls(request.character, (), request.number, stamp, request.revision,
                                     request.session, request.branch, False, request=request, is_current=is_current)
