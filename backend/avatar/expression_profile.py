"""Bounded semantic overlays for character-pack expressions."""
from dataclasses import dataclass
import json
import math
from pathlib import Path
import re

FACE_INDEX = {"joy_eyes": 1, "nagomi": 2, "brow_up": 3, "brow_down": 4, "nikori": 5,
              "komaru": 6, "brow_pinch": 8, "corner_up": 9, "corner_down": 10}


def bounded(value, low, high):
    if type(value) not in (int, float) or not math.isfinite(value):
        raise ValueError("表情权重必须是有限数值")
    return max(low, min(high, value))


def channels(row):
    limits = {**dict.fromkeys(FACE_INDEX, (0, 0.60)), "blush": (0, 0.45), "pitch": (-4, 4), "roll": (-4, 4)}
    if not isinstance(row, dict) or row.keys() - limits.keys():
        raise ValueError("表情通道无效")
    return {key: bounded(value, *limits[key]) for key, value in row.items()}


@dataclass(frozen=True)
class StageExpressionProfile:
    idle_baseline: dict
    expressions: dict
    emotion_to_expression: dict
    explicit_aliases: dict
    transition_groups: dict


def load_stage_expression_profile(path: Path) -> StageExpressionProfile:
    if path.stat().st_size > 256 * 1024:
        raise ValueError("表情文件过大")
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(data, dict) or any(not isinstance(data.get(key, {}), dict) for key in
                                         ("expressions", "explicit_aliases", "emotion_to_expression", "transition_groups")):
        raise ValueError("表情配方格式无效")
    expressions, aliases, emotions = {}, dict(data.get("explicit_aliases", {})), {}
    for key, row in data.get("expressions", {}).items():
        if not re.fullmatch(r"[a-z][a-z0-9_-]{0,47}", key):
            raise ValueError("表情标识无效")
        if not isinstance(row, dict) or not isinstance(row.get("aliases", []), list) or any(
                not isinstance(alias, str) for alias in row.get("aliases", [])):
            raise ValueError("表情别名格式无效")
        expressions[key] = channels(row.get("channels"))
        for alias in [key, *row.get("aliases", [])]:
            aliases[alias.casefold()] = key
    if any(value not in expressions for value in aliases.values()):
        raise ValueError("表情别名无效")
    for emotion, row in data.get("emotion_to_expression", {}).items():
        key = row if isinstance(row, str) else row["expr_id"]
        if key not in expressions:
            raise ValueError("情绪引用了未知表情")
        strength = 1 if isinstance(row, str) else bounded(row.get("strength", 1), 0, 1)
        emotions[emotion] = (key, strength)
    groups = data.get("transition_groups", {})
    if not isinstance(groups, dict) or set(groups.values()) - {"low_valence", "neutral_calm", "upbeat_warm", "sharp_contrast"}:
        raise ValueError("情绪过渡分组无效")
    return StageExpressionProfile(channels(data.get("idle_baseline", {})), expressions, emotions, aliases, groups)
