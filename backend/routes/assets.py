# -*- coding: utf-8 -*-
"""人设、角色卡、世界书与预设管理路由（严格遵循只读 data/ 与可写 user_data/overrides/ 隔离，0 SQL）。"""
from __future__ import annotations

import asyncio
import hashlib
import json
import re
import shutil
import tempfile
import uuid
import zipfile
from contextlib import asynccontextmanager
from copy import deepcopy
from pathlib import Path
from typing import Annotated, Any, AsyncIterator, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel
from starlette.concurrency import run_in_threadpool
from backend.attachments.image_privacy import display_image, image_preview, verify_image

from backend.core.asset_store import (
    pack_theme_url,
    list_domain_assets,
    reset_asset_override,
    resolve_asset_read_path,
    save_override_json,
    card_replacement,
    card_undo_path,
    save_override_bytes,
)
from backend.core.security import plugin_media_headers
from mimetypes import guess_type
from urllib.parse import quote
from backend.core.character_pack import (CharacterPack, list_character_packs, resolve_pack_resource, resolve_pack_emotions_file,
                                         resolve_pack_lora_dir, has_pack_gsv_weights, resolve_pack_stage_outfits_dir)
from backend.core.config_manager import load_user_config
from backend.core.paths import resolve_engine_layout
from backend.core.security import read_bounded_body
from backend.core.local_data import LocalDataError, read_document
from backend.prompt.world_info import read_world_info, world_info_book
from backend.prompt.card_loader import (
    load_character_card,
    normalize_card_to_ccv3,
    read_card_from_png,
    write_card_to_png,
)
from backend.prompt.preset_manager import (
    export_sillytavern_preset,
    import_sillytavern_preset,
    lint_preset_prefix_cache,
)
from backend.services.runtime import AppRuntime

router = APIRouter(prefix="/api", tags=["assets"])


def _rt(request: Request) -> AppRuntime:
    return request.app.state.rt


def _asset_pack(request: Request, pack: str | None = None) -> CharacterPack:
    active = _rt(request).active_pack
    if pack is not None and pack != active.id:
        raise HTTPException(409, "角色已切换，请刷新后再试。")
    return active


async def _editable_pack(request: Request, pack: str | None = None) -> AsyncIterator[CharacterPack]:
    # switch_active_pack holds this lock while replacing the active character.
    async with _rt(request).tts_switch_lock:
        yield _asset_pack(request, pack)


ReadPack = Annotated[CharacterPack, Depends(_asset_pack)]
EditablePack = Annotated[CharacterPack, Depends(_editable_pack)]
_edit_pack = asynccontextmanager(_editable_pack)


def _check_json(data: Any) -> None:
    # Validate opaque extension fields too, before replacing files or building
    # a UTF-8 JSON response. json.loads accepts infinities and unpaired surrogates.
    try:
        json.dumps(data, allow_nan=False, ensure_ascii=False).encode("utf-8")
    except (ValueError, RecursionError):
        raise HTTPException(422, "文件包含无效的字符或数值，原文件未改动。") from None


def _validated_card(data: Any, *, png: bool = False) -> dict:
    if not png and isinstance(data, dict) and "data" not in data and "entries" in data:
        raise HTTPException(422, "这是世界设定文件，请到「世界设定」页导入。")
    if png:
        # Check the actual cover separately. Large compressed card text has
        # its own decoder and limit, independent of Pillow's text chunk limit.
        try:
            verify_image(display_image(data, "image/png"), "image/png")
        except ValueError:
            raise HTTPException(422, "角色档案的封面不完整或已损坏，原角色未改动。") from None
    try:
        card = read_card_from_png(data, validate=True) if png else normalize_card_to_ccv3(data, validate=True)
    except (ValueError, TypeError, RecursionError, OverflowError):
        raise HTTPException(422, "无法读取角色档案，请检查角色信息与开场白格式。") from None
    _check_json(card)
    return card


class PersonaCreateReq(BaseModel):
    name: str
    description: str = ""
    avatar_url: str = ""
    injection_mode: str = "in_prompt"
    injection_depth: int = 2


class PersonaPatchReq(BaseModel):
    name: Optional[str] = None
    description: Optional[str] = None
    avatar_url: Optional[str] = None
    injection_mode: Optional[str] = None
    injection_depth: Optional[int] = None


@router.get("/personas")
def list_personas(request: Request) -> Dict[str, Any]:
    return {"personas": [_rt(request).display_persona(p) for p in _rt(request).personas.list_personas()]}


