# -*- coding: utf-8 -*-
"""只读官方资产 (data/) 与用户覆盖层 (user_data/overrides/) 隔离读写管理 + 皮套清单发现。"""
from __future__ import annotations

import filecmp
import os
import shutil
import uuid
import zipfile
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

from backend.core.character_pack import CharacterPack, resolve_pack_resource, resolve_pack_preset_path, resolve_pack_theme_asset
from backend.core.local_data import write_document
from urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit

from backend.core.paths import (
    CHAR_DIR,
    EMOTIONS_DIR,
    OVERRIDES_CHAR_DIR,
    OVERRIDES_EMOTIONS_DIR,
    OVERRIDES_PRESETS_DIR,
    OVERRIDES_WORLD_INFO_DIR,
    PRESETS_DIR,
    WORLD_INFO_DIR,
)

DOMAIN_DIRS: Dict[str, Tuple[Path, Path]] = {
    "characters": (CHAR_DIR, OVERRIDES_CHAR_DIR),
    "presets": (PRESETS_DIR, OVERRIDES_PRESETS_DIR),
    "world_info": (WORLD_INFO_DIR, OVERRIDES_WORLD_INFO_DIR),
    "emotions": (EMOTIONS_DIR, OVERRIDES_EMOTIONS_DIR),
}


@dataclass(frozen=True)
class AssetEntry:
    filename: str
    path: Path
    has_override: bool
    has_base: bool


def _validate_domain(domain: str) -> Tuple[Path, Path]:
    pair = DOMAIN_DIRS.get(domain)
    if not pair:
        raise ValueError(f"未知资产域: {domain}")
    return pair


def sanitize_filename(name: str, default_ext: str = ".json") -> str:
    clean = Path(name.strip()).name
    if not clean:
        raise ValueError("文件名不能为空")
    if default_ext and not clean.lower().endswith(default_ext.lower()):
        clean = f"{clean}{default_ext}"
    return clean


def _filename(name: str) -> str:
    if not name or Path(name).name != name or any(c in name for c in ":/\\") or name in (".", ".."):
        raise ValueError("Invalid asset filename")
    return name


def _layers(domain, pack):
    _, flat = _validate_domain(domain)
    if pack is None:
        return [flat]
    root = pack.user_data_dir / "overrides" if pack.source == "plugin" else flat.parent
    scoped = root / _filename(pack.id) / domain
    layers = [scoped, flat] if pack.source == "builtin" and pack.legacy_data_fallback else [scoped]
    if any(d.resolve() != d for d in layers):
        raise ValueError("Invalid override directory")
    return layers


def _base(domain, name, pack):
    default, _ = _validate_domain(domain)
    if pack is None:
        return default / name
    if domain == "presets":
        return resolve_pack_preset_path(pack, Path(name).stem)
    resource = {"characters": pack.card_file, "world_info": pack.world_info_file,
                "emotions": pack.emotions_file}[domain]
    return resolve_pack_resource(pack, str(Path(resource).with_name(name)))


def _overrides(domain, name, pack):
    for folder in _layers(domain, pack):
        candidate = folder / _filename(name)
        if candidate.resolve().parent != folder or candidate.is_symlink():
            raise ValueError("Invalid override path")
        yield candidate


def resolve_asset_read_path(domain: str, filename: str, *, pack: CharacterPack | None = None) -> Path:
    for path in _overrides(domain, filename, pack):
        if path.is_file():
            return path
    return _base(domain, filename, pack)


def get_asset_override_path(domain: str, filename: str, *, pack: CharacterPack | None = None) -> Path:
    target = next(_overrides(domain, filename, pack))
    target.parent.mkdir(parents=True, exist_ok=True)
    return target


def has_base_asset(domain: str, filename: str, *, pack: CharacterPack | None = None) -> bool:
    return _base(domain, _filename(filename), pack).is_file()


def list_domain_assets(domain, pattern="*.json", exclude_filenames=(), *, pack=None):
    if pack and domain == "presets":
        bases = [pack.app_root / "data/presets", resolve_pack_resource(pack, pack.presets_dir)]
    else:
        bases = [_base(domain, "placeholder.json", pack).parent]
    names = {p.name for folder in bases + _layers(domain, pack) for p in folder.glob(pattern) if p.is_file()}
    excluded = {x.lower() for x in exclude_filenames}
    entries = []
    for name in sorted(names):
        if name.lower() not in excluded:
            path = resolve_asset_read_path(domain, name, pack=pack)
            base = _base(domain, name, pack)
            entries.append(AssetEntry(name, path, path != base, base.is_file()))
    return entries


def save_override_json(domain: str, filename: str, payload: Any, *, pack: CharacterPack | None = None) -> Path:
    """同目录写入并落盘后再原子替换用户覆盖层，绝不污染只读 data/。"""
    target = get_asset_override_path(domain, filename, pack=pack)
    write_document(target, payload)
    return target


