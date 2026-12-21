# -*- coding: utf-8 -*-
"""SillyTavern 兼容 World Info（世界书）引擎：支持驼峰/蛇形双格式、uid:0 修复、蓝绿灯分流、递归与 sticky/cooldown。"""
from __future__ import annotations

import hashlib
import re
import sys
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from backend.core.local_data import LocalDataError, read_json_file
from backend.prompt.regex_pipeline import matches_lore_pattern


@dataclass
class WorldInfoState:
    """单会话的世界书防抖记忆态（sticky 锁存与 cooldown 冷却）。"""

    sticky_remaining: Dict[str, int] = field(default_factory=dict)
    cooldown_remaining: Dict[str, int] = field(default_factory=dict)


def _wi_bool(entry: Dict[str, Any], snake: str, camel: str, default: bool = False) -> bool:
    if snake in entry and entry[snake] is not None:
        return bool(entry[snake])
    if camel in entry and entry[camel] is not None:
        return bool(entry[camel])
    return default


def _wi_int(entry: Dict[str, Any], snake: str, camel: str = "", default: int = 0) -> int:
    val = entry.get(snake)
    if val is None and camel:
        val = entry.get(camel)
    try:
        return int(val) if val is not None else default
    except (ValueError, TypeError, OverflowError):
        return default


def _keys(raw: Any) -> list[str]:
    """Keep array keys literal. In plaintext lists, commas inside /.../ are data."""
    if isinstance(raw, str):
        keys = []
        start = 0
        while start < len(raw):
            while start < len(raw) and raw[start].isspace():
                start += 1
            end = start
            if raw.startswith("/", start):
                end += 1
                while end < len(raw) and raw[end] != "/":
                    end += 2 if raw[end] == "\\" else 1
                if end >= len(raw):
                    end = start
            while end < len(raw) and raw[end] not in ",，":
                end += 1
            if key := raw[start:end].strip():
                keys.append(key)
            start = end + 1
        return keys
    if not isinstance(raw, (list, tuple)):
        return []
    return [str(k).strip() for k in raw if k is not None and str(k).strip()]


def _wi_uid(entry: Dict[str, Any], idx: int) -> str:
    uid_val = entry.get("uid")
    if uid_val is not None and str(uid_val).strip() != "":
        return str(uid_val)
    comment = entry.get("comment")
    return str(comment) if comment else f"wi_{idx}"


def _passes_probability(entry: dict, uid: str, turn_count: int, scope: str) -> bool:
    if not _wi_bool(entry, "use_probability", "useProbability", True):
        return True
    chance = entry.get("probability")
    if chance is None:
        return True
    try:
        chance = float(chance)
    except (ValueError, TypeError):
        return True
    if chance >= 100:
        return True
    if chance <= 0:
        return False
    seed = f"{scope}\0{turn_count}\0{uid}".encode("utf-8")
    roll = int.from_bytes(hashlib.sha256(seed).digest()[:8], "big")
    return roll / 2**64 < chance / 100


def _match_single_key(text: str, key: str, case_sensitive: bool = False, whole_word: bool = False) -> bool:
    if not key:
        return False
    if key.startswith("/"):
        matched = matches_lore_pattern(key, text, case_sensitive)
        if matched is not None:
            return matched

    flags = 0 if case_sensitive else re.IGNORECASE
    if whole_word and re.fullmatch(r"[A-Za-z0-9_]+", key):
        return bool(re.search(rf"\b{re.escape(key)}\b", text, flags))
    if case_sensitive:
        return key in text
    return key.lower() in text.lower()


def extract_matched_keys(entry: Dict[str, Any], haystack: str) -> List[str]:
    """提取在 haystack 中实际命中的主关键词/次关键词（用于透视弹窗关键词高亮）。"""
    case_sen = _wi_bool(entry, "case_sensitive", "caseSensitive", False)
    whole = _wi_bool(entry, "match_whole_words", "matchWholeWords", False)
    keys = _keys(entry.get("keys") or entry.get("key"))
    sec = _keys(entry.get("secondary_keys") or entry.get("keysecondary"))
    hits = [k for k in keys if _match_single_key(haystack, k, case_sen, whole)]
    if entry.get("selective", True) is not False:
        hits.extend(k for k in sec if _match_single_key(haystack, k, case_sen, whole))
    return list(dict.fromkeys(hits))


