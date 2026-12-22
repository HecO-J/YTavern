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
_VAGUE_CUES = frozenset("这次 上次 那次 那个 那场 这场 那家 那件 那种 上回 原来 最近 以前 后来 现在 之前 当时 到底 过去 大概 事情 情况 多少 名字 "
                        "一起 哪个 具体 可以 记得 时候 来着 还有 知道 自己 朋友 家里 周末 晚上 那天 每周 "
                        "旁边 附近 前面 后面 里面 外面 路过 看到 看见 刚才 上面 下面 左边 右边 我家 我们家".split())
_JOINT_CUES = _VAGUE_CUES | frozenset("我们 你们 咱俩 咱们 一块 共同 一同 两个 参加 不会 忘记 是不是 故事 记不记得".split())
_COUNT = re.compile(r"[一二三四五六七八九十百千万两几多半这那]+(?:小时|[张件个次台双条份本位瓶杯把只枚包盒支辆趟间座家场罐颗首块种样套段根句])")
_NAME_VERB = re.compile(r"[阿小老][\u4e00-\u9fff][送给寄用借买带做]")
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


def empty_diagnostics(reason=""):
    return {"mode": "none", "query": "", "elapsed_ms": 0.0, "matrix_rows": 0,
            "source_counts": {"live": 0, "seed": 0}, "candidates": [], "blocked": [],
            "selected": [], "low_mood_guard": False, "skip_reason": reason}


@dataclass
class RetrievalResult:
    memories: list[dict] = field(default_factory=list)
    low_mood_guard: bool = False
    diagnostics: dict = field(default_factory=empty_diagnostics)
    _write: tuple | None = field(default=None, repr=False)
    retry_selection: dict | None = field(default=None, repr=False)


def _item_signature(row):
    return signature([row.get(name) for name in ("character_id", "source_type", "id", "created_at",
                      "category", "text_full", "embed_text", "topic_cluster", "cue_tags_json",
                      "subject_scope", "evidence_refs_json", "event_year", "event_date", "source_date",
                      "superseded_by", "historical", "confidence", "is_archived_dormant", "text_fuzzy", "user_locked", "cue_policy")])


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


def _vector_signature(index, pos):
    offset = index.vector_positions.get(pos)
    return hashlib.sha256(index.matrix[offset]).hexdigest() if offset is not None else None


@dataclass
class _RetrySelection:
    outputs: set
    candidates: set
    similarities: dict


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


_ASK_COMPLETION = re.compile(r"([\u4e00-\u9fff])(?:好|完|成|上|掉|齐|妥)了(?:吗|没|没有|[？?])")
_PENDING = re.compile(r"打算|计划|还没|尚未|准备去|准备把")
_ASK_COMPANION = re.compile(r"(?:与|跟|和)谁|谁(?:跟|和|陪|一起|一块|带)[你我]?")
_ASK_GIVER = re.compile(r"谁(?:给|送|赠|请|买)|谁.{0,5}给[我你]")
_HAS_COMPANION = re.compile(
    r"(?:[你我](?:跟|和|与)|跟着)[^，。！？；、\s]{1,9}?(?:一[块起道]|去|在|看|到|逛|出发)"
    r"|[^，。！？；、\s]{1,6}(?:陪|带)[你我](?:一起|去|看|出发)|(?:跟|和|与)[你我]一[块起道]")
_HAS_GIVER = re.compile(r"(?:送|赠|给|买给)[你我]|(?:是|由)[^，。！？；、\s]{1,9}(?:送|给|买|赠)的|[替给][你我]买")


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


