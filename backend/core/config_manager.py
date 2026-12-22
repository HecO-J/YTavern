# -*- coding: utf-8 -*-
"""分层配置管理：隔离非敏感用户偏好 (user_data/config.json) 与敏感密钥 (secrets.local.json)，升级至两级渠道-模型标准。"""
from __future__ import annotations

import re
import threading
from contextlib import nullcontext
from copy import deepcopy
from pathlib import Path
from typing import Any, Callable, Dict, List, Tuple

from backend.avatar.base import normalize_avatar_settings
from backend.avatar.stage_protocol import (
    DEFAULT_M1_OUTFIT_ID,
    DEFAULT_STAGE_OUTFIT_ID,
    UNITY_STAGE_ADAPTER,
    load_merged_outfits,
)
from backend.core.character_pack import (
    CharacterPack, list_character_packs, resolve_active_character_pack, resolve_pack_stage_outfits_dir,
)
from backend.core.local_data import CONFIG_UNREADABLE, LocalDataError, read_document, write_document
from backend.core.model_selection import select_provider_model
from backend.core.performance import startup_device_defaults
from backend.core.recall_policy import plan_recall_flow
from backend.core.config_defaults import (
    DEFAULT_CONFIG,
    DEFAULT_PROVIDERS,
    DEFAULT_QUICK_REPLIES,
    DEFAULT_SUMMARIZER_PROMPT,
)
from backend.core.paths import (
    BUILTIN_STAGE_OUTFITS_DIR,
    USER_CONFIG_FILE,
    USER_DATA_DIR,
    USER_STAGE_DIR,
    USER_STAGE_OUTFITS_DIR,
    resolve_stage_player_exe,
)

_CONFIG_LOCK = threading.RLock()
LEGACY_CONFIG_KEYS = ("active_profile_id", "summarizer_profile_id", "profiles", "active_wallpaper_url")


def normalize_quick_replies(raw_items: Any) -> List[Dict[str, Any]]:
    """兼容旧版纯字符串数组与新版结构化快捷回复 QuickReplyItem。"""
    if not isinstance(raw_items, list):
        return deepcopy(DEFAULT_QUICK_REPLIES)
    out: List[Dict[str, Any]] = []
    seen_ids = set()
    for idx, item in enumerate(raw_items):
        if isinstance(item, str):
            text = item.strip()
            if not text:
                continue
            label = text[:12] + ("…" if len(text) > 12 else "")
            entry = {
                "id": f"qr_{idx}",
                "label": label,
                "text": text,
                "category": "常用",
                "enabled": True,
                "send_mode": "send",
            }
        elif isinstance(item, dict):
            text = str(item.get("text", "")).strip()
            label = str(item.get("label", "")).strip() or (text[:12] + ("…" if len(text) > 12 else ""))
            if not text and not label:
                continue
            item_id = str(item.get("id") or f"qr_{idx}").strip() or f"qr_{idx}"
            send_mode = "fill" if str(item.get("send_mode", "send")).strip().lower() == "fill" else "send"
            entry = {
                "id": item_id,
                "label": label,
                "text": text or label,
                "category": str(item.get("category") or "常用").strip() or "常用",
                "enabled": bool(item.get("enabled", True)),
                "send_mode": send_mode,
            }
            if isinstance(item.get("extensions"), dict):
                entry["extensions"] = item["extensions"]
        else:
            continue
        while entry["id"] in seen_ids:
            entry["id"] = f"{entry['id']}_{idx}"
        seen_ids.add(entry["id"])
        out.append(entry)
    return out


def _normalize_voice_section(vs: Dict[str, Any]) -> None:
    sm_mode = str(vs.get("smoothing_mode", "auto")).strip().lower()
    vs["smoothing_mode"] = "manual" if sm_mode == "manual" else "auto"
    vs["emotion_transition_smoothing"] = round(
        max(0.0, min(0.85, float(vs.get("emotion_transition_smoothing", 0.35)))), 3
    )
    vs["natural_breath_enabled"] = bool(vs.get("natural_breath_enabled", True))
    vs["cosyvoice_lora_enabled"] = bool(vs.get("cosyvoice_lora_enabled", True))
    vs["cosyvoice_breath_enabled"] = bool(vs.get("cosyvoice_breath_enabled", False))
    vs["cosyvoice_stream_first_sentence"] = bool(vs.get("cosyvoice_stream_first_sentence", False))
    vs["cosyvoice_fast_first_clause"] = bool(vs.get("cosyvoice_fast_first_clause", True))
    vs["cosyvoice_compact_pauses"] = bool(vs.get("cosyvoice_compact_pauses", True))
    vs["cosyvoice_paralinguistic_enabled"] = bool(vs.get("cosyvoice_paralinguistic_enabled", True))
    vs["cosyvoice_instruct_enabled"] = bool(vs.get("cosyvoice_instruct_enabled", True))
    vs["cosyvoice_hw_accel"] = bool(vs.get("cosyvoice_hw_accel", True))
    vs["tts_yield_stage_gpu"] = bool(vs.get("tts_yield_stage_gpu", True))