def _entry_matches(entry: Dict[str, Any], haystack: str) -> bool:
    case_sen = _wi_bool(entry, "case_sensitive", "caseSensitive", False)
    whole = _wi_bool(entry, "match_whole_words", "matchWholeWords", False)
    prim_keys = _keys(entry.get("keys") or entry.get("key"))
    if not prim_keys or not any(_match_single_key(haystack, k, case_sen, whole) for k in prim_keys):
        return False

    if entry.get("selective") is False:
        return True

    sec_keys = _keys(entry.get("secondary_keys") or entry.get("keysecondary"))
    if not sec_keys:
        return True
    logic = str(entry.get("selectiveLogic", "AND_ANY")).upper()
    hits = [_match_single_key(haystack, k, case_sen, whole) for k in sec_keys]
    if logic in ("AND_ANY", "0"):
        return any(hits)
    if logic in ("NOT_ALL", "1"):
        return not all(hits)
    if logic in ("NOT_ANY", "2"):
        return not any(hits)
    if logic in ("AND_ALL", "3"):
        return all(hits)
    return any(hits)


def _is_disabled(entry: Dict[str, Any]) -> bool:
    if "disable" in entry and entry["disable"] is not None:
        return bool(entry["disable"])
    if "enabled" in entry and entry["enabled"] is not None:
        return not bool(entry["enabled"])
    return False


def parse_entries_container(raw: Any) -> List[Dict[str, Any]]:
    if isinstance(raw, dict) and isinstance(raw.get("entries"), dict):
        return list(raw["entries"].values())
    if isinstance(raw, dict) and isinstance(raw.get("entries"), list):
        return list(raw["entries"])
    if isinstance(raw, list):
        return list(raw)
    return []


def world_info_book(raw: Any) -> dict:
    """Accept legacy top-level arrays and ST dictionaries without dropping extension fields."""
    doc = {"entries": raw} if isinstance(raw, list) else raw
    if not isinstance(doc, dict) or not isinstance(doc.get("entries"), (dict, list)):
        raise ValueError("缺少词条列表，请选择世界设定文件。")
    entries = parse_entries_container(doc)
    for i, entry in enumerate(entries, 1):
        if not isinstance(entry, dict) or not isinstance(entry.get("content"), (str, type(None))):
            raise ValueError(f"世界设定第 {i} 条格式不正确，请检查词条和正文。")
        for field in ("key", "keys", "secondary_keys", "keysecondary"):
            keys = entry.get(field)
            if keys is not None and not isinstance(keys, (str, list)):
                raise ValueError(f"世界设定第 {i} 条的关键词格式不正确。")
    return {**doc, "entries": entries}


def read_world_info(path: Path) -> dict | None:
    warning = "世界设定无法读取，已保留原文件。请检查词条格式或从备份恢复。"
    raw = read_json_file(path, warning)
    if raw is None:
        return None
    try:
        return world_info_book(raw)
    except ValueError:
        raise LocalDataError(warning) from None


