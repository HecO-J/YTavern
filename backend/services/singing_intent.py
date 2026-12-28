"""Classify the current request using only user speech and confirmed playback."""
from __future__ import annotations

import re
from dataclasses import dataclass, field


PASSIVE_SONG_GUARD = "这轮不演唱，照常聊。不要承诺播放或输出演唱标签。"


DECLINE = re.compile(
    r"(?:别|不要|不想|不必|不用|停止|不许|拒绝|先不|不准|禁止|不再|不爱|讨厌).{0,6}(?:唱|哼|听|放歌|点歌|音乐)"
    r"|(?:没(?:有)?|不是|并非|哪有|从没).{0,4}(?:让|叫|说|要|请|想).{0,6}(?:唱|听|哼|放歌)"
    r"|(?:不|没)(?:太|怎么|再)?(?:想|愿意)?(?:再)?(?:唱|听|哼|放歌)"
    r"|不(?:唱|哼|听歌|放歌)了|不想听|不爱听|不喜欢.{0,5}(?:唱|哼)|别放了|停一下|停下|别出声|闭嘴|不用了|算了"
    r"|\b(?:do not|don't|stop) sing(?:ing)?\b", re.I,
)
_SHORT = re.compile(r"清唱|无伴奏|不要伴奏|别[放加]伴奏|副歌|主歌|[一二三四两几这那上下]句|[一小]小?段|片段|短一点|短点")
_QUIET = re.compile(r"安静|别[再多]?[说聊]|不[要用]再?[说聊]|不[要用]再?[问追]|别问|不用回应|别打扰|静一静|睡前|睡觉|睡着|要睡|入睡|哄.{0,3}睡|晚安")
_SENSITIVE = re.compile(
    r"难过|难受|不开心|不高兴|伤心|失落|失眠|低落|孤独|崩溃|焦虑|抑郁|失恋|压力|烦|痛苦|去世|哭|累|没心情|不舒服|生病"
    r"|专心|专注|开会|上课|想静静|静一会|只想聊|先听我说|别吵|吵死|不打扰|休息|困了"
)
_INVITE = re.compile(
    r"(?:给我|请你?|想听你|能不能|可以|你能|帮我|能(?:否|不能|再|先|给|帮|为)?).{0,6}(?:唱|哼)(?!过|了|的|得|完)"
    r"|(?:^|[，,。！？!?\s])(?:唱|哼|清唱|点歌(?!单|台)|放歌|演唱|(?:再|重新)?(?:来|整)一?[首曲])"
    r"|(?:再|重新|改|接着|继续|只|就)(?:清唱|唱|哼)(?!过|了|的|得)"
    r"|(?:唱|哼)一?段|(?:唱|哼|来|整|点|想听|再听)一?[首曲](?!过|了)"
    r"|(?:唱|哼)[个两几一二三四]句|想听(?:首歌|歌)|嗓子.{0,6}露一手"
    r"|^(?:please |can you |could you |would you )?sing\b", re.I,
)
_DISCUSSION = re.compile(
    r"(?:昨天|刚才|之前|以前|上次|刚刚|曾经).{0,8}(?:唱|哼|听)(?:过|了)"
    r"|(?:唱|哼|点)(?:哪些|哪几|多少)(?:首)?(?:歌|曲)?"
    r"|你会唱.{0,24}(?:吗|么|[?？])|唱(?:的|得|法|腔|功|片|歌技巧)|唱过|唱了|听过|唱完了|好会唱"
    r"|唱歌.{0,5}(?:好听|真好|怎么|为什么|好玩|开心|有趣)|(?:听|唱)歌(?:时|的|会|让|能|真)"
    r"|(?:歌词|歌名|曲名|副歌).{0,12}(?:什么|怎么|是哪|意思|含义|谁|解释|翻译|分析|发我)"
    r"|(?:发|写|念|聊聊|说说|分析|翻译|解释|看|查|找|问).{0,12}歌词|谁唱|好听吗|怎么唱|教我唱"
    r"|听我唱|(?<![给帮])我(?:来|想|再|也?会|给你)唱|我唱给你|要不要听我"
    r"|(?:想听|再听)(?:你|你来)?(?:聊|讲|说|谈|解释|分析|评论|评价)|(?:唱|哼).{0,32}(?:时(?:候)?(?:在|你|会|是)|谁|哪年|什么|为什么)"
    r"|(?:喜欢|听说|听见|听到|有人说|听你|觉得).{0,12}(?:唱|哼).{0,24}(?:好听|真棒|开心|喜欢)"
    r"|(?:来|整|讲|写|说)(?:一?[首段个])?(?:诗|笑话|故事|相声|代码|段子)"
)
_NAMED_INVITE = re.compile(
    r"(?:^|[，,。！？!?\s])(?:我|你|今天|现在|想|还|再|请|可以|能不能|帮我|给我){0,5}"
    r"(?:想听|再听|听听|点|来|唱|放|播|哼)(?:一?[首曲段])?\s*《?♪》?"
    r"(?:的|副歌|主歌|清唱版|给我听|吧|呀|啊|呗|好吗|可以吗|行吗|好不好|嘛|吗|呢|[，,。！!?？~～\s])*$"
)
_MUSIC = re.compile(r"旋律|音乐|节奏|哼歌|唱歌|歌声|曲子|音符|舞曲")
_POSITIVE = re.compile(r"开心|高兴|好心情|心情(?:真好|很好|超好|不错|特别好)|好快乐|好欢快|好轻松|太棒|庆祝|好兴奋")
_PREFERENCE = re.compile(
    r"(?:我|本人)(?:也|最|很|特别|真的|一直|不再|再也|尤其|还是|更|比较){0,3}"
    r"(?P<verb>不喜欢|不想听|不爱听|讨厌|喜欢|爱听)|(?:以后|今后|下次)(?P<ban>别再?|不要再?)(?:给我)?(?:放|唱|哼|播|听)"
)
_AGAIN = re.compile(r"上(?:次|回|一首)|刚刚|刚才|刚唱|那首|这首|刚那|那两句|再[来唱听]一遍|接着唱|继续唱")
_REPLAY = re.compile(r"再唱一[遍次]|重新唱|继续唱|接着唱|就刚才那(?:两句|首)|再来刚才那(?:段|首)")
_WRAP = "《》「」『』“”\"'!?？！。，,、~～ "


