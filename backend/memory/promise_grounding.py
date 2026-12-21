"""Check proposed commitments against the actual speakers before sleep writes anything."""
from __future__ import annotations

from datetime import datetime
import re
import unicodedata


# A receipt identifies an utterance, not what (if anything) its speaker agreed to.
_QUOTED = re.compile(r'“[^”]*”|「[^」]*」|‘[^’]*’|"[^"]*"')
_REPORTED = re.compile(r"^(?:如果|假如|假设|比如|举例|台词|假装|要是)|(?:他说|她说|你说过|原话是|跟我说)[:：]?")
_ACK = re.compile(r"(?:嗯哼|好[的吧]?|收到|谢谢你?|谢啦|听到[了啦]?|"
                  r"知道[了啦]?|辛苦了|我知道了|明白了|[呀啊啦呢哦噢哟嗯哎哈唔])+")
_ACCEPT = re.compile(r"(?:好[啊呀哇嘞]|行[啊呀]?|成[啊呀]?|可以[啊呀]?|没问题|我同意|"
                     r"(?:嗯+|好[的啊呀]?|行|那)?(?:那就|就)?(?:这么定|这样定|说定|说好|一言为定|成交)[了啦吧]?)"
                     r"(?:谢谢你?|谢啦|辛苦了)?")
_QUESTION = re.compile(r"[?？]|(?:吗|怎么样|好不好|行不行|要不要)[。!~\s]*$")
_PAST = re.compile(r"上(?:周|星期|个月)|昨[天晚日]|前天|去年|上次|上回|那天")
_WHEN = re.compile(r"今[晚夜天]|明[早晚天日年]|后天|周[末一二三四五六日天]|星期[一二三四五六日天]|下个?[月周礼]|"
                   r"下次|到时候|稍后|一会|过会|[\d一二三四五六七八九十两]{1,4}[点时号日月分]|[0-2]?\d:\d\d")
_REQUEST = re.compile(r"提醒我|叫醒我|(?:你|请|帮我|给我|记得|麻烦).{0,12}(?:提醒|叫醒|喊我|叫我|"
                      r"问我|问问我|陪我|来找我|给我发|通知我)")
_JOINT = re.compile(r"咱俩|咱们|我们|你和我|我和你|你跟我|我跟你|我俩|一起|一块|陪[你我]|帮[你我]")
_PARTICIPATION = re.compile(r"一起|一块|陪[你我]|(?:我们|咱们|咱俩)去")
_OTHER = re.compile(r"(?:[你我](?:要|会|打算|准备)?|^)(?:和|与|跟|陪|带)(?!我|你|咱)[\u3400-\u9fff]")
_COMMIT = re.compile(r"约好|约定|说好|说定|商量好|定好|就这[么样]定|一言为定|答应|你同意|你让我|我承诺")
_FUTURE = re.compile(r"明[早晚天日年]|后天|下(?:次|个?[月周礼])|到时候|我会|届时")
_ACTION = re.compile(r"陪你|提醒你|来找你|叫醒你|给你发|一起|一块")
_REMINDER = re.compile(r"提醒|叫醒|通知你")
_REMINDER_OFFER = re.compile(r"提醒你|叫醒你|通知你")
_NO = re.compile(r"算了|改天再说|到时候?再说|再说吧|再看看|再考虑|不一定|不约|不行|不必|不用|不需要|没法|(?<!能)不能|"
                 r"不想(?:再|你|聊|要|被|让你|了|[，。!！]|$)|不要|先别|(?<!特)别(?!忘|急|人|的)|"
                 r"取消|作废|(?:没[有]?|不曾|不是)(?:答应|同意|约好|让你|叫你|要你|说过?要)|拒绝")
_CANCEL = re.compile(r"取消.{0,16}(?:提醒|约定|安排)|(?:提醒|约定|安排).{0,12}(?:取消|作废)|提醒不用了|"
                     r"(?:不必|不用|不需要|不要|(?<!特)别(?!忘)).{0,8}(?:提醒|再问|问我|叫我|来找我|陪我)")
