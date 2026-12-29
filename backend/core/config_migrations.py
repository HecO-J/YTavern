"""Ordered upgrades for user preferences. No credential or file writes."""
from __future__ import annotations

from copy import deepcopy

from backend.avatar.stage_protocol import DEFAULT_M1_OUTFIT_ID, DEFAULT_STAGE_OUTFIT_ID, UNITY_STAGE_ADAPTER
from backend.core.config_defaults import DEFAULT_CONFIG, DEFAULT_PROVIDERS
from backend.core.config_normalize import (
    _PLACEMENT_KEYS, _normalize_live_voice_section, _normalize_remote_section,
    _normalize_singing_section, _normalize_theme_section, _normalize_voice_section,
    context_limits, merge_defaults, normalize_memory, normalize_quick_replies, normalize_updates,
)
from backend.core.recall_policy import plan_recall_flow


def migrate_stage_adapter(theme: dict, resolve_player, outfits_dir) -> bool:
    if theme.get("avatar_adapter_id") not in ("warudo_spout", "mmd_3d"):
        return False
    if resolve_player() is None:
        theme.update(avatar_adapter_id="portrait_2d", avatar_manifest_id="built_in_portrait_2d")
    else:
        preferred = outfits_dir / DEFAULT_STAGE_OUTFIT_ID / "outfit.json"
        theme.update(avatar_adapter_id=UNITY_STAGE_ADAPTER,
                     avatar_manifest_id=DEFAULT_STAGE_OUTFIT_ID if preferred.is_file() else DEFAULT_M1_OUTFIT_ID)
    theme["unity_stage_migrated"] = True
    return True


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
    # Undo the merged factory value so older, smaller chat targets also cap
    # the initial summary budget. An explicit summary target stays independent.
    if "summarizer_max_context_tokens" not in saved:
        memory.pop("summarizer_max_context_tokens", None)
    memory["window_strategy"] = saved.get("window_strategy", "legacy_half")
    memory.update(context_limits(memory))
    comparable.setdefault("summarizer_max_context_tokens", memory["summarizer_max_context_tokens"])
    comparable.setdefault("window_strategy", "legacy_half")
    return comparable


def _migrate_device_flags(cfg: dict, loaded: dict) -> bool:
    changed = False
    # A previously saved explicit value wins. An installer-only config can omit both.
    for section, flag, key in (("theme_settings", "stage_quality_auto", "stage_quality_preset"),
                              ("voice_settings", "auto_play_adaptive", "auto_play")):
        saved = loaded.get(section) or {}
        if not isinstance(saved.get(flag), bool):
            cfg[section][flag] = key not in saved
            changed = True
    if "remote_settings" not in loaded or not isinstance(loaded.get("remote_settings"), dict):
        changed = True
    return changed


def _migrate_memory(cfg: dict, loaded: dict) -> bool:
    memory = cfg["memory_settings"]
    loaded_memory = loaded.get("memory_settings")
    memory["engine_version"] = "legacy" if memory["engine_version"] == "legacy" else "v2"
    comparable = _migrate_context_policy(memory, loaded_memory if isinstance(loaded_memory, dict) else {})
    return normalize_memory(memory, comparable)


def _migrate_voice(cfg: dict, loaded: dict) -> bool:
    changed = False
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
    return changed


def _upgrade_legacy_schema(cfg: dict, old_ver: int) -> bool:
    changed = False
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
    return changed


def _migrate_presentation(cfg: dict, loaded: dict) -> bool:
    changed = False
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
    return changed


def migrate_settings(loaded: dict, old_ver: int) -> tuple[dict, bool]:
    """Run every step, even when an earlier repair already requires a save."""
    cfg, changed = merge_defaults(loaded)
    changed |= _migrate_device_flags(cfg, loaded)
    changed |= normalize_updates(cfg, loaded)
    changed |= _migrate_memory(cfg, loaded)
    changed |= _migrate_voice(cfg, loaded)
    changed |= _upgrade_legacy_schema(cfg, old_ver)
    changed |= _migrate_presentation(cfg, loaded)
    return cfg, changed


def migrate_character_v5(cfg: dict, loaded: dict, pack, apply_default_stage) -> None:
    cfg["version"] = 5
    cfg["active_character_id"] = pack.id
    # The installer may have written a voice-only config before first launch.
    if "theme_settings" not in loaded:
        apply_default_stage(cfg["theme_settings"], pack)
    if "quick_replies" not in loaded:
        cfg["quick_replies"] = normalize_quick_replies(pack.quick_replies)
