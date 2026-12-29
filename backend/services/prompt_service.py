# -*- coding: utf-8 -*-
"""会话资产 Overlay 加载、Prompt 装配透视（支持草稿附件与历史截断）及开场会话初始化。"""
from __future__ import annotations

import sqlite3
import uuid
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from itertools import chain
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from backend.attachments.registry import hydrate_message_attachments
from backend.core.asset_store import list_domain_assets, resolve_asset_read_path
from backend.core.character_pack import CharacterPack, resolve_pack_card_path
from backend.core.config_manager import context_limits, load_user_config
from backend.core.model_selection import ModelSelectionError
from backend.core.paths import character_bgm_dir
from backend.llm.base import ConnectionProfile, GenerationParams
from backend.llm.generation import resolve_generation
from backend.llm.stream_parser import DirectorSegment, DirectorStreamParser
from backend.memory.retriever_v2 import empty_diagnostics
from backend.prompt import token_cost
from backend.prompt.card_loader import load_character_card, ytavern_options
from backend.prompt.composer import CompiledPromptResult, WorldTimerReplay, compose_prompt
from backend.prompt.context_budget import budget_details, fit_request, read_calibration
from backend.prompt.living_memory import LivingMemoryContext, local_now
from backend.prompt.preset_manager import PromptSources, render_macros
from backend.prompt.world_info import WorldInfoEngine
from backend.core.local_data import read_document
from backend.services.connection_resolver import resolve_session_connection
from backend.services.runtime import AppRuntime, character_snapshot
from backend.services.sleep_scheduler import (
    preview_stored_window, preview_window_status, recent_prompt_window, summary_target,
)
from backend.services import bgm_store, song_store
from backend.services.singing_director import prepare_song_turn, songbook_prompt, song_background
from backend.services.vision_service import VisionFrame
from backend.storage.repositories.memory_v2_repo import new_session_flags
from backend.storage.repositories.memory_trace import build_receipt, prompt_stamp
from backend.storage.repositories.recall_turns import discard_pending_recall
from backend.storage.repositories.session_repo import ActiveBranchChanged
from backend.voice.emotion_registry import format_emotion_menu_for_prompt


def strip_director_tags_for_display(
    raw_text: str,
    strip_stage_actions: bool = False,
    *,
    allow_paralinguistic: bool = False,
) -> Tuple[str, List[DirectorSegment]]:
    """一次性剥离文本内的导演标签并返回分段列表与纯展示文本。"""
    parser = DirectorStreamParser(
        strip_stage_actions=strip_stage_actions,
        allow_paralinguistic=allow_paralinguistic,
    )
    ui_a, segs_a = parser.feed(raw_text or "")
    ui_b, segs_b = parser.flush()
    segs = segs_a + segs_b
    display = (ui_a + ui_b).strip()
    if not display and segs:
        display = "".join(s.display_text for s in segs)
    return display, segs


def _load_domain_json(domain: str, stem: str, fallback_stem: str, pack: Optional[CharacterPack] = None) -> Dict[str, Any]:
    path = resolve_asset_read_path(domain, f"{stem}.json", pack=pack)
    if not path.is_file():
        path = resolve_asset_read_path(domain, f"{fallback_stem}.json", pack=pack)
    if not path.is_file():
        entries = list_domain_assets(domain, "*.json", pack=pack)
        if entries:
            path = entries[0].path
    if path.is_file():
        return read_document(path, "预设无法读取，原文件已保留。请检查文件或选择其他预设。") or {}
    return {}


def _session_preset(rt, sess, cfg, pack):
    preset_id = str(sess.get("preset_id") or (cfg.get("active_preset_id") if pack.id == rt.active_pack.id else "")
                    or pack.default_preset_id)
    return _load_domain_json("presets", preset_id, pack.default_preset_id, pack)


def session_allows_memory(rt: AppRuntime, session_id: str) -> bool:
    sess = rt.sessions.get_session(session_id)
    if not sess:
        return False
    pack = rt.pack_for_session(sess)
    return PromptSources(_session_preset(rt, sess, load_user_config(), pack)).memory


def load_session_bundle(rt: AppRuntime, session_id: str, *, branch_id: Optional[str] = None) -> Dict[str, Any]:
    """统一加载会话、活跃分支、Overlay 覆盖后的人设卡/预设/世界书与当前连接档。"""
    cfg = load_user_config()
    sess = rt.sessions.get_session(session_id)
    if not sess:
        raise KeyError(f"会话不存在: {session_id}")

    persona = rt.personas.get_persona(str(sess["persona_id"]))
    if not persona:
        all_p = rt.personas.list_personas()
        persona = all_p[0] if all_p else {"id": "default_user", "name": "", "description": ""}

    pack = rt.pack_for_session(sess)
    persona = rt.display_persona(persona, pack)
    char_path = resolve_asset_read_path("characters", Path(pack.card_file).name, pack=pack)
    card = load_character_card(char_path)

    preset = _session_preset(rt, sess, cfg, pack)

    wi_path = resolve_asset_read_path("world_info", Path(pack.world_info_file).name, pack=pack)
    wi = WorldInfoEngine.from_file(wi_path)

    try:
        prof_dict, profile = resolve_session_connection(cfg, sess)
    except ModelSelectionError:
        # Local slash commands and independently configured memory jobs can
        # still work. This placeholder must never be used for a remote call.
        prof_dict = {}
        profile = ConnectionProfile(id="", name="", model_id="", base_url="", supports_vision=False)

    return {
        "config": cfg,
        "pack": pack,
        "session": sess,
        "branch_id": str(sess["active_branch_id"]) if branch_id is None else branch_id,
        "persona": persona,
        "card": card,
        "preset": preset,
        "world_info": wi,
        "profile_dict": prof_dict,
        "profile": profile,
    }


