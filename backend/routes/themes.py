# -*- coding: utf-8 -*-
"""主题清单、自定义背景上传及开放形象/皮套清单路由（0 SQL）。"""
from __future__ import annotations

import json
import math
import re
import uuid
from pathlib import Path
from typing import Any, Dict, Optional
from urllib.parse import quote

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, Response
from backend.attachments.image_privacy import image_preview
from backend.core.character_pack import resolve_pack_resource, resolve_pack_soundboard_dir, resolve_pack_themes_dir

from backend.avatar.base import get_registered_avatar_adapters
from backend.avatar.live2d_store import list_live2d_models, resolve_live2d_rig_path, resolve_live2d_thumb_path
from backend.avatar.stage_protocol import UNITY_STAGE_ADAPTER
from backend.core.asset_store import scan_avatar_manifests, scoped_asset_url
from backend.core.paths import CUSTOM_THEMES_DIR, resolve_stage_player_exe
from backend.core.security import plugin_media_headers, read_bounded_body

router = APIRouter(prefix="/api", tags=["themes"])
asset_router = APIRouter(tags=["pack assets"])


def _asset_file(base: Path, rel: str, *, plugin_media: bool = False, preview: str | None = None) -> Response:
    if not rel or ":" in rel or Path(rel).anchor:
        raise HTTPException(404, "资源不存在")
    candidate = (base / rel).resolve()
    if not candidate.is_relative_to(base) or not candidate.is_file():
        raise HTTPException(404, "资源不存在")
    headers = {"Cache-Control": "no-cache", "X-Content-Type-Options": "nosniff"}
    if plugin_media:
        headers.update(plugin_media_headers(candidate))
    elif candidate.suffix.lower() == ".svg":
        headers["Content-Security-Policy"] = "default-src 'none'; sandbox"
    thumb = image_preview(candidate, preview)
    if thumb:
        return Response(thumb, media_type="image/webp", headers=headers)
    return FileResponse(candidate, headers=headers)


def _asset_pack(request: Request):
    pack = request.app.state.rt.active_pack
    if request.query_params.get("pack", pack.id) != pack.id:
        raise HTTPException(404, "角色已切换")
    return pack


@asset_router.api_route("/assets/pack/themes/{rel:path}", methods=["GET", "HEAD"])
@asset_router.api_route("/assets/themes/{rel:path}", methods=["GET", "HEAD"])
def theme_asset(request: Request, rel: str):
    pack = _asset_pack(request)
    return _asset_file(resolve_pack_themes_dir(pack), rel, plugin_media=bool(pack.plugin_id),
                       preview=request.query_params.get("preview"))


@asset_router.api_route("/assets/pack/soundboard/{rel:path}", methods=["GET", "HEAD"])
@asset_router.api_route("/assets/soundboard/{rel:path}", methods=["GET", "HEAD"])
def soundboard_asset(request: Request, rel: str):
    pack = _asset_pack(request)
    return _asset_file(resolve_pack_soundboard_dir(pack), rel, plugin_media=bool(pack.plugin_id))


def _custom_dirs(pack):
    scoped = CUSTOM_THEMES_DIR / pack.id
    if scoped.resolve() != scoped:
        raise HTTPException(404, "图片目录不可用")
    return (scoped, CUSTOM_THEMES_DIR) if pack.legacy_data_fallback else (scoped,)


@asset_router.api_route("/assets/custom_themes/{name}", methods=["GET", "HEAD"])
def custom_asset(request: Request, name: str):
    if Path(name).name != name:
        raise HTTPException(404, "图片不存在")
    pack = _asset_pack(request)
    for base in _custom_dirs(pack):
        if (base / name).is_file():
            return _asset_file(base, name, plugin_media=bool(pack.plugin_id), preview=request.query_params.get("preview"))
    raise HTTPException(404, "图片不存在")


def _theme_urls(value, pack):
    if isinstance(value, dict):
        return {key: _theme_urls(item, pack) for key, item in value.items()}
    if isinstance(value, list):
        return [_theme_urls(item, pack) for item in value]
    if isinstance(value, str) and value.startswith(("/assets/pack/themes/", "/assets/themes/", "/assets/custom_themes/")):
        return scoped_asset_url(pack, value)
    return value


@router.get("/themes")
def get_themes(request: Request) -> Dict[str, Any]:
    pack = request.app.state.rt.active_pack
    m_path = resolve_pack_resource(pack, pack.themes_manifest)
    doc = json.loads(m_path.read_text(encoding="utf-8-sig")) if m_path.is_file() else {"version": 2, "packs": [], "shared": {}}
    wallpapers, portraits = [], []
    files = {p.name: p for folder in reversed(_custom_dirs(pack)) if folder.is_dir() for p in folder.iterdir()}
    for p in sorted(files.values()):
        if p.is_file() and p.suffix.lower() in (".png", ".jpg", ".jpeg", ".webp"):
            item = {"id": p.stem, "label": p.name, "url": f"/assets/custom_themes/{quote(p.name)}"}
            if p.name.startswith("portrait_"):
                portraits.append(item)
            else:
                wallpapers.append(item)
    manager = getattr(request.app.state.rt, "plugin_manager", None)
    if manager and pack.plugin_id:
        images = manager.image_urls(pack)
        for theme in doc.get("packs", []):
            if "wallpaper" in images:
                theme["wallpaper_url"] = images["wallpaper"]
            if "portrait" in images:
                theme["portrait_url"] = images["portrait"]
        if "portrait" in images:
            doc.setdefault("shared", {}).update(cutout_url=images["portrait"], portrait_default=images["portrait"])
    doc["custom_wallpapers"] = wallpapers
    doc["custom_portraits"] = portraits
    doc["pack_id"] = pack.id
    return _theme_urls(doc, pack)