def _normalize_singing_section(ss: Dict[str, Any]) -> None:
    ss["spontaneous_enabled"] = bool(ss.get("spontaneous_enabled", True))
    try:
        ss["spontaneous_cooldown_min"] = max(1, min(1440, round(float(ss.get("spontaneous_cooldown_min", 120)))))
    except (TypeError, ValueError, OverflowError):
        ss["spontaneous_cooldown_min"] = 120
    for key in ("relay_enabled", "duet_enabled"):
        ss[key] = ss.get(key) is True
    ss["subtitle_enabled"] = bool(ss.get("subtitle_enabled", True))
    ss["default_clip_seconds"] = max(15, min(25, int(round(float(ss.get("default_clip_seconds", 20))))))
    ss["pause_tts_for_gpu"] = bool(ss.get("pause_tts_for_gpu", True))
    ss["volume"] = round(max(0.0, min(1.0, float(ss.get("volume", 0.72)))), 3)
    ss["acapella_volume"] = round(max(0.0, min(1.0, float(ss.get("acapella_volume", 0.55)))), 3)


def _normalize_hhmm(raw: Any, default: str) -> str:
    if not isinstance(raw, str):
        return default
    m = re.fullmatch(r"\s*(\d{1,2}):(\d{2})\s*", raw)
    if not m:
        return default
    hh, mm = int(m.group(1)), int(m.group(2))
    if not (0 <= hh <= 23 and 0 <= mm <= 59):
        return default
    return f"{hh:02d}:{mm:02d}"


def _normalize_live_voice_section(lvs: Dict[str, Any]) -> None:
    defaults = DEFAULT_CONFIG["live_voice_settings"]
    try:
        limit = int(lvs.get("proactive_daily_limit", defaults["proactive_daily_limit"]))
    except (TypeError, ValueError, OverflowError):
        limit = defaults["proactive_daily_limit"]
    lvs["proactive_daily_limit"] = max(1, min(2, limit))
    lvs["proactive_quiet_enabled"] = bool(lvs.get("proactive_quiet_enabled", defaults["proactive_quiet_enabled"]))
    lvs["proactive_quiet_start"] = _normalize_hhmm(
        lvs.get("proactive_quiet_start"), str(defaults["proactive_quiet_start"])
    )
    lvs["proactive_quiet_end"] = _normalize_hhmm(
        lvs.get("proactive_quiet_end"), str(defaults["proactive_quiet_end"])
    )


def _normalize_remote_section(rs: Dict[str, Any]) -> None:
    defaults = DEFAULT_CONFIG["remote_settings"]
    rs["enabled"] = bool(rs.get("enabled", defaults["enabled"]))
    raw_port = rs.get("port", defaults["port"])
    try:
        port = int(defaults["port"] if isinstance(raw_port, bool) else raw_port)
    except (TypeError, ValueError):
        port = int(defaults["port"])
    rs["port"] = port if 1024 <= port <= 65535 else int(defaults["port"])
    rs["prevent_sleep"] = bool(rs.get("prevent_sleep", defaults["prevent_sleep"]))
    rs["easytier_enabled"] = bool(rs.get("easytier_enabled", defaults["easytier_enabled"]))
    raw_peers = rs.get("easytier_peers")
    if isinstance(raw_peers, list):
        rs["easytier_peers"] = [str(p).strip() for p in raw_peers if isinstance(p, str) and p.strip()]
    else:
        rs["easytier_peers"] = list(defaults["easytier_peers"])
    raw_vip = rs.get("easytier_virtual_ip")
    rs["easytier_virtual_ip"] = (
        raw_vip.strip() if isinstance(raw_vip, str) and raw_vip.strip() else str(defaults["easytier_virtual_ip"])
    )
    for key, lo, hi in (
        ("stage_remote_fps", 5, 60),
        ("stage_remote_max_width", 240, 1280),
        ("stage_remote_quality", 30, 95),
    ):
        raw_val = rs.get(key, defaults[key])
        try:
            num = int(round(float(defaults[key] if isinstance(raw_val, bool) else raw_val)))
        except (TypeError, ValueError):
            num = int(defaults[key])
        rs[key] = max(lo, min(hi, num))


