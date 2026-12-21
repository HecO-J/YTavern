# -*- coding: utf-8 -*-
"""SillyTavern 兼容分作用域 Regex 正则管线（支持 /pattern/flags、disabled、placement 与 $1 反向引用）。"""
from __future__ import annotations

import re
from collections import Counter
from typing import Any, Dict, List

import regex

# Only imported expressions go through this budget. Fixed application patterns
# use the standard library. VERSION0 keeps simple sets and case folding.
MATCH_SECONDS = 0.05
MAX_EXPANSION = 1_048_576


class RuleLimitError(ValueError):
    def __init__(self, source: str):
        self.code = source
        super().__init__("世界设定的匹配规则耗时过长，请简化关键词后重试。" if source == "world_rule"
                         else "预设中的正则规则运行过久或替换内容过多，请简化规则后重试。")


_FLAG_MAP = {
    "i": re.IGNORECASE,
    "m": re.MULTILINE,
    "s": re.DOTALL,
    "u": re.UNICODE,
}


def _parse_pattern_and_flags(raw_pat: str) -> tuple[str, int]:
    """兼容标准 Python 正则与 SillyTavern /pattern/flags 写法。"""
    s = raw_pat.strip()
    if len(s) >= 2 and s.startswith("/") and "/" in s[1:]:
        last_slash = s.rfind("/")
        body = s[1:last_slash]
        flags_str = s[last_slash + 1 :]
        if re.fullmatch(r"[gimsuy]*", flags_str):
            flags = 0
            for ch in flags_str:
                flags |= _FLAG_MAP.get(ch, 0)
            return body, flags
    return raw_pat, 0


def _normalize_replacement(raw_repl: str) -> str:
    """将 JS 风格 $1/$2 捕获组引用兼容转为 Python re.sub \\g<1> 写法。"""
    return re.sub(r"(?<!\$)\$(\d+)", r"\\g<\1>", raw_repl or "")


def _compile(pattern: str, flags: int, source: str):
    if len(pattern) > 65536:
        raise RuleLimitError(source)
    return regex.compile(pattern, flags | regex.VERSION0)


def matches_lore_pattern(key: str, text: str, case_sensitive: bool) -> bool | None:
    """None denotes a literal key. Invalid /expressions/ never match."""
    pattern, flags = _parse_pattern_and_flags(key)
    if pattern == key:
        return None
    if not case_sensitive:
        flags |= re.IGNORECASE
    try:
        return _compile(pattern, flags, "world_rule").search(text, timeout=MATCH_SECONDS) is not None
    except TimeoutError:
        raise RuleLimitError("world_rule") from None
    except RuleLimitError:
        raise
    except (regex.error, ValueError, KeyError, OverflowError, RecursionError):
        return False


def _replace(pattern: str, flags: int, replacement: str, text: str, budget: int) -> str:
    compiled = _compile(pattern, flags, "preset_rule")
    if not replacement:
        return compiled.sub("", text, timeout=MATCH_SECONDS)
    available = budget - len(text)
    if "\\" not in replacement and len(replacement) * (len(text) + 1) <= available:
        return compiled.sub(replacement, text, timeout=MATCH_SECONDS)

    # A single expansion can repeat a long capture thousands of times. Check
    # captured spans without allocating the expanded string or copying groups.
    references = Counter()
    if "\\" in replacement and len(replacement) * len(text) > MAX_EXPANSION:
        for token in re.finditer(r"\\(?:\\|[0-7]{3}|g<([^>]+)>|([1-9][0-9]?))", replacement):
            name = token[1] or token[2]
            if name:
                references[int(name) if name.isdecimal() else name] += 1

    def expand(match):
        nonlocal available
        if references:
            remaining = available + match.end() - match.start()
            for name, count in references.items():
                start, end = match.span(name)
                remaining -= (end - start) * count
                if remaining < 0:
                    raise RuleLimitError("preset_rule")
        value = match.expand(replacement)
        available -= len(value) - (match.end() - match.start())
        if available < 0:
            raise RuleLimitError("preset_rule")
        return value

    return compiled.sub(expand, text, timeout=MATCH_SECONDS)


def _rule_matches_scope(rule: Dict[str, Any], scope: str) -> bool:
    s = scope.lower()
    explicit_scope = str(rule.get("scope") or "").lower().strip()
    if explicit_scope:
        return explicit_scope in ("all", s)

    # SillyTavern native flags (markdownOnly / promptOnly / placement)
    if rule.get("markdownOnly") and s not in ("ui", "markdown"):
        return False
    if rule.get("promptOnly") and s not in ("prompt",):
        return False
    placement = rule.get("placement")
    if isinstance(placement, list) and placement:
        if s == "user_input" and 1 not in placement:
            return False
        if s in ("ui", "tts", "memory") and 2 not in placement:
            return False
    return True


def apply_regex_rules(text: str, rules: List[Dict[str, Any]], scope: str) -> str:
    """按顺序执行启用的指定作用域正则规则，安全忽略异常正则语法。"""
    out = text or ""
    budget = len(out) + MAX_EXPANSION
    for r in rules or []:
        if not isinstance(r, dict):
            continue
        if r.get("disabled") is True or not r.get("enabled", True):
            continue
        if not _rule_matches_scope(r, scope):
            continue
        pat_raw = str(r.get("pattern") or r.get("findRegex") or "")
        if not pat_raw:
            continue
        repl = _normalize_replacement(str(r.get("replacement") if r.get("replacement") is not None else (r.get("replaceString") or "")))
        pat_str, flags = _parse_pattern_and_flags(pat_raw)
        try:
            out = _replace(pat_str, flags, repl, out, budget)
        except TimeoutError:
            raise RuleLimitError("preset_rule") from None
        except RuleLimitError:
            raise
        except (regex.error, ValueError, LookupError, OverflowError, RecursionError):
            continue
    return out