_RESCHEDULE = re.compile(r"(?:(?:提醒|叫醒)(?:的?时间)?|^)(?:改到|改成|改为|推迟到|提前到)")
_PERSONAL_ALARM = re.compile(r"(?:手机|手表|闹钟|日历|备忘录)(?:里|上|中|内|的)|我自己(?:给自己)?设|"
                             r"^(?:他|她|同事|朋友|妈妈|爸爸)|^(?!我|你).{1,12}把")
_HOUR = re.compile(r"(?<!\d)([0-9]{1,2}|[一二两三四五六七八九十]{1,3})(?:点|时|:\d\d)")
_KEEP = re.compile(r"(?:别|不(?:要|必|用|需要)?|没(?:有|说过?|想)?|无需)(?:再|去|给我|帮我)?取消|"
                   r"提醒.{0,12}(?:保留|留着|照旧)|还没|尚未|未完成")
_GENERIC_CANCEL = re.compile(r"(?:算了吧?)?(?:刚才|之前|那个|这个|这次|刚才的|之前的|明天|今天)?"
                             r"(?:(?:不用|别|不要|不必)(?:再|你)?提醒我?|取消(?:刚才的|之前的)?提醒|提醒取消)[了吧啦啊]?")
_COMPLETED = re.compile(r"已经.{1,10}了|(?:过|好|完|完成|搞定|结束|解决|办妥)了")
_TOPIC_NOISE = re.compile(r"提醒|叫醒|记得|别忘了?|不要|不用|不需要|取消|安排|已经|明天|今天|中午|晚上|那次|这次|"
                          r"早上|下午|一起|我们|咱们|陪我|陪你|帮我|帮你|再来|一下|[你我他她了的吧啊]")


def _compact(text):
    return re.sub(r"[\W_]+", "", text)


def _clauses(text):
    # A question mark carries evidence even when the other punctuation is discarded.
    return (part.strip() for part in re.split(r"[,，。!！;；\n]|(?<=[?？])", text) if part.strip())


def _other_party(text):
    # “我明天和朋友” and “明天我和朋友” have the same participants.
    return _OTHER.search(_WHEN.sub("", text))


def _yes(text):
    return not _QUESTION.search(text) and bool(_ACCEPT.fullmatch(_compact(text)))


def _acknowledgement(text):
    return not text or bool(_ACK.fullmatch(_compact(text))) or _yes(text)


def _topics(text):
    # Do not match two different reminders just because both say "明天提醒我".
    chunks = re.findall(r"\w+", _TOPIC_NOISE.sub(" ", _WHEN.sub(" ", text.casefold())))
    return {chunk[i:i+2] for chunk in chunks for i in range(len(chunk) - 1)}


def _promise_topics(content):
    # An extractor may append a scope note such as “（只提醒寄画，不提醒取件）”.
    # An excluded errand must not authorize, cancel or rename the actual reminder.
    main = re.sub(r"[（(][^()（）]*(?:不|别|无需)(?:再|要|用|必)?提醒[^()（）]*[)）]", " ", content)
    main = re.sub(r"[，,；;、](?:不|别|无需)(?:再|要|用|必)?提醒[^，,；;。！？]*", " ", main)
    return _topics(main)


def _reschedule(clause, *, accepted_offer=False):
    change = _RESCHEDULE.search(clause)
    return (change and _REMINDER.search(clause) and _WHEN.search(clause, change.end())
            and not (_NO.search(clause) or (not accepted_offer and _QUESTION.search(clause))
                     or _PERSONAL_ALARM.search(clause) or _other_party(clause)))