_PLACEMENT_KEYS = ("cutout_scale", "cutout_opacity", "portrait_2d_x_pct", "portrait_2d_y_pct", "portrait_2d_flip")
_MANIFEST_KEYS = {UNITY_STAGE_ADAPTER: "unity_manifest_id", "live2d_web": "live2d_manifest_id"}


def _normalize_placement(values: dict) -> dict:
    return {
        "cutout_opacity": round(max(0.2, min(1.0, float(values.get("cutout_opacity", 1.0)))), 3),
        "cutout_scale": int(max(40, min(96, round(float(values.get("cutout_scale", 70)))))),
        "portrait_2d_x_pct": round(max(-35.0, min(35.0, float(values.get("portrait_2d_x_pct", 0.0)))), 1),
        "portrait_2d_y_pct": round(max(-25.0, min(25.0, float(values.get("portrait_2d_y_pct", 0.0)))), 1),
        "portrait_2d_flip": bool(values.get("portrait_2d_flip", False)),
    }


def _normalize_live2d_models(models: Any) -> dict:
    if not isinstance(models, dict):
        return {}
    clean = {}
    for model_id, model in models.items():
        if not isinstance(model, dict) or not model_id:
            continue
        poses = model.get("poses")
        clean[model_id] = {
            **_normalize_placement(model),
            "view": str(model.get("view") or "")[:128],
            "poses": {k: v for k, v in poses.items() if isinstance(v, str)} if isinstance(poses, dict) else {},
        }
    return clean


def _avatar_patch(theme: dict, patch: dict) -> dict:
    target_key = _MANIFEST_KEYS.get(patch.get("avatar_adapter_id"))
    if target_key and "avatar_manifest_id" not in patch:
        patch = {**patch, "avatar_manifest_id": patch.get(target_key, theme[target_key])}
    # Older static portraits retained a single model ID without its renderer.
    # Keep it as a candidate for the other mode, which checks its available list.
    previous = theme.get("avatar_manifest_id")
    if (target_key and theme.get("avatar_adapter_id") == "portrait_2d"
            and previous and previous not in ("built_in_portrait_2d", patch["avatar_manifest_id"])
            and not theme["unity_manifest_id"] and not theme["live2d_manifest_id"]):
        other = "live2d_manifest_id" if target_key == "unity_manifest_id" else "unity_manifest_id"
        patch = {other: previous, **patch}
    if "live2d_models" not in patch:
        return patch
    # Only overwrite the edited model and pose groups. Empty maps explicitly
    # reset all models or all pose groups for one model.
    changes = patch["live2d_models"]
    if not isinstance(changes, dict) or not all(isinstance(m, dict) for m in changes.values()):
        raise ValueError("动态立绘设置必须为对象")
    if not changes:
        return patch
    models = theme["live2d_models"].copy()
    for model_id, edits in changes.items():
        previous = models.get(model_id, {})
        model = {**previous, **edits}
        if isinstance(edits.get("poses"), dict) and edits["poses"]:
            model["poses"] = {**previous.get("poses", {}), **edits["poses"]}
        models[model_id] = model
    return {**patch, "live2d_models": models}


def _normalize_theme_section(ts: Dict[str, Any]) -> None:
    if ts.get("appearance") not in ("light", "dark", "system", "day_night"):
        ts["appearance"] = DEFAULT_CONFIG["theme_settings"]["appearance"]
    ui_style = str(ts.get("ui_style") or "").strip().lower()
    ts["ui_style"] = (ui_style if ui_style in ("classic", "porcelain", "starlight", "ephemera")
                      else DEFAULT_CONFIG["theme_settings"]["ui_style"])
    layout_mode = str(ts.get("chat_layout_mode") or "bubble").strip().lower()
    ts["chat_layout_mode"] = layout_mode if layout_mode in ("bubble", "galgame") else "bubble"
    top_bar_style = str(ts.get("top_bar_style") or "pinned").strip().lower()
    ts["top_bar_style"] = top_bar_style if top_bar_style in ("pinned", "floating") else "pinned"
    singing_anchor = str(ts.get("singing_bar_anchor") or "composer").strip().lower()
    ts["singing_bar_anchor"] = singing_anchor if singing_anchor in (
        "composer", "top_center", "top_left", "top_right", "bottom_left", "bottom_right"
    ) else "composer"
    ts["show_thought_inline"] = bool(ts.get("show_thought_inline", False))
    sc = float(ts.get("scrim_opacity", 0.88))
    ts["scrim_opacity"] = round(max(0.78, min(0.96, sc)), 3)
    ts.update(_normalize_placement(ts))
    ts["portrait_2d_url"] = str(ts.get("portrait_2d_url") or "")[:300]
    ts["unity_cutout_scale"] = int(max(40, min(96, round(float(ts.get("unity_cutout_scale", 70))))))
    ts["unity_cutout_opacity"] = round(max(0.2, min(1.0, float(ts.get("unity_cutout_opacity", 1.0)))), 3)
    ts["live2d_models"] = _normalize_live2d_models(ts.get("live2d_models"))
    for adapter, key in _MANIFEST_KEYS.items():
        manifest = ts.get("avatar_manifest_id") if ts.get("avatar_adapter_id") == adapter else ts.get(key)
        ts[key] = str(manifest or "")
    ts["avatar_settings"] = normalize_avatar_settings(ts.get("avatar_settings"))
    if "unity_stage_migrated" in ts:
        ts["unity_stage_migrated"] = bool(ts["unity_stage_migrated"])


