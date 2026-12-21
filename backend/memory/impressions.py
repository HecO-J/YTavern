"""Conservative, extractive impressions for unprompted recall of minor past events."""
from __future__ import annotations

from math import isfinite
import re

from backend.prompt.living_memory import parse_time


# Preserve the whole statement if its opening could be misleading by itself.
_DEPENDENT = re.compile(
    r"如果|要是|假如|本来|以为|据说|听说|听人|似乎|好像|可能|或许|猜|打算|准备|希望|想要|"
    r"不是|没去|没能|并没|说错|记错|搞错|弄错|误会|改口|口误|更正|其实|原来|只好|可惜|取消|退了|"
    r"但是|然而|不过|反而|结果|却|后来|相反|澄清|约好|约定|答应|承诺|提醒|不能|别再|"
    r"过敏|用药|禁忌|隐私|秘密|密码|忌口|不许|不要|拒绝|不愿|难受|讨厌|还没|从没|从不|梦见|虚构|假装|"
    r"没[买看做拍吃去]成|没来得及|没[有赶]去|骗我|做梦|个梦|梦里|前提|开玩笑|要看天气|并非|打趣|瞎编|传言|能不能|"
    r"才发现|发现没|根本不|想象|设想|要不是|本想|未能|没赶上|放弃|作废|才知道|改成|变卦|说反|说着玩")
_REQUEST = re.compile(r"记得|想起来|回忆|上次|当时|那次|那回|那天|到底|具体|细节|怎么|什么|多少|哪[天个里位家]|谁")
_DATE = re.compile(r"^([你我]?)(?:\d{4}-\d\d-\d\d|(?:\d{4}年)?(?:0?[1-9]|1[0-2])月(?:0?[1-9]|[12]\d|3[01])[日号])"
                   r"(?:星期[一二三四五六日天]|周[一二三四五六日天])?(?:凌晨|早上|上午|中午|下午|傍晚|晚上|晚)?[，, ]*")
_REPORT = re.compile(r"^(?:你(?:跟我说|告诉我|说起|说过|说|提到)|我听你说)[，, ]*(?=你)")
_OPENING = re.compile(r"^((?:我们|你|我)[^。！？!?；;，,：:“”‘’「」\n\d]{6,32})([。，；,;])")
_UNSAFE = re.compile(r"没有|[不未]|之前|之后|以后|当时|当天|今天|昨天|明天|前天|上周|下周|每周|星期|"
                     r"周[一二三四五六日天]|[上下每前去今明一二三四五六七八九十]+[年月日]|[《》]|时候|"
                     r"要去|想去|想买|要买|正要|还要|如果|等到|会去|计划|预计|才去|想做|要做|将要|那天要|打算")
_DONE = re.compile(r"(?:[拍吃画喝买看捡做写读收逛搭摘带去]|捡到|看到|收到|遇到)[了过].+|"
                   r"(?:已经|终于).{1,8}(?:好|完|成|到|掉|回来了?)了$")
_ACTIVITY = re.compile(r"^(?:你|我|我们)(?:去|到|在).{1,10}(?:[拍看画吃读游逛赏].{1,10}|跑步|散步|散心|骑车|打球)$")


def extract_impression(text):
    """Keep a self-contained event verbatim. Reject uncertain, incomplete or dependent clauses."""
    if _DEPENDENT.search(text):
        return ""
    # The reporter and a calendar prefix may occur in either order. Strip just these
    # two annotations, never an arbitrary substring or somebody else's attribution.
    clean = _REPORT.sub("", text)
    dated = _DATE.match(clean)
    body = _REPORT.sub("", _DATE.sub(r"\1", clean))
    match = _OPENING.match(body)
    if not match or len(body) - match.end() < 8:
        return ""
    first, punctuation = match.groups()
    if _UNSAFE.search(first):
        return ""
    if punctuation != "。":
        if first.endswith(("的", "时", "后", "前", "就", "和", "在", "要", "想", "过")):
            return ""
        if not (_DONE.search(first) or dated and _ACTIVITY.fullmatch(first)):
            return ""
    return first + "。"


def faded_text(row, *, usage, now, matched_terms, question):
    """Recover detail on deliberate recall. Retain the stored fact and its original citations."""
    short = row.get("text_fuzzy")
    if (not short or row.get("source_type") != "live" or row.get("user_locked") or row.get("superseded_by")
            or row.get("category") != "one_off_event" or row.get("durability") != "temporary_state"
            or row.get("importance", 5) > 3 or row.get("subject_scope") not in {"shared", "user"}
            or _REQUEST.search(question)):
        return ""
    full = row["text_full"]
    if short != extract_impression(full):
        return ""
    source = parse_time(row.get("source_date"), now)
    event = parse_time(row.get("event_date"), now)
    if not source or (row.get("event_date") and not event) or (row.get("event_year") or 0) > now.year:
        return ""
    days = (now.date() - max(source, event or source).date()).days
    stability = usage.get("stability_days", 30)
    if (not isfinite(stability) or stability <= 0 or
            days < max(45, stability * (1 + row["importance"] * .4))):
        return ""
    if any(t in full.casefold() and t not in short.casefold() for t in matched_terms if len(t) >= 2):
        return ""
    return short