def _rank(index, query_vector, terms, latest_user, now, turn, period, low_mood, settings, scale, diagnostics,
          retry, evidence_text, evidence_vector, capture, db, followup=None):
    weights = _weights(settings)
    # A descriptive word in the user's question can corroborate a weaker vector match.
    # Common words in the assistant's recap must not independently qualify a memory.
    evidence_text = evidence_text.casefold()
    user_terms = {t.casefold() for t in terms if t.casefold() in evidence_text}
    specific_terms = {t for t in user_terms if index.term_frequency[t] <= max(3, len(index.rows) // 20)}
    anchors = {t for t in user_terms - _JOINT_CUES if not _COUNT.fullmatch(t)}
    values = requested_values(latest_user, user_terms)
    completion = None if period != "current" or values else _ASK_COMPLETION.search(latest_user)
    subjects = anchors - {"已经", "没有", "好了吗", "后来", "现在", "到底", "做完", "完成", "好了", "还是"}
    titles = [title.strip().casefold() for title in re.findall(r"《([^《》]+)》", latest_user) if title.strip()]
    joint_title = bool(titles and (re.search(r"咱|我们|一起|共同|一块", latest_user)
                                  or ("我" in latest_user and "你" in latest_user)))
    ask_participant = bool(_ASK_COMPANION.search(latest_user) or _ASK_GIVER.search(latest_user))

    def usage(row):
        return index.usage[row["storage_id"]]

    blocked = {}
    focused = {}
    successors = {}
    revisions = set()
    historical = period != "current"
    for p, row in enumerate(index.rows):
        if row["superseded_by"]:
            # Preserve the per-character namespace for factory IDs.
            prefix = row["storage_id"].removesuffix(row["id"])
            newer = index.by_storage_id.get(prefix + row["superseded_by"])
            if newer is not None and all(row[k] == index.rows[newer][k]
                                         for k in ("topic_cluster", "subject_scope", "source_type")):
                successors[p] = newer
                revisions.add(newer)
        reason = _blocked(row, usage(row), turn, historical, now, low_mood)
        if reason == "cooldown" and p == followup:
            reason = ""
        if reason:
            blocked[p] = reason
        elif retry is not None and row["storage_id"] not in retry.candidates:
            blocked[p] = "outside_retry_selection"
        elif row.get("cue_policy") == "focused":
            strength = _cue_match(index.cues[p], evidence_text, titles, row["text_full"])
            if strength:
                focused[p] = strength
            else:
                blocked[p] = "missing_topic_cue"
    if historical:
        _filter_versions(period, successors, blocked)
    lexical = index.lexical(terms, blocked)
    sims = index.semantic(query_vector)
    positions = index.positions if query_vector is not None else index.positions[:0]
    dense = positions[np.argsort(-sims[positions], kind="stable")]
    evidence_sims = sims
    evidence_order = dense
    if evidence_vector is not query_vector:
        evidence_sims = index.semantic(evidence_vector)
        evidence_order = positions[np.argsort(-evidence_sims[positions], kind="stable")] if evidence_vector is not None else ()
    # A paraphrase with no shared words can still identify a single topic distinctly.
    first = next((p for p in evidence_order if blocked.get(p) in (None, "outside_retry_selection")), None)
    leading_topic = None
    if first is not None and .44 <= evidence_sims[first] < .50:
        topic = index.rows[first]["topic_cluster"]
        runner_up = next((evidence_sims[p] for p in evidence_order if blocked.get(p) in (None, "outside_retry_selection")
                          and index.rows[p]["topic_cluster"] != topic), 0.)
        if evidence_sims[first] - runner_up >= .05:
            leading_topic = topic
    # Keep leading blocked matches for the inspector without losing slots for eligible memories.
    pool = set(lexical)
    exchange = None if historical or values else _exchange_match(index, latest_user, blocked, db)
    if exchange is not None:
        pool.add(exchange)
    avoided = None if historical or values else _avoided_name(index, latest_user, blocked, db)
    if avoided is not None:
        pool.add(avoided)
    pool.update(focused)
    pool.update(p for p in dense[:20] if p in blocked)
    if retry and retry.similarities:
        # Exact document vectors and the unchanged query prove these previous dot products.
        # No offline comparison can establish a fresh lead over the rest of the corpus.
        evidence_sims = evidence_sims.copy()
        for p, (semantic, evidence) in retry.similarities.items():
            sims[p], evidence_sims[p] = semantic, evidence
        pool.update(retry.similarities)
        diagnostics["mode"] = "hybrid"
        evidence_order = sorted(retry.similarities, key=lambda p: -evidence_sims[p])
    pool.update(_diverse_matches(index, dense, sims, blocked))
    previous_match = revision_match = None
    if not historical:
        previous_match, revision_match = _current_revision(
            index, evidence_order, evidence_sims, sims, blocked, turn, now, low_mood, retry)
        if revision_match is not None:
            pool.update((previous_match, revision_match))

    def score(p):
        row = index.rows[p]
        pos = lexical.get(p, 0.)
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
        return _score(row, usage(row), float(sims[p]), pos, now, index.confirmed_live, weights)
    scores = {p: score(p) for p in pool}

    def order(p):
        return p not in (exchange, avoided), -scores[p]["final_score"], index.rows[p]["source_type"], index.rows[p]["id"]

    def has_evidence(p):
        # A different joint activity cannot corroborate work on a named title.
        row = index.rows[p]
        if p in focused:
            return True
        if titles and (joint_title or ask_participant or row.get("subject_scope") == "shared") and row["source_type"] == "live":
            if not any(title in row["text_full"].casefold() for title in titles):
                return False
        matches = (anchors or user_terms).intersection(index.tokens[p])
        if matches and (specific_terms.intersection(matches) or matches == (anchors or user_terms)):
            return True
        sem = evidence_sims[p]
        if not np.isfinite(sem):
            return bool(matches and p in lexical)
        return p == revision_match or sem >= .50 or (sem >= .44 and row["topic_cluster"] == leading_topic)

    ranked = sorted(pool, key=order)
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
        elif not has_evidence(p):
            blocked[p] = "insufficient_evidence"
    passing = [p for p in ranked if p not in blocked]
    # "We both..." matches many otherwise unrelated memories. Prefer a concrete subject
    # when present, keeping semantic retrieval available when the wording is all new.
    joint = joint_recollection(latest_user)
    if joint:
        details = user_terms - _JOINT_CUES
        relevant = [p for p in passing if p == exchange or p in focused or details.intersection(index.tokens[p])]
        if relevant:
            for p in set(passing) - set(relevant):
                blocked[p] = "unrelated_participation"
            passing = relevant
    # Limit anecdotes to one focused subject. For an explicit time comparison,
    # both independently eligible versions of that subject form a single line.
    anecdotes = [p for p in passing if p in focused and (not values or any(
        value.search(index.rows[p]["text_full"]) for value in values))]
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

    def has_detail(p):
        return not values or any(value.search(index.rows[p]["text_full"]) for value in values)

    # A precise question can have more than one object. Keep both when each has
    # independent evidence, but avoid e.g. another weekly appointment or a word
    # game containing just one word of the actual place name.
    if len(passing) > 1 and anchors and re.search(r"几|哪|什么|多少|谁|何时|啥", latest_user):
        coverage = {p: anchors.intersection(index.tokens[p]) for p in passing
                    if index.rows[p]["source_type"] == "live" and has_detail(p)}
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

    paired = {}
    if ask_participant and not historical and not values:
        passing = _prefer_participants(index.rows, passing, latest_user)
    if period in ("both", "endpoints"):
        paired = _comparison_pairs(period, successors, [p for p in passing if has_detail(p)])
        joined = {old: new for new, old in paired.items()}
        passing = list(dict.fromkeys(joined.get(p, p) for p in passing))

    sources = {index.rows[p]["source_type"] for p in passing}
    chosen, output, lines, topics = [], [], [], set()
    source_counts = {"live": 0, "seed": 0}

    def build_memory(row, *, expand=False):
        memory = {k: row.get(k) for k in ("id", "source_type", "category", "text_full", "event_date",
                                          "event_year", "source_date", "created_at", "topic_cluster", "subject_scope")}
        memory["origin"] = recall_origin(db, row)
        if (not expand and not values and not historical and memory["origin"] in ("user", "user_quote", "shared")
                and (impression := faded_text(row, usage=usage(row), now=now,
                                              matched_terms=specific_terms - _VAGUE_CUES, question=latest_user))):
            memory.update(text_full=impression, impression=True, event_date=None, event_year=None,
                          source_date="", created_at="")
        if row["superseded_by"] or row.get("historical"):
            memory["historical"] = True
            memory["text_full"] = HISTORY_LABEL + memory["text_full"]
        return memory

    def fits(line):
        return line and estimate_tokens_offline("\n".join([*lines, line]), scale) <= 350

    def take(p, *, assignment=False):
        row = index.rows[p]
        source = row["source_type"]
        if retry is not None and row["storage_id"] not in retry.outputs:
            blocked[p] = "retry_association_root"
            return False
        if not assignment and not has_detail(p):
            blocked[p] = "missing_requested_detail"
            return False
        if row["topic_cluster"] in topics:
            blocked[p] = "topic_limit"
            return False
        if len(sources) > 1 and source_counts[source] >= 2:
            blocked[p] = "source_limit"
            return False
        memory = build_memory(row, expand=p == followup)
        if p == followup:
            if not memory["origin"]:
                blocked[p] = "cooldown"
                return False
            scores[p]["via"] = "impression_followup"
        if (p in revisions and not historical and row["subject_scope"] == "user"
                and memory["origin"] in ("user", "user_quote") and not memory.get("impression")):
            memory["latest_revision"] = True
        if p in paired:
            memory["previous"] = build_memory(index.rows[paired[p]])
        line = recall_line(memory, now)
        if not fits(line):
            if p in paired:
                blocked[paired.pop(p)] = "memory_budget"
                del memory["previous"]
                line = recall_line(memory, now)
            if not fits(line):
                blocked[p] = "memory_budget"
                return False
        lines.append(line)
        topics.add(row["topic_cluster"])
        source_counts[source] += 1
        chosen.append(p)
        output.append(memory)
        blocked.pop(p, None)
        return True

    for p in passing:
        if p in chosen:
            continue
        if (take(p) and values and joint and not historical and output[-1]["origin"] == "shared"
                and len(chosen) < 3 and (pattern := partner_assignment(latest_user, output[-1]["text_full"]))
                and not pattern.search(output[-1]["text_full"])):
            # The user asked for a name AND a role. The second note must mention
            # the same name and requested assignment. A suggestion quoted from
            # the user keeps that origin and cannot establish mutual agreement.
            related = [q for q in passing if q not in chosen and index.rows[q]["source_type"] == "live"
                       and index.rows[q]["subject_scope"] == "shared" and pattern.search(index.rows[q]["text_full"])
                       and recall_origin(db, index.rows[q]) in ("shared", "user")]
            if len(related) == 1 and take(related[0], assignment=True):
                scores[related[0]]["via"] = "assignment"
        if len(chosen) == 3:
            break
    root = next((p for p in passing if p in chosen or blocked.get(p) in
                 ("missing_requested_detail", "retry_association_root")), None)
    association_root = None
    if root is not None and not joint and len(chosen) < 3 and scores[root]["final_score"] >= .65:
        neighbors = []
        event_cues = {cue for cue in index.cues[root] if index.cue_frequency[cue] <= max(3, len(index.rows) // 100)}
        independent_terms = (specific_terms & anchors) - index.tokens[root]
        for p in index.neighbors(root):
            if p in chosen or blocked.get(p) not in (None, "below_threshold", "insufficient_evidence"):
                continue
            if index.rows[p].get("cue_policy") == "focused" or (titles and not has_evidence(p)):
                continue
            row = index.rows[p]
            if row["superseded_by"] or row.get("historical") or row["topic_cluster"] in topics:
                continue
            if not (event_cues.intersection(index.cues[p]) or independent_terms.intersection(index.tokens[p])):
                continue
            related = min(sims[p], evidence_sims[p]) >= .38 if np.isfinite(sims[p]) else bool(index.tokens[p].intersection(user_terms))
            if related:
                if p not in scores:
                    scores[p] = score(p)
                neighbors.append(p)
        for p in sorted(neighbors, key=order):
            if take(p):
                scores[p]["via"] = "association"
                association_root = root
                break
    diagnostics["missing_requested_detail"] = bool(values and not chosen)
    hint_root = None
    if diagnostics["missing_requested_detail"] and not historical:
        for p in passing[:3]:
            row = index.rows[p]
            if (row["source_type"] != "live" or row.get("subject_scope") not in {"user", "third_party"}
                    or row["category"] == "inside_joke" or has_detail(p)):
                continue
            cues = _subject_cues(row["text_full"], specific_terms & index.tokens[p], evidence_text)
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
                hint_root = p
                break
    # The user graph can only narrow the already-safe, budgeted selections.
    # Filter before forming usage writes and retry receipts, treating a time
    # comparison as one selection with two independently verified source rows.
    flow = (settings or {}).get("recall_flow", DEFAULT_RECALL_FLOW)
    items = []
    for p, memory in zip(chosen, output):
        if p == revision_match:
            scores[p]["via"] = "revision"
        detail = {**scores[p], "text_full": memory["text_full"], "origin": memory["origin"],
                  "impression": memory.get("impression", False),
                  "subject_scope": memory["subject_scope"]}
        if p in paired:
            previous = memory["previous"]
            detail.update(previous_id=previous["id"], previous_origin=previous["origin"],
                          text_full=previous["text_full"] + "\n" + memory["text_full"])
        items.append(detail)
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
        diagnostics["missing_requested_detail"] = bool(values and not chosen)
    # A missing-detail hint must not reintroduce facts from a filtered source.
    if hint_root is not None and not apply_recall_flow(flow, [scores[hint_root]])[0]:
        hint_root = None
        for key in ("known_subject", "known_context", "earlier_context"):
            diagnostics.pop(key, None)
    diagnostics["selected"] = [items[i] for i in kept]
    diagnostics["candidates"] = [scores[p] for p in sorted(scores, key=order)]
    diagnostics["blocked"] = [{"id": index.rows[p]["id"], "source_type": index.rows[p]["source_type"], "reason": reason}
                               for p, reason in sorted(blocked.items()) if p in scores]
    injected = chosen + [paired[p] for p in chosen if p in paired]
    if capture is not None:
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
    return output, [index.rows[p] for p in injected]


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
                selected, source_rows = _rank(index, qvec, terms, latest_user, now, current_turn, period,
                                              low_mood, settings, token_scale, diagnostics, retry,
                                              evidence_text, evidence_vector, capture, self.repo.db, followup)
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