def _migrate_stage_adapter(theme: Dict[str, Any]) -> bool:
    if theme.get("avatar_adapter_id") not in ("warudo_spout", "mmd_3d"):
        return False
    if resolve_stage_player_exe() is None:
        theme.update(avatar_adapter_id="portrait_2d", avatar_manifest_id="built_in_portrait_2d")
    else:
        preferred = BUILTIN_STAGE_OUTFITS_DIR / DEFAULT_STAGE_OUTFIT_ID / "outfit.json"
        theme.update(avatar_adapter_id=UNITY_STAGE_ADAPTER,
                     avatar_manifest_id=DEFAULT_STAGE_OUTFIT_ID if preferred.is_file() else DEFAULT_M1_OUTFIT_ID)
    theme["unity_stage_migrated"] = True
    return True


CHARACTER_THEME_KEYS = (
    "avatar_adapter_id", "avatar_manifest_id", "bg_mode", "bg_image_url", "portrait_2d_url",
    *_PLACEMENT_KEYS, "unity_manifest_id", "unity_cutout_scale", "unity_cutout_opacity",
    "live2d_manifest_id", "live2d_models",
)
# Older snapshots stored only the images. Keep their current palette until a character
# has its own saved colors, so upgrading does not reset system mode or custom accents.
CHARACTER_PALETTE_KEYS = ("appearance", "accent_color_id", "bg_focal", "show_studio_cutout")


def _snapshot(cfg):
    state = {key: cfg["theme_settings"][key] for key in (*CHARACTER_THEME_KEYS, *CHARACTER_PALETTE_KEYS)}
    state["active_theme_id"] = cfg["active_theme_id"]
    state["quick_replies"] = deepcopy(cfg["quick_replies"])
    state["active_preset_id"] = cfg.get("active_preset_id", "")
    bgm = cfg.get("bgm_settings") or {}
    state["bgm_last_track_id"] = str(bgm.get("last_track_id") or "")
    state["bgm_enabled"] = bool(bgm.get("enabled", False))
    cfg.setdefault("character_states", {})[cfg["active_character_id"]] = state


def _apply_default_stage(theme: Dict[str, Any], pack: CharacterPack) -> None:
    """Only open the stage when the pack's chosen model is actually installed."""
    if not getattr(pack, "default_stage_outfit_id", "") or resolve_stage_player_exe() is None:
        return
    try:
        outfits = load_merged_outfits(
            resolve_pack_stage_outfits_dir(pack),
            USER_STAGE_OUTFITS_DIR / pack.id,
            USER_STAGE_DIR / pack.id / "outfit_overrides.json",
            legacy_user_dir=USER_STAGE_OUTFITS_DIR if pack.legacy_data_fallback else None,
            preferred_id=pack.default_stage_outfit_id,
            reference_id=pack.reference_stage_outfit_id,
        )
    except (OSError, ValueError):
        return
    if any(outfit["id"] == pack.default_stage_outfit_id for outfit in outfits):
        theme.update(avatar_adapter_id=UNITY_STAGE_ADAPTER, avatar_manifest_id=pack.default_stage_outfit_id,
                     unity_manifest_id=pack.default_stage_outfit_id)