@router.post("/personas")
def create_persona(request: Request, body: PersonaCreateReq) -> Dict[str, Any]:
    p = _rt(request).personas.create_persona(
        name=body.name.strip() or _rt(request).active_pack.default_user_name,
        description=body.description,
        avatar_url=body.avatar_url,
        injection_mode=body.injection_mode,
        injection_depth=body.injection_depth,
    )
    return {"persona": _rt(request).display_persona(p)}


@router.patch("/personas/{persona_id}")
def update_persona(request: Request, persona_id: str, body: PersonaPatchReq) -> Dict[str, Any]:
    p = _rt(request).personas.update_persona(persona_id, body.model_dump(exclude_none=True))
    if p is None:
        raise HTTPException(status_code=404, detail="用户画像不存在")
    return {"persona": _rt(request).display_persona(p)}


@router.delete("/personas/{persona_id}")
def delete_persona(request: Request, persona_id: str) -> Dict[str, Any]:
    if persona_id == "default_user":
        raise HTTPException(status_code=400, detail="默认用户画像不可删除，可修改名称和介绍")
    _rt(request).personas.delete_persona(persona_id)
    return {"ok": True}


def _card_png(pack):
    cover = resolve_asset_read_path("characters", Path(pack.card_file).with_suffix(".png").name, pack=pack)
    if cover.is_file():
        return cover
    if pack.cover_image:
        image = resolve_pack_resource(pack, pack.cover_image)
        if image.suffix.lower() == ".png" and image.is_file():
            return image
    return None


def _version_of(path: Path | None) -> str:
    if not path:
        return ""
    try:
        st = path.stat()
    except FileNotFoundError:
        return ""
    return hashlib.sha256(f"{st.st_ino}:{st.st_size}:{st.st_mtime_ns}".encode()).hexdigest()[:20]


def _metadata(pack):
    cover = _card_png(pack)
    cover_url = (f"/api/character/cover/{quote(pack.id, safe='')}?v={_version_of(cover)}" if cover is not None
                 else pack_theme_url(pack, pack.cover_image))
    fields = ("id", "display_name", "app_title", "subtitle", "character_nickname", "default_user_name",
              "default_session_title", "default_preset_id", "default_emotion", "audition_sample_text", "soundboard_labels",
              "corner_mascot_enabled", "default_stage_outfit_id", "source", "quick_replies")
    return {**{key: getattr(pack, key) for key in fields}, "cover_image_url": cover_url,
            "card_png_export_available": cover is not None,
            "cutout_image_url": pack_theme_url(pack, pack.cutout_image)}


@router.get("/characters")
def list_characters(request: Request):
    rows = []
    try:
        layout = resolve_engine_layout(configured_root=load_user_config()["voice_settings"].get("gsv_root"))
    except FileNotFoundError:
        layout = None
    for pack in list_character_packs():
        outfits = resolve_pack_stage_outfits_dir(pack)
        rows.append({"id": pack.id, "display_name": pack.display_name, "source": pack.source,
                     "has_emotions": bool(pack.emotions_file and resolve_pack_emotions_file(pack).is_file()),
                     "has_lora": resolve_pack_lora_dir(pack) is not None, "has_gsv": has_pack_gsv_weights(pack, layout),
                     "plugin_id": pack.plugin_id, "extends_pack_id": pack.extends_pack_id,
                     "outfit_count": sum(1 for p in outfits.glob("*/outfit.json") if p.is_file()),
                     "is_active": pack.id == _rt(request).active_pack.id})
    return {"characters": rows}


@router.get("/characters/active")
def active_character(request: Request):
    return _metadata(_rt(request).active_pack)


class CharacterSwitch(BaseModel):
    character_id: str


@router.post("/characters/active")
async def switch_character(request: Request, body: CharacterSwitch):
    from backend.services.runtime import switch_active_pack
    from backend.routes.system import get_health
    async with request.app.state.plugin_manager.lock:
        target = next((p for p in list_character_packs() if p.id == body.character_id), None)
        if target is None:
            raise HTTPException(404, "角色不存在")
        await switch_active_pack(request, target)
        return {"ok": True, "character": _metadata(target), "health": await asyncio.to_thread(get_health, request)}


