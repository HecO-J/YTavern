# -*- coding: utf-8 -*-
"""纯 Python 中文口语读音规整（零重依赖）：把年份、日期、时间、百分比、分数、小数、范围与常见数字转为自然中文读法。

特性：
1. 完整保留 CosyVoice 3 原生句内副语言标签（[laughter]、[sigh]、[breath]、[quick_breath]、<strong>...</strong>）；
2. 保护常见网络梗、版本号与专有英文缩写（233、666、2D、3D、4K、8K、Live2D、MP3/MP4、v2.5、CosyVoice 3 等）；
3. 仅用于 TTS 发音轨，绝不改动前端气泡展示文本。
"""
from __future__ import annotations

import re
from typing import List, Match

PARALINGUISTIC_TAG_RE = re.compile(
    r"\[(?:laughter|sigh|breath|quick_breath)\]|</?strong>",
    re.IGNORECASE,
)

_STRONG_WRAP_RE = re.compile(r"</?strong>", re.IGNORECASE)
_INLINE_BRACKET_TAG_RE = re.compile(r"\[(?:laughter|sigh|breath|quick_breath)\]", re.IGNORECASE)

_PROTECTED_TOKEN_RE = re.compile(
    r"(?:"
    r"\[(?:laughter|sigh|breath|quick_breath)\]|</?strong>"
    r"|https?://\S+"
    r"|(?<![A-Za-z0-9])[vV]\d+(?:\.\d+)+(?![A-Za-z0-9])"
    r"|(?<![A-Za-z0-9])\d+\.\d+\.\d+(?:\.\d+)*(?![A-Za-z0-9])"
    r"|(?<![A-Za-z0-9])(?:CosyVoice\s*\d+|GPT-SoVITS|Live2D|MP3|MP4|H\.?264|H\.?265|WebGL|WebView2)(?![A-Za-z0-9])"
    r"|(?<![A-Za-z0-9])(?:[234][dDkK]|8[kK])(?![A-Za-z0-9])"
    r"|(?<![A-Za-z0-9])[A-Za-z]+\d+(?:\.\d+)?(?![A-Za-z0-9])"
    r"|(?<![0-9])(?:233+|666+|520|1314|996|007|404)(?![0-9%％年月日点分秒元块米克斤岁天周度℃/])"
    r")",
    re.IGNORECASE,
)

_DIGITS = "零一二三四五六七八九"
_SMALL_UNITS = ("", "十", "百", "千")
_BIG_UNITS = ("", "万", "亿", "兆")

_DATE_YMD_RE = re.compile(r"(?<![0-9])(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})(?![0-9])")
_YEAR_RE = re.compile(r"(?<![0-9])(\d{4})年")
_TIME_RE = re.compile(r"(?<![0-9:])(\d{1,2})[:：](\d{2})(?:[:：](\d{2}))?(?![0-9:])")
_PERCENT_RE = re.compile(r"(?<![0-9A-Za-z])(-?)(\d+(?:\.\d+)?)[%％]")
_FRACTION_RE = re.compile(r"(?<![0-9A-Za-z/])(\d{1,4})/(\d{1,4})(?![0-9A-Za-z/])")
_RANGE_RE = re.compile(r"(?<![0-9A-Za-z])(\d+(?:\.\d+)?)\s*[~～\-—]\s*(\d+(?:\.\d+)?)(?=\s*[\u4e00-\u9fff%％℃])")
_NEG_TEMP_RE = re.compile(r"(?<![0-9A-Za-z])-(\d+(?:\.\d+)?)(?=\s*(?:度|℃))")
_NEG_NUM_RE = re.compile(r"(?<![0-9A-Za-z])-(\d+(?:\.\d+)?)(?![0-9A-Za-z])")
_DECIMAL_RE = re.compile(r"(?<![0-9A-Za-z.])(\d+)\.(\d+)(?![0-9A-Za-z.])")
_UNIT_NUM_RE = re.compile(r"(?<![0-9A-Za-z])(\d+(?:\.\d+)?)(?=(?:GB|MB|KB|TB|kHz|Hz|fps|ms|km|cm|mm|kg)(?![A-Za-z]))", re.IGNORECASE)
_INT_RE = re.compile(r"(?<![0-9A-Za-z])(\d+)(?![0-9A-Za-z])")


def has_paralinguistic_tags(text: str) -> bool:
    return bool(PARALINGUISTIC_TAG_RE.search(text or ""))


def strip_paralinguistic_tags(text: str, *, unwrap_strong: bool = True) -> str:
    """移除句内副语言标签；unwrap_strong=True 时把 <strong>词</strong> 还原为纯文字 词。"""
    out = _INLINE_BRACKET_TAG_RE.sub("", text or "")
    if unwrap_strong:
        out = _STRONG_WRAP_RE.sub("", out)
    else:
        out = re.sub(r"<strong>.*?</strong>", "", out, flags=re.IGNORECASE | re.DOTALL)
    return out


def _digits_literal(num_str: str) -> str:
    return "".join(_DIGITS[int(ch)] for ch in num_str)