def positive_request(text: str) -> str:
    """Only a direct correction can override a refusal, never a descriptive trailing clause."""
    if not DECLINE.search(text):
        return text.strip()
    correction = re.search(r"(?:别|不要|不用|不想).{0,4}(?:唱|放|听)(?:整首|全曲|完整版|全部|全首|完整的)(.*)", text)
    if correction and _SHORT.search(correction[1]) and not DECLINE.search(correction[1]):
        return "唱" + correction[1].lstrip("了啊吧，,。 ").replace("唱的", "")
    return ""


def is_singing_request(text: str, names: list[str]) -> bool:
    text = positive_request(text)
    if not text:
        return False
    if (_REPLAY.search(text) or re.fullmatch(r"再[来听]一遍[！!。~～吧呀…]*", text)):
        return True
    if _DISCUSSION.search(text) or re.fullmatch(r"哼[！!。~～…]*", text):
        return False
    if any(text.strip(_WRAP).casefold() == name.casefold() for name in names):
        return True
    if _INVITE.search(text):
        return True
    if _AGAIN.search(text) and re.search(r"想听|再听|再来|再唱|来一遍", text):
        return True
    # A title in a compliment or a story is not an instruction to play it.
    if "《" in text:
        return bool(_NAMED_INVITE.search(re.sub(r"《[^》]+》", "♪", text)))
    folded = text.casefold()
    return any(len(name) >= 2 and name.casefold() in folded
               and _NAMED_INVITE.search(folded.replace(name.casefold(), "♪")) for name in names)