def _chat_generation(profile, preset):
    params = GenerationParams(
        temperature=float(preset.get("temperature", 0.85)), top_p=float(preset.get("top_p", 0.95)),
        max_tokens=int(preset.get("max_tokens", 2048)), presence_penalty=preset.get("presence_penalty"),
        frequency_penalty=preset.get("frequency_penalty"), stop=preset.get("stop"),
        soft_content_char_limit=int(preset.get("soft_content_char_limit", 340)),
    )
    return resolve_generation(profile, params, purpose="chat")


def compile_session_prompt(
    rt: AppRuntime,
    session_id: str,
    draft_user_text: str = "",
    commit_wi_state: bool = False,
    *,
    branch_id: Optional[str] = None,
    pending_attachments: Optional[List[Dict[str, Any]]] = None,
    cutoff_before_seq: Optional[int] = None,
    read_only: Optional[bool] = None,
    ephemeral_vision_frames: Optional[list[VisionFrame]] = None,
    ephemeral_vision_summary: str = "",
    turn_source: str = "chat",
    proactive_hint: str = "",
    bundle: Optional[Dict[str, Any]] = None,
    now: datetime | None = None,
    turn_is_current: Callable[[], bool] | None = None,
    defer_until_model_event: bool = False,
    assistant_message_id: str = "",
    assistant_swipe_id: str = "",
    continuation: bool = False,
    enable_tts: Optional[bool] = None,
    context_draft: Optional[dict] = None,
) -> Tuple[Dict[str, Any], CompiledPromptResult]:
    """装配当前激活分支的提示词（read_only 默认随 commit_wi_state 反向设定，确保透视无副作用）。"""
    is_read_only = (not commit_wi_state) if read_only is None else bool(read_only)
    workbench = context_draft is not None
    if workbench and (not is_read_only or commit_wi_state):
        raise ValueError("上下文草稿仅支持只读试算。")
    bundle = bundle or load_session_bundle(rt, session_id, branch_id=branch_id)
    sess = bundle["session"]
    branch_id = bundle["branch_id"]
    cfg = bundle["config"]
    mem_cfg = cfg.get("memory_settings", {})
    if workbench:
        mem_cfg = {**mem_cfg, **context_draft}
    v2 = mem_cfg.get("engine_version", "v2") == "v2"
    if v2 and not is_read_only and defer_until_model_event and sess.get("character_id"):
        bundle["memory_stamp"] = prompt_stamp(rt.db, sess["character_id"])
    sources = PromptSources(bundle["preset"])
    profile: ConnectionProfile = bundle["profile"]
    token_scale, samples = read_calibration(rt.db, profile)

    limits = context_limits(mem_cfg)
    counts = None
    bounded = windowed = False
    if v2:
        generation = _chat_generation(profile, bundle["preset"])
        bundle["resolved_generation"] = generation
        details = budget_details(profile, generation, limits["max_context_tokens"],
                                 window_strategy=limits["window_strategy"],
                                 calibration_samples=samples, ema_ratio=token_scale)
        windowed = (sess.get("is_primary_companion") and not sess.get("is_test_session")
                    and branch_id == sess.get("active_branch_id") and cutoff_before_seq is None
                    and mem_cfg.get("auto_summarize", True))
        # The director inspects 80 visible rows. Leave room for an in-flight
        # question, its placeholder, six grace turns and an older group.
        turns = limits["max_window_turns"] + 8
        all_msgs, counts = rt.memory.prompt_history_for_budget(
            session_id, branch_id, token_budget=details["input_limit"],
            cutoff_before_seq=cutoff_before_seq, history_enabled=sources.history,
            max_turns=max(82, turns) if windowed else None, min_rows=82,
            hard_row_cap=max(96, 4 * turns) if windowed else 6000, extra_tail_groups=2,
        )
        # The total message count also includes hidden rows. Only missing
        # visible turns indicate that the preview is a partial history.
        bounded = sources.history and counts["world_turns"] > sum(
            m["role"] == "user" or m["source"] in ("proactive", "screen_watch", "sing_outro") for m in all_msgs)
    else:
        all_msgs = rt.memory.get_active_branch_messages(session_id, branch_id, cutoff_before_seq=cutoff_before_seq)
    window_messages = all_msgs
    placeholder = bool(all_msgs and all_msgs[-1]["role"] == "assistant"
                       and not (all_msgs[-1]["raw_content"] or all_msgs[-1]["display_text"]))
    if placeholder:
        window_messages = all_msgs[:-1]
    has_draft = bool(draft_user_text.strip() or pending_attachments)
    if not sources.history:
        # A committed send/retry has one question immediately before the
        # assistant. Never promote an older visible row when that one is hidden.
        saved_question = (not has_draft and not continuation and turn_source == "chat"
                          and (not is_read_only or cutoff_before_seq is not None)
                          and window_messages and window_messages[-1]["role"] == "user"
                          and not window_messages[-1]["is_hidden"])
        window_messages = window_messages[-1:] if saved_question else []
    if not sources.memory and turn_source in ("screen_watch", "proactive", "sing_outro"):
        proactive_hint = ""
    visible_window = [m for m in window_messages if not m["is_hidden"]]
    pack = bundle.get("pack") or rt.pack_for_session(sess)
    primary = (pack.id == sess.get("character_id") and sess.get("is_primary_companion")
               and not sess.get("is_test_session") and branch_id == sess.get("active_branch_id"))
    request = previous_selection = None
    if v2 and primary and not continuation and (cutoff_before_seq is None or (assistant_message_id and not is_read_only)):
        if not assistant_message_id and not is_read_only and not has_draft and placeholder:
            assistant_message_id = all_msgs[-1]["id"]
            assistant_swipe_id = all_msgs[-1]["swipe_id"]
        current_turn, request, previous_selection = rt.memory_v2.recall_turns.read(
            pack.id, session_id, branch_id, assistant_message_id, assistant_swipe_id, turn_source,
            retry=cutoff_before_seq is not None)
    else:
        # Historical and isolated views use the initial cooldowns from their read-only seed pack.
        past_turns = (counts["turns"] - int(placeholder and all_msgs[-1]["source"] == "proactive")
                      if counts and sources.history else sum(m["role"] == "user" or
                      (m["role"] == "assistant" and m.get("source") == "proactive") for m in visible_window))
        current_turn = past_turns + int(has_draft or turn_source == "proactive")
    current_retry = cutoff_before_seq is not None and request is not None
    living = None
    pending = False
    draft = None
    if has_draft:
        draft = dict(role="user", raw_content=draft_user_text.strip(), display_text=draft_user_text.strip(),
                     attachments=list(pending_attachments or []))
    removed_for_window = 0
    window_plan = None
    completed_turns = 0
    if v2:
        if sources.memory:
            living, settled_seq = rt.prompt_snapshots.for_turn(rt.memory_v2, sess, branch_id, now or local_now(),
                                                             None if current_retry else cutoff_before_seq, read_only=is_read_only)
        else:
            living, settled_seq = LivingMemoryContext(now=now or local_now()), -1
        recent_win = [m for m in visible_window if m["seq"] > settled_seq]
        if workbench:
            # A draft does not complete a turn. Check the unsummarized history
            # before trimming it, as the scheduler does after a real reply.
            window_plan = preview_window_status(recent_win, limits)
            completed_turns = window_plan.window_turns
            if windowed and primary and sources.memory and sources.history and counts["messages"] > len(all_msgs):
                # completed_turns describes the paged suffix used for this preview.
                # The decision to consolidate instead starts at the durable cursor.
                window_plan = preview_stored_window(rt.db, session_id, branch_id, settled_seq, limits)
        # The current question is already visible here. Short windows need no second DB read after the reply.
        missing_unsettled = bounded and (not all_msgs or all_msgs[0]["seq"] > settled_seq)
        bundle["window_may_seal"] = sources.memory and primary and (
            sum(m["role"] == "user" for m in recent_win) >= 12 or (missing_unsettled and counts["turns"] >= 12))
        if draft:
            recent_win.append(draft)
        if primary and mem_cfg.get("auto_summarize", True) and (cutoff_before_seq is None or current_retry):
            pending = sources.memory and rt.sleep_scheduler.window_pending(session_id, branch_id)
            # A bounded grace period keeps the sealed segment in view until
            # its bridge is committed. The whole-request limit still applies.
            window = limits
            if pending:
                window = dict(limits, max_window_turns=limits["max_window_turns"] + 6,
                              max_window_tokens=limits["max_window_tokens"] + 4096)
            original_count = sum(m["role"] == "user" for m in recent_win)
            recent_win = recent_prompt_window(recent_win, window)
            removed_for_window = original_count - sum(m["role"] == "user" for m in recent_win)
        to_summarize = []
        living.vision_summary = ephemeral_vision_summary
        char_id = sess.get("character_id") or rt.active_pack.id
        bgm = cfg.get("bgm_settings") or {}
        if bgm.get("enabled") and bgm.get("last_track_id") and char_id == rt.active_pack.id:
            tracks = bgm_store.list_tracks(character_bgm_dir(char_id))
            living.bgm_title = next((t["title"] for t in tracks if t["id"] == bgm["last_track_id"]), "")
    elif not sources.history:
        recent_win, to_summarize = visible_window, []
    else:
        recent_win, to_summarize = rt.memory.split_epoch_window(
            window_messages, min_keep_turns=int(mem_cfg.get("min_keep_turns", 8)),
            max_keep_turns=int(mem_cfg.get("max_keep_turns", 24)))
        if not sources.memory:
            to_summarize = []
    if cutoff_before_seq is not None:
        last_visible = visible_window[-1] if visible_window else None
        if not has_draft and last_visible and last_visible["role"] == "user" and last_visible not in recent_win:
            recent_win.append(last_visible)
        to_summarize = []

    draft_list = list(recent_win)
    if draft and not v2:
        draft_list.append(draft)

    is_test_sess = bool(int(sess.get("is_test_session") or 0))
    active_timeline = (cutoff_before_seq is None or current_retry) and branch_id == sess.get("active_branch_id")
    saved_user_turn = bool(visible_window and visible_window[-1]["role"] == "user")
    formal = active_timeline and not is_read_only
    recall_mode = str(mem_cfg.get("recall_mode") or "hybrid")
    retrieved = None
    skip_reason = ""
    if not sources.recall:
        skip_reason = "preset"
    elif not v2:
        skip_reason = "legacy"
    elif pack.id != sess.get("character_id"):
        # An old session may still open with the default card after its pack was removed.
        skip_reason = "character_unavailable"
    elif turn_source in ("screen_watch", "sing_outro"):
        skip_reason = turn_source
    elif continuation:
        skip_reason = "continuation"
    elif recall_mode == "off":
        skip_reason = "off"
    if skip_reason:
        bundle["retrieval"] = empty_diagnostics(skip_reason)
    else:
        seed_only = is_test_sess or not sess.get("is_primary_companion") or not active_timeline
        write_recalls = formal and request is not None
        retrieved = rt.memory.retriever_v2.retrieve(
            pack, draft_list, current_turn=current_turn, now=living.now,
            read_only=not write_recalls, seed_only=seed_only, turn_source=turn_source, proactive_hint=proactive_hint,
            seed_enabled=bool(mem_cfg.get("seed_memory_enabled", True)), token_scale=token_scale,
            session_id=session_id, branch_id=branch_id, defer_write=True, settings=mem_cfg,
            track_request=write_recalls, retry_selection=previous_selection,
            prepare_vectors=not workbench,
        )
        living.apply_retrieval(retrieved)
        bundle["retrieval"] = retrieved.diagnostics

    history_for_prompt = hydrate_message_attachments(
        draft_list,
        attach_images_for_recent=4,
        supports_vision=profile.supports_vision,
    )
    triggers = {
        "proactive": "（陪伴模式：用户暂时安静，结合对话自然地主动搭一句。）",
        "screen_watch": "（画面有变化。如值得分享，自然地说一句；无须打扰时只输出 [SILENT_SKIP]。）",
        "sing_outro": "（演唱自然结束。顺着之前聊天的心情和语气，轻轻接回一小句。不要报幕、索要评价、催人回应或再次点歌。）",
    }
    # The adapters need to see why consecutive assistant messages appeared.
    # Keep these user-role cues in this prompt only.
    def with_turn_cues(messages):
        history = []
        for item in messages:
            source = item.get("source")
            if source in triggers and item.get("role") == "assistant":
                history.append({"role": "user", "raw_content": triggers[source]})
            history.append(item)
        return history

    history_for_prompt = with_turn_cues(history_for_prompt)
    if turn_source in triggers:
        if turn_source == "screen_watch" and cutoff_before_seq is not None:
            hint = "请改写上一次画面评论，仅依据先前的回应。本次未采集画面。\n先前的回应：" + proactive_hint
        else:
            hint = (triggers[turn_source] + " " + proactive_hint).strip()
        history_for_prompt.append({"role": "user", "raw_content": hint})
    if ephemeral_vision_summary or (ephemeral_vision_frames and profile.supports_vision):
        # A normal send has already inserted its user row and an empty assistant
        # placeholder. Put the observation on the current user turn only.
        last = next((item for item in reversed(history_for_prompt)
                     if item.get("raw_content") or item.get("display_text") or item.get("image_blocks")), {})
        if last.get("role") != "user":
            last = {"role": "user", "raw_content": "请结合当前画面回应。"}
            history_for_prompt.append(last)
        if ephemeral_vision_summary and not v2:
            last["raw_content"] = (last.get("raw_content") or last.get("display_text") or "") + "\n[当前视觉观察摘要] " + ephemeral_vision_summary
        if profile.supports_vision and ephemeral_vision_frames:
            last["vision_blocks"] = [part for frame in ephemeral_vision_frames for part in frame.content_blocks()]

    recent_cap_limit = int(mem_cfg.get("recent_capsule_limit", 4))
    rag_token_budget = int(mem_cfg.get("rag_token_budget", 900))
    if v2 or recall_mode == "off" or not sources.memory:
        pinned_recent = []
        rag_caps = []
    elif recall_mode == "pinned_only" or not sources.recall:
        pinned_recent = rt.memory.get_pinned_and_recent_capsules(session_id, branch_id, recent_limit=recent_cap_limit,
                                                                cutoff_before_seq=cutoff_before_seq)
        rag_caps = []
    else:
        pinned_recent = rt.memory.get_pinned_and_recent_capsules(session_id, branch_id, recent_limit=recent_cap_limit,
                                                                cutoff_before_seq=cutoff_before_seq)
        exclude_ids = {str(c["id"]) for c in pinned_recent}
        last_user = next((m for m in reversed(all_msgs) if m["role"] == "user" and not m["is_hidden"]), {})
        query_txt = draft_user_text.strip() or str(last_user.get("display_text") or last_user.get("raw_content") or "")
        rag_caps = rt.memory.retrieve_relevant_capsules(
            session_id=session_id,
            branch_id=branch_id,
            query_text=query_txt,
            exclude_ids=exclude_ids,
            top_k=int(mem_cfg.get("rag_top_k", 3)),
            min_score=float(mem_cfg.get("rag_min_score", 0.28)),
            sticky_turns=int(mem_cfg.get("sticky_turns", 2)),
            recall_mode=recall_mode,
            rag_token_budget=rag_token_budget,
            read_only=is_read_only,
            cutoff_before_seq=cutoff_before_seq,
        )

    if not v2 and sources.memory and bool(mem_cfg.get("enable_global_impressions", False)) and not is_test_sess:
        char_id = str(sess.get("character_id") or rt.active_pack.id)
        g_rows = rt.memory_repo.list_global_impressions(char_id, branch_id=branch_id, cutoff_before_seq=cutoff_before_seq)
        if g_rows:
            g_caps = [
                {"id": str(r["id"]), "summary_text": f"[长期核心印象] {str(r['summary_text']).strip()}"}
                for r in g_rows[:12]
                if str(r.get("summary_text") or "").strip()
            ]
            pinned_recent = g_caps + list(pinned_recent)

    cur_wi_state = rt.wi_states.get(branch_id)
    visible_world_history = [m for m in all_msgs if not m.get("is_hidden")] if sources.history else []
    replay_world = cutoff_before_seq is not None or cur_wi_state is None

    def world_history_for_replay():
        # Expand document text as it appeared when sent. Timer replay consumes no image bytes.
        earlier = (rt.memory.earlier_world_history(session_id, branch_id, visible_world_history[0]["seq"],
                                                   visible_world_history[0]["id"])
                   if counts and visible_world_history and counts["messages"] > len(visible_world_history) else ())
        for message in chain(earlier, visible_world_history):
            hydrated = hydrate_message_attachments([message], supports_vision=profile.supports_vision,
                                                   load_image_data=False)
            yield from with_turn_cues(hydrated)

    theme = cfg.get("theme_settings") or {}
    songs = song_store.list_songs(sess.get("character_id") or rt.active_pack.id)
    bundle["songbook"] = songs
    song_prefs = cfg.get("singing_settings") or {}
    listener_turns = [m["display_text"] or m["raw_content"] or "" for m in visible_window[-80:] if m["role"] == "user"]
    if has_draft:
        listener_turns.append(draft_user_text.strip())
    current_request = (listener_turns[-1] if turn_source == "chat" and (saved_user_turn or has_draft) and not continuation else "")
    song_turn = prepare_song_turn(
        rt.db, songs, song_prefs, character_id=sess.get("character_id") or rt.active_pack.id,
        session_id=session_id, branch_id=branch_id, cutoff=cutoff_before_seq, history=listener_turns,
        request=current_request, turn_source=turn_source, continuation=continuation, history_enabled=sources.history,
        core_slots=living.core_slots if living and "personaDescription" not in sources.disabled else (),
    )
    bundle["song_turn"] = song_turn
    background, active_music = song_background(song_turn, (now or local_now()).timestamp())
    song_context = "\n".join(filter(None, [
        songbook_prompt(songs, song_prefs, song_turn, budget=1500),
        background,
    ]))
    plugin_result = {}
    manager = getattr(rt, "plugin_manager", None)
    if not workbench and manager and manager.hosts:
        latest_user = next((m.get("raw_content") or "" for m in reversed(recent_win) if m.get("role") == "user"), "")
        plugin_result = manager.run_before_prompt(sess.get("character_id") or rt.active_pack.id,
                                                   draft_user_text or latest_user)
    bundle["plugin_slash_reply"] = plugin_result.get("slash_reply", "")
    if not workbench and not profile.id and not (turn_source == "chat" and bundle["plugin_slash_reply"]):
        raise ModelSelectionError()
    voice_cfg = cfg.get("voice_settings") or {}
    speak = (voice_cfg.get("auto_play", True) if enable_tts is None else enable_tts) and rt.tts_ready and rt.pipeline is not None
    active_tts_engine = (getattr(rt.tts_engine, "engine_id", None) or "gsv") if speak else "text"
    is_cv3_engine = str(active_tts_engine).strip().lower() == "cosyvoice3"
    instruct_on = bool(voice_cfg.get("cosyvoice_instruct_enabled", True))
    prompt_recipes = (
        {k: r for k, r in rt.recipes.items() if instruct_on or not getattr(r, "instruct_text", "")}
        if is_cv3_engine
        else rt.recipes
    )
    previous_iso = str((sess.get("last_user_interaction_at") if turn_source in triggers else None)
                       or sess.get("last_interaction_at") or "")
    if v2:
        # A normal send has already saved its question. The interval starts at the preceding real user turn.
        preceding = visible_window[:-1] if not has_draft and turn_source not in triggers and saved_user_turn else visible_window
        previous_iso = next((m["created_at"] for m in reversed(preceding) if m["role"] == "user"), "")
    common = dict(
        card_v3=bundle["card"],
        preset=bundle["preset"],
        persona=bundle["persona"],
        world_info=bundle["world_info"],
        wi_state=cur_wi_state,
        capsules_pinned_recent=pinned_recent,
        capsules_rag=rag_caps,
        author_note=str(sess.get("author_note") or ""),
        author_note_depth=int(sess["author_note_depth"]) if sess.get("author_note_depth") is not None else 3,
        author_note_role=str(sess.get("author_note_role") or "system"),
        available_emotions=format_emotion_menu_for_prompt(prompt_recipes, detailed=is_cv3_engine),
        last_interaction_iso=previous_iso,
        token_scale=token_scale,
        turn_seed=str(counts["messages"] if counts and sources.history else len(all_msgs)),
        world_info_scope=branch_id,
        world_info_turn=((counts["world_turns"] if counts and sources.history else
                          sum(m.get("role") == "user" or m.get("source") in triggers for m in visible_world_history))
                         + int(bool(draft_user_text.strip() or pending_attachments or turn_source in triggers))),
        stage_performance=(
            theme.get("avatar_adapter_id") == "unity_stage"
            and (theme.get("show_studio_cutout", True) or theme.get("bg_mode") == "cutout")
        ),
        tts_engine=active_tts_engine,
        paralinguistic_enabled=bool(voice_cfg.get("cosyvoice_paralinguistic_enabled", True)),
        living_memory=living,
        active_music=active_music,
        revisit_thought_enabled=mem_cfg.get("revisit_thought_enabled") is True,
    )
    local_reply = turn_source == "chat" and bool(bundle["plugin_slash_reply"])
    plugin = plugin_result.get("extra_system_context", "")
    # Cuts change the current hits, never the timers preceding this turn.
    replay = WorldTimerReplay(world_history_for_replay()) if replay_world else None
    # Use the same content-based TokenCostCache as pagination and fit_request.
    # The per-compile memo avoids even hashing retained documents on a re-render.
    estimates = {}
    cache = token_cost.DEFAULT_TOKEN_COST_CACHE

    def history_tokens(text):
        if text not in estimates:
            estimates[text] = token_cost.estimate_text_tokens(text, ema_ratio=token_scale, cache=cache)
        return estimates[text]

    def render(history, song_text, plugin_text):
        if workbench:
            # Summarize the last successful fit, ignoring synthetic proactive
            # cues and the as-yet unsaved draft (neither has a stored id).
            bundle["workbench"]["retained_history_turns"] = sum(
                m["role"] == "user" and "id" in m for m in history)
        return compose_prompt(**common, recent_history=history, song_context=song_text, plugin_context=plugin_text,
                              prior_world_history=replay, history_tokens=history_tokens)

    if workbench:
        can_consolidate = bool(windowed and primary and sources.memory and sources.history)
        bundle["workbench"] = dict(
            character_id=pack.id, branch_id=branch_id, model_configured=bool(profile.id),
            plugins_skipped=bool(manager and manager.hosts),
            window_enabled=bool(windowed and primary and sources.history),
            consolidation_enabled=can_consolidate, window_due=bool(can_consolidate and window_plan.should_seal),
            window_strategy=limits["window_strategy"], window_plan=asdict(window_plan) if window_plan else None,
            completed_turns=completed_turns, history_truncated=bounded,
        )
    if v2 and not local_reply:
        compiled, report = fit_request(
            render, history_for_prompt, song_context,
            lambda: songbook_prompt(songs, song_prefs, song_turn, budget=96) if song_turn.explicit else "",
            plugin, details["input_limit"], token_scale, structured_tokens=details["structured_input_tokens"])
        bundle["context_budget"] = dict(details, **report, calibration_samples=samples, ema_ratio=token_scale,
                                        summarizer_max_context_tokens=summary_target(limits),
                                        removed_for_window=removed_for_window, summary_pending=pending)
    else:
        compiled = render(history_for_prompt, song_context, plugin)
    if workbench:
        meta = bundle["workbench"]
        meta["removed_for_budget"] = (sum(m["role"] == "user" and "id" in m for m in history_for_prompt)
                                      - meta["retained_history_turns"])
        # Activation is measured before layer clipping; these are hit counts,
        # not additional tokens on top of L1/L4.
        meta["world_constant_count"] = compiled.world_constant_count
        meta["world_dynamic_count"] = len(compiled.activated_world_info_details)
    can_record = formal and not local_reply
    # A new swipe after a successful reply is a fresh model request but may
    # intentionally refrain from charging the recall clock.
    if v2 and primary and defer_until_model_event and not is_read_only and not local_reply:
        bundle["memory_receipt"] = build_receipt(living, retrieved)
    legacy_request = not v2 and not is_read_only and primary and assistant_message_id and not local_reply
    digest = compiled.static_prefix_sha256 if compiled.static_prefix_message_count else None
    is_current = turn_is_current or (lambda: True)
    stamp = living.now.astimezone(timezone.utc).isoformat() if living else None
    if can_record and request is not None and is_current():
        rt.memory_v2.recall_turns.stage(request, retrieved.retry_selection if retrieved else None, stamp, is_current)
        if request.receipt is None and is_current():
            raise ValueError("该轮对话已更新，请重新生成。")

    def finish_prompt(record: bool) -> str | None:
        # A restore must invalidate both the accepted request and its prefix together.
        with rt.db.maintenance.connection():
            current = record and is_current()
            if current and legacy_request:
                with rt.db.connect() as conn:
                    conn.execute("BEGIN IMMEDIATE")
                    if is_current():
                        discard_pending_recall(conn, session_id, branch_id, assistant_message_id, assistant_swipe_id)
            if current and can_record and request is not None:
                rt.memory.retriever_v2.commit(retrieved, request=request, is_current=is_current, stamp=stamp)
            return rt.prompt_snapshots.previous_prefix(session_id, branch_id, digest, record=current and can_record)

    bundle["previous_static_prefix_sha256"] = finish_prompt(record=not defer_until_model_event)
    bundle["on_model_accept"] = (lambda: finish_prompt(record=True)) if defer_until_model_event and (can_record or legacy_request) else None
    if commit_wi_state and cutoff_before_seq is None:
        rt.wi_states[branch_id] = compiled.next_wi_state

    bundle["to_summarize"] = to_summarize
    bundle["token_scale"] = token_scale
    return bundle, compiled


