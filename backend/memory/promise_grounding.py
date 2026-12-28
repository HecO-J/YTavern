"""Check proposed commitments against the actual speakers before sleep writes anything."""
from __future__ import annotations

from datetime import datetime, timedelta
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


_NUMBER = r"(?:[0-9]{1,3}|[一二两三四五六七八九]?十[一二三四五六七八九]?|零?[一二两三四五六七八九]|零)"
_QUARTERS = r"[一二两三123]"
_RELATIVE = (rf"(?:(?P<hours>{_NUMBER})个?(?:(?P<extra_half>半)小时|小时(?:(?P<after_half>半)|"
             rf"又?(?P<extra_minutes>{_NUMBER})分钟?)?)|半个?小时|(?P<minutes>{_NUMBER})分钟?|"
             rf"(?P<quarters>{_QUARTERS})刻钟?)(?:以|之)?后")
_CLOCK = (rf"(?:今天|今晚)?(?P<period>上午|下午|中午|晚上|凌晨|早上)?(?P<hour>{_NUMBER})"
          rf"(?::(?P<minute>\d\d)|[点时](?:(?P<half>半)|(?P<quarter>{_QUARTERS})刻|(?P<part>{_NUMBER})分?)?)")
_TIME = re.compile(rf"(?<![\d零一二两三四五六七八九十百])(?:{_RELATIVE}|{_CLOCK})")
_TIME_NUMERALS = r"[\d零一二两三四五六七八九十百千万几半]"
_OTHER_TIME = re.compile(
    r"明[日天早晚年晨]|后[天年]|次日|翌日|周[一二三四五六日天末]|星期|礼拜|[节年假][前后]|"
    r"(?:[下本这隔]|每隔?)个?(?:年|季|月|周|天|日|晚|工作日)|[年月][初中底末]|"
    rf"{_TIME_NUMERALS}+个?半?(?:年|季度?|月|周|日|号|天|工作日|分|秒|刻|点|时)|"
    r"\d+[-/.]\d+|\d+[hH]|钟头|小时|分钟|刻钟|上午|下午|中午|晚上|凌晨|早上|傍晚|清晨|半夜|"
    r"大概|大约|差不多|左右|前后|约莫|将近")
_TIME_SUFFIX = re.compile(
    rf"[\d刻半多点时分秒:]|钟?(?:以|之)?[前后]|左右|至|(?:钟?再?过|到|差|零|又){_TIME_NUMERALS}")
_DIRECT = re.compile(r"(?:请你?|麻烦你?|帮我|记得|到时|能不能|可以|在|过){0,4}"
                     r"(?P<action>提醒我|叫醒我|叫我|喊我|通知我)(?P<task>[^。！!？?；;，,\n]{0,100})[。！!？?]*")
_AGREEMENT = re.compile(r"(?:我们|咱们|咱俩)?(?:约好|说好|说定)了?,?(?:我们|咱们|咱俩)?一起[^,。!？?；;\n]{2,80}[。!]*")
_WORDING = re.compile(r"这句|这段话|(?:怎么|如何)(?:翻译|说|写|读|表达|措辞)|什么意思|翻译成")
_CALL_ACTION = re.compile(r"一下[吧啊呀哦]?$|起床|起来|出发|出门|开会|上课|下班|休息|睡觉|复习|"
                          r"吃饭|吃药|喝水|拿快递|取件|取快递|做饭|做作业|看书|交作业|写作业|"
                          r"跑步|买菜|回家|打电话|关灯|关火|开车|洗澡|去.+")


def _number(raw):
    if not raw:
        return 0
    if raw.isdigit():
        return int(raw)
    digits = "零一二三四五六七八九"
    tens, ten, units = raw.replace("两", "二").lstrip("零").partition("十")
    if not ten:
        return digits.find(tens)
    return digits.find(tens or "一") * 10 + digits.find(units or "零")


def reminder_time(text, sent):
    """Resolve one exact delay or local wall time within the next two hours."""
    matches = list(_TIME.finditer(text))
    if len(matches) != 1:
        return None
    match = matches[0]
    before, after = text[:match.start()], text[match.end():]
    # Never schedule just the suffix of a date, a range or an unsupported duration.
    if (_PAST.search(text) or _OTHER_TIME.search(before) or _OTHER_TIME.search(after)
            or before.endswith(("约", "差", "个半", "个", "百"))
            or re.search(r"[\d一二两三四五六七八九十][.到至~/-]$", before)
            or _TIME_SUFFIX.match(after)):
        return None
    if match["hour"]:
        hour = _number(match["hour"])
        minute = _number(match["minute"] or match["part"])
        if match["half"]:
            minute = 30
        elif match["quarter"]:
            minute = 15 * _number(match["quarter"])
        if not (0 <= hour < 24 and 0 <= minute < 60):
            return None
        if hour > 12 and match["period"] in ("上午", "早上", "凌晨"):
            return None
        if 1 <= hour < 12 and re.search("下午|晚上|今晚|中午", match[0]):
            hour += 12
        elif 1 <= hour < 12 and not match["period"] and sent.hour >= 12 and "点" in match[0]:
            hour += 12
        if ("今晚" in match[0] or match["period"] == "晚上") and hour < 18:
            return None
        trigger = sent.replace(hour=hour, minute=minute, second=0, microsecond=0)
    else:
        if match["hours"]:
            extra = 30 if match["extra_half"] or match["after_half"] else _number(match["extra_minutes"])
            if extra >= 60:
                return None
            delay = _number(match["hours"]) * 60 + extra
        elif match["quarters"]:
            delay = 15 * _number(match["quarters"])
        else:
            delay = _number(match["minutes"]) if match["minutes"] else 30
        trigger = sent + timedelta(minutes=delay)
    return trigger if sent < trigger <= sent + timedelta(hours=2) else None


