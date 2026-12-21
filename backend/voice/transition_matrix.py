# -*- coding: utf-8 -*-
"""9×9 跨情绪声线跃迁阻尼矩阵与 AI 导演可控平滑解析器。"""
from __future__ import annotations

import math
from typing import Mapping, Optional

_LOW_VALENCE = {"soft_empathy", "soft_gentle", "whisper_soft", "sad_vulnerable"}
_NEUTRAL_CALM = {"default_warm", "story_calm"}
_UPBEAT_WARM = {"bright_smile", "curious_light", "excited_hype"}
_SHARP_CONTRAST = {"playful_tease", "playful_laugh", "angry_pout"}

# 9×9 跃迁基础矩阵思路（兼顾用户实测三大规律）：
# 1. 大跨度极性反转（如 感性走心 <-> 明快微笑/元气惊喜，或 元气惊喜 -> 轻柔哄人）：给 0.60~0.68 高惯性防炸裂或突然蔫掉；
# 2. 同向升温/平缓衔接（如 平稳叙述 -> 元气惊喜）：给 0.28~0.32 轻中度平滑，保留惊喜光彩同时去生硬台阶；
# 3. 娇嗔吐槽 / 忍俊不禁接梗反转（目标为 playful_tease / playful_laugh）：仅给 0.04~0.08 近似直切，保住灵动傲娇反差。
def lookup_pair_smoothing(prev_emotion_id: Optional[str], cur_emotion_id: str,
                          custom_groups: Mapping[str, str] | None = None) -> float:
    if not prev_emotion_id or prev_emotion_id == cur_emotion_id:
        return 0.0

    representatives = {"low_valence": "soft_gentle", "neutral_calm": "default_warm",
                       "upbeat_warm": "curious_light", "sharp_contrast": "playful_tease"}
    groups = custom_groups or {}
    p = representatives.get(groups.get(prev_emotion_id), prev_emotion_id)
    c = representatives.get(groups.get(cur_emotion_id), cur_emotion_id)

    if c in _SHARP_CONTRAST:
        if p in _LOW_VALENCE:
            return 0.14
        return 0.05

    if (p in _LOW_VALENCE and c in _UPBEAT_WARM) or (p in _UPBEAT_WARM and c in _LOW_VALENCE):
        return 0.65 if c == "bright_smile" or p == "excited_hype" else 0.58

    if p in _SHARP_CONTRAST and c in _LOW_VALENCE:
        return 0.56

    if p in _NEUTRAL_CALM and c in _UPBEAT_WARM:
        return 0.28

    if p in _UPBEAT_WARM and c in _NEUTRAL_CALM:
        return 0.36

    if (p in _LOW_VALENCE and c in _LOW_VALENCE) or (p in _UPBEAT_WARM and c in _UPBEAT_WARM):
        return 0.22

    return 0.30


def resolve_transition_smoothing(
    *,
    prev_emotion_id: Optional[str],
    cur_emotion_id: str,
    smoothing_mode: str = "auto",
    manual_smoothing: float = 0.35,
    ai_override: Optional[float] = None,
    is_cross_turn: bool = False,
    custom_groups: Mapping[str, str] | None = None,
) -> float:
    """结合 AI 显式 smooth 指示、9×9 跃迁矩阵与手动覆盖，计算当句最终过渡惯性 [0.0, 0.85]。"""
    if not prev_emotion_id or prev_emotion_id == cur_emotion_id:
        return 0.0

    if ai_override is not None and math.isfinite(ai_override):
        base = max(0.0, min(0.85, float(ai_override)))
    elif str(smoothing_mode).strip().lower() == "manual":
        base = max(0.0, min(0.85, float(manual_smoothing if math.isfinite(manual_smoothing) else 0.35)))
    else:
        base = lookup_pair_smoothing(prev_emotion_id, cur_emotion_id, custom_groups)

    if is_cross_turn and ai_override is None:
        base *= 0.45
    return round(max(0.0, min(0.85, base)), 3)


def resolve_cross_emotion_pause_bonus_ms(
    prev_emotion_id: Optional[str],
    cur_emotion_id: str,
    smoothing: float,
) -> int:
    """CosyVoice 3 跨情绪大跨度切换时，按跃迁平滑度自动补充柔和气口缓冲（0~160ms）。"""
    if not prev_emotion_id or prev_emotion_id == cur_emotion_id:
        return 0
    val = float(smoothing) if math.isfinite(float(smoothing)) else 0.0
    if val < 0.25:
        return 0
    return int(round(min(160.0, max(0.0, (val - 0.15) * 240.0))))
