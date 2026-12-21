"""Validate and install a release without importing the running application.

The restart helper loads this standard-library-only policy before acknowledging
the handoff, then waits for the old process to exit before it publishes files.
Its write policy is compiled into the installed version, never read from the ZIP.
"""
from __future__ import annotations

import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import stat
import tempfile
from typing import Callable
import zipfile
import zlib


MANIFEST_NAME = "ytavern-update.json"
ARCHIVE_NAME = "ytavern-update.zip"
MAX_ARCHIVE_BYTES = 32 * 1024 * 1024
MAX_UNPACKED_BYTES = 64 * 1024 * 1024
_RECEIPT = ".runtime/asset-cache/installed/frontend_dist.json"
_REQUIREMENT = re.compile(r"(?:tools/voice/)?requirements-[a-z0-9_-]+\.txt")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_REPO = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9-]{0,38}/[a-zA-Z0-9][a-zA-Z0-9._-]{0,99}")
_TAG = re.compile(
    r"v?(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)"
    r"(?:-([A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*))?(?:\+[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*)?"
)
_PROTECTED = {
    "backend/avatar/warudo_performance.py", "backend/avatar/warudo_curves.py",
    "frontend/src/avatar/warudopointer.ts", "frontend/src/avatar/warudotouchfeedback.ts",
    "frontend/src/avatar/warudotouchsfx.ts",
}
_FIXED = {
    "start.bat", "assets_manifest.json", "frontend/package.json", "frontend/package-lock.json",
    "frontend/index.html", "frontend/tsconfig.json", "frontend/vite.config.ts",
    "frontend/src/avatar/p2l/license.json",
    "frontend_dist/index.html", "frontend_dist/manifest.json", "frontend_dist/tavern.ico",
    "frontend_dist/live2d/license.json", "frontend_dist/live2d/p2l_runtime.wasm",
    "tools/desktop_app.py", "tools/desktop_tray.py", "tools/desktop_window_state.py",
    "tools/launch.py", "tools/setup_tavern.py", "tools/voice/service_probe.py",
    "tools/voice/worker.py", "tools/voice/asr_worker.py", "tools/voice/gsv_worker.py",
    "tools/voice/prepare.py", "tools/voice/prepare_asr.py",
    "tools/songs/lyrics_worker.py", "tools/songs/prepare_lyrics.py",
    "tools/songs/prepare_demucs.py", "tools/songs/separate_vocals.py",
    "tools/remote/setup_easytier.py",
}
_SOURCE = re.compile(
    r"backend/(?:[a-z_][a-z0-9_]*/)*[a-z_][a-z0-9_]*\.py"
    r"|frontend/src/(?:[a-zA-Z0-9_-]+/)*[a-zA-Z0-9_-]+(?:\.d)?\.(?:tsx?|js|css)"
    r"|frontend_dist/assets/[a-zA-Z0-9_-]+\.(?:js|css|png|svg|webp|woff2?)"
)


class PackageError(ValueError):
    """The release is invalid or cannot safely be installed."""


class RollbackError(PackageError):
    """Stop before restarting a partially restored installation."""


class ManualUpdate(ValueError):
    """The release requires a manual upgrade."""


def repository(value) -> str:
    return value if isinstance(value, str) and _REPO.fullmatch(value) else ""


def version_key(tag):
    match = _TAG.fullmatch(tag) if isinstance(tag, str) and len(tag) <= 100 else None
    if not match:
        return None
    major, minor, patch, preview = match.groups()
    fields = preview.split(".") if preview else []
    if any(p.isdigit() and len(p) > 1 and p.startswith("0") for p in fields):
        return None
    # A final release sorts above its prereleases. Numeric identifiers sort numerically.
    parts = tuple((0, int(p)) if p.isdigit() else (1, p) for p in fields)
    return int(major), int(minor), int(patch), not preview, parts


def allowed_member(name: str) -> bool:
    if not (_REQUIREMENT.fullmatch(name) or name in _FIXED or _SOURCE.fullmatch(name)):
        return False
    if name.casefold() in _PROTECTED:
        return False
    # Match Windows device names even when a release is built on another OS.
    return not any(re.fullmatch(r"con|aux|nul|prn|(?:com|lpt)[0-9]", part.split(".")[0], re.I)
                   or part.casefold() in {"user_data", "characters", "__pycache__", "node_modules"}
                   for part in name.split("/"))