def intent_label(text: str, spontaneous: bool) -> str:
    if spontaneous:
        return "spontaneous"
    if not text.strip():
        return "manual"
    return "quiet" if _QUIET.search(text) else "chat"


def named_songs(text: str, names: dict[str, list[str]]) -> list[str]:
    """Prefer specific names when one title is a prefix of another."""
    folded = text.casefold()
    matches = [(sid, name.casefold()) for sid, aliases in names.items() for name in aliases
               if (len(name) > 1 or f"《{name}》" in text) and name.casefold() in folded]
    return list(dict.fromkeys(sid for sid, name in matches
                              if not any(name != other and name in other for _, other in matches)))


def stated_preferences(history: list[str], names: dict[str, list[str]]) -> dict[str, bool]:
    """Do not infer tastes from a skip, a request, or what the assistant said."""
    choices = {}
    for line in history:
        for clause in re.split(r"[，,。！!?？；;\n]|但(?:是)?|不过", line):
            match = _PREFERENCE.search(clause)
            if not match or re.search(r"说|以为|假如|如果|觉得我", clause[:match.start()]) or "吗" in clause:
                continue
            for sid in named_songs(clause[match.end():], names):
                choices[sid] = match["verb"] in ("喜欢", "爱听") and "不再" not in match[0]
    return choices


def song_tags(song):
    tags = set()
    for key in ("mood", "scene", "style", "genre", "language", "tags"):
        values = song.get(key)
        if isinstance(values, str):
            values = re.split(r"[,，/、;；|]", values)
        if isinstance(values, (list, tuple)):
            tags.update(v.strip().casefold() for v in values if isinstance(v, str) and 2 <= len(v.strip()) <= 32)
    return tags


_AVOID = re.compile(r"(?:避开|不要|(?<!特)别|不想听)(?:再)?(?:唱|听|放)?\s*([^，,。！？!?；;\n]+)")


def song_constraints(request, tags):
    """Separate a local tag veto from a refusal to sing at all."""
    excluded = set()

    def constraint(match):
        parts = re.split(r"[、/]|或者|和|或", match[1].casefold())
        values = {re.sub(r"(?:风格)?(?:的?歌曲?|的)?[吧了]?$", "", part.strip()) for part in parts}
        known = values.intersection(tags)
        if known:
            excluded.update(known)
            return ""
        return match[0]

    positive = _AVOID.sub(constraint, request)
    return (positive.strip(" ，,。；;") if excluded else request), excluded


def confirmed_tastes(slots):
    # Only active user facts from the prompt snapshot. No draft, reflection or assistant inference.
    for slot in slots:
        if slot.get("status") != "active" or slot.get("slot_type") not in ("hard_fact", "long_term_trait"):
            continue
        text = slot["content"].strip()
        if text.startswith(("用户", "对方", "听众")):
            yield "我" + text[2:]
        elif slot.get("user_locked") and text.startswith("我"):
            yield text


def song_rank(song, turn):
    """Explicit scene > confirmed taste > spacing. Playback never becomes a taste claim."""
    sid = song["id"]
    tags = song_tags(song)
    positive = _AVOID.sub("", turn.request).casefold()
    requested = sum(tag in positive for tag in tags - turn.excluded_tags)
    taste = sum(1 if turn.tag_preferences[tag] else -1 for tag in tags if tag in turn.tag_preferences)
    spacing = sum(1 / (i + 1) for i, played in enumerate(turn.recent_plays) if played == sid)
    return (-requested, -int(turn.preferences.get(sid, False)), -taste, spacing)


def suitable_for_spontaneous(history: list[str], source: str) -> bool:
    if not history or source not in ("chat", "proactive"):
        return False
    if any(DECLINE.search(line) or _SENSITIVE.search(line) or _QUIET.search(line) for line in history[-4:]):
        return False
    for line in reversed(history):
        if re.search(r"(?:可以|允许).{0,4}(?:主动|自己).{0,3}(?:唱|哼)", line):
            break
        if re.search(r"(?:不要|别|禁止).{0,5}(?:主动|自己|突然|随便).{0,3}(?:唱|哼)", line):
            return False
    recent = history[-1]
    if _DISCUSSION.search(recent) or re.search(r"歌词|[？?]|别|不想|不要|不太|不喜欢|打住|没有.{0,4}(?:开心|快乐)", recent):
        return False
    return bool(_POSITIVE.search(recent) and (len(history) >= 6 or _MUSIC.search(recent)))