def _apply(cfg, pack):
    state = cfg["character_states"].get(pack.id, {})
    for key in CHARACTER_THEME_KEYS:
        cfg["theme_settings"][key] = deepcopy(state.get(key, DEFAULT_CONFIG["theme_settings"][key]))
    if not state:
        _apply_default_stage(cfg["theme_settings"], pack)
    # A fresh character starts with the app defaults. Pre-palette snapshots keep
    # the user's legacy global appearance until they are saved again.
    fallback_palette = cfg["theme_settings"] if state else DEFAULT_CONFIG["theme_settings"]
    for key in CHARACTER_PALETTE_KEYS:
        fallback = fallback_palette[key]
        # An older snapshot cannot have opted into scheduled changes.
        if key == "appearance" and fallback == "day_night":
            fallback = DEFAULT_CONFIG["theme_settings"][key]
        cfg["theme_settings"][key] = state.get(key, fallback)
    cfg["active_theme_id"] = state.get("active_theme_id", cfg["active_theme_id"] if state else DEFAULT_CONFIG["active_theme_id"])
    cfg["quick_replies"] = normalize_quick_replies(state.get("quick_replies", pack.quick_replies))
    cfg["active_preset_id"] = state.get("active_preset_id") or pack.default_preset_id
    bgm = cfg.setdefault("bgm_settings", deepcopy(DEFAULT_CONFIG["bgm_settings"]))
    bgm["last_track_id"] = str(state.get("bgm_last_track_id") or "")
    bgm["enabled"] = bool(state.get("bgm_enabled", False))
    cfg["active_character_id"] = pack.id
    _snapshot(cfg)


def _fresh_config():
    cfg = deepcopy(DEFAULT_CONFIG)
    _apply(cfg, resolve_active_character_pack(cfg))
    return cfg


def _apply_device_defaults(cfg: dict) -> bool:
    """Apply at startup or when opting back in. Ordinary config reads never probe the GPU."""
    theme, voice = cfg["theme_settings"], cfg["voice_settings"]
    changed = False
    if theme["stage_quality_auto"]:
        quality = startup_device_defaults().stage_quality
        if theme["stage_quality_preset"] != quality:
            theme["stage_quality_preset"] = quality
            changed = True
    if voice["auto_play_adaptive"]:
        auto_play = startup_device_defaults().auto_play
        if voice["auto_play"] != auto_play:
            voice["auto_play"] = auto_play
            changed = True
    return changed


def switch_character_config(target: CharacterPack, path: Path | None = None):
    with _CONFIG_LOCK:
        cfg = load_user_config(path)
        _snapshot(cfg)
        _apply(cfg, target)
        return save_user_config(cfg, path)


def context_limits(settings: dict) -> dict[str, int]:
    """Validate a window whether it came from a complete config or a partial override."""
    defaults = DEFAULT_CONFIG["memory_settings"]

    def bounded(key, low, high):
        value = settings.get(key)
        if isinstance(value, str) and re.fullmatch(r"[+-]?[0-9]{1,18}", value.strip()):
            value = int(value)
        if type(value) is not int:
            return defaults[key]
        return max(low, min(high, value))

    turns = bounded("max_window_turns", 12, 512)
    return dict(max_context_tokens=bounded("max_context_tokens", 2048, 131072),
                max_window_tokens=bounded("max_window_tokens", 1, 131072),
                max_window_turns=turns, min_keep_turns_v2=bounded("min_keep_turns_v2", 6, turns - 1))


def _migrate_context_policy(memory: dict, saved: dict) -> dict:
    """Return the old settings with only the reversible policy upgrade applied."""
    defaults = DEFAULT_CONFIG["memory_settings"]
    if not isinstance(memory["auto_summarize"], bool):
        memory["auto_summarize"] = False
    # A healthy v0.1.0 installation can fail its update health check and roll
    # back. Defer the new policy on disk until a normal save or another repair.
    comparable = dict(saved)
    # The straight-through graph changes no retrieval behavior. Do not rewrite
    # an older, otherwise valid configuration just to install this default.
    comparable.setdefault("recall_flow", defaults["recall_flow"])
    if memory["recall_flow"] != defaults["recall_flow"]:
        plan_recall_flow(memory["recall_flow"])
    if "context_policy_version" not in saved and "max_context_tokens" not in saved:
        for key in ("context_policy_version", "max_context_tokens"):
            comparable[key] = defaults[key]
        if (memory["engine_version"] == "v2" and memory["auto_summarize"] is True
                and saved.get("max_window_tokens") == 10000 and saved.get("max_window_turns") == 40
                and memory["min_keep_turns_v2"] == 6):
            for key in ("max_window_tokens", "max_window_turns"):
                memory[key] = comparable[key] = defaults[key]
    version = saved.get("context_policy_version")
    if type(version) is not int or version < defaults["context_policy_version"]:
        memory["context_policy_version"] = defaults["context_policy_version"]
    memory.update(context_limits(memory))
    return comparable


