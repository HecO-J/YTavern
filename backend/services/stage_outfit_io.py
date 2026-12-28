"""Blocking wardrobe filesystem and VRM parsing operations for worker threads."""
from __future__ import annotations

from email.parser import BytesParser
from email.policy import default as default_email_policy
import json
import logging
from pathlib import Path
import re
import secrets
import shutil
import threading
from typing import Any, Callable

from fastapi import HTTPException

from backend.avatar.stage_protocol import (
    DEFAULT_OUTFIT_TUNING, delete_outfit_override, extract_cropped_thumbnail_png, load_merged_outfits,
    parse_vrm_glb_metadata, patch_outfit_override, resolve_default_outfit_id, sanitize_outfit_override,
)

_LOG = logging.getLogger(__name__)
# Serialize catalog mutations only. Parsing, model writes and crops remain concurrent.
_CATALOG_LOCK = threading.RLock()
OutfitPaths = tuple[Any, Path, Path, Path]


def _list_outfits(proc: Any, builtin_dir: Path, user_dir: Path, overrides_file: Path) -> list[dict[str, Any]]:
    if proc is not None and hasattr(proc, "list_outfits"):
        return proc.list_outfits()
    return load_merged_outfits(builtin_dir, user_dir, overrides_file)


def read_thumbnail(paths: OutfitPaths, outfit_id: str) -> bytes:
    proc, builtin_dir, user_dir, overrides_file = paths
    merged = _list_outfits(proc, builtin_dir, user_dir, overrides_file)
    target = next((o for o in merged if o["id"] == outfit_id), None)
    if target is None:
        raise HTTPException(status_code=404, detail="未找到指定服装")

    outfit_dir = Path(target["outfit_dir"]).resolve()
    thumb_path = (outfit_dir / "thumb.png").resolve()
    try:
        thumb_path.relative_to(outfit_dir)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail="缩略图不存在") from exc
    if not thumb_path.is_file():
        raise HTTPException(status_code=404, detail="缩略图不存在")

    return thumb_path.read_bytes()


def _sanitize_vrm_filename(raw_filename: str) -> tuple[str, str]:
    basename = (raw_filename or "").replace("\\", "/").split("/")[-1].strip()
    parsed = Path(basename)
    if not basename or parsed.suffix.lower() != ".vrm":
        raise HTTPException(status_code=400, detail="仅支持上传 .vrm 格式模型文件")
    stem = parsed.stem.strip()
    slug = re.sub(r"[^a-z0-9_-]+", "_", stem.lower()).strip("_-")[:32].strip("_-") or "model"
    return stem or slug, slug


def _extract_vrm_upload(content_type: str, filename: str, raw_body: bytes, limit: int) -> tuple[str, bytes]:
    if content_type.lower().startswith("multipart/form-data"):
        header_prefix = f"Content-Type: {content_type}\r\nMIME-Version: 1.0\r\n\r\n".encode(
            "latin-1",
            errors="ignore",
        )
        msg = BytesParser(policy=default_email_policy).parsebytes(header_prefix + raw_body)
        if not msg.is_multipart():
            raise HTTPException(status_code=400, detail="无效的 multipart 上传内容")

        chosen_part = None
        for part in msg.iter_parts():
            if part.get_param("name", header="content-disposition") == "file":
                chosen_part = part
                break
            if chosen_part is None and part.get_filename():
                chosen_part = part
        if chosen_part is None:
            raise HTTPException(status_code=400, detail="上传表单中缺少 file 字段")
        if chosen_part.is_multipart():
            raise HTTPException(status_code=400, detail="不支持嵌套 multipart 文件字段")

        effective_name = chosen_part.get_filename() or filename
        vrm_bytes = chosen_part.get_payload(decode=True)
        if vrm_bytes is None:
            raw_content = chosen_part.get_content()
            vrm_bytes = raw_content.encode("utf-8") if isinstance(raw_content, str) else bytes(raw_content or b"")
        if len(vrm_bytes) > limit:
            raise HTTPException(status_code=413, detail="VRM 文件超过 120 MiB 上限")
        return effective_name, vrm_bytes

    if len(raw_body) > limit:
        raise HTTPException(status_code=413, detail="VRM 文件超过 120 MiB 上限")
    return filename, raw_body