@router.get("/character")
def get_character_card(pack: ReadPack) -> Dict[str, Any]:
    path = resolve_asset_read_path("characters", Path(pack.card_file).name, pack=pack)
    if not path.is_file():
        raise HTTPException(status_code=404, detail="角色档案不存在")
    card = load_character_card(path)
    card.pop("_meta", None)
    cover = _metadata(pack)["cover_image_url"]
    undo_version = _version_of(card_undo_path(pack))
    card["_meta"] = {
        "has_override": path != resolve_pack_resource(pack, pack.card_file),
        "can_undo": bool(undo_version),
        "revision": hashlib.sha256(json.dumps([card, cover, undo_version], sort_keys=True).encode()).hexdigest(),
        "cover_url": cover,
    }
    return card


def _check_revision(pack, expected):
    if expected is not None and get_character_card(pack)["_meta"]["revision"] != expected:
        raise HTTPException(409, "角色档案已在其他页面更新，请先复制草稿，再重新载入档案。")


@router.put("/character")
def save_character_card(pack: EditablePack, payload: Dict[str, Any]) -> Dict[str, Any]:
    clean = dict(payload)
    meta = clean.pop("_meta", None)
    if isinstance(meta, dict):
        _check_revision(pack, meta.get("revision"))
    normalized = _validated_card(clean)
    save_override_json("characters", Path(pack.card_file).name, normalized, pack=pack)
    return get_character_card(pack)


def _save_imported_card(active: CharacterPack, card: dict, png: bytes | None) -> None:
    filename = Path(active.card_file)
    try:
        with card_replacement(active):
            if png is not None:
                save_override_bytes("characters", filename.with_suffix(".png").name, png, pack=active)
            save_override_json("characters", filename.name, card, pack=active)
    except (OSError, LocalDataError):
        raise HTTPException(503, "未能保存角色档案，请检查剩余空间和写入权限。") from None


async def _read_character_import(request: Request) -> tuple[dict, bytes | None]:
    raw_bytes = await read_bounded_body(request, 20 * 1024 * 1024, "角色档案文件过大（超过 20MB 限制）")
    if not raw_bytes:
        raise HTTPException(status_code=400, detail="上传内容为空")
    is_png = raw_bytes.startswith(b"\x89PNG\r\n\x1a\n")
    def parse():
        try:
            return _validated_card(raw_bytes if is_png else json.loads(raw_bytes.decode("utf-8-sig")), png=is_png)
        except (ValueError, RecursionError):
            raise HTTPException(400, "无法解析角色档案，请检查 PNG 或 JSON 文件。") from None

    card = await run_in_threadpool(parse)
    card.pop("_meta", None)
    return card, raw_bytes if is_png else None


