# -*- coding: utf-8 -*-
"""情绪配方表（Overlay 隔离读写）与 Soundboard 彩蛋映射。"""
from __future__ import annotations

import logging
import math
from pathlib import Path
from typing import Any, Dict, List

from backend.core.asset_store import resolve_asset_read_path, save_override_json
from backend.core.character_pack import CharacterPack, resolve_pack_emotions_file
from backend.core.local_data import LocalDataError, read_document
from backend.core.paths import EMOTIONS_DIR, SOUNDBOARD_DIR
from backend.voice.base import EmotionRecipe

DEFAULT_RECIPES_FILE = EMOTIONS_DIR / "emotion_presets.json"
_UNREADABLE = "情绪配方无法读取，原文件已保留。"
_LOGGER = logging.getLogger(__name__)


def resolve_active_recipes_file(pack: CharacterPack | None = None) -> Path:
    name = Path(pack.emotions_file).name if pack else "emotion_presets.json"
    return resolve_asset_read_path("emotions", name, pack=pack)


def _parse_recipes(raw: dict) -> Dict[str, EmotionRecipe]:
    if not isinstance(raw.get("presets"), list):
        raise LocalDataError(_UNREADABLE)
    out: Dict[str, EmotionRecipe] = {}
    for item in raw["presets"]:
        if not isinstance(item, dict) or not item.get("id"):
            raise LocalDataError(_UNREADABLE)
        reference = str(item.get("ref_wav_rel") or "")
        alt_pairs: list[tuple[str, str]] = []
        for alt in item.get("alt_refs") or ():
            if isinstance(alt, dict):
                a_wav = str(alt.get("ref_wav_rel") or "").strip()
                a_txt = str(alt.get("ref_text") or "").strip()
                if a_wav and a_txt:
                    alt_pairs.append((a_wav, a_txt))
        cv3_pause_raw = item.get("cosyvoice_pause_ms")
        cv3_pause = int(cv3_pause_raw) if cv3_pause_raw is not None else None
        rec = EmotionRecipe(
            id=str(item["id"]),
            label=str(item.get("label", item["id"])),
            ref_wav_rel=reference,
            ref_text=str(item["ref_text"] if reference else item.get("ref_text", "")),
            anchor_alpha=float(item.get("anchor_alpha", 0.25)),
            default_speed=float(item.get("default_speed", 1.0)),
            temperature=float(item.get("temperature", 0.50)),
            top_k=int(item.get("top_k", 15)),
            top_p=float(item.get("top_p", 0.65)),
            target_dbfs=float(item.get("target_dbfs", -20.0)),
            default_pause_ms=int(item.get("default_pause_ms", 320)),
            description=str(item.get("description", "")),
            instruct_text=str(item.get("instruct_text") or "").strip(),
            instruct_llm_scale=float(item.get("instruct_llm_scale", 0.5)),
            alt_refs=tuple(alt_pairs),
            cosyvoice_pause_ms=cv3_pause,
        )
        if rec.id in out or not rec.id.strip() or not all(math.isfinite(value) for value in (
            rec.anchor_alpha, rec.default_speed, rec.temperature, rec.top_p, rec.target_dbfs, rec.instruct_llm_scale,
        )):
            raise LocalDataError(_UNREADABLE)
        # Legacy packs may omit these fields or store numbers as strings.
        # Keep unknown fields and alternate reference metadata on the next edit.
        item.update(id=rec.id, label=rec.label, anchor_alpha=rec.anchor_alpha, default_speed=rec.default_speed)
        for key in ("description", "instruct_text"):
            if key in item and not isinstance(item[key], str):
                item[key] = getattr(rec, key)
        out[rec.id] = rec
    return out


def read_recipes_file(path: Path) -> tuple[dict, Dict[str, EmotionRecipe]]:
    raw = read_document(path, _UNREADABLE)
    if raw is None:
        return {"version": 2, "anchor_id": "default_warm", "presets": []}, {}
    raw.pop("recipe_error", None)
    try:
        return raw, _parse_recipes(raw)
    except (TypeError, ValueError, KeyError, OverflowError, RecursionError):
        raise LocalDataError(_UNREADABLE) from None


def pack_recipes(pack: CharacterPack) -> tuple[dict, Dict[str, EmotionRecipe]]:
    """Keep chat usable if a local edit is unreadable. Never repair files on read."""
    target = resolve_active_recipes_file(pack)
    base = resolve_pack_emotions_file(pack)
    override = target != base
    try:
        raw, recipes = read_recipes_file(target)
    except LocalDataError:
        try:
            if not override or not base.is_file():
                raise
            raw, recipes = read_recipes_file(base)
            raw["recipe_error"] = "override"
        except LocalDataError:
            raw = {"version": 2, "anchor_id": pack.default_emotion, "presets": [], "recipe_error": "defaults"}
            recipes = {}
        _LOGGER.warning("情绪配方读取异常，已保留文件 (%s)", raw["recipe_error"])
    raw["has_override"] = override
    return raw, recipes


def load_emotion_recipes(path: Path | None = None, *, pack: CharacterPack | None = None) -> Dict[str, EmotionRecipe]:
    if path is None and pack is not None:
        return pack_recipes(pack)[1]
    return read_recipes_file(path if path is not None else resolve_active_recipes_file())[1]


def save_emotion_recipes_override(raw_payload: Dict[str, Any], pack: CharacterPack | None = None) -> Path:
    """仅写入 user_data/overrides/emotions/emotion_presets.json，保持只读 data/ 洁净。"""
    return save_override_json("emotions", Path(pack.emotions_file).name if pack else "emotion_presets.json",
                              raw_payload, pack=pack)


def format_emotion_menu_for_prompt(recipes: Dict[str, EmotionRecipe], *, detailed: bool = False) -> str:
    if not detailed:
        return "、".join(f"{r.id}({r.label})" for r in recipes.values())
    parts: list[str] = []
    for r in recipes.values():
        brief = (r.description or "").split("（")[0].split("(")[0].strip("。 ")
        tag = "·指令情绪" if r.instruct_text else ""
        if brief:
            parts.append(f"{r.id}({r.label}{tag}：{brief})")
        else:
            parts.append(f"{r.id}({r.label}{tag})")
    return "；".join(parts)


def list_soundboard_clips(sfx_dir: Path = SOUNDBOARD_DIR) -> Dict[str, List[Path]]:
    out: Dict[str, List[Path]] = {}
    if not sfx_dir.is_dir():
        return out
    for p in sorted(sfx_dir.glob("*.wav")):
        key = p.stem.rsplit("_", 1)[0] if "_" in p.stem else p.stem
        out.setdefault(key, []).append(p)
    return out