def save_override_bytes(domain: str, filename: str, raw: bytes, *, pack: CharacterPack | None = None) -> Path:
    target = get_asset_override_path(domain, filename, pack=pack)
    tmp = target.with_name(f"{target.name}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        with tmp.open("xb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        tmp.replace(target)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)
    return target


def card_undo_path(pack: CharacterPack) -> Path:
    return next(_overrides("characters", ".card-undo.zip", pack))


@contextmanager
def card_replacement(pack: CharacterPack, *, undo: bool = False):
    """One private undo slot per pack. Only fixed card/cover paths are eligible.

    Keep the original files on the same volume until both the write and the
    new undo slot succeed. No archive member is ever used as a filesystem path.
    The caller holds the character edit lock.
    """
    slot = card_undo_path(pack)
    slot.parent.mkdir(parents=True, exist_ok=True)
    card = Path(pack.card_file)
    targets = [p for name in (card.name, card.with_suffix(".png").name)
               for p in _overrides("characters", name, pack)]
    suffix = f".{uuid.uuid4().hex}.tmp"
    pending = slot.with_name(slot.name + suffix)
    original = {}
    missing = set()
    try:
        with zipfile.ZipFile(pending, "x") as backup:
            backup.writestr("pack", pack.id)
            for i, path in enumerate(targets):
                if path.is_file():
                    backup.write(path, str(i))
        for path in targets:
            if not path.exists():
                missing.add(path)
                continue
            tmp = path.with_name(path.name + suffix)
            try:
                tmp.hardlink_to(path)
            except OSError:
                try:
                    shutil.copyfile(path, tmp)
                except OSError:
                    tmp.unlink(missing_ok=True)
                    raise
            original[path] = tmp
        if undo:
            with zipfile.ZipFile(slot) as saved:
                if saved.read("pack") != pack.id.encode():
                    raise ValueError("角色备份不匹配")
                for i, path in enumerate(targets):
                    if str(i) not in saved.namelist():
                        path.unlink(missing_ok=True)
                        continue
                    item = saved.getinfo(str(i))
                    if item.compress_type != zipfile.ZIP_STORED:
                        raise ValueError("无法读取档案备份")
                    restored = path.with_name(path.name + ".restore" + suffix)
                    try:
                        with saved.open(item) as src, restored.open("xb") as dst:
                            shutil.copyfileobj(src, dst)
                            dst.flush()
                            os.fsync(dst.fileno())
                        restored.replace(path)
                    finally:
                        restored.unlink(missing_ok=True)
        yield
        # A second click or retry must not erase the last different version.
        if (any(p.exists() for p in missing)
                or any(not p.exists() or not filecmp.cmp(p, tmp, shallow=False)
                       for p, tmp in original.items())):
            pending.replace(slot)
    except BaseException:
        for path in missing:
            path.unlink(missing_ok=True)
        rollback, original = original, {}
        for path, tmp in rollback.items():
            if path.is_file() and tmp.samefile(path):
                tmp.unlink()
            else:
                tmp.replace(path)
        raise
    finally:
        pending.unlink(missing_ok=True)
        for tmp in original.values():
            tmp.unlink(missing_ok=True)


def reset_asset_override(domain: str, filename: str, *, pack: CharacterPack | None = None,
                         keep_backup: bool = False) -> bool:
    paths = [path for path in _overrides(domain, filename, pack) if path.is_file()]
    if keep_backup:
        # Moving on the same volume also preserves an unreadable file's exact
        # bytes. Roll back scoped files if a legacy override cannot be moved.
        moved = []
        try:
            for path in paths:
                backup = path.with_name(f"{path.name}.{uuid.uuid4().hex}.bak")
                path.rename(backup)
                moved.append((path, backup))
        except OSError:
            for path, backup in reversed(moved):
                backup.rename(path)
            raise
        return bool(moved)
    removed = False
    for path in paths:
        path.unlink()
        removed = True
    return removed


def scoped_asset_url(pack: CharacterPack, url: str) -> str:
    """Distinguish active-pack assets with the same relative filename in browser caches."""
    parts = urlsplit(url)
    query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k != "pack"]
    query.append(("pack", pack.id))
    return urlunsplit(parts._replace(query=urlencode(query)))


def pack_theme_url(pack: CharacterPack, resource: str) -> str:
    if not resource:
        return ""
    try:
        relative = resolve_pack_theme_asset(pack, resource)
    except ValueError:
        return ""
    return scoped_asset_url(pack, "/assets/pack/themes/" + quote(relative.as_posix()))


def scan_avatar_manifests(*, pack: CharacterPack | None = None) -> List[Dict[str, Any]]:
    """供前端选择内置 2D 立绘。"""
    return [
        {
            "id": "built_in_portrait_2d",
            "adapter_id": "portrait_2d",
            "name": "内置 2D 立绘光环驱动",
            "version": "1.0",
            "model_url": pack_theme_url(pack, pack.cutout_image) if pack else "",
            "builtin": True,
            "available": True,
            "vram_budget_mb": 0,
            "description": "使用官方立绘叠加音频振幅微呼吸与情绪滤镜，零额外显存占用。",
        }
    ]