def _greeting_index(conn: sqlite3.Connection, character_id: str, persona_id: str,
                    slots: list[str], local_time: datetime) -> int:
    """Slot names follow alternate_greetings. Index zero remains the card's first message."""
    last = conn.execute(
        """SELECT s.greeting_index, s.created_at, COALESCE(r.fresh_started_at, '') AS fresh_start
           FROM sessions s LEFT JOIN rolling_context_state r ON r.character_id=s.character_id
           WHERE s.character_id=? AND s.persona_id=?
           ORDER BY s.created_at DESC, s.rowid DESC LIMIT 1""", (character_id, persona_id),
    ).fetchone()
    if last is None:
        return 0

    hour = local_time.hour
    period = ("morning" if 5 <= hour < 11 else "day" if 11 <= hour < 18
              else "evening" if 18 <= hour < 23 else "night")
    # Empty chats also carry last_user_interaction_at. Only an actual visible turn on
    # the companion timeline qualifies, and rapidly opening another chat isn't a return.
    cutoff = (local_time.astimezone(timezone.utc) - timedelta(hours=8)).isoformat()
    if "return" in slots and last["created_at"] <= cutoff:
        turn = conn.execute(
            """SELECT m.created_at FROM sessions s JOIN messages m
                 ON m.session_id=s.id AND m.branch_id=s.active_branch_id
               WHERE s.character_id=? AND s.persona_id=? AND s.is_primary_companion=1
                 AND s.is_test_session=0 AND m.role='user' AND m.is_hidden=0
               ORDER BY m.seq DESC LIMIT 1""", (character_id, persona_id),
        ).fetchone()
        if turn and last["fresh_start"] < turn["created_at"] <= cutoff:
            period = "return"

    for choice in (period, "any"):
        for index, slot in enumerate(slots, start=1):
            if slot == choice and index != last["greeting_index"]:
                return index
    return slots.index(period) + 1 if period in slots else 0