@dataclass
class SongTurn:
    """The prompt and the playback gate must use the same interpretation of this turn."""
    request: str = ""
    explicit: bool = False
    spontaneous: bool = False
    target_id: str = ""
    mode: str = ""
    reason: str = ""
    lyric: str = ""
    preferences: dict[str, bool] = field(default_factory=dict)
    previous: dict | None = None
    recent_plays: list[str] = field(default_factory=list)
    tag_preferences: dict[str, bool] = field(default_factory=dict)
    excluded_tags: set[str] = field(default_factory=set)

    @property
    def allowed(self) -> bool:
        return not self.reason and (self.explicit or self.spontaneous)


def interpret_request(turn: SongTurn, names: dict[str, list[str]]) -> None:
    text = positive_request(turn.request)
    if not text:
        turn.reason = "对方没有要求演唱或已拒绝，尊重对方的意思。"
        return
    turn.explicit = is_singing_request(text, [alias for aliases in names.values() for alias in aliases])
    if not turn.explicit:
        return
    quote = re.search(r"[“「‘\"']([^”」’\"']{3,100})[”」’\"']", text)
    if quote and re.search(r"句|歌词|那段|这段", text):
        turn.lyric = quote[1]
    titles = re.findall(r"《([^》]+)》", turn.request)
    if titles:
        requested = {title.strip().casefold() for title in titles}
        available = {alias.casefold() for aliases in names.values() for alias in aliases}
        hits = [sid for sid, aliases in names.items()
                if any(alias.casefold() in requested for alias in aliases)]
        if not hits:
            turn.reason = "点的歌不在当前歌单里。坦白说这首暂时唱不了，别直接换歌。"
            return
        if requested - available:
            turn.reason = "只找到了部分点名的歌曲，先确认对方想听哪首，不要直接换歌。"
            return
    else:
        hits = named_songs(turn.request.replace(turn.lyric, "") if turn.lyric else turn.request, names)
    if len(hits) > 1:
        turn.reason = "曲目有歧义，先简短确认想听哪首。"
        return
    turn.target_id = hits[0] if hits else ""
    if _SHORT.search(text) or turn.lyric:
        turn.mode = "acapella"
    if "哼" in text:
        turn.mode = "hum"
    elif re.search(r"整首|全曲|完整(?:版|唱)|带伴奏", text):
        turn.mode = "full"
    repeat = _AGAIN.search(text) or _REPLAY.search(text) or (text != turn.request.strip() and turn.previous)
    if not turn.target_id and not turn.lyric and repeat:
        if not turn.previous or turn.previous["song_id"] not in names:
            turn.reason = "没有可确认的上一首歌曲，问清曲名，不要假装记得。"
            return
        turn.target_id = turn.previous["song_id"]
        turn.mode = turn.mode or turn.previous["mode"]
    elif not turn.target_id and not turn.lyric:
        # Unpunctuated ASR often produces a direct "唱一首<曲名>". Do not let the
        # model silently swap the name for the first available title.
        exact = re.fullmatch(
            r"(?:请你?|帮我|给我|能不能|我想听你)?(?:再)?(?:唱|清唱|放|哼)(?:一?首)?\s*"
            r"([\w ]{2,24}?)(?:吧|吗|呀|啊|呗)?[。!！?？]*", text)
        if exact and not re.search(
                r"歌|我|你|她|他|的|一|两|几|点|段|句|首|听|来|清唱|哄|好听|开心|快乐|轻松|温柔|随便|助眠|副歌|主歌",
                exact[1]):
            turn.reason = "没能在歌单里确认曲名，先问清楚，别换成别的歌。"