def install_vrm(paths: OutfitPaths, content_type: str, filename: str, chunks: list[bytes], limit: int) -> dict:
    effective_filename, vrm_bytes = _extract_vrm_upload(content_type, filename, b"".join(chunks), limit)
    stem, slug = _sanitize_vrm_filename(effective_filename)
    if not vrm_bytes:
        raise HTTPException(status_code=400, detail="上传的 VRM 文件为空")

    try:
        meta = parse_vrm_glb_metadata(vrm_bytes)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    proc, builtin_dir, user_dir, overrides_file = paths
    user_dir.mkdir(parents=True, exist_ok=True)
    resolved_user_root = user_dir.resolve()
    existing_ids = {o["id"] for o in _list_outfits(proc, builtin_dir, user_dir, overrides_file)}

    # mkdir reserves the ID even when two workers scanned the same snapshot.
    for _ in range(16):
        outfit_id = f"user_{slug}_{secrets.token_hex(2)}"
        outfit_dir = resolved_user_root / outfit_id
        if outfit_id in existing_ids or outfit_dir.resolve().parent != resolved_user_root:
            continue
        try:
            outfit_dir.mkdir()
        except FileExistsError:
            continue
        break
    else:
        raise HTTPException(status_code=500, detail="无法分配唯一的服装目录")

    try:
        display_name = (meta.get("title") or stem or outfit_id)[:64].strip() or outfit_id
        manifest = {
            "id": outfit_id,
            "name": display_name,
            "series": "custom",
            "format": "vrm",
            "vrm_version": meta["vrm_version"],
            "body_type": "standard",
            "default_stance": "seated",
            "arm_scale": 1.0,
            "asset_file": "model.vrm",
            "morph_map": {},
            "tuning": dict(DEFAULT_OUTFIT_TUNING),
        }
        (outfit_dir / "model.vrm").write_bytes(vrm_bytes)
        thumb_bytes = meta.get("thumbnail_bytes")
        if thumb_bytes:
            cropped_png = extract_cropped_thumbnail_png(thumb_bytes, size=256)
            if cropped_png:
                (outfit_dir / "thumb.png").write_bytes(cropped_png)
        # The catalog only recognizes outfit.json. Publish it last in one rename.
        pending = outfit_dir / "outfit.json.tmp"
        pending.write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        with _CATALOG_LOCK:
            pending.replace(outfit_dir / "outfit.json")
            created = next((o for o in _list_outfits(*paths) if o["id"] == outfit_id), None)
        if created is None:
            raise HTTPException(status_code=500, detail="服装写入后读取失败")
        return {"outfit": created}
    except Exception:
        try:
            shutil.rmtree(outfit_dir)
        except OSError as exc:
            _LOG.error("outfit rollback failed (%s)", type(exc).__name__)
        raise


def remove_outfit(paths: OutfitPaths, outfit_id: str, check_owner: Callable[[], None] | None = None) -> str:
    proc, _, user_dir, overrides_file = paths
    with _CATALOG_LOCK:
        merged = _list_outfits(*paths)
        target = next((o for o in merged if o["id"] == outfit_id), None)
        if target is None:
            raise HTTPException(status_code=404, detail="未找到指定服装")
        if target.get("source") != "user":
            raise HTTPException(status_code=400, detail="内置服装不允许删除")

        outfit_dir = Path(target["outfit_dir"]).resolve()
        allowed_parents = {user_dir.resolve()}
        legacy_dir = getattr(proc, "legacy_user_dir", None)
        if legacy_dir and outfit_dir.parent == legacy_dir.resolve():
            # A flat outfit directory may also contain scoped outfits for a pack of the same name.
            if outfit_dir == user_dir.resolve() or any(outfit_dir.glob("*/outfit.json")):
                raise HTTPException(status_code=409, detail="服装目录也包含角色数据，无法删除")
            allowed_parents.add(legacy_dir.resolve())
        if outfit_dir.parent not in allowed_parents:
            raise HTTPException(status_code=400, detail="非法服装目录路径")

        # The worker may have waited for another catalog edit while the active pack changed.
        if check_owner is not None:
            check_owner()
        shutil.rmtree(outfit_dir)
        delete_outfit_override(overrides_file, outfit_id, getattr(proc, "legacy_overrides", None))
        remaining = _list_outfits(*paths)
        if not remaining:
            return ""
        return proc.default_outfit_id(remaining) if proc else resolve_default_outfit_id(remaining)


def edit_overrides(paths: OutfitPaths, outfit_id: str, payload: dict | None) -> tuple[dict, dict]:
    proc, _, _, overrides_file = paths
    legacy = getattr(proc, "legacy_overrides", None)
    with _CATALOG_LOCK:
        if not any(o["id"] == outfit_id for o in _list_outfits(*paths)):
            raise HTTPException(status_code=404, detail="未找到指定服装")
        cleaned = {}
        if payload is None:
            delete_outfit_override(overrides_file, outfit_id, legacy)
        else:
            try:
                cleaned = sanitize_outfit_override(payload)
                patch_outfit_override(overrides_file, outfit_id, cleaned, legacy)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
        updated = next((o for o in _list_outfits(*paths) if o["id"] == outfit_id), None)
        if updated is None:
            raise HTTPException(status_code=404, detail="未找到指定服装")
        return updated, cleaned
