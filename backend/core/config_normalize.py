"""Schema validation and normalization for non-sensitive user preferences."""
from __future__ import annotations

import re
from copy import deepcopy
from typing import Any, Dict, List, Tuple

from backend.avatar.base import normalize_avatar_settings
from backend.avatar.stage_protocol import UNITY_STAGE_ADAPTER
from backend.core.config_defaults import DEFAULT_CONFIG, DEFAULT_QUICK_REPLIES
from backend.core.local_data import CONFIG_UNREADABLE, LocalDataError

LEGACY_CONFIG_KEYS = ("active_profile_id", "summarizer_profile_id", "profiles", "active_wallpaper_url")
LEGACY_CONTEXT_BOUNDS = (131_072, 131_072, 512)
WATERMARK_CONTEXT_BOUNDS = (1_048_576, 1_048_576, 2_560)
SUMMARIZER_CONTEXT_CAP = 131_072


def validate_document(loaded: dict) -> None:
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


def merge_defaults(loaded: dict) -> tuple[dict, bool]:
    """Keep extension keys and shallow section overrides, skipping retired profiles."""
    cfg = deepcopy(DEFAULT_CONFIG)
    changed = False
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
    return cfg, changed


def normalize_updates(cfg: dict, loaded: dict) -> bool:
    updates = cfg["update_settings"]
    cfg["update_settings"] = {
        "channel": "beta" if updates.get("channel") == "beta" else "stable",
        "auto_check_enabled": updates.get("auto_check_enabled") is True,
        "auto_update_enabled": updates.get("auto_update_enabled") is True,
    }
    # JSON numbers compare equal to booleans in Python. Never opt in via 1 or "true".
    return (cfg["update_settings"] != loaded.get("update_settings")
            or any(type(updates[k]) is not type(v) for k, v in cfg["update_settings"].items()))


def normalize_memory(memory: dict, comparable: dict) -> bool:
    changed = False
    if not isinstance(memory["revisit_thought_enabled"], bool):
        memory["revisit_thought_enabled"] = False
        changed = True
    try:
        memory["idle_sleep_minutes"] = max(45, min(60, int(memory["idle_sleep_minutes"])))
    except (ValueError, TypeError, OverflowError):
        memory["idle_sleep_minutes"] = DEFAULT_CONFIG["memory_settings"]["idle_sleep_minutes"]
    if comparable != memory or any(type(comparable[key]) is not type(value) for key, value in memory.items()):
        changed = True
    return changed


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


def context_strategy_bounds(strategy: str) -> Tuple[int, int, int]:
    """Return the caps for the input target, history tokens and history turns."""
    return WATERMARK_CONTEXT_BOUNDS if strategy == "watermark" else LEGACY_CONTEXT_BOUNDS


def context_limits(settings: dict) -> dict[str, int | str]:
    """Validate a window whether it came from a complete config or a partial override."""
    defaults = DEFAULT_CONFIG["memory_settings"]

    def bounded(key, low, high):
        value = settings.get(key)
        if isinstance(value, str) and re.fullmatch(r"[+-]?[0-9]{1,18}", value.strip()):
            value = int(value)
        if type(value) is not int:
            return defaults[key]
        return max(low, min(high, value))

    strategy = "watermark" if settings.get("window_strategy") == "watermark" else "legacy_half"
    context_cap, window_cap, turns_cap = context_strategy_bounds(strategy)
    target = bounded("max_context_tokens", 2048, context_cap)
    turns = bounded("max_window_turns", 12, turns_cap)
    if "summarizer_max_context_tokens" in settings:
        summary_target = bounded("summarizer_max_context_tokens", 2048, SUMMARIZER_CONTEXT_CAP)
    else:
        summary_target = min(target, defaults["summarizer_max_context_tokens"])
    return dict(window_strategy=strategy, max_context_tokens=target,
                summarizer_max_context_tokens=summary_target,
                max_window_tokens=bounded("max_window_tokens", 1, window_cap),
                max_window_turns=turns, min_keep_turns_v2=bounded("min_keep_turns_v2", 6, turns - 1))
