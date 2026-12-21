# -*- coding: utf-8 -*-
"""SillyTavern Chat Completion Preset JSON 完整导入/导出与 Prompt 编排、Cache-Lint 及离线校准估算。"""
from __future__ import annotations

import hashlib
import json
import random
import re
from copy import deepcopy
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

CJK_RE = re.compile(r"[\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]")
ASCII_RE = re.compile(r"[A-Za-z0-9_]")
PICK_MACRO_RE = re.compile(r"\{\{pick::([^}]+)\}\}", re.IGNORECASE)
RANDOM_MACRO_RE = re.compile(r"\{\{random::([^}]+)\}\}", re.IGNORECASE)
COMMENT_MACRO_RE = re.compile(r"\{\{//.*?\}\}", re.DOTALL)
DEFAULT_ADJACENT_EMOTION_RULE = "同一情绪可以自然延续，不为切换而改变语气"


class PromptSources:
    """A disabled marker excludes its input everywhere, including fallback paths.

    Older presets without a marker retain their existing defaults. In a malformed
    order with duplicate entries an explicit opt-out takes precedence.
    """
    def __init__(self, preset: dict):
        order = (preset.get("prompt_order") or [{}])[0].get("order", [])
        specified = {row["identifier"] for row in order}
        self.disabled = {row["identifier"] for row in order if not row.get("enabled", True)}
        self.disabled.update(p["identifier"] for p in preset.get("prompts", [])
                             if p["identifier"] not in specified and not p.get("enabled", True))
        self.history = "chatHistory" not in self.disabled
        self.memory = self.history and "eventCapsules" not in self.disabled
        self.recall = self.memory and "worldInfoAfter" not in self.disabled

    def card(self, data: dict) -> dict:
        selected = dict(data)
        if "charDescription" in self.disabled:
            for key in ("description", "name", "nickname", "system_prompt", "extensions", "character_book",
                        "post_history_instructions", "personality", "scenario"):
                selected.pop(key, None)
        for marker, key in (("charPersonality", "personality"), ("scenario", "scenario"),
                            ("dialogueExamples", "mes_example"),
                            ("post_history_instructions", "post_history_instructions")):
            if marker in self.disabled:
                selected.pop(key, None)
        return selected


# SillyTavern OpenAI preset marker 名到酒馆内部槽位的映射
ST_MARKER_MAP = {
    "main": "main_rules",
    "nsfw": "auxiliary_prompt",
    "jailbreak": "post_history_instructions",
    "worldInfoBefore": "worldInfoBefore",
    "worldInfoAfter": "worldInfoAfter",
    "personaDescription": "personaDescription",
    "charDescription": "charDescription",
    "charPersonality": "charPersonality",
    "scenario": "scenario",
    "dialogueExamples": "dialogueExamples",
    "chatHistory": "chatHistory",
    "enhanceDefinitions": "enhanceDefinitions",
}


def estimate_tokens_offline(text: str, scale: float = 1.0) -> int:
    """不联网、不依赖 tiktoken 的语种分段启发式 Token 估算器，支持 API 返回值 EMA 校准。"""
    if not text:
        return 0
    cjk = len(CJK_RE.findall(text))
    ascii_chars = len(ASCII_RE.findall(text))
    other = max(0, len(text) - cjk - ascii_chars)
    raw = cjk * 0.92 + ascii_chars * 0.28 + other * 0.55
    return max(1, int(round(raw * scale)))


