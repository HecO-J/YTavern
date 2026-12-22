"""Render fixed profile and continuity text separately from per-turn observations."""
from __future__ import annotations

import re
import threading
from dataclasses import dataclass, field
from datetime import datetime

from backend.core.config_defaults import BRIDGE_SUMMARY_CHARS
from backend.prompt.preset_manager import estimate_tokens_offline

HISTORY_LABEL = "（过往经历，现状已更新）"


def local_now() -> datetime:
    return datetime.now().astimezone()


@dataclass
class LivingMemoryContext:
    now: datetime = field(default_factory=local_now)
    core_slots: list[dict] = field(default_factory=list)
    bridge_text: str = ""
    memories: list[dict] = field(default_factory=list)
    low_mood_guard: bool = False
    vision_summary: str = ""
    bgm_title: str = ""
    missing_requested_detail: bool = False
    known_subject: str = ""
    known_context: str = ""
    earlier_context: bool = False
    # Populated on every render, including each pass of the budget fitter.
    complete_recalls: list[dict] = field(default_factory=list, init=False, repr=False, compare=False)
    recalls_clipped: bool = field(default=False, init=False, repr=False, compare=False)

    def apply_retrieval(self, result):
        self.memories = result.memories
        self.low_mood_guard = result.low_mood_guard
        self.missing_requested_detail = result.diagnostics.get("missing_requested_detail", False)
        self.known_subject = result.diagnostics.get("known_subject", "")
        self.known_context = result.diagnostics.get("known_context", "")
        self.earlier_context = result.diagnostics.get("earlier_context", False)


@dataclass
class _Snapshot:
    day: str
    cursor: int
    revision: tuple[int, int]
    library_version: int
    slots: list[dict]
    bridge: str


class PromptSnapshots:
    """Rebuild the bridge after a manual edit, a committed cut or a local day change."""
    def __init__(self):
        self._snapshots = {}
        self._prefixes: dict[tuple[str, str], str] = {}
        self._lock = threading.Lock()

    def clear(self):
        with self._lock:
            self._snapshots.clear()
            self._prefixes.clear()

    def refresh_profile(self, repo, character_id):
        """Apply an explicit human correction without replacing the current continuity bridge."""
        from backend.storage.repositories.sleep_repo import active_slots

        with repo.db.maintenance.connection(), self._lock:
            with repo.db.connect() as conn:
                slots = active_slots(conn, character_id)
            for scope, snapshot in self._snapshots.items():
                if scope[0] == character_id:
                    snapshot.slots = slots

    def previous_prefix(self, session_id: str, branch_id: str, digest: str | None, *, record: bool) -> str | None:
        scope = (session_id, branch_id)
        with self._lock:
            previous = self._prefixes.get(scope)
            if record:
                if digest:
                    self._prefixes[scope] = digest
                else:
                    self._prefixes.pop(scope, None)
            return previous if digest else None

    def for_turn(self, repo, session, branch, now, cutoff, *, read_only=False):
        context = LivingMemoryContext(now=now)
        if (not session.get("is_primary_companion") or session.get("is_test_session")
                or cutoff is not None or branch != session.get("active_branch_id")):
            return context, -1
        scope = (session["character_id"], session["id"], branch)
        day = now.date().isoformat()
        # Admission precedes the cache lock on both prompt reads and exclusive restores.
        with repo.db.maintenance.connection(), self._lock:
            revision = repo.db.maintenance.memory_revision(scope[0])
            previous = self._snapshots.get(scope)
            same_day = previous is not None and previous.day == day and previous.revision == revision
            known = previous.library_version if same_day else None
            cursor, inputs = repo.read_prompt_snapshot(*scope, previous.cursor if same_day else None, now.isoformat(), known)
            if inputs is not None:
                state, slots, promises = inputs
                version = state["_library_version"]
                previous = _Snapshot(day, cursor, revision, version, previous.slots if known == version else slots,
                                     render_bridge(state, promises, now))
                if not read_only:
                    self._snapshots[scope] = previous
            context.core_slots = previous.slots
            context.bridge_text = previous.bridge
        return context, cursor


