# -*- coding: utf-8 -*-
"""Character-neutral discovery and safe file lookup for web Live2D (.p2lrt) models (0 SQL)."""
from __future__ import annotations

import json
import math
import re
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import quote

from backend.core.character_pack import CharacterPack
from backend.core.paths import USER_DATA_DIR

LIVE2D_WEB_ADAPTER = "live2d_web"
_SAFE_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")
_SURROGATES = re.compile(r"[\ud800-\udfff]")
_THUMB_NAMES = ("thumb.webp", "thumb.png", "thumb.jpg", "preview.webp", "preview.png")
_IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp"}


def _safe_rel_file(base: Path, rel: str) -> Optional[Path]:
    if not isinstance(rel, str) or not rel or ":" in rel or "\\" in rel:
        return None
    if Path(rel).is_absolute():
        return None
    try:
        resolved_base = base.resolve()
        candidate = (resolved_base / rel).resolve()
    except (OSError, ValueError, RuntimeError):
        return None
    if not candidate.is_relative_to(resolved_base) or not candidate.is_file():
        return None
    return candidate


def _candidate_roots(
    pack: CharacterPack | None = None,
    user_data_dir: Path | None = None,
) -> List[tuple[str, Path]]:
    """Return ordered (source, directory) roots; later roots override earlier ones by id."""
    roots: List[tuple[str, Path]] = []
    if pack is not None:
        if pack.source == "builtin" and pack.legacy_data_fallback:
            roots.append(("builtin", pack.app_root / "data" / "live2d"))
        roots.append((pack.source, pack.pack_root / "live2d"))
    user_root = Path(user_data_dir) if user_data_dir is not None else (
        pack.user_data_dir if pack is not None else USER_DATA_DIR
    )
    roots.append(("user", user_root / "live2d"))
    if pack is not None:
        roots.append(("user", user_root / "characters" / pack.id / "live2d"))
    return roots