def _direct_reminder(line):
    match = _DIRECT.fullmatch(_TIME.sub("", line, count=1).strip(","))
    if not match or _WORDING.search(line) or re.search(r"提醒我|叫醒我|叫我|通知我", match["task"]):
        return ""
    # Without a recognizable action, “叫我小王” may just be a form of address.
    if (match["action"] in {"叫我", "喊我"} and match["task"]
            and not _CALL_ACTION.match(match["task"])):
        return ""
    action = "叫醒" if match["action"] == "叫醒我" else "提醒"
    return action + "你" + match["task"]


def near_term_request(mid, text, reply, sent):
    """Only a direct, unquoted command qualifies. Leave ambiguous turns to consolidation."""
    if len(text) > 180 or _QUOTED.search(text) or _REPORTED.search(text) or _PERSONAL_ALARM.search(text):
        return None
    line = re.sub(r"[ \t]+", "", unicodedata.normalize("NFKC", text))
    if _WORDING.search(line):
        return None
    if re.search(r"(?:不能|没法|无法|不会|不支持|做不到|不可以|拒绝|不方便|没办法|不行|办不到|没有)"
                 r".{0,16}(?:提醒|叫醒|叫你|通知|设置|定时|闹钟)|(?:提醒|闹钟).{0,10}(?:不了|做不到|不支持|设不了)"
                 r"|(?:无法|没法|不能|没办法)做到|做不到|办不到"
                 r"|^(?:抱歉|对不起)?[,， ]*我?(?:不行|没办法|拒绝)[。！!，, ]*$", reply):
        return None
    trigger = reminder_time(line, sent)
    if not trigger or _NO.search(line) or re.search(r"明天|后天|每[天周]|如果|假如|举例|比如|假设|可能|大概|左右", line):
        return None
    content = _direct_reminder(line)
    if not content and not (_NO.search(reply) or _QUESTION.search(line)):
        agreement = _TIME.sub("", line).strip(",")
        if _AGREEMENT.fullmatch(agreement):
            content = agreement
    if not content:
        return None
    grounding = PromiseGrounding([(mid, "user", line), ("", "assistant", reply)], {mid})
    if (grounding.source(mid, content, "scheduled_event") == mid
            and grounding.matches_schedule(mid, content, trigger, sent)):
        return content, trigger
    return None


def _compact(text):
    return re.sub(r"[\W_]+", "", text)


def reminder_task(text):
    """Keep the entire action and object together, including distinguishing modifiers."""
    task = _compact(_TIME.sub("", unicodedata.normalize("NFKC", text)))
    task = re.sub(r"^(?:今天|明天|到时)?(?:再)?(?:提醒|通知|叫|喊)[你我]?", "", task)
    task = re.sub(r"的?提醒$", "", task)
    return re.sub(r"^去(?=..)", "", task)


def completed_task(line, content):
    task = reminder_task(content)
    if len(task) < 2:
        return False
    verb, obj = re.escape(task[0]), re.escape(task[1:])
    # Bind the completion marker to the target predicate, never to another clause.
    return bool(re.fullmatch(
        rf"我?(?:已(?:经)?{verb}{obj}[了啦]|(?:已(?:经)?)?(?:去?{verb}(?:完|到|过|好){obj}[了啦]|"
        rf"{verb}{obj}(?:搞定了|完成了)|{verb}了{obj}|把?{obj}(?:已经)?{verb}(?:完|到|过|好)?[了啦]))",
        _compact(line)))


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
    stated = _number(match[1])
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
        return terms <= words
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
        if not acceptance and _TIME.search(line) and content == _direct_reminder(line):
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
        if not accepted and _TIME.search(user) and content == _direct_reminder(user):
            return _hour_matches(user, trigger.astimezone(now.tzinfo).hour)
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
                    candidates = matches.intersection(proposed)
                    result.update(p["id"] for p in active if p["id"] in candidates
                                  and (not _REMINDER.search(p["content"]) or completed_task(clause, p["content"])))
        return sorted(result)