@router.post("/themes/upload")
async def upload_custom_wallpaper(request: Request, filename: str = "custom_bg.png", kind: str = "wallpaper") -> Dict[str, Any]:
    pack = _asset_pack(request)
    raw = await read_bounded_body(request, 25 * 1024 * 1024, "图片为空或超过 25MB 限制", status_code=400)
    if not raw:
        raise HTTPException(status_code=400, detail="图片为空或超过 25MB 限制")
    suffix = Path(filename).suffix.lower()
    if suffix not in (".png", ".jpg", ".jpeg", ".webp"):
        suffix = ".png" if raw.startswith(b"\x89PNG") else ".jpg"
    clean_stem = re.sub(r"[^a-zA-Z0-9_-]+", "_", Path(filename).stem).strip("_") or "custom"
    prefix = "portrait_" if kind == "portrait" else ""
    out_name = f"{prefix}{clean_stem}_{uuid.uuid4().hex[:6]}{suffix}"
    directory = _custom_dirs(pack)[0]
    directory.mkdir(parents=True, exist_ok=True)
    (directory / out_name).write_bytes(raw)
    return {"url": scoped_asset_url(pack, f"/assets/custom_themes/{out_name}"), "label": out_name}


def _parse_vram_budget_mb(value: Any) -> Optional[int]:
    """Parse optional VRAM budget (MiB); return None on malformed or non-finite values."""
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(parsed):
        return None
    return int(parsed)


@router.get("/avatars")
def list_avatars(request: Request) -> Dict[str, Any]:
    active_pack = request.app.state.rt.active_pack
    player_ready = resolve_stage_player_exe() is not None
    merged_outfits = request.app.state.unity_stage.list_outfits()

    stage_manifests = []
    for outfit in merged_outfits:
        oid = outfit["id"]
        asset_ready = player_ready and Path(outfit["asset_path"]).is_file()
        stage_manifests.append({
            "id": oid,
            "adapter_id": UNITY_STAGE_ADAPTER,
            "name": outfit["name"],
            "version": str(outfit.get("version") or "1.0"),
            "model_url": "",
            "builtin": outfit.get("source") == "builtin",
            "source": str(outfit.get("source") or "builtin"),
            "available": asset_ready,
            "vram_budget_mb": _parse_vram_budget_mb(outfit.get("vram_budget_mb") or 550),
            "recommended": bool(asset_ready and outfit.get("recommended")),
            "is_reference": bool(outfit.get("is_reference")),
            "motions": [],
            "description": str(outfit.get("description") or ""),
            "format": outfit.get("format", "vrm"),
            "series": outfit.get("series", ""),
            "body_type": str(outfit.get("body_type") or "standard"),
            "default_stance": str(outfit.get("default_stance") or "seated"),
            "thumb_url": str(outfit.get("thumb_url") or ""),
            "has_override": bool(outfit.get("has_override", False)),
            "default_tuning": outfit.get("default_tuning", {}),
            "tuning": outfit.get("tuning", {}),
        })

    adapters = []
    for desc in get_registered_avatar_adapters():
        item = dict(desc)
        if item.get("id") == UNITY_STAGE_ADAPTER:
            item.update(enabled=player_ready, ready=player_ready)
        adapters.append(item)

    live2d_manifests = list_live2d_models(pack=active_pack)
    if request.app.state.rt.active_pack is not active_pack:
        raise HTTPException(409, "角色已切换，请重新加载形象")
    return {
        "pack_id": active_pack.id,
        "adapters": adapters,
        "manifests": [*scan_avatar_manifests(pack=active_pack), *live2d_manifests, *stage_manifests],
    }


@router.get("/live2d/models/{model_id}/rig")
def get_live2d_rig(request: Request, model_id: str):
    pack = _asset_pack(request)
    path = resolve_live2d_rig_path(model_id, pack=pack)
    if path is None:
        raise HTTPException(404, "动态 2D 模型不存在")
    return FileResponse(
        path,
        media_type="application/octet-stream",
        headers={"Cache-Control": "no-cache", "X-Content-Type-Options": "nosniff"},
    )


@router.get("/live2d/models/{model_id}/thumb")
def get_live2d_thumb(request: Request, model_id: str):
    pack = _asset_pack(request)
    path = resolve_live2d_thumb_path(model_id, pack=pack)
    if path is None:
        raise HTTPException(404, "动态 2D 缩略图不存在")
    return FileResponse(
        path,
        headers={"Cache-Control": "no-cache", "X-Content-Type-Options": "nosniff"},
    )