def _target(root: Path, name: str) -> Path:
    path = root / name
    profile = (root / (os.environ.get("YTAVERN_USER_DATA", "").strip() or "user_data")).resolve()
    if path.is_relative_to(profile) or path.resolve() != path or not path.is_relative_to(root):
        raise PackageError("更新目标与个人资料重叠或经过目录链接。")
    cursor = root
    for part in name.split("/"):
        cursor /= part
        try:
            info = cursor.lstat()
        except FileNotFoundError:
            break
        if (stat.S_ISLNK(info.st_mode)
                or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
                or (cursor == path and (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1))
                or (cursor != path and not stat.S_ISDIR(info.st_mode))):
            raise PackageError("更新目标包含链接、特殊文件或同名目录。")
    return path


def requirements(root: Path) -> dict[str, str]:
    result = {}
    for pattern in ("requirements-*.txt", "tools/voice/requirements-*.txt"):
        for path in sorted(root.glob(pattern)):
            name = path.relative_to(root).as_posix()
            if not _REQUIREMENT.fullmatch(name):
                raise ManualUpdate("发现额外的依赖文件，请按发布说明手动更新。")
            result[name] = hashlib.sha256(_target(root, name).read_bytes()).hexdigest()
    return result


def validate_manifest(root: Path, manifest: dict, tag: str, repo: str) -> None:
    if (not isinstance(manifest, dict) or type(manifest.get("format")) is not int
            or manifest["format"] != 1 or manifest.get("tag") != tag
            or not version_key(tag)
            or manifest.get("release_repo") != repo or not repository(repo)
            or not isinstance(manifest.get("sha256"), str) or not _SHA256.fullmatch(manifest["sha256"])):
        raise PackageError("更新清单的格式、发行标签、仓库或 SHA256 无效。")
    installed = requirements(root)
    if "requirements-core.txt" not in installed or manifest.get("requirements") != installed:
        raise ManualUpdate("新版本的依赖清单与本机不同，请按发布说明手动更新。")


def read_zip(archive: Path, sha256: str, *, prefix: str = "") -> dict[str, bytes]:
    """Hash and read the same bounded byte snapshot. Never extract paths from ZIP."""
    with archive.open("rb") as file:
        raw = file.read(MAX_ARCHIVE_BYTES + 1)
    if len(raw) > MAX_ARCHIVE_BYTES or hashlib.sha256(raw).hexdigest() != sha256:
        raise PackageError("更新包过大或 SHA256 校验失败，请重新检查更新。")
    result, seen, total = {}, set(), 0
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as source:
            if len(source.infolist()) > 4096:
                raise PackageError("更新包文件数量超出限制。")
            for item in source.infolist():
                total += item.file_size
                name = prefix + item.filename
                if (total > MAX_UNPACKED_BYTES or not allowed_member(name) or name.casefold() in seen
                        or item.orig_filename != item.filename or item.flag_bits & 1
                        or item.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
                        or stat.S_IFMT(item.external_attr >> 16) not in (0, stat.S_IFREG)
                        or item.external_attr & (stat.FILE_ATTRIBUTE_REPARSE_POINT | stat.FILE_ATTRIBUTE_DIRECTORY)):
                    raise PackageError("更新包有重复路径、越界文件、链接或超限内容，已拒绝安装。")
                seen.add(name.casefold())
                result[name] = source.read(item)
    except (zipfile.BadZipFile, NotImplementedError, zlib.error, EOFError, UnicodeError) as exc:
        raise PackageError("更新压缩包损坏或格式不受支持。") from exc
    return result


def _assets(data: bytes) -> dict:
    try:
        obj = json.loads(data)
        if (isinstance(obj, dict) and obj.get("version") == 1 and isinstance(obj.get("bundles"), list)
                and all(isinstance(row, dict) for row in obj["bundles"])):
            return obj
    except (ValueError, RecursionError):
        pass
    raise PackageError("无法读取发行资产清单。")


