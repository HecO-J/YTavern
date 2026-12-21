# -*- coding: utf-8 -*-
"""实时分句表情与整活微动提取器：把 AI 语气标签、舞台括号词与文本线索转为低延迟 3D/2D 表现包。"""
from __future__ import annotations

import re
from typing import Any, Dict, Tuple

from backend.avatar.base import DEFAULT_EMOTION_TO_AVATAR_MAP

_EXPLICIT_TAG_RE = re.compile(r"\[(?:expr|cue|表情)\s*[:：]\s*([a-zA-Z0-9_\u4e00-\u9fff]+)\s*\]", re.IGNORECASE)

_FACIAL_KEYWORDS: Tuple[Tuple[str, Tuple[str, ...], float], ...] = (
    ("star_eyes", ("星星眼", "亮晶晶", "闪闪", "超赞", "厉害死", "哇塞", "太棒", "好耶", "天才", "梦幻"), 0.85),
    ("heart_eyes", ("爱心眼", "超喜欢", "好爱你", "么么", "抱抱", "亲亲", "心动", "贴贴", "最喜欢你"), 0.80),
    ("blush", ("害羞", "脸红", "别说啦", "讨厌啦", "哪有啊", "呜哇别看", "怪不好意思", "哼哼才没有"), 0.78),
    ("deadpan", ("无语", "死鱼眼", "就这", "认真的吗", "离谱", "好冷", "呵呵", "白眼", "懒得吐槽", "不是吧阿sir"), 0.80),
    ("shock", ("吓死", "吓一跳", "天哪", "不会吧", "真的假的", "震惊", "卧槽", "啊这", "居然"), 0.82),
    ("teary", ("委屈", "想哭", "呜呜", "心疼", "眼泪", "难受", "好可怜", "酸酸的"), 0.72),
    ("sweat", ("尴尬", "擦汗", "汗颜", "饶了我", "救命", "慌张", "差点翻车"), 0.72),
    ("dark_aura", ("黑化", "腹黑", "盯——", "记仇", "小本本", "敢再说一遍", "威胁", "微笑警告"), 0.78),
)

_EXPLICIT_ALIAS: Dict[str, str] = {
    "星目": "star_eyes",
    "star_eyes": "star_eyes",
    "爱心眼": "heart_eyes",
    "heart_eyes": "heart_eyes",
    "脸红": "blush",
    "害羞": "blush",
    "blush": "blush",
    "死鱼眼": "deadpan",
    "deadpan": "deadpan",
    "震惊": "shock",
    "shock": "shock",
    "泪目": "teary",
    "teary": "teary",
    "汗": "sweat",
    "sweat": "sweat",
    "黑化": "dark_aura",
    "光无": "dark_aura",
    "dark_aura": "dark_aura",
}

_STAGE_MOTION_HINTS: Tuple[Tuple[str, Tuple[str, ...]], ...] = (
    ("lean_in", ("凑近", "悄悄说", "仔细看", "好奇", "伸头")),
    ("shy_fidget", ("害羞", "低头", "绞手指", "别过头", "脸红")),
    ("head_tilt", ("歪头", "思考", "想想", "嗯……")),
    ("laugh", ("哈哈", "噗嗤", "笑死", "偷笑", "咯咯")),
    ("shock_recoil", ("一惊", "吓", "后仰", "瞪大")),
)


def resolve_avatar_cue(emotion_id: str, text: str = "", raw_text: str = "", *, extra_profile=None) -> Dict[str, Any]:
    """根据当前分句情绪与内容零延迟生成 Avatar 表情 + 整活特效权重 + 肢体倾向。"""
    base = dict(DEFAULT_EMOTION_TO_AVATAR_MAP.get(emotion_id) or DEFAULT_EMOTION_TO_AVATAR_MAP["default_warm"])
    combined = f"{raw_text or ''} {text or ''}".strip()

    facial_cues: Dict[str, float] = {}
    if emotion_id == "excited_hype":
        facial_cues["star_eyes"] = 0.75
    elif emotion_id == "playful_tease":
        facial_cues["deadpan"] = 0.28
    elif emotion_id == "curious_light":
        facial_cues["star_eyes"] = 0.35
    elif emotion_id == "soft_empathy":
        facial_cues["teary"] = 0.25
    elif emotion_id == "whisper_soft":
        facial_cues["blush"] = 0.35
    elif emotion_id == "sad_vulnerable":
        facial_cues["teary"] = 0.65
    elif emotion_id == "angry_pout":
        facial_cues["dark_aura"] = 0.35

    expression = base.get("expr", "neutral_warm")
    if extra_profile and emotion_id in extra_profile.emotion_to_expression:
        expression = extra_profile.emotion_to_expression[emotion_id][0]
    for tag in _EXPLICIT_TAG_RE.findall(combined):
        if extra_profile and tag.casefold() in extra_profile.explicit_aliases:
            expression = extra_profile.explicit_aliases[tag.casefold()]
        mapped = _EXPLICIT_ALIAS.get(tag.strip().lower()) or _EXPLICIT_ALIAS.get(tag.strip())
        if mapped:
            facial_cues[mapped] = 0.95

    for cue_key, words, weight in _FACIAL_KEYWORDS:
        if any(w in combined for w in words):
            facial_cues[cue_key] = max(facial_cues.get(cue_key, 0.0), weight)

    motion_cue = str(base.get("motion_cue") or "idle_breath")
    for m_cue, hints in _STAGE_MOTION_HINTS:
        if any(h in combined for h in hints):
            motion_cue = m_cue
            break

    gaze_target = str(base.get("gaze_target") or "user")
    if "blush" in facial_cues and emotion_id in ("soft_gentle", "default_warm", "playful_tease"):
        gaze_target = "shy_down"

    blink_suppress = bool(base.get("blink_suppress", False)) or ("star_eyes" in facial_cues and facial_cues["star_eyes"] >= 0.8)

    return {
        "emotion": emotion_id,
        "expr": expression,
        "gaze_target": gaze_target,
        "blink_suppress": blink_suppress,
        "motion_cue": motion_cue,
        "mouth_form": float(base.get("mouth_form", 0.2)),
        "extras": {
            "facial_cues": facial_cues,
            "arousal": float(base.get("arousal", 0.35)),
        },
    }