def _create_card_pack(active: CharacterPack, card: dict, png: bytes | None) -> dict:
    """Create a separate text companion. No inherited memories, settings or executable assets."""
    directory = active.user_data_dir / "characters"
    template = active.app_root / "characters" / "_template"
    if directory.resolve() != directory or template.resolve() != template:
        raise HTTPException(409, "角色目录无效，请检查角色包位置。")
    key = "card_" + uuid.uuid4().hex
    label = (card["data"].get("name") or card["data"].get("nickname") or "").strip()[:80] or "新角色"
    directory.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=directory, prefix=".import-") as tmp:
        folder = Path(tmp) / key
        folder.mkdir()
        for rel in ("emotions/emotion_presets.json", "themes/themes_manifest.json",
                    "themes/shared/avatar.svg", "themes/shared/cutout.svg"):
            (folder / rel).parent.mkdir(exist_ok=True, parents=True)
            shutil.copyfile(template / rel, folder / rel)
        manifest = json.loads((template / "pack.json").read_text("utf-8-sig"))
        manifest.update(id=key, display_name=label, character_nickname=label,
                        is_default_pack=False, legacy_data_fallback=False)
        # The card keeps its embedded character_book. The template's sample town
        # would otherwise become real lore in every newly imported character.
        (folder / "world_info.json").write_text(json.dumps(
            {"version": 1, "name": label, "entries": []}, ensure_ascii=False), encoding="utf-8")
        (folder / "card.json").write_text(json.dumps(card, ensure_ascii=False), encoding="utf-8")
        if png is not None:
            (folder / "card.png").write_bytes(png)
            manifest["cover_image"] = "card.png"
        (folder / "pack.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
        folder.rename(directory / key)
    return {"id": key, "display_name": label}


@router.post("/characters/import")
async def import_as_new_character(request: Request, pack: ReadPack) -> Dict[str, Any]:
    card, png = await _read_character_import(request)
    async with _edit_pack(request, pack.id) as active:
        try:
            return await run_in_threadpool(_create_card_pack, active, card, png)
        except (OSError, ValueError):
            raise HTTPException(503, "新角色创建失败，请检查模板是否齐全、磁盘空间和写入权限。") from None


@router.post("/character/import")
async def import_character_card(request: Request, pack: ReadPack, revision: str | None = None) -> Dict[str, Any]:
    card, png = await _read_character_import(request)
    async with _edit_pack(request, pack.id) as active:
        await run_in_threadpool(_check_revision, active, revision)
        await run_in_threadpool(_save_imported_card, active, card, png)
        return await run_in_threadpool(get_character_card, active)


@router.post("/character/reset_override")
def reset_character_override(pack: EditablePack, revision: str | None = None) -> Dict[str, Any]:
    _check_revision(pack, revision)
    try:
        with card_replacement(pack):
            reset_asset_override("characters", Path(pack.card_file).name, pack=pack)
            reset_asset_override("characters", Path(pack.card_file).with_suffix(".png").name, pack=pack)
            _validated_card(get_character_card(pack))
    except (OSError, LocalDataError, ValueError):
        raise HTTPException(503, "默认档案无法读取或保存，请检查文件和磁盘空间。") from None
    return get_character_card(pack)


@router.post("/character/undo")
def undo_character_replacement(pack: EditablePack, revision: str | None = None) -> Dict[str, Any]:
    _check_revision(pack, revision)
    if not card_undo_path(pack).is_file():
        raise HTTPException(404, "这个角色没有可恢复的上一版档案。")
    try:
        with card_replacement(pack, undo=True):
            _validated_card(get_character_card(pack))
        return get_character_card(pack)
    except (OSError, ValueError, KeyError, LocalDataError, zipfile.BadZipFile):
        raise HTTPException(503, "无法恢复上一版档案，请检查备份和可用空间。") from None


@router.get("/character/cover/{char_id}")
def get_character_cover(request: Request, char_id: str) -> Response:
    pack = _rt(request).active_pack
    if char_id != pack.id:
        raise HTTPException(404)
    png_p = _card_png(pack)
    if png_p:
        if request.query_params.get("preview") == "128":
            thumb = image_preview(png_p, "128")
            if thumb:
                return Response(thumb, media_type="image/webp", headers={"Cache-Control": "private, no-cache"})
        try:
            preview = display_image(png_p.read_bytes(), "image/png")
        except (ValueError, OSError):
            raise HTTPException(422, "封面图片无法读取，请检查 PNG 文件。") from None
        return Response(content=preview, media_type="image/png",
                        headers=plugin_media_headers(png_p) if pack.plugin_id else {})
    if not pack.cover_image:
        raise HTTPException(404, detail="角色封面不存在")
    fallback = resolve_pack_resource(pack, pack.cover_image)
    if fallback.is_file():
        headers = plugin_media_headers(fallback) if pack.plugin_id else {}
        return Response(content=fallback.read_bytes(), media_type=guess_type(fallback.name)[0], headers=headers)
    raise HTTPException(status_code=404, detail="角色封面不存在")


@router.get("/character/export")
def export_character_card(pack: ReadPack, format: str = "json"):
    path = resolve_asset_read_path("characters", Path(pack.card_file).name, pack=pack)
    card = load_character_card(path)
    extension = "png" if format.lower() == "png" else "json"
    filename = f"{pack.id}_ccv3.{extension}"
    ascii_name = re.sub(r"[^A-Za-z0-9_.-]", "_", filename)
    headers = {"Content-Disposition": f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(filename, safe='')}"}
    if format.lower() == "png":
        base_png = _card_png(pack)
        if base_png is None:
            raise HTTPException(status_code=404, detail="缺少默认立绘 PNG 底图")
        out_bytes = write_card_to_png(base_png.read_bytes(), card)
        return Response(
            content=out_bytes,
            media_type="image/png",
            headers=headers,
        )
    return Response(
        content=(json.dumps(card, ensure_ascii=False, indent=2) + "\n").encode("utf-8"),
        media_type="application/json; charset=utf-8",
        headers=headers,
    )


@router.get("/world_info")
def get_world_info(pack: ReadPack) -> Dict[str, Any]:
    wi_file = resolve_asset_read_path("world_info", Path(pack.world_info_file).name, pack=pack)
    return read_world_info(wi_file) or {"name": f"{pack.display_name} 世界书", "version": 1, "entries": []}


def _validated_book(raw: Any) -> dict:
    _check_json(raw)
    try:
        return world_info_book(raw)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@router.put("/world_info")
def save_world_info(pack: EditablePack, payload: Dict[str, Any]) -> Dict[str, Any]:
    payload = _validated_book(payload)
    save_override_json("world_info", Path(pack.world_info_file).name, payload, pack=pack)
    return payload


@router.post("/world_info/import")
async def import_world_info(request: Request, pack: ReadPack) -> Dict[str, Any]:
    raw_bytes = await read_bounded_body(request, 10 * 1024 * 1024, "世界设定文件过大（超过 10MB 限制）")
    def parse():
        try:
            raw = json.loads(raw_bytes.decode("utf-8-sig"))
        except (ValueError, RecursionError):
            raise HTTPException(400, "世界设定 JSON 无效，请检查文件格式和编码。") from None
        return {"name": "导入世界书", "version": 1, **_validated_book(raw)}

    doc = await run_in_threadpool(parse)
    async with _edit_pack(request, pack.id) as active:
        await run_in_threadpool(save_override_json, "world_info", Path(active.world_info_file).name, doc, pack=active)
        return doc


@router.post("/world_info/reset_override")
def reset_world_info_override(pack: EditablePack) -> Dict[str, Any]:
    reset_asset_override("world_info", Path(pack.world_info_file).name, pack=pack)
    return get_world_info(pack)


def _check_preset(payload: dict, *, imported: bool = False) -> None:
    _check_json(payload)

    def rows(value):
        return isinstance(value, list) and all(isinstance(item, dict) for item in value)

    prompts = payload.get("prompts", [])
    order = payload.get("prompt_order", [])
    if (not rows(prompts) or any(not item.get("identifier") for item in prompts)
            or not rows(order) or any(not rows(item.get("order", [])) for item in order)
            or not rows(payload.get("regex_rules") or [])):
        raise HTTPException(422, "预设中的提示词、顺序或正则规则格式不正确，请检查后再试。")
    if imported and not prompts:
        raise HTTPException(400, "预设里没有提示词，请选用 SillyTavern 聊天补全预设。")


@router.get("/presets")
def list_presets(pack: ReadPack) -> Dict[str, Any]:
    items: List[Dict[str, Any]] = []
    for entry in list_domain_assets("presets", "*.json", pack=pack):
        try:
            obj = json.loads(entry.path.read_text(encoding="utf-8-sig"))
            items.append(
                {
                    "id": str(obj.get("id") or entry.path.stem),
                    "file_stem": entry.path.stem,
                    "name": str(obj.get("name") or entry.path.stem),
                    "source": str(obj.get("source") or "ytavern"),
                    "has_override": entry.has_override,
                    "has_base": entry.has_base,
                    "prompt_count": len(obj.get("prompts") or []),
                    "cache_lint_warnings": lint_preset_prefix_cache(obj),
                }
            )
        except Exception:
            continue
    return {"presets": items}


@router.get("/presets/{preset_id}")
def get_preset(pack: ReadPack, preset_id: str) -> Dict[str, Any]:
    p = resolve_asset_read_path("presets", f"{Path(preset_id).name}.json", pack=pack)
    if not p.is_file():
        raise HTTPException(status_code=404, detail="预设不存在")
    data = read_document(p, "预设无法读取，请检查文件格式或选择其他预设。")
    if data is None:
        raise HTTPException(404, "预设不存在")
    _check_preset(data)
    data["cache_lint_warnings"] = lint_preset_prefix_cache(data)
    return data


@router.put("/presets/{preset_id}")
def save_preset(pack: EditablePack, preset_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    stem = re.sub(r"[^a-zA-Z0-9_-]+", "_", preset_id).strip("_") or "custom_preset"
    clean = deepcopy(payload)
    clean["id"] = stem
    clean.pop("cache_lint_warnings", None)
    _check_preset(clean)
    warnings = lint_preset_prefix_cache(clean)
    save_override_json("presets", f"{stem}.json", clean, pack=pack)
    clean["cache_lint_warnings"] = warnings
    return clean


@router.delete("/presets/{preset_id}")
def delete_preset(pack: EditablePack, preset_id: str) -> Dict[str, Any]:
    if preset_id == pack.default_preset_id:
        raise HTTPException(status_code=400, detail="默认陪聊预设不可删除")
    safe_fn = f"{Path(preset_id).name}.json"
    reset_asset_override("presets", safe_fn, pack=pack)
    return {"ok": True}


@router.post("/presets/import_st")
async def import_st_preset_route(request: Request, pack: ReadPack, name: Optional[str] = None) -> Dict[str, Any]:
    raw_bytes = await read_bounded_body(request, 10 * 1024 * 1024, "预设文件过大（超过 10MB 限制）")
    def parse():
        try:
            raw_st = json.loads(raw_bytes.decode("utf-8-sig"))
            if not isinstance(raw_st, dict):
                raise ValueError
            _check_preset(raw_st, imported=True)
            preset = import_sillytavern_preset(raw_st, preset_name=name)
            _check_json(preset)
            return preset, lint_preset_prefix_cache(preset)
        except (ValueError, TypeError, RecursionError, OverflowError):
            raise HTTPException(400, "无法读取预设，请检查 JSON 格式和模型参数。") from None

    def save(active):
        original = stem = imported["id"]
        suffix = 2
        while resolve_asset_read_path("presets", f"{stem}.json", pack=active).is_file():
            stem = f"{original}_{suffix}"
            suffix += 1
        imported["id"] = stem
        save_override_json("presets", f"{stem}.json", imported, pack=active)
    imported, warnings = await run_in_threadpool(parse)
    async with _edit_pack(request, pack.id) as active:
        await run_in_threadpool(save, active)
    imported["cache_lint_warnings"] = warnings
    return imported


@router.get("/presets/{preset_id}/export_st")
def export_st_preset_route(pack: ReadPack, preset_id: str) -> Response:
    p = resolve_asset_read_path("presets", f"{Path(preset_id).name}.json", pack=pack)
    if not p.is_file():
        raise HTTPException(status_code=404, detail="预设不存在")
    preset = json.loads(p.read_text(encoding="utf-8-sig"))
    st_json = export_sillytavern_preset(preset)
    return Response(
        content=(json.dumps(st_json, ensure_ascii=False, indent=2) + "\n").encode("utf-8"),
        media_type="application/json; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{p.stem}_ST_preset.json"'},
    )


@router.post("/presets/cache_lint")
def check_preset_cache_lint(payload: Dict[str, Any]) -> Dict[str, Any]:
    return {"warnings": lint_preset_prefix_cache(payload)}


@router.post("/presets/{preset_id}/auto_optimize_cache")
def optimize_preset_for_cache(pack: EditablePack, preset_id: str) -> Dict[str, Any]:
    p = resolve_asset_read_path("presets", f"{Path(preset_id).name}.json", pack=pack)
    if not p.is_file():
        raise HTTPException(status_code=404, detail="预设不存在")
    preset = json.loads(p.read_text(encoding="utf-8-sig"))
    static_priority = ["main_rules", "worldInfoBefore", "personaDescription", "charDescription", "dialogueExamples", "eventCapsules"]
    po = (preset.get("prompt_order") or [{"character_id": 100001, "order": []}])[0]
    order_items = po.get("order", [])
    by_id = {x["identifier"]: x for x in preset.get("prompts", [])}

    for ident in ("worldInfoAfter", "authorNote", "emotionDirectorGuide"):
        if ident in by_id:
            by_id[ident]["injection_position"] = 1
            if ident == "worldInfoAfter":
                by_id[ident]["injection_depth"] = 3
            elif ident == "authorNote":
                by_id[ident]["injection_depth"] = 2

    def _sort_key(item: Dict[str, Any]) -> tuple[int, int]:
        ident = item["identifier"]
        if ident in static_priority:
            return (0, static_priority.index(ident))
        if ident == "chatHistory":
            return (1, 0)
        return (2, 0)

    order_items.sort(key=_sort_key)
    po["order"] = order_items
    preset["prompt_order"] = [po]
    save_override_json("presets", f"{Path(preset_id).name}.json", preset, pack=pack)
    preset["cache_lint_warnings"] = lint_preset_prefix_cache(preset)
    return preset


@router.post("/presets/{preset_id}/reset_override")
def reset_preset_override(pack: EditablePack, preset_id: str) -> Dict[str, Any]:
    reset_asset_override("presets", f"{Path(preset_id).name}.json", pack=pack)
    return get_preset(pack, preset_id)