def _migrate_in_memory(loaded: Dict[str, Any]) -> Tuple[Dict[str, Any], bool]:
    """在内存中完成版本升级与字段清洗，绝不执行磁盘 I/O。"""
    cfg = deepcopy(DEFAULT_CONFIG)
    changed = False
    old_ver = int(loaded.get("version", 1))

    for k, v in loaded.items():
        if k in LEGACY_CONFIG_KEYS:
            changed = True
            continue
        if isinstance(v, dict) and isinstance(cfg.get(k), dict):
            cfg[k].update(v)
        elif isinstance(cfg.get(k), dict):
            changed = True
        else:
            cfg[k] = v

    # A previously saved explicit value wins. An installer-only config can omit both.
    for section, flag, key in (("theme_settings", "stage_quality_auto", "stage_quality_preset"),
                              ("voice_settings", "auto_play_adaptive", "auto_play")):
        saved = loaded.get(section) or {}
        if not isinstance(saved.get(flag), bool):
            cfg[section][flag] = key not in saved
            changed = True
    if "remote_settings" not in loaded or not isinstance(loaded.get("remote_settings"), dict):
        changed = True
    updates = cfg["update_settings"]
    cfg["update_settings"] = {
        "channel": "beta" if updates.get("channel") == "beta" else "stable",
        "auto_check_enabled": updates.get("auto_check_enabled") is True,
        "auto_update_enabled": updates.get("auto_update_enabled") is True,
    }
    # JSON numbers compare equal to booleans in Python. Never opt in via 1 or "true".
    if (cfg["update_settings"] != loaded.get("update_settings")
            or any(type(updates[k]) is not type(v) for k, v in cfg["update_settings"].items())):
        changed = True
    memory = cfg["memory_settings"]
    loaded_memory = loaded.get("memory_settings")
    memory["engine_version"] = "legacy" if memory["engine_version"] == "legacy" else "v2"
    comparable = _migrate_context_policy(memory, loaded_memory if isinstance(loaded_memory, dict) else {})
    if not isinstance(memory["revisit_thought_enabled"], bool):
        memory["revisit_thought_enabled"] = False
        changed = True
    try:
        memory["idle_sleep_minutes"] = max(45, min(60, int(memory["idle_sleep_minutes"])))
    except (ValueError, TypeError, OverflowError):
        memory["idle_sleep_minutes"] = DEFAULT_CONFIG["memory_settings"]["idle_sleep_minutes"]
    if comparable != memory or any(type(comparable[key]) is not type(value) for key, value in memory.items()):
        changed = True
    if not isinstance(loaded.get("live_voice_settings"), dict) or any(
        key not in loaded["live_voice_settings"]
        for key in ("proactive_quiet_enabled", "proactive_quiet_start", "proactive_quiet_end", "proactive_daily_limit")
    ):
        changed = True

    loaded_vs = loaded.get("voice_settings") if isinstance(loaded.get("voice_settings"), dict) else {}
    new_cv3_keys = (
        "cosyvoice_fast_first_clause",
        "cosyvoice_compact_pauses",
        "cosyvoice_paralinguistic_enabled",
        "cosyvoice_instruct_enabled",
    )
    if any(key not in loaded_vs for key in new_cv3_keys):
        changed = True
        if "cosyvoice_fast_first_clause" not in loaded_vs and loaded_vs.get("cosyvoice_stream_first_sentence") is True:
            # 一次性迁移旧默认（流式首句在 8GB 显卡偏慢），升级为无损整句短首句抢跑
            cfg["voice_settings"]["cosyvoice_stream_first_sentence"] = False

    if old_ver < 2:
        changed = True
        cfg["active_provider_id"] = "deepseek"
        cfg["active_model_id"] = "deepseek-flash"
        cfg["summarizer_provider_id"] = "deepseek"
        cfg["summarizer_model_id"] = "deepseek-flash"
        cfg["providers"] = deepcopy(DEFAULT_PROVIDERS)
        if cfg.get("active_theme_id") in ("peach_daylight", ""):
            cfg["active_theme_id"] = "light"
            cfg["theme_settings"]["appearance"] = "light"
        elif cfg.get("active_theme_id") == "starlight_midnight":
            cfg["active_theme_id"] = "dark"
            cfg["theme_settings"]["appearance"] = "dark"

    if old_ver < 3:
        changed = True
        ts = cfg["theme_settings"]
        if ts.get("bg_mode") in ("cutout", ""):
            ts["bg_mode"] = "studio"
            ts["bg_image_url"] = ""
            ts["bg_opacity"] = 0.92
        ts["show_studio_cutout"] = True
        ts["cutout_opacity"] = 1.0
        ts["corner_mascot_type"] = "chibi"
        ts["chat_max_width_px"] = 840

    if old_ver < 4:
        changed = True
        cfg["version"] = 4

    if not cfg.get("providers"):
        cfg["providers"] = deepcopy(DEFAULT_PROVIDERS)
        changed = True

    raw_qr = cfg.get("quick_replies")
    if isinstance(raw_qr, list) and any(isinstance(x, str) for x in raw_qr):
        changed = True
    cfg["quick_replies"] = normalize_quick_replies(raw_qr)

    # Older versions shared the static portrait's placement across all modes.
    # Copy it once into the active renderer before any new slider edits.
    theme = cfg["theme_settings"]
    saved_theme = loaded.get("theme_settings") or {}
    if theme.get("avatar_adapter_id") == UNITY_STAGE_ADAPTER and "unity_cutout_scale" not in saved_theme:
        theme.update(unity_cutout_scale=theme["cutout_scale"], unity_cutout_opacity=theme["cutout_opacity"])
        changed = True
    if theme.get("avatar_adapter_id") == "live2d_web" and "live2d_models" not in saved_theme and theme.get("avatar_manifest_id"):
        theme["live2d_models"] = {theme["avatar_manifest_id"]: {k: theme[k] for k in _PLACEMENT_KEYS}}
        changed = True
    _normalize_theme_section(theme)
    _normalize_voice_section(cfg.setdefault("voice_settings", {}))
    saved_singing = loaded.get("singing_settings")
    singing = cfg["singing_settings"]
    if isinstance(saved_singing, dict) and not {"relay_enabled", "duet_enabled"}.intersection(saved_singing):
        # Treat only the previous factory interval as the legacy default.
        if saved_singing.get("spontaneous_cooldown_min") == 15:
            singing["spontaneous_cooldown_min"] = 120
    _normalize_singing_section(singing)
    if singing != saved_singing:
        changed = True
    _normalize_live_voice_section(cfg.setdefault("live_voice_settings", {}))
    _normalize_remote_section(cfg.setdefault("remote_settings", {}))

    if _migrate_stage_adapter(cfg["theme_settings"]):
        changed = True
    pack = resolve_active_character_pack(cfg)
    if old_ver < 5:
        pack = next((p for p in list_character_packs() if p.legacy_data_fallback), pack)
        cfg["version"] = 5
        cfg["active_character_id"] = pack.id
        # The installer may have written a voice-only config before first launch.
        if "theme_settings" not in loaded:
            _apply_default_stage(cfg["theme_settings"], pack)
        if "quick_replies" not in loaded:
            cfg["quick_replies"] = normalize_quick_replies(pack.quick_replies)
        _snapshot(cfg)
        changed = True
    elif cfg.get("active_character_id") != pack.id:
        _apply(cfg, pack)
        changed = True
    elif "quick_replies" not in loaded:
        state = cfg["character_states"].get(pack.id, {})
        cfg["quick_replies"] = normalize_quick_replies(state.get("quick_replies", pack.quick_replies))
        changed = True
    return cfg, changed