def _hour_matches(clause, hour):
    """Reject a conflicting explicit hour. Leave approximate times to the extractor."""
    matches = list(_HOUR.finditer(clause))
    if not matches:
        return "中午" not in clause or 11 <= hour <= 13
    if len(matches) != 1:
        return True
    match = matches[0]
    value = match[1].replace("两", "二")
    if value.isdigit():
        stated = int(value)
    else:
        digits = "零一二三四五六七八九"
        tens, ten, units = value.partition("十")
        if not ten:
            stated = digits.find(value)
        else:
            stated = digits.find(tens or "一") * 10 + digits.find(units or "零")
    if not 0 <= stated <= 23:
        return False
    prefix = clause[:match.start()]
    if 1 <= stated <= 11:
        if re.search(r"晚|下午|傍晚", prefix):
            return hour == stated + 12
        if not re.search(r"早|上午|凌晨", prefix):
            return hour in (stated, stated + 12)
    if stated == 12 and re.search(r"晚|凌晨|半夜", prefix):
        return hour == 0
    return hour == stated


def _action_matches(text, terms, action):
    # “提醒我做甲，我还要做乙” only covers 甲. Also allow “甲的事，记得提醒我”。
    previous = set()
    for part in _clauses(text):
        words = _topics(part)
        if action(part) and terms & (words or previous):
            return True
        previous = words
    return False


def _withdrawal_matches(clause, terms):
    words = _topics(clause)
    if not words & terms:
        return False
    if _REMINDER.search(clause) and _CANCEL.search(clause):
        # “钢琴比赛报名表” and “唱歌比赛报名表” share a suffix, but neither names the other.
        return words <= terms or terms <= words
    return True


def _evidence(text, content, reply):
    """Keep a replacement request separate from a cancellation in the same utterance."""
    if _QUESTION.search(text):
        request = _REQUEST.search(text) and re.search(r"麻烦|请|可以|能不能|能否", text)
        invitation = _PARTICIPATION.search(text) and _yes(reply)
        if not (request or invitation):
            return ""
    if _PAST.search(text) and not _FUTURE.search(text):
        return ""
    if not _NO.search(text):
        return text
    terms = _promise_topics(content)
    for clause in reversed(list(_clauses(text))):
        if _topics(clause) & terms:
            if (_REQUEST.search(clause) and not _NO.search(clause)) or _reschedule(clause):
                return clause
            break
    return ""


def _binding(text, shared=False):
    """Apply the agreement gate to a claim, not to a recollection of making a suggestion."""
    if not shared and _other_party(text):
        return False
    if re.search(r"(?:还没|没有|并未|尚未|没|不算)(?:有|和我)?(?:约好|约定|答应|说好|同意)", text):
        return False
    if _COMMIT.search(text) and (shared or _JOINT.search(text) or
            re.search(r"你(?:让我|同意|答应)|我(?:答应|承诺)|^(?:约好|说好|约定)", text)):
        return True
    if re.search(r"建议|提议|想过|问你|要不要|打算|还没定|取消|撤回|不用|不必", text):
        return False
    # Extractors often replace “明晚” with a calendar date in the afterglow.
    if re.search(r"\d{4}-\d\d-\d\d[^。！？；]{0,12}(?:提醒你|叫醒你)", text):
        return not re.search(r"提醒过|已(?:经)?提醒|叫醒了", text)
    return bool(_FUTURE.search(text) and _ACTION.search(text))


