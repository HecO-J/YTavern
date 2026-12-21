"""Select an isolated speech worker using filesystem-only capability probes."""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from backend.core.config_manager import load_user_config
from backend.core.character_pack import (CharacterPack, has_pack_gsv_weights, resolve_active_character_pack, resolve_pack_gsv_weights,
                                         resolve_pack_lora_dir, resolve_pack_reference)
from backend.core.paths import (cosyvoice_runtime_ready, discover_gsv_root, gsv_missing,
                                resolve_engine_layout)
from backend.core.performance import startup_device_defaults
from backend.voice.base import BaseTTSEngine, EmotionRecipe
from backend.voice.cosyvoice_process import CosyVoice3Process, resolve_lora_dir
from backend.voice.gsv_process import GSVProcess


def resolve_requested_engine(cfg: dict[str, Any]) -> str:
    return (os.getenv("YTAVERN_TTS_ENGINE") or cfg.get("voice_settings", {}).get("tts_engine") or "auto").strip().lower()


def configured_engine_name() -> str:
    return resolve_requested_engine(load_user_config())


def _current_pack(app_root: Path, cfg: dict[str, Any], active_pack: CharacterPack | None) -> CharacterPack | None:
    if active_pack is not None:
        return active_pack
    try:
        return resolve_active_character_pack(cfg, app_root=app_root)
    except FileNotFoundError:
        return None


def _resolve_cosyvoice_runtime(app_root: Path, configured_dir: Any) -> Path:
    env_dir = (os.getenv("YTAVERN_COSYVOICE_RUNTIME") or "").strip()
    if env_dir:
        if env_dir.startswith(("\\\\", "//")):
            return (app_root / ".runtime/voice").resolve()
        return (app_root / env_dir).resolve()
    raw = str(configured_dir or ".runtime/voice").strip()
    default_dir = (app_root / ".runtime/voice").resolve()
    if not raw or raw.startswith(("\\\\", "//")):
        return default_dir
    candidate = (app_root / raw).resolve()
    if not candidate.is_relative_to(app_root.resolve()):
        return default_dir
    return candidate


def probe_tts_engines(app_root: Path, cfg: dict[str, Any], active_pack: CharacterPack | None = None) -> dict[str, dict[str, Any]]:
    pack = _current_pack(app_root, cfg, active_pack)
    settings = cfg.get("voice_settings", {})
    runtime = _resolve_cosyvoice_runtime(app_root, settings.get("cosyvoice_runtime_dir"))
    cosy = cosyvoice_runtime_ready(runtime)
    candidate = (resolve_pack_lora_dir(pack) or pack.pack_root / "voice_lora") if pack else None
    lora = resolve_lora_dir(app_root, candidate)
    root = discover_gsv_root(app_root, settings.get("gsv_root"))
    layout = resolve_engine_layout(gsv_root=root) if root else None
    weights = bool(pack and has_pack_gsv_weights(pack, layout))
    installed = bool(root and not gsv_missing(root))
    return {
        "cosyvoice3": dict(installed=cosy, runtime_dir=str(runtime), lora_available=lora is not None, reason="" if cosy else "缺少 CosyVoice 运行时或模型"),
        "gsv": dict(installed=installed, root_dir=str(root or ""), weights_available=weights, reason=("缺少 GPT-SoVITS 运行时" if not installed else "" if weights else "缺少 GPT-SoVITS 权重")),
    }


def create_tts_engine(app_root: Path, cfg: dict[str, Any] | None = None, *,
                      engine_override: str | None = None, active_pack: CharacterPack | None = None) -> BaseTTSEngine | None:
    cfg = load_user_config() if cfg is None else cfg
    name = engine_override or resolve_requested_engine(cfg)
    if name == "none":
        return None
    pack = _current_pack(app_root, cfg, active_pack)
    engines = probe_tts_engines(app_root, cfg, pack)
    if name == "auto":
        name = next((key for key in startup_device_defaults().engine_order
                     if engines[key]["installed"] and engines[key].get("weights_available", True)), None)
        if name is None:
            return None
    if name not in engines:
        raise ValueError(f"未知语音引擎 {name}")
    if not engines[name]["installed"] or not engines[name].get("weights_available", True):
        raise FileNotFoundError(engines[name]["reason"])
    if pack is None:
        raise FileNotFoundError("未找到角色包")
    def reference(recipe: EmotionRecipe) -> Path:
        return resolve_pack_reference(pack, recipe.ref_wav_rel)
    if name == "cosyvoice3":
        return CosyVoice3Process(app_root, Path(engines[name]["runtime_dir"]), os.getenv("YTAVERN_COSYVOICE_PRECISION", "fp16"),
                                 lora_dir=resolve_pack_lora_dir(pack) or pack.pack_root / "voice_lora",
                                 recipe_wav_resolver=reference)
    root = Path(engines[name]["root_dir"])
    gpt, sovits = resolve_pack_gsv_weights(pack, resolve_engine_layout(gsv_root=root))
    if gpt is None or sovits is None:
        raise FileNotFoundError("当前角色包缺少 GPT-SoVITS 权重")
    return GSVProcess(app_root, root, gpt, sovits, anchor_id=pack.default_emotion, recipe_wav_resolver=reference)