def _read_config(path: Path) -> dict | None:
    loaded = read_document(path, CONFIG_UNREADABLE)
    if loaded is not None:
        for name, default in DEFAULT_CONFIG.items():
            if isinstance(default, dict) and name in loaded and not isinstance(loaded[name], dict):
                raise LocalDataError(CONFIG_UNREADABLE)
        if not all(isinstance(state, dict) for state in loaded.get("character_states", {}).values()):
            raise LocalDataError(CONFIG_UNREADABLE)
        providers = loaded.get("providers", [])
        if not isinstance(providers, list) or not all(
            isinstance(p, dict) and isinstance(p.get("id"), str) and p["id"].strip()
            and isinstance(p.get("models", []), list)
            and all(isinstance(m, dict) and isinstance(m.get("id"), str) and m["id"].strip()
                    for m in p.get("models", []))
            for p in providers
        ):
            raise LocalDataError(CONFIG_UNREADABLE)
    return loaded


def _load_config(path: Path) -> tuple[dict, bool]:
    try:
        loaded = _read_config(path)
        if loaded is None:
            return _fresh_config(), True
        return _migrate_in_memory(loaded)
    except (LocalDataError, ValueError, TypeError, KeyError, AttributeError, OverflowError):
        # Allow opening the UI and reading history, but never replace an unreadable
        # file with defaults on the next automatic settings write.
        return {**_fresh_config(), "storage_warning": CONFIG_UNREADABLE}, False