def clip_tokens(text: str, budget: int, scale: float = 1.0) -> str:
    if estimate_tokens_offline(text, scale) <= budget:
        return text
    lo, hi = 0, len(text)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if estimate_tokens_offline(text[:mid], scale) <= budget:
            lo = mid
        else:
            hi = mid - 1
    return text[:lo].rstrip()


def parse_time(value: str, now: datetime) -> datetime | None:
    try:
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if len(value) == 10 and stamp.tzinfo is None:
            # A local calendar date is not an instant at midnight in the host timezone.
            return stamp.replace(tzinfo=now.tzinfo)
        return stamp.astimezone(now.tzinfo)
    except (ValueError, TypeError, AttributeError, OverflowError):
        return None


def render_bridge(state: dict, promises: list[dict], now: datetime) -> str:
    parts = [state.get("recent_summary", "").strip()[:BRIDGE_SUMMARY_CHARS]]
    expiry = parse_time(state.get("afterglow_expires_at", ""), now)
    if expiry and expiry > now:
        parts.append(state.get("emotional_afterglow", "").strip()[:100])
    count = 0
    for promise in promises:
        end = promise.get("expires_at")
        if end and (parse_time(end, now) or now) <= now:
            continue
        if promise["status"] in ("pending", "notified") and promise["content"].strip():
            excerpt = promise["content"].strip()[:35]
            when = parse_time(promise.get("trigger_at", ""), now)
            if (promise.get("promise_type") == "scheduled_event" and when
                    and re.search(r"提醒|叫醒|通知你", excerpt)):
                parts.append(f"约定的提醒时间为{when:%Y-%m-%d %H:%M}，内容是{excerpt}。"
                             "这个时间只指提醒，事情何时截止要另看依据。")
            else:
                parts.append("我还惦记着，" + excerpt)
            count += 1
            if count == 3:
                break
    text = "\n".join(filter(None, parts))
    return "上回的印象，话题碰到再接，不必逐件追问。\n" + text if text else ""


def _time_note(now: datetime, previous_iso: str, detail: str = "day") -> str:
    day = "周" + "一二三四五六日"[now.weekday()]
    hour = now.hour
    period = "凌晨" if hour < 6 else "上午" if hour < 12 else "下午" if hour < 18 else "晚上"
    previous = parse_time(previous_iso, now)
    coarse = f"现在是{day if detail != 'period' else ''}{period}。"
    if not previous:
        return f"现在是{day} {now:%H:%M}。" if detail == "clock" else coarse
    minutes = max(0, int((now.timestamp() - previous.timestamp()) / 60))
    night_changed = (hour < 6 or hour >= 23) != (previous.hour < 6 or previous.hour >= 23)
    reunion = minutes >= 120 or previous.date() != now.date() or night_changed
    if not reunion and minutes < 30 and detail != "clock":
        return coarse
    note = f"现在是{day} {now:%H:%M}"
    if reunion:
        elapsed = f"{minutes // 60} 小时" if minutes >= 60 else f"{minutes} 分钟"
        note += f"，距离上次聊天过了约 {elapsed}"
    return note + "。"


def recall_line(row: dict, now: datetime) -> str:
    if row.get("previous"):
        return _memory_line(row["previous"], now) + "\n目前的情况" + _memory_line(row, now)
    return _memory_line(row, now)


def _origin_label(row, future):
    if row.get("source_type") == "seed":
        return "角色自己的背景资料，文中我指角色。这件事不能算在用户头上"
    origin = row.get("origin")
    if origin == "shared":
        planned = future or re.search(r"提醒你|到点|叫醒你", row.get("text_full", ""))
        return ("我们商量过" if planned else "我们一起经历过") + "，角色就是我，用户是对方，文中的你指用户。说自己用我，说对方用你"
    if origin == "user_quote":
        return "用户当时的原话，第一人称指用户本人"
    if origin == "user":
        return {"third_party": "用户提过别人的事", "user": "用户提过自己的情况，我只听对方说过，文中的你指用户本人，别当作我的经历",
                "shared": "对方提出的说法，只能确定对方提过，不据此断言我同意或参加了"}.get(
            row.get("subject_scope"), "用户提过")
    return {"performance": "我确实为用户唱过", "assistant": "我提过，未经用户确认"}.get(origin, "来源待核实")