def _payload(root: Path, archive: Path, manifest: dict, tag: str, repo: str) -> dict[str, bytes]:
    validate_manifest(root, manifest, tag, repo)
    files = read_zip(archive, manifest["sha256"])
    dependencies = {name: hashlib.sha256(files.pop(name)).hexdigest()
                    for name in list(files) if _REQUIREMENT.fullmatch(name)}
    if dependencies != manifest["requirements"]:
        raise ManualUpdate("更新包中的依赖文件与清单不一致，请手动检查发布说明。")
    if not {"assets_manifest.json", "backend/main.py", "frontend/package.json", "frontend_dist/index.html"} <= files.keys():
        raise PackageError("更新包缺少必需的框架文件。")
    current = _assets(_target(root, "assets_manifest.json").read_bytes())
    new = _assets(files["assets_manifest.json"])
    if current.get("release_repo") != repo or new.get("release_repo") != repo or new.get("tag") != tag:
        raise PackageError("发行资产清单与选定的仓库或版本不一致。")
    before = version_key(current.get("tag"))
    if not before or before[0] != version_key(tag)[0]:
        raise ManualUpdate("跨主版本更新请按发布说明手动安装。")
    for row in current["bundles"]:
        if row.get("character_id") and not any(
                (other.get("character_id"), other.get("id")) == (row["character_id"], row.get("id"))
                for other in new["bundles"]):
            raise ManualUpdate("新版本缺少本机的角色发行索引，请按发布说明手动更新。")
    web = [row for row in new["bundles"] if row.get("id") == "frontend_dist"]
    names = sorted(name.removeprefix("frontend_dist/") for name in files if name.startswith("frontend_dist/"))
    if (len(web) != 1 or web[0].get("target_dir") != "frontend_dist"
            or not _SHA256.fullmatch(str(web[0].get("sha256", "")))
            or not isinstance(web[0].get("files"), list)
            or not all(isinstance(name, str) for name in web[0]["files"])
            or sorted(web[0]["files"]) != names):
        raise PackageError("更新包中的网页文件与发行资产清单不一致。")
    # Keep setup_tavern's ownership record in sync. This exact local path is
    # generated here and cannot be supplied by a ZIP entry.
    if _target(root, _RECEIPT).exists():
        digests = {n: hashlib.sha256(data).hexdigest() for n, data in files.items() if n.startswith("frontend_dist/")}
        files[_RECEIPT] = json.dumps({"sha256": web[0]["sha256"], "files": digests, "preexisting": []}).encode()
    for name in files:
        _target(root, name)
    return files


def verify_package(root: Path, archive: Path, manifest: dict, tag: str, repo: str) -> None:
    _payload(root, archive, manifest, tag, repo)


def apply_package(root: Path, archive: Path, manifest: dict, tag: str, repo: str,
                  restart: Callable[[], None]) -> None:
    """Publish files atomically on one volume. A failed health check also rolls back."""
    files = _payload(root, archive, manifest, tag, repo)
    installed = _assets(_target(root, "assets_manifest.json").read_bytes())
    if version_key(tag) <= version_key(installed["tag"]):
        raise ManualUpdate("已安装相同或更新版本，已取消替换。")
    scratch = Path(tempfile.mkdtemp(dir=root, prefix=".ytavern-update-"))
    applied = []
    keep_backup = False
    try:
        # Keep the old version visible until all its replacements are in place.
        for index, name in enumerate(sorted(files, key=lambda n: n == "assets_manifest.json")):
            dest = _target(root, name)
            old = None
            if dest.is_file():
                if dest.read_bytes() == files[name]:
                    continue
                old = scratch / "backup" / name
                old.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(dest, old)
            dest.parent.mkdir(parents=True, exist_ok=True)
            staged = scratch / str(index)
            staged.write_bytes(files[name])
            os.replace(staged, dest)
            applied.append((name, old))
        restart()
    except BaseException as error:
        for name, old in reversed(applied):
            try:
                dest = _target(root, name)
                if old is not None:
                    os.replace(old, dest)
                else:
                    dest.unlink(missing_ok=True)
            except (OSError, ValueError):
                keep_backup = True
        if keep_backup:
            raise RollbackError(f"旧版未能完全恢复，请检查文件占用。备份保留在 {scratch.name}/backup。") from error
        raise
    finally:
        if not keep_backup:
            shutil.rmtree(scratch, ignore_errors=True)