def _int_section_to_zh(section: int) -> str:
    out: List[str] = []
    zero_pending = False
    for idx in range(4):
        digit = (section // (10 ** (3 - idx))) % 10
        unit = _SMALL_UNITS[3 - idx]
        if digit == 0:
            if out:
                zero_pending = True
        else:
            if zero_pending:
                out.append("零")
                zero_pending = False
            out.append(_DIGITS[digit] + unit)
    return "".join(out)


def int_to_zh(num: int) -> str:
    if num < 0:
        return "负" + int_to_zh(-num)
    if num == 0:
        return "零"
    if 10 <= num < 20:
        return "十" + ("" if num == 10 else _DIGITS[num - 10])
    if num >= 10 ** 16:
        return _digits_literal(str(num))

    sections: List[int] = []
    rem = num
    while rem > 0:
        sections.append(rem % 10000)
        rem //= 10000

    parts: List[str] = []
    need_zero = False
    for idx in range(len(sections) - 1, -1, -1):
        sec = sections[idx]
        if sec == 0:
            if parts:
                need_zero = True
            continue
        sec_zh = _int_section_to_zh(sec)
        if parts and (need_zero or sec < 1000):
            parts.append("零")
        if idx == len(sections) - 1 and 10 <= sec < 20:
            sec_zh = sec_zh[1:]
        parts.append(sec_zh + _BIG_UNITS[idx])
        need_zero = False
    return "".join(parts)


def num_str_to_zh(raw: str) -> str:
    raw = raw.strip()
    if "." in raw:
        whole, frac = raw.split(".", 1)
        return f"{int_to_zh(int(whole))}点{_digits_literal(frac)}"
    if len(raw) > 1 and raw.startswith("0"):
        return _digits_literal(raw)
    return int_to_zh(int(raw))


def _replace_ymd(m: Match[str]) -> str:
    year, month, day = m.group(1), int(m.group(2)), int(m.group(3))
    if not (1 <= month <= 12 and 1 <= day <= 31):
        return m.group(0)
    return f"{_digits_literal(year)}年{int_to_zh(month)}月{int_to_zh(day)}日"


def _replace_time(m: Match[str]) -> str:
    hour, minute_str, sec_str = int(m.group(1)), m.group(2), m.group(3)
    minute = int(minute_str)
    if not (0 <= hour <= 24 and 0 <= minute <= 59):
        return m.group(0)
    if sec_str is not None:
        sec = int(sec_str)
        if not (0 <= sec <= 59):
            return m.group(0)
        m_part = f"零{int_to_zh(minute)}分" if 0 < minute < 10 else f"{int_to_zh(minute)}分"
        s_part = f"零{int_to_zh(sec)}秒" if 0 < sec < 10 else f"{int_to_zh(sec)}秒"
        return f"{int_to_zh(hour)}点{m_part}{s_part}"
    if minute == 0:
        return f"{int_to_zh(hour)}点"
    if minute < 10:
        return f"{int_to_zh(hour)}点零{int_to_zh(minute)}分"
    return f"{int_to_zh(hour)}点{int_to_zh(minute)}分"


def _replace_percent(m: Match[str]) -> str:
    neg = "负" if m.group(1) else ""
    return f"{neg}百分之{num_str_to_zh(m.group(2))}"


def _replace_fraction(m: Match[str]) -> str:
    num, den = int(m.group(1)), int(m.group(2))
    if den == 0:
        return m.group(0)
    return f"{int_to_zh(den)}分之{int_to_zh(num)}"


def _replace_int(m: Match[str]) -> str:
    raw = m.group(1)
    if len(raw) >= 6 or (len(raw) > 1 and raw.startswith("0")):
        return _digits_literal(raw)
    return int_to_zh(int(raw))


def normalize_zh_spoken_text(text: str) -> str:
    """将中文台词中的阿拉伯数字、日期、时间、百分比、分数、小数等转为自然中文口语。"""
    if not text or not any(ch.isdigit() for ch in text):
        return text or ""

    saved: List[str] = []

    def _shield(m: Match[str]) -> str:
        idx = len(saved)
        saved.append(m.group(0))
        return chr(0xE100 + idx)

    work = _PROTECTED_TOKEN_RE.sub(_shield, text)
    work = _DATE_YMD_RE.sub(_replace_ymd, work)
    work = _YEAR_RE.sub(lambda m: f"{_digits_literal(m.group(1))}年", work)
    work = _TIME_RE.sub(_replace_time, work)
    work = _PERCENT_RE.sub(_replace_percent, work)
    work = _FRACTION_RE.sub(_replace_fraction, work)
    work = _RANGE_RE.sub(lambda m: f"{num_str_to_zh(m.group(1))}到{num_str_to_zh(m.group(2))}", work)
    work = _NEG_TEMP_RE.sub(lambda m: f"零下{num_str_to_zh(m.group(1))}", work)
    work = _NEG_NUM_RE.sub(lambda m: f"负{num_str_to_zh(m.group(1))}", work)
    work = _DECIMAL_RE.sub(lambda m: f"{int_to_zh(int(m.group(1)))}点{_digits_literal(m.group(2))}", work)
    work = _UNIT_NUM_RE.sub(lambda m: num_str_to_zh(m.group(1)), work)
    work = _INT_RE.sub(_replace_int, work)
    work = work.replace("℃", "度")

    for idx, token in enumerate(saved):
        work = work.replace(chr(0xE100 + idx), token)
    return work
