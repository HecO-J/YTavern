# -*- coding: utf-8 -*-
"""分层配置管理：隔离非敏感用户偏好 (user_data/config.json) 与敏感密钥 (secrets.local.json)，升级至两级渠道-模型标准。"""
from __future__ import annotations

import hashlib
import json
import re
import threading
from contextlib import nullcontext
from copy import deepcopy
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Sequence, Tuple

from backend.avatar.base import normalize_avatar_settings
from backend.core import config_migrations as _migrations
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
from backend.core.security import public_settings, url_origin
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
from backend.core.config_normalize import (
    LEGACY_CONFIG_KEYS, _MANIFEST_KEYS, _PLACEMENT_KEYS, _avatar_patch, _normalize_hhmm,
    _normalize_live2d_models, _normalize_live_voice_section, _normalize_placement,
    _normalize_remote_section, _normalize_singing_section, _normalize_theme_section,
    _normalize_voice_section, context_limits, normalize_quick_replies, validate_document as _validate_document,
)
from backend.core.config_migrations import _migrate_context_policy
from backend.llm.vendors import resolve_dialect_id, resolve_vendor_id

_CONFIG_LOCK = threading.RLock()


def _migrate_stage_adapter(theme: Dict[str, Any]) -> bool:
    return _migrations.migrate_stage_adapter(theme, resolve_stage_player_exe, BUILTIN_STAGE_OUTFITS_DIR)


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


def _migrate_in_memory(loaded: Dict[str, Any]) -> Tuple[Dict[str, Any], bool]:
    """在内存中完成版本升级与字段清洗，绝不执行磁盘 I/O。"""
    old_ver = int(loaded.get("version", 1))
    cfg, changed = _migrations.migrate_settings(loaded, old_ver)
    if _migrate_stage_adapter(cfg["theme_settings"]):
        changed = True
    pack = resolve_active_character_pack(cfg)
    if old_ver < 5:
        pack = next((p for p in list_character_packs() if p.legacy_data_fallback), pack)
        _migrations.migrate_character_v5(cfg, loaded, pack, _apply_default_stage)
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
        _validate_document(loaded)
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


def update_provider_metadata(
    previous: list[dict], current: list[dict], provider_key: tuple[str, str] | None = None,
) -> None:
    """Derive server-owned state from disk, including when a client replaces the whole array."""
    by_id = {provider["id"]: provider for provider in previous}
    for provider in current:
        pid = provider["id"]
        old = by_id.get(pid, {})
        had_catalogue = bool(old.get("models")) or old.get("catalog_emptied") is True
        if not provider.get("models") and (had_catalogue or provider.get("catalog_emptied") is True):
            provider["catalog_emptied"] = True
        else:
            provider.pop("catalog_emptied", None)

        # Legacy catalogues lack a remote label. Capture the previous name on
        # the first local rename, including edits made before a fetch starts.
        old_models = {m["id"]: m for m in old.get("models", [])}
        for model in provider.get("models", []):
            prior = old_models.get(model["id"])
            if prior and "remote_name" not in model:
                if "remote_name" in prior or model.get("name") != prior.get("name"):
                    model["remote_name"] = prior.get("remote_name") or prior.get("name") or model["id"]

        # Origin changes invalidate the old key in provider_key_change. Only
        # count writes/clears, never derive public state from a key's value.
        revision = old.get("key_revision", 0)
        if type(revision) is not int or revision < 0:
            revision = 0
        if (provider_key and provider_key[0] == pid) or (
                old and url_origin(old.get("base_url")) != url_origin(provider.get("base_url"))):
            revision += 1
        if revision:
            provider["key_revision"] = revision
        else:
            provider.pop("key_revision", None)


def _providers_mutation_seq(cfg: Mapping[str, Any]) -> int:
    seq = cfg.get("providers_mutation_seq", 0)
    return seq if type(seq) is int and seq >= 0 else 0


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
        update_provider_metadata(previous, clean["providers"], provider_key)
        # Only the on-disk counter survives a full client replacement or deletion of a provider.
        providers_changed = provider_key is not None or previous != clean["providers"]
        clean["providers_mutation_seq"] = _providers_mutation_seq(old or {}) + int(providers_changed)
        # Exported workspaces and explicitly supplied test paths never share keys.
        credentials = nullcontext()
        if path == USER_CONFIG_FILE and providers_changed:
            from backend.core.security import provider_key_change
            credentials = provider_key_change(previous, clean["providers"], provider_key)
        with credentials:
            write_document(path, clean)
        return clean


class CharacterChangedError(ValueError):
    pass


class ProvidersRevisionConflict(ValueError):
    def __init__(self, revision: str):
        super().__init__("模型渠道已更改，请刷新后重试。")
        self.revision = revision


def provider_settings_for_storage(providers: Sequence[Mapping[str, Any]]) -> list[dict]:
    """Drop response-only fields when older clients send a complete view back."""
    clean = public_settings([dict(provider) for provider in providers])
    for provider in clean:
        provider.pop("revision", None)
        # A read/write round trip of the pristine templates must still compare
        # equal to DEFAULT_PROVIDERS. Keep actual overrides, not inferred labels.
        if provider.get("vendor_dialect") == resolve_dialect_id({**provider, "vendor_dialect": ""}):
            provider.pop("vendor_dialect")
        if provider.get("vendor") == resolve_vendor_id({**provider, "vendor": ""}):
            provider.pop("vendor")
        for model in provider.get("models", []):
            model.pop("capabilities", None)
    return clean


def compute_providers_revision(providers: Sequence[Mapping[str, Any]], mutation_seq: int = 0) -> str:
    """Hash the public settings and their mutation counter, never the credentials."""
    clean = provider_settings_for_storage(providers)
    canonical = json.dumps([mutation_seq, clean], ensure_ascii=False, sort_keys=True,
                           separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


def current_providers_revision(cfg: Mapping[str, Any]) -> str:
    return compute_providers_revision(cfg.get("providers", []), _providers_mutation_seq(cfg))


def check_providers_revision(cfg: dict, expected_revision: str | None) -> None:
    if expected_revision is not None:
        current = current_providers_revision(cfg)
        if current != expected_revision:
            raise ProvidersRevisionConflict(current)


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


def update_providers_atomic(
    mutator: Callable[[Dict[str, Any]], Any],
    path: Path | None = None,
    *,
    expected_revision: str | None = None,
    provider_key: tuple[str, str] | None = None,
) -> Tuple[Dict[str, Any], Any]:
    """Check the version inside the same config/key transaction as the edit."""
    def checked(cfg: Dict[str, Any]) -> Any:
        check_providers_revision(cfg, expected_revision)
        return mutator(cfg)

    return mutate_user_config(checked, path, provider_key=provider_key)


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