def import_sillytavern_preset(raw_st: Dict[str, Any], preset_name: Optional[str] = None) -> Dict[str, Any]:
    """解析 SillyTavern 真实 Chat Completion Preset JSON：严格遵从 prompt_order[] 启停排序、保留深度与合并策略。"""
    raw_prompts = raw_st.get("prompts") or []
    prompt_by_id: Dict[str, Dict[str, Any]] = {}
    for p in raw_prompts:
        if isinstance(p, dict) and p.get("identifier"):
            prompt_by_id[str(p["identifier"])] = p

    # ST 默认全局顺序 character_id=100001（回退 100000 或首个）
    order_list: List[Dict[str, Any]] = []
    prompt_order = raw_st.get("prompt_order") or []
    if isinstance(prompt_order, list) and prompt_order:
        chosen_po = (
            next((po for po in prompt_order if po.get("character_id") == 100001), None)
            or next((po for po in prompt_order if po.get("character_id") == 100000), None)
            or prompt_order[0]
        )
        if isinstance(chosen_po, dict):
            order_list = chosen_po.get("order") or []

    normalized_prompts: List[Dict[str, Any]] = []
    normalized_order: List[Dict[str, Any]] = []
    slots = []
    for item in order_list:
        ident = str(item.get("identifier", ""))
        # Some compact exports omit built-in marker definitions. Never discard
        # an explicit opt-out merely because the editor has no matching label.
        if (ident not in prompt_by_id and not item.get("enabled", True)
                and ident in {*ST_MARKER_MAP, "eventCapsules", "authorNote", "emotionDirectorGuide"}):
            prompt_by_id[ident] = {"identifier": ident, "name": ident, "marker": True}
        if ident in prompt_by_id:
            slots.append((ident, bool(item.get("enabled", prompt_by_id[ident].get("enabled", True)))))
    seen_ids = {ident for ident, _ in slots}
    # Keep unlisted prompts available in the editor, disabled by default.
    for ident, src in prompt_by_id.items():
        if ident not in seen_ids:
            slots.append((ident, bool(src.get("enabled", False))))

    for ident, enabled in slots:
        src = prompt_by_id[ident]
        mapped_id = ST_MARKER_MAP.get(ident, ident) if ident == "main" or src.get("marker") else ident
        if mapped_id != ident and mapped_id in prompt_by_id:
            mapped_id = ident  # The file also defines a separate prompt using the internal name.
        normalized_prompts.append(
            {
                "identifier": mapped_id,
                "original_identifier": ident,
                "name": str(src.get("name") or mapped_id),
                "role": str(src.get("role") or "system"),
                "marker": bool(src.get("marker", False)),
                "injection_position": int(src.get("injection_position", 0)),
                "injection_depth": int(src.get("injection_depth", 4)),
                "injection_order": int(src.get("injection_order", 100)),
                "forbid_overrides": bool(src.get("forbid_overrides", False)),
                "content": str(src.get("content") or ""),
            }
        )
        normalized_order.append({"identifier": mapped_id, "enabled": enabled})

    # 补上外部 ST preset 缺少的记忆和导演槽位
    existing_ids = {x["identifier"] for x in normalized_order}
    if "eventCapsules" not in existing_ids:
        hist_idx = next((i for i, x in enumerate(normalized_order) if x["identifier"] == "chatHistory"), len(normalized_order))
        normalized_prompts.append(
            {"identifier": "eventCapsules", "name": "长期记忆事件胶囊", "role": "system", "marker": True, "injection_position": 0, "injection_depth": 4, "content": ""}
        )
        normalized_order.insert(hist_idx, {"identifier": "eventCapsules", "enabled": True})
    if "emotionDirectorGuide" not in existing_ids:
        normalized_prompts.append(
            {
                "identifier": "emotionDirectorGuide",
                "name": "语音导演调度标签",
                "role": "system",
                "marker": False,
                "injection_position": 1,
                "injection_depth": 0,
                "content": "当前时间：{{date}} {{time}}（{{weekday}}），距上次聊天：{{idle_duration}}。\n正文控制在 1~5 句自然口语，可按需在句首加 [emo:情绪ID|spd:1.0|smooth:0.0~0.80(可选)] [pause:350]（未写 smooth 自动按跃迁矩阵平滑；刻意急转吐槽写 smooth:0.0，柔和承接写 smooth:0.65），可用情绪：{{available_emotions}}。",
            }
        )
        normalized_order.append({"identifier": "emotionDirectorGuide", "enabled": True})

    out_name = preset_name or str(raw_st.get("name") or "导入的酒馆预设")
    return {
        "name": out_name,
        "id": re.sub(r"[^a-zA-Z0-9_-]+", "_", out_name).strip("_").lower() or "imported_st_preset",
        "source": "sillytavern_imported",
        "temperature": float(raw_st.get("temperature", 0.85)),
        "top_p": float(raw_st.get("top_p", 0.95)),
        "frequency_penalty": float(raw_st.get("frequency_penalty", 0.0)),
        "presence_penalty": float(raw_st.get("presence_penalty", 0.0)),
        "max_tokens": max(1, int(raw_st.get("openai_max_tokens", raw_st.get("max_tokens", 2048)))),
        "squash_system_messages": bool(raw_st.get("squash_system_messages", True)),
        "soft_content_char_limit": max(0, int(raw_st.get("soft_content_char_limit", 340))),
        "strip_stage_actions_for_tts": True,
        "prompts": normalized_prompts,
        "prompt_order": [{"character_id": 100001, "order": normalized_order}],
        "regex_rules": deepcopy(raw_st.get("regex_rules") or []),
        "raw_st_extras": {
            k: v
            for k, v in raw_st.items()
            if k not in ("prompts", "prompt_order", "temperature", "top_p", "frequency_penalty", "presence_penalty")
        },
    }


