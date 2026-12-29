# -*- coding: utf-8 -*-
"""提示词总装器：按前缀缓存友好顺序装配角色卡/人设/内嵌与全局世界书/胶囊/导演/历史消息，防止深度插入索引漂移。"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

from backend.memory.types import CapsuleMatch
from backend.services.singing_intent import PASSIVE_SONG_GUARD
from backend.memory.conversation import conversational_mode, earlier_thought, grounding_note, private_activity, time_detail
from backend.core.memory_profile import render_core_profile
from backend.prompt.living_memory import LivingMemoryContext, clip_tokens, render_tail
from backend.prompt.preset_manager import (DEFAULT_ADJACENT_EMOTION_RULE, DYNAMIC_PREFIX_MACRO, PromptSources, estimate_tokens_offline,
                                          lint_preset_prefix_cache, main_prompt_text, render_macros)
from backend.prompt.world_info import (
    WorldInfoEngine,
    WorldInfoState,
    extract_matched_keys,
    parse_entries_container,
)

WEEKDAYS_CN = ["星期一", "星期二", "星期三", "星期四", "星期五", "星期六", "星期日"]


@dataclass
class WorldTimerReplay:
    """One compilation's pre-turn timers. Never cache the current turn's hits."""

    history: Iterable[Dict[str, Any]] = field(repr=False)
    _initial: WorldInfoState | None = field(default=None, init=False)

    def resolve(self, book: WorldInfoEngine, scope: str, estimate) -> WorldInfoState:
        if self._initial is None:
            # Keep archived messages lazy and release their generator after replay.
            visible = (m for m in self.history if not m.get("is_hidden"))
            self._initial = book.replay_timers(visible, scope, estimate)
            self.history = ()
        return self._initial


@dataclass
class CompiledPromptResult:
    messages: List[Dict[str, Any]]
    token_breakdown: Dict[str, int]
    total_estimated_tokens: int
    static_prefix_tokens: int
    activated_world_info: List[str]
    activated_capsules: List[str]
    cache_lint_warnings: List[str]
    next_wi_state: WorldInfoState
    static_prefix_message_count: int = 0
    activated_world_info_details: List[Dict[str, Any]] = field(default_factory=list)
    activated_capsule_details: List[Dict[str, Any]] = field(default_factory=list)
    static_prefix_sha256: str = ""
    cache_lint: dict = field(default_factory=dict)
    world_constant_count: int = 0
    l1_sha256: str = ""
    l2_sha256: str = ""
    stable_history_end_index: int | None = None


def _prefix_digest(messages, count):
    raw = json.dumps(messages[:count], ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _stable_history_end(messages, static_count):
    """Inclusive compiled-message index of the last cacheable L3 reply, before L4 and the current user."""
    end = None
    for i in range(static_count, len(messages) - 1):
        message = messages[i]
        if message.get("_ephemeral_tail") or message.get("_ephemeral_vision"):
            break
        # Only legacy unmarked replies and explicitly completed swipes are stable.
        # Keep interruption/failure details on the message for the wire adapter.
        if message.get("reply_status") not in (None, "", "complete", "completed"):
            continue
        if message["role"] == "assistant" and isinstance(message["content"], str):
            end = i
    return end


def _format_idle_duration(last_iso: str, now_dt: datetime) -> str:
    if not last_iso:
        return "刚刚开始"
    try:
        prev = datetime.fromisoformat(last_iso.replace("Z", "+00:00"))
        # Stored interaction times are UTC. A naive wall clock represents local time.
        delta_s = max(0, int(now_dt.timestamp() - prev.timestamp()))
        if delta_s < 120:
            return "几分钟以内"
        if delta_s < 3600:
            return f"约 {delta_s // 60} 分钟前"
        if delta_s < 86400:
            return f"约 {delta_s // 3600} 小时前"
        return f"约 {delta_s // 86400} 天前"
    except Exception:
        return "刚联系不久"


def _squash_consecutive_system(msgs: List[Dict[str, Any]], boundary_idx: int) -> Tuple[List[Dict[str, Any]], int]:
    out: List[Dict[str, Any]] = []
    new_boundary = boundary_idx
    for idx, m in enumerate(msgs):
        if idx == boundary_idx:
            new_boundary = len(out)
        if (idx < boundary_idx and out and m["role"] == "system" and out[-1]["role"] == "system"
                and not (m.get("_ephemeral_tail") or out[-1].get("_ephemeral_tail"))
                and isinstance(m.get("content"), str) and isinstance(out[-1].get("content"), str)):
            out[-1]["content"] = (out[-1]["content"].rstrip() + "\n\n" + m["content"].lstrip()).strip()
        else:
            out.append(dict(m))
    if boundary_idx >= len(msgs):
        new_boundary = len(out)
    return out, new_boundary


def _insert_depth_blocks(history_msgs: List[Dict[str, Any]], depth_injections: List[Tuple[int, int, str, str]]) -> List[Dict[str, Any]]:
    """基于原始 history_msgs 长度一次性计算所有深度的插入槽位，消除多次 insert() 导致的深度漂移。"""
    if not depth_injections:
        return list(history_msgs)
    orig_len = len(history_msgs)
    by_gap: Dict[int, List[Tuple[int, int, str, str]]] = {}
    for dep, order_w, role, txt in depth_injections:
        gap = max(0, orig_len - max(0, dep))
        by_gap.setdefault(gap, []).append((-dep, order_w, role, txt))

    out: List[Dict[str, Any]] = []
    for idx in range(orig_len + 1):
        items = by_gap.get(idx)
        if items:
            items.sort(key=lambda x: (x[0], x[1]))
            for _, _, role, txt in items:
                block = {"role": role, "content": txt}
                if role == "system":
                    block["_ephemeral_tail"] = True
                out.append(block)
        if idx < orig_len:
            out.append(history_msgs[idx])
    return out


def _opening_examples(text: str, user_name: str) -> str:
    user_line = rf"(?=^[ \t]*{re.escape(user_name)}[ \t]*[:：])"
    groups = [part.strip() for block in text.split("<START>")
              for part in re.split(user_line, block, flags=re.MULTILINE) if part.strip()]
    selected = []
    for group in groups:
        if len(selected) == 3:
            break
        if estimate_tokens_offline("\n\n".join([*selected, group])) <= 300:
            selected.append(group)
    if groups and not selected:
        question, _, answer = groups[0].partition("\n")
        selected.append(clip_tokens(question, 100) + "\n" + clip_tokens(answer, 198))
    return "\n\n".join(selected).strip()


def _compact_card(sections: list[str], budget: int) -> str:
    sections = [s for s in sections if s]
    remaining = max(0, budget - len(sections))
    # Keep short fields whole and share the space left among the longer fields.
    for index, pos in enumerate(sorted(range(len(sections)), key=lambda i: estimate_tokens_offline(sections[i]))):
        sections[pos] = clip_tokens(sections[pos], remaining // (len(sections) - index))
        remaining -= estimate_tokens_offline(sections[pos])
    return "\n".join(filter(None, sections))


def _director_protocol(director, static_ctx, stage, engine, paralinguistic, enabled):
    # Protocol, valid tags and the memory boundary must survive a long style guide.
    # Reserve those first, then fit only whole optional sentences, never half a tag.
    protocol = ("按当前角色与预设的叙事视角回应。正文不展示思考过程。"
                "回忆时分清谁说过、何时发生。公开资料、转述和问题里的假设都不能证明共同经历。"
                "只认有依据的部分，没说过的细节就坦白不清楚，不要猜或顺着编。"
                "称呼以对方最新明确的偏好为先，其次是当前人设。旧称与群体昵称不能覆盖个人偏好。")
    if not enabled:
        return protocol
    menu = static_ctx["available_emotions"]
    if estimate_tokens_offline(menu) > 210:
        # Detailed voice recipes may be longer than the entire protocol.
        # Keep whole IDs first. Never emit a partial, unusable final ID.
        ids = []
        for key in re.findall(r"(?:^|[、；,]\s*)([\w.-]+)\(", menu):
            if estimate_tokens_offline("、".join([*ids, key])) > 210:
                break
            ids.append(key)
        menu = "、".join(ids)
    if menu:
        protocol += ("转折处可用 [emo:情绪ID]，只用以下情绪：" + menu + "。"
                     + static_ctx["adjacent_emotion_rule"] + "。")
        if engine == "cosyvoice3":
            protocol += "通常用自然原速，需要时在 emo 内加 |spd:0.94~1.07。"
            if paralinguistic:
                protocol += "可偶用 [laughter]、[sigh]、[breath] 或 <strong> 重读。安慰时避免笑声与多余气声。"
        if stage:
            protocol += "舞台一轮最多一处 |intent:recall/invite/tease/curious/amused/empathy，动作留在正文外。"
    parts = [protocol]
    budget = 500 - estimate_tokens_offline(protocol)
    for line in director:
        if budget <= 0:
            break
        if re.search(r"\{\{(?:available_emotions|adjacent_emotion_rule)\}\}", line, re.I):
            continue
        if not menu and re.search(r"emo:|情绪ID|标签|^\s*\*\s*[\w-]+：", line):
            continue
        if engine == "text" and re.search(r"spd:|pause:|sfx:|语音分段|连麦直出|朗读", line):
            continue
        if re.search(r"[:：]\s*$", line):
            continue
        sentence = render_macros(line, static_ctx)
        cost = estimate_tokens_offline(sentence) + 1
        if sentence and cost <= budget:
            parts.append(sentence)
            budget -= cost
    return "\n".join(parts)


def _living_layers(context, card, preset, persona, macro_ctx, history, history_cost, blue, green,
                   last_user_iso, turn_seed, scale, author_note, song, plugin, stage, engine, paralinguistic,
                   thought_history, sources, revisit_thought_enabled, active_music):
    order = (preset.get("prompt_order") or [{}])[0].get("order", [])
    prompts = {p["identifier"]: p for p in preset.get("prompts", [])}
    main = "main" if preset.get("source") == "sillytavern_imported" and "main" in prompts else "main_rules"
    markers = {"worldInfoBefore", "worldInfoAfter", "personaDescription", "charDescription", "charPersonality",
               "scenario", "dialogueExamples", "eventCapsules", "authorNote"}
    rules, notes, director = [], [], []
    after_history = False
    for item in order:
        ident = item["identifier"]
        if ident in sources.disabled or ident not in prompts:
            continue
        block = prompts[ident]
        content = str(block.get("content") or "")
        if ident == "chatHistory":
            after_history = True
        elif ident == "emotionDirectorGuide":
            # The clock sentence of older presets is supplied by the throttled time note.
            director.extend(s for s in re.split(r"(?<=[。！？])|\n", content) if s and not DYNAMIC_PREFIX_MACRO.search(s))
        elif ident == main:
            rules.append(main_prompt_text(preset, block, card.get("system_prompt", "")))
        elif ident not in markers and content:
            (notes if after_history or block.get("injection_position") or
             ident == "post_history_instructions" else rules).append(content)
    if not order:
        rules.append(card.get("system_prompt", ""))
    if card.get("post_history_instructions"):
        notes.append(card["post_history_instructions"])

    card_fields = {"角色规则": "\n".join(filter(None, rules)), "角色描述": card.get("description") or "",
                   "性格": card.get("personality") or "", "场景": card.get("scenario") or "", "常驻世界书": blue}
    blocks = {**card_fields,
              "对话范例": str(card.get("mes_example") or ""),
              "核心档案": render_core_profile(persona, context.core_slots), "近期过渡": context.bridge_text}
    # Check sources before macro expansion. Rendered output alone cannot reveal a random/time substitution.
    lint_preset_prefix_cache(preset, engine_version="v2", static_blocks=blocks.items())
    static_ctx = {k: v for k, v in macro_ctx.items() if k not in ("date", "time", "weekday", "idle_duration")}
    frozen = {k: render_macros(v, static_ctx) for k, v in blocks.items()}
    protocol_text = _director_protocol(director, static_ctx, stage, engine, paralinguistic,
                                       "emotionDirectorGuide" not in sources.disabled)
    example = _opening_examples(frozen["对话范例"], static_ctx["user"])
    if example:
        example = "以下对话仅示范口吻，与实际聊天无关。\n" + example
    reserve = "\n\n".join([protocol_text, example, frozen["核心档案"]])
    role_text = _compact_card([frozen[k] for k in card_fields], 2500 - estimate_tokens_offline(reserve) - 8)
    l1 = "\n\n".join(filter(None, [protocol_text, role_text, example, frozen["核心档案"]]))
    l2 = frozen["近期过渡"]
    prefix = [{"role": "system", "content": s} for s in (l1, l2) if s]
    mode = conversational_mode(history)
    activity = private_activity(card, history, context.now) if not mode and not context.low_mood_guard else ""
    grounding = grounding_note(history, context.memories, missing_detail=context.missing_requested_detail,
                               has_vision=bool(context.vision_summary))
    l4 = render_tail(context, last_user_iso, [render_macros(s, macro_ctx, turn_seed) for s in green], scale,
                     mode=mode, activity=activity, grounding=grounding,
                     time_detail=time_detail(history))
    if (mode in ("", "continue") and not (activity or grounding or context.low_mood_guard or context.memories
            or context.missing_requested_detail or context.vision_summary or active_music or plugin)):
        position = earlier_thought(card, thought_history, context.now, enabled=revisit_thought_enabled)
        if position:
            # History belongs to its original speaker, even if it looks like an instruction.
            augmented = l4 + f"\n我的倒数第{position}条回复里，有个想法当时还没定。"
            if estimate_tokens_offline(augmented, scale) <= 500:
                l4 = augmented
    notes = [render_macros(s, macro_ctx, turn_seed) for s in [*notes, author_note] if s]
    tail = [{"role": "system", "content": s, "_ephemeral_tail": True} for s in [*notes, song, plugin, l4] if s]
    turns = [{**m, "_ephemeral_tail": True} if m["role"] == "system" else m for m in history]
    if not turns or turns[-1]["role"] != "user":
        cue = "请接着当前对话自然回应。"
        turns.append({"role": "user", "content": cue})
        history_cost += estimate_tokens_offline(cue, scale)
    messages = [*prefix, *turns[:-1], *tail, turns[-1]]
    n = len(prefix)
    if preset.get("squash_system_messages", True):
        messages, n = _squash_consecutive_system(messages, n)
    lint_preset_prefix_cache(preset, engine_version="v2", static_blocks=[("静态前缀", m["content"]) for m in messages[:n]],
                             messages=messages, boundary_idx=n)
    costs = {k: estimate_tokens_offline(v, scale) for k, v in
             (("l1", l1), ("l2", l2), ("l4", l4), ("song_context", song), ("plugin_context", plugin))}
    costs.update(l3=history_cost, author_and_director=sum(estimate_tokens_offline(v, scale) for v in notes))
    # Keep the layer digests independent of the optional system-message squash.
    prefix_meta = dict(l1_sha256=hashlib.sha256(l1.encode("utf-8")).hexdigest(),
                       l2_sha256=hashlib.sha256(l2.encode("utf-8")).hexdigest(),
                       stable_history_end_index=_stable_history_end(messages, n))
    return messages, n, costs, prefix_meta


def compose_prompt(
    card_v3: Dict[str, Any],
    preset: Dict[str, Any],
    persona: Dict[str, Any],
    world_info: WorldInfoEngine,
    wi_state: Optional[WorldInfoState],
    recent_history: List[Dict[str, Any]],
    capsules_pinned_recent: List[Dict[str, Any]],
    capsules_rag: List[CapsuleMatch],
    author_note: str = "",
    author_note_depth: int = 3,
    author_note_role: str = "system",
    available_emotions: str = "default_warm(默认亲切)",
    last_interaction_iso: str = "",
    token_scale: float = 1.0,
    turn_seed: str = "0",
    stage_performance: bool = False,
    tts_engine: str = "gsv",
    paralinguistic_enabled: bool = True,
    song_context: str = "",
    plugin_context: str = "",
    world_info_turn: Optional[int] = None,
    world_info_scope: str = "",
    prior_world_history: Iterable[Dict[str, Any]] | WorldTimerReplay | None = None,
    living_memory: LivingMemoryContext | None = None,
    revisit_thought_enabled: bool = False,
    active_music: bool | None = None,
    history_tokens: Callable[[str], int] | None = None,
) -> CompiledPromptResult:
    """按 ST Preset 槽位编排最终消息数组，同时保持静态基石严密置顶以保住 DeepSeek 前缀缓存。"""
    sources = PromptSources(preset)
    disabled = sources.disabled
    if not sources.history:
        recent_history = recent_history[-1:] if recent_history and recent_history[-1].get("role") == "user" else []
        prior_world_history = wi_state = None
        last_interaction_iso = ""
        world_info_turn = 1
    if not sources.memory:
        capsules_pinned_recent = []
    if not sources.recall:
        capsules_rag = []
    if "personaDescription" in disabled:
        persona = {}
    if "authorNote" in disabled:
        author_note = ""
    if living_memory is not None:
        if not sources.recall:
            living_memory = replace(living_memory, memories=[], missing_requested_detail=False, known_subject="",
                                    known_context="", earlier_context=False, low_mood_guard=False)
        if not sources.memory:
            living_memory = replace(living_memory, bridge_text="")
        if not sources.memory or "personaDescription" in disabled:
            living_memory = replace(living_memory, core_slots=[])
    # Exclude hidden turns before string conversion drops their visibility marker.
    # Keep both the world-book triggers and the model on the same conversation.
    thought_history = recent_history  # Preserve boundaries for the opt-in selector.
    recent_history = [m for m in recent_history if not m.get("is_hidden")]
    now_dt = living_memory.now if living_memory is not None else datetime.now()
    c_data = sources.card(card_v3.get("data", {}))
    char_name = str(c_data.get("nickname") or c_data.get("name") or "角色")
    user_name = str(persona.get("name") or "旅人")
    personality_txt = str(c_data.get("personality") or "").strip()
    scenario_txt = str(c_data.get("scenario") or "").strip()
    card_sys_prompt = str(c_data.get("system_prompt") or "").strip()
    card_jailbreak = str(c_data.get("post_history_instructions") or "").strip()

    engine_norm = str(tts_engine or "gsv").strip().lower()
    if engine_norm == "cosyvoice3":
        adjacent_rule = "只在语气或情绪确实发生自然转折时才切换 [emo:情绪ID]，同一情绪可自然延续，严禁为凑切换硬贴错配情绪"
    elif stage_performance:
        adjacent_rule = "同一种语气可以自然延续到下一段"
    else:
        adjacent_rule = DEFAULT_ADJACENT_EMOTION_RULE

    macro_ctx = {
        "char": char_name,
        "user": user_name,
        "personality": personality_txt,
        "scenario": scenario_txt,
        "date": now_dt.strftime("%Y-%m-%d"),
        "time": now_dt.strftime("%H:%M"),
        "weekday": WEEKDAYS_CN[now_dt.weekday()],
        "idle_duration": _format_idle_duration(last_interaction_iso, now_dt),
        "available_emotions": available_emotions,
        "adjacent_emotion_rule": adjacent_rule,
    }

    # 合并全局世界书与角色卡自带 character_book
    merged_wi = WorldInfoEngine(world_info.entries, character_entries=parse_entries_container(c_data.get("character_book")))
    turn_count = max(1, world_info_turn if world_info_turn is not None else sum(m.get("role") == "user" for m in recent_history))
    constant_wi = (merged_wi.get_constant_entries(1 if living_memory is not None else turn_count, world_info_scope)
                   if "worldInfoBefore" not in disabled else [])
    recent_plain = [str(m.get("display_text") or m.get("raw_content")) for m in recent_history
                    if m.get("display_text") or m.get("raw_content")]
    def estimate_world_tokens(text: str) -> int:
        return estimate_tokens_offline(text, token_scale)

    if "worldInfoAfter" in disabled:
        dynamic_wi, next_wi_state = [], WorldInfoState()
    else:
        if prior_world_history is not None:
            replay = (prior_world_history if isinstance(prior_world_history, WorldTimerReplay)
                      else WorldTimerReplay(prior_world_history))
            wi_state = replay.resolve(merged_wi, world_info_scope, estimate_world_tokens)
        dynamic_wi, next_wi_state = merged_wi.scan_dynamic_entries(
            recent_plain,
            turn_count=turn_count,
            scope=world_info_scope,
            state=wi_state,
            estimate_tokens_fn=estimate_world_tokens,
        )

    haystack_text = "\n".join(recent_plain[-6:])
    wi_details: List[Dict[str, Any]] = []
    for e in dynamic_wi:
        wi_details.append(
            {
                "label": str(e.get("comment") or e.get("uid") or "世界设定词条"),
                "matched_keys": extract_matched_keys(e, haystack_text),
            }
        )

    static_wi_text = "\n".join(str(e.get("content", "")) for e in constant_wi if e.get("content"))
    dynamic_wi_lines = [str(e.get("content", "")) for e in dynamic_wi if e.get("content")]
    rag_lines = [f"[往事回顾] {c.summary_text}" for c in capsules_rag]
    dynamic_tail_text = "\n".join(dynamic_wi_lines + rag_lines).strip()

    persona_raw = str(persona.get("description") or "").strip()
    persona_text = f"当前对话对象是「{user_name}」：{persona_raw}" if persona_raw else ""
    persona_at_depth = str(persona.get("injection_mode") or "in_prompt") == "at_depth"
    depth_value = persona.get("injection_depth")
    persona_depth = 2 if depth_value is None else int(depth_value)

    order = (preset.get("prompt_order") or [{}])[0].get("order", [])
    by_id = {p["identifier"]: p for p in preset.get("prompts", [])}
    # Older imports keep the ST identifier, as do files that also define a custom main_rules block.
    main_id = "main" if preset.get("source") == "sillytavern_imported" and "main" in by_id else "main_rules"
    enabled_ids = {str(x["identifier"]) for x in order if x.get("enabled", True)}

    char_parts = [str(c_data.get("description") or "").strip()]
    if "charPersonality" not in enabled_ids and personality_txt:
        char_parts.append(personality_txt)
    if "scenario" not in enabled_ids and scenario_txt:
        char_parts.append(scenario_txt)
    char_desc_text = "\n".join(x for x in char_parts if x).strip()

    examples_text = str(c_data.get("mes_example") or "").replace("<START>", "--- 对话参考 ---").strip()
    caps_text = "\n".join(f"- {c['summary_text']}" for c in capsules_pinned_recent).strip()

    relative_blocks: List[Dict[str, Any]] = []
    depth_injections: List[Tuple[int, int, str, str]] = []
    breakdown: Dict[str, int] = {
        "static_base": 0,
        "world_info_blue": 0,
        "persona": 0,
        "capsules": 0,
        "history": 0,
        "world_info_green_rag": 0,
        "author_and_director": 0,
    }

    history_inserted_idx = -1
    history_msgs: List[Dict[str, Any]] = []
    if history_tokens is None:
        history_tokens = estimate_world_tokens
    for hm in recent_history:
        role = str(hm.get("role", "user"))
        content = str(hm.get("raw_content") or hm.get("display_text") or "").strip()
        image_blocks = hm.get("image_blocks") or []
        vision_blocks = hm.get("vision_blocks") or []
        if not content and not image_blocks and not vision_blocks:
            continue
        norm_role = role if role in ("user", "assistant", "system") else "user"
        if (image_blocks or vision_blocks) and norm_role == "user":
            blocks: List[Dict[str, Any]] = []
            if content:
                blocks.append({"type": "text", "text": content})
            for img in image_blocks:
                blocks.append({"type": "image_url", "image_url": {"url": str(img["data_uri"])}})
            blocks.extend(vision_blocks)
            history_msgs.append({"role": norm_role, "content": blocks})
            images = len(image_blocks) + sum(part["type"] == "image_url" for part in vision_blocks)
            if vision_blocks:
                history_msgs[-1]["_ephemeral_vision"] = True
            breakdown["history"] += history_tokens(content) + 512 * images
            breakdown["history"] += sum(history_tokens(part.get("text", ""))
                                        for part in vision_blocks if part.get("type") == "text")
        else:
            history_msgs.append({"role": norm_role, "content": content})
            if norm_role == "assistant" and hm.get("reply_status"):
                history_msgs[-1]["reply_status"] = hm["reply_status"]
            breakdown["history"] += history_tokens(content)

    if living_memory is not None:
        messages, count, costs, prefix_meta = _living_layers(
            living_memory, c_data, preset, persona, macro_ctx, history_msgs, breakdown["history"], static_wi_text,
            dynamic_wi_lines, last_interaction_iso, turn_seed, token_scale, author_note, song_context, plugin_context,
            stage_performance, engine_norm, paralinguistic_enabled, thought_history, sources, revisit_thought_enabled,
            song_context not in ("", PASSIVE_SONG_GUARD) if active_music is None else active_music)
        return CompiledPromptResult(
            messages=messages, static_prefix_message_count=count, static_prefix_sha256=_prefix_digest(messages, count),
            world_constant_count=len(constant_wi),
            token_breakdown=costs, total_estimated_tokens=sum(costs.values()), static_prefix_tokens=costs["l1"] + costs["l2"],
            activated_world_info=[e["label"] for e in wi_details], activated_world_info_details=wi_details,
            activated_capsules=[], cache_lint_warnings=[], cache_lint={"passed": True, "issues": [], **prefix_meta},
            next_wi_state=next_wi_state, **prefix_meta)

    for order_idx, item in enumerate(order):
        if item["identifier"] in disabled:
            continue
        ident = item["identifier"]
        p = by_id.get(ident)
        if not p:
            continue
        if ident == "emotionDirectorGuide" and not available_emotions:
            continue
        pos = int(p.get("injection_position", 0))
        depth = int(p.get("injection_depth", 4))
        role = str(p.get("role") or "system")
        raw_txt = ""
        cat = "static_base"

        if ident == "chatHistory":
            history_inserted_idx = len(relative_blocks)
            continue
        if ident == "worldInfoBefore":
            raw_txt = static_wi_text
            cat = "world_info_blue"
        elif ident == "worldInfoAfter":
            raw_txt = dynamic_tail_text
            cat = "world_info_green_rag"
        elif ident == "personaDescription":
            raw_txt = persona_text
            cat = "persona"
            if persona_at_depth and raw_txt:
                rendered_p = render_macros(raw_txt, macro_ctx, turn_seed=turn_seed)
                if rendered_p:
                    breakdown[cat] += estimate_tokens_offline(rendered_p, token_scale)
                    depth_injections.append((persona_depth, int(p.get("injection_order", 100)) + order_idx, "system", rendered_p))
                continue
        elif ident == "charDescription":
            raw_txt = char_desc_text
        elif ident == "charPersonality":
            raw_txt = personality_txt
        elif ident == "scenario":
            raw_txt = scenario_txt
        elif ident == "dialogueExamples":
            raw_txt = (
                "【语言风格与节奏样本（仅作口吻参考，严禁将以下样本里的任何具体事件当成当前对话中刚刚聊过的事）】\n"
                + examples_text
            ) if examples_text else ""
        elif ident == "eventCapsules":
            raw_txt = ("【往期聊天记事】\n" + caps_text) if caps_text else ""
            cat = "capsules"
        elif ident == "authorNote":
            raw_txt = f"[场景导演便签] {author_note.strip()}" if author_note.strip() else ""
            cat = "author_and_director"
            depth = author_note_depth
            role = author_note_role
            pos = 1
        elif ident == "post_history_instructions":
            raw_txt = str(p.get("content") or card_jailbreak or "")
            cat = "author_and_director"
        elif ident == main_id:
            raw_txt = main_prompt_text(preset, p, card_sys_prompt)
        else:
            raw_txt = str(p.get("content") or "")
            if ident == "emotionDirectorGuide" or pos == 1:
                cat = "author_and_director"

        if engine_norm == "cosyvoice3" and ident == "emotionDirectorGuide":
            raw_txt += (
                "\n语速控制：默认不写 spd（保持自然原速）；仅当气氛确实需要放慢（温柔/哄人/犯困，如 |spd:0.95）"
                "或加快（兴奋吐槽/急着分享，如 |spd:1.06）时，在 emo 标签内附带 |spd:0.94~1.07。"
                "\n情景语气：日常 9 档情绪直接用 [emo:情绪ID] 即可，切勿滥用 style；"
                "仅在 angry_pout、sad_vulnerable、whisper_soft 或极少数特定演法时，可附带简短 |style:4~12字语气"
                "（如 [emo:angry_pout|style:认真严肃地提醒]）。使用 whisper_soft 时尽量说 8~16 字短句，保持全程轻声。"
            )
            if paralinguistic_enabled:
                raw_txt += (
                    "\n需要自然点缀语气细节时，可在台词内部偶尔使用 [laughter]（轻笑）、[sigh]（轻叹）、"
                    "[breath]（轻换气）或 <strong>关键词</strong>（重读强调）；每轮最多 1~2 处，自然克制、切勿滥用。"
                )
        if stage_performance and ident == "emotionDirectorGuide":
            raw_txt += (
                "\n角色会按语气自然表演。大多数回复只写原来的语气标签。"
                "当一句话确实在回想、等对方接话、打趣、好奇追问、忍笑打趣或轻叹安抚时，一轮最多选一处，"
                "在这句已有的 emo 标签里加 |intent:recall（回想）、|intent:invite（等对方接话）、"
                "|intent:tease（打趣）、|intent:curious（好奇追问）、|intent:amused（忍笑打趣）"
                "或 |intent:empathy（轻叹安抚）。例如 [emo:story_calm|intent:recall]。普通问句无需标记。"
                "只写台词和约定标签，动作不写进正文。"
            )
        rendered = render_macros(raw_txt, macro_ctx, turn_seed=turn_seed)
        if not rendered:
            continue
        breakdown[cat] += estimate_tokens_offline(rendered, token_scale)

        if pos == 1:
            depth_injections.append((depth, int(p.get("injection_order", 100)) + order_idx, role, rendered))
        else:
            relative_blocks.append({"role": role, "content": rendered})

    if author_note.strip() and "authorNote" not in enabled_ids:
        note_txt = render_macros(f"[场景导演便签] {author_note.strip()}", macro_ctx, turn_seed=turn_seed)
        if note_txt:
            depth_injections.append((author_note_depth, 999, author_note_role, note_txt))
            breakdown["author_and_director"] += estimate_tokens_offline(note_txt, token_scale)

    if card_jailbreak and "post_history_instructions" not in enabled_ids:
        jb_txt = render_macros(card_jailbreak, macro_ctx, turn_seed=turn_seed)
        if jb_txt:
            depth_injections.append((0, 950, "system", jb_txt))
            breakdown["author_and_director"] += estimate_tokens_offline(jb_txt, token_scale)

    if plugin_context:
        depth_injections.append((1, 959, "system", plugin_context))
        breakdown["author_and_director"] += estimate_tokens_offline(plugin_context, token_scale)
    if song_context:
        depth_injections.append((1, 960, "system", song_context))
        breakdown["author_and_director"] += estimate_tokens_offline(song_context, token_scale)
    hist_with_depth = _insert_depth_blocks(history_msgs, depth_injections)

    if history_inserted_idx == -1:
        boundary_idx = len(relative_blocks)
        assembled = relative_blocks + hist_with_depth
    else:
        boundary_idx = history_inserted_idx
        assembled = relative_blocks[:history_inserted_idx] + hist_with_depth + relative_blocks[history_inserted_idx:]

    if preset.get("squash_system_messages", True):
        assembled, boundary_idx = _squash_consecutive_system(assembled, boundary_idx)

    static_tok = breakdown["static_base"] + breakdown["world_info_blue"] + breakdown["persona"]
    total_tok = sum(breakdown.values())

    cap_details = [
        {
            "id": c.id,
            "summary_text": c.summary_text,
            "score": c.score,
            "matched_keywords": list(c.matched_keywords),
            "source": c.source,
        }
        for c in capsules_rag
    ]

    return CompiledPromptResult(
        messages=assembled,
        token_breakdown=breakdown,
        total_estimated_tokens=total_tok,
        static_prefix_tokens=static_tok,
        activated_world_info=[str(e.get("comment") or e.get("uid")) for e in dynamic_wi],
        activated_capsules=[c.id for c in capsules_rag],
        cache_lint_warnings=lint_preset_prefix_cache(preset),
        next_wi_state=next_wi_state,
        static_prefix_message_count=boundary_idx,
        static_prefix_sha256=_prefix_digest(assembled, boundary_idx),
        activated_world_info_details=wi_details,
        world_constant_count=len(constant_wi),
        activated_capsule_details=cap_details,
    )