class PromiseGrounding:
    def __init__(self, turns, known):
        self.users = {}
        self.previous = {}
        self.reply = {}
        self.known = known
        previous = ""
        last_user = None
        for mid, role, text in turns:
            text = unicodedata.normalize("NFKC", _QUOTED.sub("", text)).strip()
            text = re.sub(r"(?:不要|别)忘记?了?", "记得", text)
            if role == "user":
                last_user = mid
                if _compact(text) and not _REPORTED.search(text):
                    self.users[mid] = text
                    self.previous[mid] = previous
                previous = ""
            else:
                if last_user is not None:
                    self.reply[last_user] = text
                    last_user = None
                previous = text

    def _accepted(self, mid, line, content):
        """A future time alone is evidence for an event, never for a joint decision."""
        # Accepting a reminder about an outing does not add the speaker to the outing.
        acceptance = _yes(line)
        basis = self.previous[mid] if acceptance else line
        joining = _PARTICIPATION.search(content) and not _other_party(content)
        if joining and (not _PARTICIPATION.search(basis) or _other_party(basis)):
            return False
        terms = _promise_topics(content)
        if "叫醒" in content and not terms and "叫醒我" in line:
            return True
        if not terms & _topics(basis):
            return False
        if acceptance:
            action = _REMINDER_OFFER if _REMINDER.search(content) else _ACTION
            return not _NO.search(basis) and _action_matches(basis, terms, action.search)
        if not joining and (_REQUEST.search(line) or _reschedule(line)):
            return _action_matches(line, terms, lambda part: _REQUEST.search(part) or _reschedule(part))
        answer = self.reply.get(mid, "")
        if _other_party(line) or _NO.search(answer):
            return False
        return bool(_COMMIT.search(line) or (_JOINT.search(line) and _yes(answer)))

    def _withdrawn(self, mid, content):
        later = False
        previous = None
        terms = _promise_topics(content)
        for key, line in self.users.items():
            if later and _NO.search(line):
                if any(_NO.search(part) and not (_KEEP.search(part) or _QUESTION.search(part))
                       and _withdrawal_matches(part, terms) for part in _clauses(line)):
                    return True
                short = _compact(line)
                indirect = _GENERIC_CANCEL.fullmatch(short) or short in {"算了", "算了吧", "还是算了", "不用了"}
                if previous == mid and indirect and not _QUESTION.search(line):
                    last_reply = self.previous[key]
                    if _acknowledgement(last_reply) or _topics(last_reply) & terms:
                        return True
            later = later or key == mid
            previous = key
        return False

    def _supports(self, mid, content, kind=None):
        """All outputs use the same user evidence and withdrawal checks."""
        line = _evidence(self.users.get(mid, ""), content, self.reply.get(mid, ""))
        if not line or self._withdrawn(mid, content):
            return False
        if self._accepted(mid, line, content):
            return True
        # A date can establish the user's event, never permission to remind them.
        if not kind or _acknowledgement(line) or _binding(content) or _REMINDER.search(content):
            return False
        if _JOINT.search(content) and not _other_party(content):
            return False
        # A person's concern or real appointment needs no reciprocal promise.
        care = kind == "care_followup" and not re.search(r"通知|约定|说好|约好", content)
        return care or bool(_WHEN.search(line) and _topics(line) & _topics(content))

    def source(self, cited, content, kind):
        """Old extractors may omit the ID. Only infer it for one unambiguous user source."""
        ids = self.users if cited is None else (cited,)
        matches = [mid for mid in ids if mid in self.known and self._supports(mid, content, kind)]
        return matches[0] if len(matches) == 1 else None

    def matches_schedule(self, mid, content, trigger, now):
        """Check the time against the authorized clause, including an accepted offer."""
        if not _REMINDER.search(content):
            return True
        user = self.users[mid]
        accepted = _yes(user)
        basis = self.previous[mid] if accepted else user
        terms = _promise_topics(content)
        for part in _clauses(basis):
            moving = _reschedule(part, accepted_offer=accepted)
            if not moving and not (_REMINDER_OFFER if accepted else _REQUEST).search(part):
                continue
            words = _topics(part)
            if terms and words and not terms & words:
                continue
            if not (terms <= words or words <= terms):
                # Two different tasks can share a suffix such as “比赛报名表”.
                return False
            if moving and (trigger <= now or not terms <= words):
                return False
            if not _hour_matches(part, trigger.astimezone(now.tzinfo).hour):
                return False
        return True

    def supports(self, text, citations=None, *, shared=False):
        ids = self.users if citations is None else citations
        for sentence in re.split(r"[。！？!?\n]", text):
            if _binding(sentence, shared) and not any(self._supports(mid, sentence) for mid in ids):
                return False
        return True

    def bridge(self, text):
        return "".join(part for part in re.split(r"(?<=[。！？!?\n])", text) if self.supports(part)).strip()

    def unresolved_offer(self):
        """A minimal receipt can be mistaken for assent by the next day's reader.

        Only annotate a single, adjacent offer. Do not reinterpret a real request,
        multiple offers, a later acceptance or a withdrawal as an uncertain plan.
        """
        offer = False
        for mid, text in self.users.items():
            previous = self.previous[mid]
            if re.search(r"提醒|叫醒|通知我", text):
                return False
            if _REMINDER_OFFER.search(previous) and _QUESTION.search(previous):
                if offer or _REPORTED.search(previous) or not _ACK.fullmatch(_compact(text)) or _yes(text):
                    return False
                offer = True
            elif offer and (_yes(text) or _NO.search(text) or _COMMIT.search(text)):
                return False
        return offer

    def rescheduled(self, active, incoming):
        """Retire one old trigger only alongside a grounded replacement for the same reminder."""
        def scheduled(p):
            return p["promise_type"] == "scheduled_event" and _REMINDER.search(p["content"])

        retired = set()
        current = [p for p in active if scheduled(p)]
        # The extractor can return rows in any order. Replay the actual user turns.
        for mid, text in self.users.items():
            additions = [p for p in incoming if p["source_msg_id"] == mid and scheduled(p)]
            if not additions:
                continue
            accepted = _yes(text)
            for clause in _clauses(self.previous[mid] if accepted else text):
                if not _reschedule(clause, accepted_offer=accepted):
                    continue
                terms = _topics(clause)
                changes = [p for p in additions if _promise_topics(p["content"]) & terms]
                if len(changes) != 1:
                    continue
                change = changes[0]
                task = _promise_topics(change["content"])
                old = [p for p in current if p["id"] not in retired and _promise_topics(p["content"]) == task]
                if len(old) != 1:
                    continue
                try:
                    previous = datetime.fromisoformat(old[0]["trigger_at"])
                except (TypeError, ValueError):
                    # A damaged legacy time should not abort the whole night's consolidation.
                    previous = None
                if previous != datetime.fromisoformat(change["trigger_at"]):
                    retired.add(old[0]["id"])
            current.extend(additions)
        return retired

    def resolved(self, active, proposed):
        """A model can miss a clear withdrawal. Never cancel a sibling by shared boilerplate."""
        result = set()
        if not active:
            return []
        topics = {p["id"]: _promise_topics(p["content"]) for p in active}
        previous = ""
        for mid, text in self.users.items():
            preceding = self.previous[mid]
            reference = previous if _acknowledgement(preceding) else preceding
            previous = text
            if mid not in self.known or _ACK.fullmatch(_compact(text)):
                continue
            for clause in _clauses(text):
                if _KEEP.search(clause) or _QUESTION.search(clause):
                    continue
                terms = _topics(clause)
                matches = {rid for rid, words in topics.items() if terms & words}
                if _CANCEL.search(clause):
                    if _GENERIC_CANCEL.fullmatch(_compact(clause)):
                        # "刚才的" refers to the adjacent request, even when it was never stored.
                        target = _topics(reference)
                        matches = {rid for rid, words in topics.items() if not reference or target & words}
                    else:
                        matches = {rid for rid in matches if _withdrawal_matches(clause, topics[rid])}
                    if len(matches) == 1:
                        result.update(matches)
                elif (_COMPLETED.search(clause) and not _NO.search(clause)
                      and not re.search(r"没|未|准备|打算|还要|将要", clause)):
                    result.update(matches.intersection(proposed))
        return sorted(result)