def export_sillytavern_preset(preset: Dict[str, Any]) -> Dict[str, Any]:
    """导出为标准 SillyTavern Chat Completion Preset JSON（保持 prompts 与 prompt_order 标识严格一致）。"""
    st_prompts = []
    reverse_id_map: Dict[str, str] = {}
    for p in preset.get("prompts", []):
        norm_id = str(p["identifier"])
        orig_id = str(p.get("original_identifier") or norm_id)
        reverse_id_map[norm_id] = orig_id
        st_prompts.append(
            {
                "identifier": orig_id,
                "name": p.get("name", norm_id),
                "role": p.get("role", "system"),
                "marker": bool(p.get("marker", False)),
                "injection_position": int(p.get("injection_position", 0)),
                "injection_depth": int(p.get("injection_depth", 4)),
                "injection_order": int(p.get("injection_order", 100)),
                "forbid_overrides": bool(p.get("forbid_overrides", False)),
                "content": str(p.get("content") or "").replace("{{adjacent_emotion_rule}}", DEFAULT_ADJACENT_EMOTION_RULE),
            }
        )
    po_items = (preset.get("prompt_order") or [{}])[0].get("order", [])
    st_order = [
        {"identifier": reverse_id_map.get(str(x["identifier"]), str(x["identifier"])), "enabled": bool(x.get("enabled", True))}
        for x in po_items
    ]
    out = deepcopy(preset.get("raw_st_extras") or {})
    if "regex_rules" in preset:
        out["regex_rules"] = deepcopy(preset["regex_rules"])
    out.update(
        {
            "temperature": preset.get("temperature", 0.85),
            "top_p": preset.get("top_p", 0.95),
            "frequency_penalty": preset.get("frequency_penalty", 0.0),
            "presence_penalty": preset.get("presence_penalty", 0.0),
            "openai_max_tokens": preset.get("max_tokens", 2048),
            "soft_content_char_limit": preset.get("soft_content_char_limit", 340),
            "squash_system_messages": bool(preset.get("squash_system_messages", True)),
            "prompts": st_prompts,
            "prompt_order": [{"character_id": 100001, "order": st_order}],
        }
    )
    return out


def main_prompt_text(preset: Dict[str, Any], block: Dict[str, Any], card_prompt: str) -> str:
    base = str(block.get("content") or "")
    if (block.get("original_identifier") or block["identifier"]) != "main":
        return f"{base}\n\n{card_prompt}".strip() if card_prompt else base
    prefer_card = (preset.get("raw_st_extras") or {}).get("prefer_character_prompt", True)
    if card_prompt and prefer_card and not block.get("forbid_overrides"):
        return re.sub(r"\{\{original\}\}", lambda _: base, card_prompt, flags=re.IGNORECASE)
    return base


DYNAMIC_PREFIX_MACRO = re.compile(r"\{\{\s*(?:(?:time|date|weekday|idle_duration)\s*|(?:random|pick)\s*::[^}]*?)\}\}", re.I)


class PrefixCacheError(ValueError):
    def __init__(self, issues):
        self.result = {"passed": False, "issues": issues}
        super().__init__("；".join(issue["message"] for issue in issues))