def _clean_manifest_strings(value: Any) -> Any:
    # json.loads combines valid UTF-16 pairs, but preserves isolated halves even
    # in keys and arrays nested inside emotion bindings. UTF-8 cannot encode those.
    if isinstance(value, str):
        return _SURROGATES.sub("", value)
    if isinstance(value, dict):
        return {_clean_manifest_strings(k): _clean_manifest_strings(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_clean_manifest_strings(v) for v in value]
    return value


def _read_manifest_json(path: Path) -> Dict[str, Any]:
    if not path.is_file():
        return {}

    def finite_float(text: str) -> Optional[float]:
        number = float(text)
        return number if math.isfinite(number) else None

    try:
        # Non-finite values can also hide in nested emotion bindings, which
        # would otherwise make the entire catalog impossible to serialize.
        raw = json.loads(path.read_text(encoding="utf-8-sig"), parse_float=finite_float, parse_constant=finite_float)
        return _clean_manifest_strings(raw) if isinstance(raw, dict) else {}
    except (OSError, ValueError, RecursionError):
        return {}


def _find_rig_file(model_dir: Path, meta: Dict[str, Any]) -> Optional[Path]:
    declared = meta.get("rig_file")
    if isinstance(declared, str) and declared.strip():
        rig = _safe_rel_file(model_dir, declared.strip())
        if rig is not None and rig.suffix.lower() == ".p2lrt" and rig.stat().st_size > 0:
            return rig
        return None
    default_rig = _safe_rel_file(model_dir, "model.p2lrt")
    if default_rig is not None and default_rig.stat().st_size > 0:
        return default_rig
    for candidate in sorted(model_dir.glob("*.p2lrt")):
        if candidate.is_file() and candidate.resolve().is_relative_to(model_dir.resolve()) and candidate.stat().st_size > 0:
            return candidate
    return None


def _find_thumb_file(model_dir: Path, meta: Dict[str, Any]) -> Optional[Path]:
    declared = meta.get("thumb")
    if isinstance(declared, str) and declared.strip():
        thumb = _safe_rel_file(model_dir, declared.strip())
        if thumb is not None and thumb.suffix.lower() in _IMAGE_SUFFIXES:
            return thumb
    for name in _THUMB_NAMES:
        thumb = _safe_rel_file(model_dir, name)
        if thumb is not None:
            return thumb
    return None


def _finite_number(value: Any) -> bool:
    try:
        return type(value) in (int, float) and math.isfinite(value)
    except OverflowError:
        return False


def _sanitize_default_tuning(raw: Any) -> Dict[str, Any]:
    if not isinstance(raw, dict):
        return {}
    out: Dict[str, Any] = {}
    bounds = {
        "zoom_scale": (0.5, 2.0),
        "offset_x_pct": (-40.0, 40.0),
        "offset_y_pct": (-35.0, 35.0),
        "opacity": (0.2, 1.0),
    }
    for key, (lo, hi) in bounds.items():
        val = raw.get(key)
        if _finite_number(val):
            out[key] = round(max(lo, min(hi, float(val))), 4)
    if "advanced_physics" in raw:
        out["advanced_physics"] = bool(raw["advanced_physics"])
    return out


def _sanitize_default_params(raw: Any) -> Dict[str, float]:
    if not isinstance(raw, dict):
        return {}
    out: Dict[str, float] = {}
    for k, v in raw.items():
        if (isinstance(k, str) and 1 <= len(k) <= 64 and isinstance(v, (int, float))
                and not isinstance(v, bool) and -1e20 <= v <= 1e20):
            out[k] = round(max(-100.0, min(100.0, float(v))), 4)
    return out


def _label(value: Any) -> str:
    if not isinstance(value, str) or not 1 <= len(value.strip()) <= 64:
        return ""
    value = value.strip()
    if not value.isprintable() or value in {"__proto__", "constructor", "prototype"}:
        return ""
    return value


def _labels(raw: Any) -> Dict[str, str]:
    if not isinstance(raw, dict):
        return {}
    return {_label(k): _label(v) for k, v in list(raw.items())[:128] if _label(k) and _label(v)}


def _interactive_meta(meta: Dict[str, Any]) -> Dict[str, Any]:
    """Optional stage controls. The rig still owns numeric pose counts and ordering."""
    result: Dict[str, Any] = {}
    groups = meta.get("pose_groups")
    if isinstance(groups, list):
        parsed = []
        for group in groups[:32]:
            group = group if isinstance(group, dict) else {}
            entries = group.get("entries")
            # Preserve slots even for malformed groups. Never shift an index.
            parsed.append({
                "name": _label(group.get("name")),
                "entries": [_label(v) for v in entries[:64]] if isinstance(entries, list) else [],
            })
        result["pose_groups"] = parsed
    views = meta.get("views")
    if isinstance(views, list):
        parsed_views = []
        for view in views[:8]:
            if not isinstance(view, dict) or not _label(view.get("name")):
                continue
            box = view.get("box")
            if not isinstance(box, list) or len(box) != 4:
                continue
            if not all(type(v) in (int, float) and 0 <= v <= 1 and math.isfinite(v) for v in box):
                continue
            x, y, w, h = box
            if w >= 0.15 and h >= 0.15 and x + w <= 1.000001 and y + h <= 1.000001:
                parsed_views.append({"name": _label(view["name"]), "box": box})
        result["views"] = parsed_views
    for key in ("labels", "hit_clips"):
        if key in meta:
            result[key] = _labels(meta[key])
    for key in ("pose_presets", "clip_poses"):
        raw = meta.get(key)
        if isinstance(raw, dict):
            result[key] = {_label(k): _labels(v) for k, v in list(raw.items())[:32] if _label(k) and _labels(v)}
    for key in ("mipmaps", "speech_spectrum"):
        if meta.get(key) is True:
            result[key] = True
    return result


def _scan_entries(
    pack: CharacterPack | None = None,
    user_data_dir: Path | None = None,
) -> Dict[str, Dict[str, Any]]:
    found: Dict[str, Dict[str, Any]] = {}
    for source, root in _candidate_roots(pack, user_data_dir):
        if not root.is_dir():
            continue
        try:
            resolved_root = root.resolve()
        except OSError:
            continue
        for entry in sorted(resolved_root.iterdir(), key=lambda p: p.name.casefold()):
            try:
                resolved = entry.resolve()
            except OSError:
                continue
            if not resolved.is_relative_to(resolved_root):
                continue

            if resolved.is_file() and resolved.suffix.lower() == ".p2lrt":
                model_id = resolved.stem
                if not _SAFE_ID_RE.fullmatch(model_id) or resolved.stat().st_size <= 0:
                    continue
                found[model_id] = {
                    "id": model_id,
                    "source": source,
                    "rig_path": resolved,
                    "thumb_path": None,
                    "meta": {},
                }
            elif resolved.is_dir():
                model_id = resolved.name
                if not _SAFE_ID_RE.fullmatch(model_id):
                    continue
                meta = _read_manifest_json(resolved / "live2d.json")
                rig_path = _find_rig_file(resolved, meta)
                if rig_path is None:
                    continue
                found[model_id] = {
                    "id": model_id,
                    "source": source,
                    "rig_path": rig_path,
                    "thumb_path": _find_thumb_file(resolved, meta),
                    "meta": meta,
                }
    return found


def list_live2d_models(
    pack: CharacterPack | None = None,
    user_data_dir: Path | None = None,
) -> List[Dict[str, Any]]:
    """Return frontend-ready AvatarManifestItem entries for all valid .p2lrt models."""
    pack_q = f"?pack={quote(pack.id, safe='')}" if pack is not None else ""
    items: List[Dict[str, Any]] = []
    for model_id, entry in _scan_entries(pack, user_data_dir).items():
        meta = entry["meta"]
        source = entry["source"]
        thumb_url = (
            f"/api/live2d/models/{quote(model_id, safe='')}/thumb{pack_q}"
            if entry["thumb_path"] is not None
            else ""
        )
        default_tuning = _sanitize_default_tuning(meta.get("default_tuning"))
        default_params = _sanitize_default_params(meta.get("default_params"))
        emotion_map = meta.get("emotion_map") if isinstance(meta.get("emotion_map"), dict) else {}
        budget = meta.get("vram_budget_mb")
        if isinstance(budget, str):
            text = budget.strip()
            try:
                budget = int(text) if len(text) < 16 and text.isdecimal() else None
            except (ValueError, TypeError):
                budget = None
        pose_defaults = _labels(meta.get("default_pose_groups"))
        preferred = pack is not None and model_id == pack.default_live2d_model_id
        controls = _interactive_meta(meta)
        view_names = {v["name"] for v in controls.get("views", [])}
        for view in (meta.get("default_view"), pack.default_live2d_view if preferred else ""):
            if _label(view) in view_names:
                controls["default_view"] = _label(view)
                break
        items.append({
            "id": model_id,
            "adapter_id": LIVE2D_WEB_ADAPTER,
            "name": str(meta.get("name") or model_id).strip()[:80],
            "version": str(meta.get("version") or "1.0").strip()[:32],
            "model_url": f"/api/live2d/models/{quote(model_id, safe='')}/rig{pack_q}",
            "builtin": source == "builtin",
            "source": "builtin" if source == "builtin" else "user",
            "available": True,
            "vram_budget_mb": int(budget) if _finite_number(budget) and budget >= 1 else 80,
            "recommended": preferred or bool(meta.get("recommended")),
            "motions": [],
            "description": str(meta.get("description") or "P2LRT 动态 2D 模型（本地 WebAssembly WebGL 渲染）")[:200],
            "format": "p2lrt",
            "series": str(meta.get("series") or "live2d")[:40],
            "thumb_url": thumb_url,
            "has_override": False,
            "default_tuning": default_tuning,
            "tuning": default_tuning,
            "live2d_meta": {
                "runtime": "p2lrt",
                "emotion_map": emotion_map,
                "default_pose_groups": pose_defaults,
                "default_params": default_params,
                "advanced_physics": bool(default_tuning.get("advanced_physics", False)),
                **controls,
            },
        })
    if pack and pack.default_live2d_model_id:
        items.sort(key=lambda item: item["id"] != pack.default_live2d_model_id)
    return items


def resolve_live2d_rig_path(
    model_id: str,
    pack: CharacterPack | None = None,
    user_data_dir: Path | None = None,
) -> Optional[Path]:
    if not _SAFE_ID_RE.fullmatch(model_id or ""):
        return None
    entry = _scan_entries(pack, user_data_dir).get(model_id)
    return entry["rig_path"] if entry else None


def resolve_live2d_thumb_path(
    model_id: str,
    pack: CharacterPack | None = None,
    user_data_dir: Path | None = None,
) -> Optional[Path]:
    if not _SAFE_ID_RE.fullmatch(model_id or ""):
        return None
    entry = _scan_entries(pack, user_data_dir).get(model_id)
    return entry["thumb_path"] if entry else None
