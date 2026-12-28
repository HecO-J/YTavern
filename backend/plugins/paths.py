"""Standard-library checks shared by plugin discovery and the manifest validator."""
from pathlib import Path, PureWindowsPath
import re


RESERVED_CHARACTERS = frozenset({"all", "characters", "presets", "world_info", "emotions", "outfits", "motions"})


def validate_plugin_id(value: str) -> str:
    if not re.fullmatch(r"[a-z][a-z0-9_-]{1,47}", value) or PureWindowsPath(value).is_reserved():
        raise ValueError("插件或角色标识无效")
    return value


def safe_path(root: Path, name: str) -> Path:
    parts = name.replace("\\", "/").split("/")
    for part in parts:
        if (not part or part in (".", "..") or part.endswith((" ", ".")) or PureWindowsPath(part).is_reserved()
                or re.search(r'[<>:"|?*\x00-\x1f]', part)):
            raise ValueError("插件资源路径无效")
    target = root.joinpath(*parts).absolute()
    if target.resolve() != target or not target.resolve().is_relative_to(root.resolve()):
        raise ValueError("插件路径含有目录链接")
    return target