def create_session_with_greeting(
    rt: AppRuntime,
    title: str = "",
    character_id: str = "",
    persona_id: str = "default_user",
    preset_id: str = "",
    profile_id: str = "deepseek",
    *,
    ensure_default: bool = False,
    expected_pack: CharacterPack | None = None,
    expected_character_epoch: int | None = None,
) -> Dict[str, Any]:
    """创建新会话并把角色卡去重后的开场白填入 Turn-0 的多版本 Swipe。"""
    current, epoch = character_snapshot(rt)
    pack = expected_pack or current
    if (pack is not current or (character_id and pack.id != character_id)
            or (expected_character_epoch is not None and epoch != expected_character_epoch)):
        if ensure_default:
            return {}
        raise ActiveBranchChanged("当前角色已切换，请刷新后重试")
    cfg = load_user_config()
    session_id = f"sess_{uuid.uuid4().hex[:10]}"
    branch_id = f"br_{uuid.uuid4().hex[:8]}"
    local_time = local_now()
    now = local_time.astimezone(timezone.utc).isoformat()

    character_id = pack.id
    title = title or pack.default_session_title or "新对话"
    preset_id = preset_id or cfg.get("active_preset_id") or pack.default_preset_id
    char_path = resolve_asset_read_path("characters", Path(pack.card_file).name, pack=pack)
    card = load_character_card(char_path)
    c_data = card.get("data", {})

    pers = rt.personas.get_persona(persona_id)
    user_name = rt.display_persona(pers or {"id": "default_user"}, pack).get("name") or pack.default_user_name

    first = c_data.get("first_mes") or ""
    alternates = c_data.get("alternate_greetings") or []
    lines = (str(g or "").strip() for g in [first, *alternates])
    raw_greetings = list(dict.fromkeys(line for line in lines if line))
    slots = ytavern_options(c_data).get("greeting_slots")
    # A saved override can retain extension metadata after the user edits or reorders
    # greetings. Never let stale positional hints supersede their chosen opening.
    scheduled = (isinstance(slots, list) and slots and all(isinstance(s, str) for s in slots)
                 and len(slots) == len(alternates) == len(raw_greetings) - 1
                 and char_path == resolve_pack_card_path(pack))

    macro_ctx = {"char": str(c_data.get("nickname") or c_data.get("name") or pack.display_name), "user": user_name}

    with rt.db.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        if rt.active_pack is not pack or rt.character_epoch != epoch:
            if ensure_default:
                return {}
            raise ActiveBranchChanged("当前角色已切换，请刷新后重试")
        if ensure_default:
            # Concurrent tabs may all have seen an empty list. Only the first
            # writer may create an implicit session. Explicit POSTs stay distinct.
            existing = conn.execute("""
                SELECT id AS session_id, active_branch_id AS branch_id FROM sessions
                WHERE character_id=? AND library_state!='trash' ORDER BY updated_at DESC LIMIT 1
            """, (character_id,)).fetchone()
            if existing:
                return dict(existing)
        primary, trial = new_session_flags(conn, character_id, session_id, branch_id)
        greeting_index = _greeting_index(conn, character_id, persona_id, slots, local_time) if scheduled else 0
        conn.execute(
            """
            INSERT INTO sessions
            (id, title, character_id, persona_id, preset_id, profile_id, active_branch_id, greeting_index,
             last_interaction_at, last_user_interaction_at, created_at, updated_at, is_primary_companion, is_test_session)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                session_id,
                title,
                character_id,
                persona_id,
                preset_id or cfg.get("active_preset_id", "default_companion"),
                profile_id or cfg.get("active_provider_id", "deepseek"),
                branch_id,
                greeting_index,
                now,
                now,
                now,
                now,
                primary,
                trial,
            ),
        )
        conn.execute(
            "INSERT INTO branches (id, session_id, parent_branch_id, fork_message_id, name, is_checkpoint, created_at) VALUES (?, ?, NULL, NULL, ?, 0, ?)",
            (branch_id, session_id, "主时间线", now),
        )
        if raw_greetings:
            msg_id = f"msg_{uuid.uuid4().hex[:10]}"
            conn.execute(
                """
                INSERT INTO messages (id, session_id, branch_id, seq, role, active_swipe_index, is_hidden, created_at, updated_at)
                VALUES (?, ?, ?, 0, 'assistant', ?, 0, ?, ?)
                """,
                (msg_id, session_id, branch_id, greeting_index, now, now),
            )
            for idx, rg in enumerate(raw_greetings):
                rendered_raw = render_macros(rg, macro_ctx, turn_seed=str(idx))
                disp, _ = strip_director_tags_for_display(rendered_raw, strip_stage_actions=False)
                swp_id = f"swp_{uuid.uuid4().hex[:10]}"
                conn.execute(
                    """
                    INSERT INTO swipes (id, message_id, swipe_index, thought_text, raw_content, display_text, created_at)
                    VALUES (?, ?, ?, '', ?, ?, ?)
                    """,
                    (swp_id, msg_id, idx, rendered_raw, disp, now),
                )
        with rt.character_lock:
            if rt.active_pack is not pack or rt.character_epoch != epoch:
                if ensure_default:
                    conn.rollback()
                    return {}
                raise ActiveBranchChanged("当前角色已切换，请刷新后重试")
            conn.commit()
    return {"session_id": session_id, "branch_id": branch_id}