_OWNERSHIP = re.compile(r"自己|亲手|买|借|挑了|送给|拿走|收下|保管|带回|还给|寄给|(?:正|在)?拍(?:照|摄|了|下)|按快门")
_ACTOR = re.compile(r"(^|[。！？、，,；]\s*|(?<=[里中：:]))([我你])(?=给|说|回|答|接|安排|把|选|取|起|编|先|负责|提议|画|写|唱|"
                    r"想|做|决定|送|猜|提出|点头|拍板|同意|定下|确认|当(?!时|初|然|天|晚|年|下)|扮演|担任|"
                    rf"(?:在[^。；，]{{1,20}})?(?:{_OWNERSHIP.pattern}))")
_QUOTES = dict(zip('“「《‘"', '”」》’"'))
_NAMING = re.compile(r"(?:^|[。！？、，,；：:])\s*(角色|用户)给[\u4e00-\u9fff]{1,8}?[取起]名(?!字|的|是)叫?[“「《‘]?"
                     r"([\u4e00-\u9fff]{2,6})[”」》’]?(?=[。！、，,；]|$)")
_PROPOSED = re.compile(r"(?:^|[。！？、，,；：:])\s*(角色|用户)提议[\u4e00-\u9fff]{1,6}?叫[“「《‘]?"
                       r"([\u4e00-\u9fff]{2,3})[”」》’]?[，,；]\s*(角色|用户)(?:点头说定|拍板|同意|答应)了(?=[。！、，,；]|$)")
_ASSIGNMENT = re.compile(r"(?:^|[。！？、，,；：:])\s*(角色|用户)给[\u4e00-\u9fff]{1,8}安排了"
                         r"[\u4e00-\u9fff]{1,8}的(?:工作|任务|职位|身份|角色)(?=[。！、，,；]|$)")


def _quoted_offsets(phrase):
    # Keep quoted lines, names, titles and plural pronouns intact.
    quoted, stack = set(), []
    for i, char in enumerate(phrase):
        if stack and char == stack[-1]:
            stack.pop()
        elif char in _QUOTES:
            stack.append(_QUOTES[char])
        elif stack:
            quoted.add(i)
    return quoted


def _clarify_actors(phrase):
    quoted = _quoted_offsets(phrase)
    def label(m):
        if m.start(2) in quoted:
            return m[0]
        return m[1]+("角色" if m[2] == "我" else "用户")
    return _ACTOR.sub(label, phrase)


def _participation_notes(phrase):
    quoted = _quoted_offsets(phrase)
    notes = []
    assigned = [m[1] for m in _ASSIGNMENT.finditer(phrase) if m.start(1) not in quoted]
    if len(assigned) == 1:
        notes.append("分工是我安排的" if assigned[0] == "角色" else "分工是对方安排的")
    for pattern, verb in ((_NAMING, "起"), (_PROPOSED, "提议")):
        for match in pattern.finditer(phrase):
            if match.start(1) in quoted or (pattern is _PROPOSED and match[1] == match[3]):
                continue
            actor = "我" if match[1] == "角色" else "对方"
            notes.append(f"{actor}{verb}的名字是{match[2]}")
            if len(notes) == 2:
                return notes
    return notes