def lint_preset_prefix_cache(preset: Dict[str, Any], *, engine_version: str = "legacy",
                             static_blocks=None, messages=None, boundary_idx=None) -> List[str]:
    """Cache-Lint：检测是否因在静态头部前误放动态宏/绿灯世界书导致 DeepSeek 前缀缓存失效。"""
    warnings: List[str] = []
    order = (preset.get("prompt_order") or [{}])[0].get("order", [])
    by_id = {p["identifier"]: p for p in preset.get("prompts", [])}

    if engine_version == "v2":
        if static_blocks is None:
            static_blocks = [(i["identifier"], by_id[i["identifier"]].get("content", "")) for i in order
                             if i.get("enabled", True) and i["identifier"] in by_id
                             and not by_id[i["identifier"]].get("injection_position", 0)
                             and i["identifier"] not in ("authorNote", "worldInfoAfter", "emotionDirectorGuide")]
        issues = []
        for label, text in static_blocks:
            if DYNAMIC_PREFIX_MACRO.search(COMMENT_MACRO_RE.sub("", text)):
                issues.append({"code": "dynamic_macro", "block": label, "message": f"{label} 含有时间或随机宏"})
        if messages is not None:
            if (not isinstance(boundary_idx, int) or not 0 < boundary_idx <= len(messages)
                    or any(m["role"] != "system" or m.get("_ephemeral_tail") for m in messages[:boundary_idx])
                    or any(m["role"] == "system" and not m.get("_ephemeral_tail") for m in messages[boundary_idx:])):
                issues.append({"code": "prefix_boundary", "block": "L1/L2", "message": "静态前缀和瞬时消息的边界无效"})
        if issues:
            raise PrefixCacheError(issues)
        return []

    seen_dynamic = False
    dynamic_triggers = {"worldInfoAfter", "authorNote"}
    for item in order:
        if not item.get("enabled", True):
            continue
        ident = item["identifier"]
        p = by_id.get(ident, {})
        content = str(p.get("content") or "")
        pos = int(p.get("injection_position", 0))
        if pos == 0:
            if ident in dynamic_triggers or "{{time}}" in content or "{{date}}" in content or "{{random" in content.lower():
                seen_dynamic = True
                if ident in ("worldInfoAfter",) or "{{time}}" in content:
                    warnings.append(f"区块 [{p.get('name', ident)}] 含实时动态内容却使用相对前排位置，可能提前截断头部前缀缓存。")
            if seen_dynamic and ident in ("charDescription", "dialogueExamples", "personaDescription"):
                warnings.append(f"静态基石 [{p.get('name', ident)}] 排在了动态块之后，建议一键重排至最前以保住 90% 缓存命中率。")
    return warnings


def render_macros(text: str, context: Dict[str, str], turn_seed: str = "0") -> str:
    """确定性宏替换（支持 {{// 注释}}、{{pick::A::B}}、{{random::A::B}}、{{newline}} 与 {{trim}}）。"""
    out = COMMENT_MACRO_RE.sub("", text or "")

    def _pick_repl(m: re.Match[str]) -> str:
        opts = m.group(1).split("::")
        if not opts:
            return ""
        h = int(hashlib.md5((turn_seed + ":" + m.group(1)).encode("utf-8")).hexdigest(), 16)
        return opts[h % len(opts)]

    def _random_repl(m: re.Match[str]) -> str:
        opts = [x for x in m.group(1).split("::") if x != ""]
        return random.choice(opts) if opts else ""

    out = PICK_MACRO_RE.sub(_pick_repl, out)
    out = RANDOM_MACRO_RE.sub(_random_repl, out)
    out = re.sub(r"\{\{newline\}\}", "\n", out, flags=re.IGNORECASE)
    for k, v in context.items():
        out = re.sub(r"\{\{" + re.escape(k) + r"\}\}", lambda _: str(v), out, flags=re.IGNORECASE)
    out = re.sub(r"[ \t]*\{\{trim\}\}[ \t]*", "", out, flags=re.IGNORECASE)
    return out.strip()