def load_user_config(path: Path | None = None) -> Dict[str, Any]:
    """严格只读加载与内存兼容迁移（无写盘副作用）。"""
    with _CONFIG_LOCK:
        cfg, _ = _load_config(path or USER_CONFIG_FILE)
        return cfg


def save_user_config(cfg: Dict[str, Any], path: Path | None = None, *,
                     provider_key: tuple[str, str] | None = None) -> Dict[str, Any]:
    """线程安全的原子写盘保存，自动剥离历史废弃键。"""
    with _CONFIG_LOCK:
        path = path or USER_CONFIG_FILE
        if cfg.get("storage_warning"):
            raise LocalDataError(CONFIG_UNREADABLE)
        old = _read_config(path)
        clean, _ = _migrate_in_memory(deepcopy(cfg))
        ms = clean.setdefault("memory_settings", {})
        ms["rag_token_budget"] = max(200, min(4000, int(ms.get("rag_token_budget", 900))))

        _snapshot(clean)
        previous = (old or {}).get("providers") or DEFAULT_PROVIDERS
        # Exported workspaces and explicitly supplied test paths never share keys.
        credentials = nullcontext()
        if path == USER_CONFIG_FILE and (provider_key or previous != clean["providers"]):
            from backend.core.security import provider_key_change
            credentials = provider_key_change(previous, clean["providers"], provider_key)
        with credentials:
            write_document(path, clean)
        return clean


class CharacterChangedError(ValueError):
    pass


def mutate_user_config(
    mutator: Callable[[Dict[str, Any]], Any],
    path: Path | None = None,
    *,
    provider_key: tuple[str, str] | None = None,
) -> Tuple[Dict[str, Any], Any]:
    """在配置锁内执行读-改-写，避免长时间网络请求或并发修改覆盖最新配置。"""
    with _CONFIG_LOCK:
        cfg = load_user_config(path)
        result = mutator(cfg)
        saved = save_user_config(cfg, path, provider_key=provider_key)
        return saved, result


def update_user_config(changes: Dict[str, Any], path: Path | None = None, *, expected_character_id: str | None = None) -> Dict[str, Any]:
    with _CONFIG_LOCK:
        cfg = load_user_config(path)
        if expected_character_id is not None and cfg["active_character_id"] != expected_character_id:
            raise CharacterChangedError("角色已切换，请刷新后再试。")
        for key, value in changes.items():
            if key in ("active_character_id", "character_states"):
                continue
            if key in (
                "voice_settings",
                "theme_settings",
                "memory_settings",
                "bgm_settings",
                "vision_settings",
                "live_voice_settings",
                "singing_settings",
                "remote_settings",
                "update_settings",
            ):
                if not isinstance(value, dict):
                    raise ValueError(f"配置分组 {key} 必须为对象")
                if key == "theme_settings":
                    value = _avatar_patch(cfg[key], value)
                if key == "theme_settings" and "show_studio_cutout" in value and "bg_mode" not in value:
                    # Resolve visibility against the saved background after earlier queued writes.
                    has_wall = cfg[key]["bg_mode"] in ("studio", "custom", "wallpaper")
                    visible = value["show_studio_cutout"]
                    next_mode = ("studio" if visible else "wallpaper") if has_wall else ("cutout" if visible else "clean")
                    value = {**value, "bg_mode": next_mode}
                if key == "theme_settings" and "stage_quality_preset" in value:
                    value = {"stage_quality_auto": False, **value}
                if key == "voice_settings" and "auto_play" in value:
                    value = {"auto_play_adaptive": False, **value}
                cfg.setdefault(key, {}).update(value)
            else:
                cfg[key] = value
        if (changes.get("theme_settings", {}).get("stage_quality_auto") is True
                or changes.get("voice_settings", {}).get("auto_play_adaptive") is True):
            _apply_device_defaults(cfg)
        return save_user_config(cfg, path)


def migrate_and_save_config(path: Path | None = None) -> Dict[str, Any]:
    """启动时显式执行一次迁移与废弃键清理落盘。"""
    with _CONFIG_LOCK:
        cfg, changed = _load_config(path or USER_CONFIG_FILE)
        if not cfg.get("storage_warning") and (_apply_device_defaults(cfg) or changed):
            return save_user_config(cfg, path)
        return cfg


def get_active_provider_and_model(cfg: Dict[str, Any], *, for_summarizer: bool = False) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """从两级 channels-models 配置中解析当前主对话或摘要模型定义。"""
    pid = cfg.get("summarizer_provider_id") if for_summarizer else None
    mid = cfg.get("summarizer_model_id") if for_summarizer else None
    return select_provider_model(cfg, pid, mid)