def _memory_line(row: dict, now: datetime) -> str:
    phrase = row["text_full"].strip()
    historical = row.get("historical", False)
    if historical:
        phrase = phrase.removeprefix(HISTORY_LABEL)
    if not phrase:
        return ""
    event = parse_time(row.get("event_date"), now)
    source = parse_time(row.get("source_date"), now)
    when = event or source or parse_time(row.get("created_at", ""), now)
    faded = when and (now.date() - when.date()).days > 30 and row.get("category") != "milestone"
    year = row.get("event_year")
    future = event.date() > now.date() if event else type(year) is int and year > now.year
    label = _origin_label(row, future)
    if row.get("latest_revision") and not historical and not future:
        if source and source.date() < now.date():
            label += "，按上回所知仍有效"
        else:
            label += "，这是用户最近确认的状态"
    if row.get("impression"):
        label += "，很久以前的事，只记得大概，日期和细节都不补"
    if row.get("origin") == "user_quote":
        phrase = f"「{phrase}」"
    elif row.get("origin") == "shared" or (row.get("origin") == "user" and (
            row.get("subject_scope") == "shared" or row.get("subject_scope") == "user" and _OWNERSHIP.search(phrase))):
        phrase = _clarify_actors(phrase)
        if row.get("origin") == "shared" and not re.search(
                "改口|改成|作废|换成|原来|没定|本来|打算|如果|更正|不行|取消|拒绝|否决|想法|玩笑|没被|不同意", phrase):
            for note in _participation_notes(phrase):
                label += "，" + note
    if event or type(year) is int:
        label += "，预计" if future else "，事件时间"
        label += str(event.date()) if event else f"{year}年"
    if source and (not event or source.date() != event.date()):
        label += f"，资料日期{source.date()}" if row.get("source_type") == "seed" else f"，记录于{source.date()}"
        if row.get("source_type") == "seed" and not event and type(year) is not int:
            label += "，不代表发生时间，不补哪天或最近一次"
    if source and row.get("origin") in ("user", "user_quote", "shared", "assistant"):
        elapsed = (now.date() - source.date()).days
        if elapsed > 0:
            label += f"，这段对话在{elapsed}天前"
    if faded and row.get("source_type") != "seed":
        label += "，大约是早些时候的零碎印象"
    if historical:
        return f"（{label}，只问旧情况就只答旧情况）变更前的情况是{phrase}{HISTORY_LABEL}"
    return f"（{label}）{phrase}"


_USER_PRONOUN = re.compile(
    r"(^|[帮给为请让陪问带送约替找跟叫借喊接催等和向醒时是把]|(?:了|照看|照顾|保管|借用|照料)(?=我的))我(?![们方国省市校院])")


def _user_fragment(context: LivingMemoryContext) -> str:
    """Paraphrase only an attributable user clause. Leave the saved evidence untouched."""
    text = context.known_context
    if text and text.count("我") <= 1:
        phrased = _USER_PRONOUN.sub(r"\1用户", text)
        if "我" not in phrased:
            return phrased
    return "用户提过" + context.known_subject