class WorldInfoEngine:
    """区分蓝灯常驻（进入静态前缀）与绿灯按需触发（进入尾部动态区）。"""

    def __init__(self, entries: Optional[List[Dict[str, Any]]] = None, *, character_entries=None) -> None:
        self.entries: List[Dict[str, Any]] = entries or []
        self.character_entries = character_entries or []

    def _identified_entries(self):
        for source, entries in (("world", self.entries), ("card", self.character_entries)):
            for idx, entry in enumerate(entries):
                if isinstance(entry, dict) and not _is_disabled(entry):
                    yield f"{source}:{_wi_uid(entry, idx)}", entry

    @classmethod
    def from_file(cls, path: Path) -> "WorldInfoEngine":
        doc = read_world_info(path)
        return cls(doc["entries"] if doc else [])

    def get_constant_entries(self, turn_count: int = 1, scope: str = "") -> List[Dict[str, Any]]:
        """所有蓝灯常驻条目：归入静态前缀区吃满缓存。"""
        out = [e for uid, e in self._identified_entries()
               if e.get("constant") and _passes_probability(e, uid, turn_count, scope)]
        out.sort(key=lambda e: _wi_int(e, "order", default=100))
        return out

    def replay_timers(self, messages, scope: str, estimate_tokens_fn) -> WorldInfoState:
        """Rebuild the timers from visible turns preceding a saved reply."""
        state = WorldInfoState()
        entries = [e for _, e in self._identified_entries() if not e.get("constant")]
        if not any(e.get("sticky") or e.get("cooldown") for e in entries):
            return state
        depth = max(6, max(_wi_int(e, "scan_depth", "scanDepth") for e in entries))
        recent = deque(maxlen=min(depth, sys.maxsize))
        turn = 0
        for message in messages:
            text = message.get("display_text") or message.get("raw_content")
            if message.get("role") == "user":
                turn += 1
            elif message.get("role") == "assistant" and turn and text:
                _, state = self.scan_dynamic_entries(list(recent), turn, state,
                                                     estimate_tokens_fn=estimate_tokens_fn, scope=scope)
            if text:
                recent.append(str(text))
        return state

    def scan_dynamic_entries(
        self,
        recent_messages: List[str],
        turn_count: int,
        state: Optional[WorldInfoState] = None,
        scan_depth: int = 6,
        max_recursion_steps: int = 2,
        token_budget: int = 900,
        estimate_tokens_fn=None,
        scope: str = "",
    ) -> Tuple[List[Dict[str, Any]], WorldInfoState]:
        """按绿灯触发 + 递归扫描 + sticky/cooldown/delay + 互斥组与预算剪枝。"""
        previous = state or WorldInfoState()
        st = WorldInfoState()
        est = estimate_tokens_fn or (lambda s: max(1, int(len(s) * 0.75)))
        haystack = "\n".join(recent_messages[-max(1, scan_depth) :])

        activated: Dict[str, Dict[str, Any]] = {}
        eligible = []
        for uid, e in self._identified_entries():
            if e.get("constant") or turn_count < _wi_int(e, "delay"):
                continue
            sticky = previous.sticky_remaining.get(uid, 0)
            cooldown = previous.cooldown_remaining.get(uid, 0)
            if sticky:
                activated[uid] = e
                if sticky > 1:
                    st.sticky_remaining[uid] = sticky - 1
                elif (period := _wi_int(e, "cooldown")) > 0:
                    st.cooldown_remaining[uid] = period
                continue
            if cooldown:
                if cooldown > 1:
                    st.cooldown_remaining[uid] = cooldown - 1
                continue
            if not _passes_probability(e, uid, turn_count, scope):
                continue
            eligible.append((uid, e))
            if _wi_bool(e, "delay_until_recursion", "delayUntilRecursion", False):
                continue
            entry_depth = _wi_int(e, "scan_depth", "scanDepth", 0)
            local_haystack = "\n".join(recent_messages[-entry_depth:]) if entry_depth > 0 else haystack
            if _entry_matches(e, local_haystack):
                activated[uid] = e

        for _ in range(max_recursion_steps):
            rec_texts = [
                str(e.get("content", ""))
                for e in activated.values()
                if not _wi_bool(e, "prevent_recursion", "preventRecursion", False)
            ]
            if not rec_texts:
                break
            rec_haystack = "\n".join(rec_texts)
            added = False
            for uid, e in eligible:
                if uid in activated:
                    continue
                if _wi_bool(e, "exclude_recursion", "excludeRecursion", False):
                    continue
                if _entry_matches(e, rec_haystack):
                    activated[uid] = e
                    added = True
            if not added:
                break

        by_group: Dict[str, Tuple[int, str]] = {}
        for uid, e in activated.items():
            grp = str(e.get("group") or "").strip()
            if not grp:
                continue
            w = _wi_int(e, "group_weight", "groupWeight", 100)
            if grp not in by_group or w > by_group[grp][0]:
                by_group[grp] = (w, uid)
        winning_group_uids = {v[1] for v in by_group.values()}
        filtered = [(uid, e) for uid, e in activated.items() if not str(e.get("group") or "").strip() or uid in winning_group_uids]

        filtered.sort(key=lambda pair: _wi_int(pair[1], "order", default=100), reverse=True)
        chosen: List[Tuple[str, Dict[str, Any]]] = []
        used_tokens = 0
        for uid, e in filtered:
            tok = est(str(e.get("content", "")))
            if chosen and used_tokens + tok > token_budget:
                continue
            used_tokens += tok
            chosen.append((uid, e))

        for uid, e in chosen:
            if uid in previous.sticky_remaining:
                continue
            sticky = _wi_int(e, "sticky")
            cooldown = _wi_int(e, "cooldown")
            if sticky > 1:
                st.sticky_remaining[uid] = sticky - 1
            elif cooldown > 0:
                st.cooldown_remaining[uid] = cooldown

        chosen.sort(key=lambda pair: _wi_int(pair[1], "order", default=100))
        return [e for _, e in chosen], st
