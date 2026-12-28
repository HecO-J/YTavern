"""Pure reply classification. Only a whole, unambiguous request can change a reminder."""
from __future__ import annotations

import re
import unicodedata

from backend.memory.promise_grounding import (
    _GENERIC_CANCEL, _KEEP, _NO, _QUESTION, _QUOTED, _REPORTED, _TIME, _compact,
    completed_task, reminder_task, reminder_time,
)


_SHORT_CANCEL = {"取消", "取消了", "不用再叫我了", "取消吧", "取消这个提醒", "提醒不用了"}
_CANCEL_TASK = re.compile(r"(?:请|麻烦)?(?:取消(?:提醒我)?(.+?)的?提醒|(?:不用|不要|别)再?提醒我(.+?)|(.+?)的?提醒取消)[了吧啦]?")
_MOVE = r"(?:改到|改为|改成|推迟到|延后|再过)"
_MOVE_TASK = re.compile(rf"(?:请|麻烦|那就)?(?:把)?(?:(?:(.*?)的?提醒(?:时间)?)?{_MOVE}(?:再?提醒我(.*?))?|再(?:提醒我|叫我|喊我)(.*?))[吧了]*")
_DONE = re.compile(r"(?:好的?)?我?(?P<past>已经?)?(?P<action>拿完|拿到|取完|取到|做完|办完|去过|去|吃完|喝完|办妥|"
                   r"完成|搞定|弄完|解决|处理完)[了啦咯][啊呀呢]*")


def _target(rows, waiting, task=""):
    if task:
        name = reminder_task(task)
        matches = [r for r in rows if name and reminder_task(r["content"]) == name]
        return matches[0] if len(matches) == 1 else None
    # Only an explicit receipt can bind a short reply to a snoozed delivery.
    # Never substitute another task for an expired, deleted or disabled one.
    if waiting is not None:
        return next((r for r in rows if r["id"] == waiting and (
            r["status"] == "notified" or (r["status"] == "pending" and dict(r).get("notified_count", 0) > 0)
        )), None)
    notified = [r for r in rows if r["status"] == "notified"]
    return notified[0] if len(notified) == 1 else None


def possible_reply(text):
    return len(text) <= 180 and re.search(r"提醒|取消|叫我|喊我|改到|改为|改成|推迟|延后|再过|[了啦咯]", text)


def classify_reply(text, rows, now, waiting):
    line = unicodedata.normalize("NFKC", text).strip()
    if not line or any(p.search(line) for p in (_QUOTED, _REPORTED, _QUESTION, _KEEP)):
        return None
    short = _compact(line)
    # A time-qualified cancellation cannot implicitly target the latest notification.
    if _NO.search(line) and (_TIME.search(line) or re.search(r"明[天日早晚]|后天|下个?[周月]|下星期", line)):
        return None
    if short in _SHORT_CANCEL or _GENERIC_CANCEL.fullmatch(short):
        target = _target(rows, waiting)
        return (target, "cancelled", None) if target else None
    cancel = _CANCEL_TASK.fullmatch(short)
    if cancel:
        target = _target(rows, waiting, next(filter(None, cancel.groups())))
        return (target, "cancelled", None) if target else None
    if _NO.search(line) or re.search(r"没|未|准备|打算|等我|如果|可能|明天|后天|每天", line):
        return None
    if _TIME.search(line):
        move = _MOVE_TASK.fullmatch(_compact(_TIME.sub("", line)))
        trigger = reminder_time(line, now)
        if move and trigger:
            tasks = list(filter(None, move.groups()))
            if len(tasks) <= 1:
                target = _target(rows, waiting, tasks[0] if tasks else "")
                return (target, "rescheduled", trigger) if target else None
        return None
    done = _DONE.fullmatch(short)
    if done:
        if done["action"] == "去" and not done["past"]:
            return None
        target = _target(rows, waiting)
        if target and target["status"] == "notified":
            verb = done["action"][0]
            if verb not in "吃喝拿取做办" or reminder_task(target["content"]).startswith(verb):
                return target, "resolved", None
        return None
    matches = [r for r in rows if completed_task(short, r["content"])]
    if len(matches) == 1 and matches[0]["status"] == "notified":
        return matches[0], "resolved", None
    return None