def render_tail(context: LivingMemoryContext, last_user_iso: str, dictionary: list[str], scale: float,
                *, mode="", activity="", grounding="", time_detail="day") -> str:
    context.complete_recalls.clear()
    context.recalls_clipped = False
    prefix = "" if time_detail == "clock" else "（背景时间，不必报时）"
    # A visit yesterday does not mean that a remembered episode was mentioned yesterday.
    if time_detail == "period" and last_user_iso and context.memories:
        previous = parse_time(last_user_iso, context.now)
        for row in context.memories[:3]:
            recorded = parse_time(row.get("source_date"), context.now)
            if row.get("impression") or (row.get("source_type") == "live" and previous and recorded
                                         and recorded.date() < previous.date()):
                last_user_iso = ""
                break
    parts = [prefix + _time_note(context.now, last_user_iso, time_detail)]
    if mode == "pause":
        return parts[0] + " 对方想安静。极短应一声就停，不另起话题、不追问。"
    if mode == "agreed":
        return parts[0] + " 刚才商量好了。顺着眼前的话应一句就好，不另起话题、不回头追问。"
    if mode == "listen":
        parts.append("这会儿先听对方说，顺着眼下的事接一句就好，不追问、不给方案。")
    elif mode == "continue":
        parts.append("对方愿意接着听。接着讲我自己的想法或故事，往下讲一点，不分析对方、不让人家再找话题。")
    elif mode == "advice":
        parts.append("对方这次主动问办法了。说一个自己真会试的具体做法就好。")
    elif context.low_mood_guard:
        parts.append("我想先认真听你说，留心安抚你的情绪。")
    elif activity:
        parts.append("此刻我的小事（角色虚构日常，有前文则接前文，不引申成现实行程）。"
                     + activity + " 顺口讲一件。上回对方的事不能当成我在做的事。")
    if grounding:
        parts.append(grounding)
    if context.bridge_text and context.memories and not (mode or activity or context.low_mood_guard):
        parts.append("先接眼前的话题。上回没聊完的别的事，等对方提到再接。")
    if context.missing_requested_detail:
        if context.known_subject:
            fragment = _user_fragment(context)
            if context.earlier_context:
                parts.append("早前聊天的旧印象，时间词按当时算。不说是哪次聊的。")
            if fragment == "用户提过" + context.known_subject:
                parts.append("这段记忆只剩话题，不补具体情景、外观或经历。想起来的片段是" + fragment)
            elif re.search(r"给用户[看听]|让用户[看听]|发给用户", fragment):
                parts.append("当时用户提过的片段（我没有收到那份东西）" + fragment)
            elif re.search(r"准备|打算|计划|约好|要去|想去", fragment):
                parts.append("听来的片段（对方的打算，问的是对方自己的事）" + fragment)
            else:
                parts.append("当时听对方说的片段（不是我亲历的事）" + fragment)
            parts.append("用户是眼前和我说话的人。我没有亲眼见过，不替旁人说话。"
                         "眼前对话里也找不到的细节，只说自己记不记得。不确定就停，不报猜测的数字，不断言对方没说过。短短一句。")
        else:
            parts.append("当时聊到哪儿也记不全。眼前对话帮不上忙时，只谈自己的记性。"
                         "问到的不确定就直说，不猜数值，不断言对方没说过，不添细节。一句就够。")
    if any(row.get("origin") in ("user", "user_quote") and (row.get("latest_revision") or row.get("historical"))
           for row in context.memories):
        parts.append("是以前聊天留下的印象。想起答案就停，没问来源不用交代。安排不等于到场或做过。")
    if any(row.get("origin") in ("user", "user_quote", "shared")
           and re.search(r"打算|计划|还没|尚未|准备去|准备把", row.get("text_full", ""))
           for row in context.memories):
        parts.append("当时的打算，后来成没成得看有没有下文。没法确定时说到上回知道的那一步。")
    event_days = {event.date() for row in context.memories[:3]
                  if row.get("origin") in ("user", "user_quote", "shared") and not row.get("impression")
                  and (event := parse_time(row.get("event_date"), context.now))}
    if len(event_days) > 1:
        parts.append("不同日子的经历分开想，别把另一次的细节挪过来。")
    recalls = [(row, line) for row in context.memories[:3] if (line := recall_line(row, context.now))]
    if recalls:
        start = len("\n".join(parts)) + 1
        section = clip_tokens("\n".join(line for _, line in recalls), 350, scale)
        parts.append(section)
    if context.bgm_title:
        parts.append("我听见背景里正放着《" + context.bgm_title + "》。")
    if context.vision_summary:
        parts.append("[当前视觉观察摘要] 我看到" + context.vision_summary)
    parts.extend(dictionary)
    tail = clip_tokens("\n".join(parts), 500, scale)
    if recalls:
        # Only credit complete groups at their actual position. A matching
        # phrase in a user's text or world entry is not evidence of inclusion.
        available = min(len(tail) - start, len(section))
        for row, line in recalls:
            if len(line) > available:
                context.recalls_clipped = True
                break
            context.complete_recalls.append(row)
            available -= len(line) + 1
    return tail
