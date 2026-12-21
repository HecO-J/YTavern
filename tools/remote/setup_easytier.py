# -*- coding: utf-8 -*-
"""Download, verify, and atomically extract official EasyTier cores into .runtime/remote/easytier."""
from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import shutil
import struct
import subprocess
import sys
import urllib.request
import uuid
import zipfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Dict, Iterable, Optional, Sequence, Tuple

APP_ROOT = Path(__file__).resolve().parents[2]
if str(APP_ROOT) not in sys.path:
    sys.path.insert(0, str(APP_ROOT))

from backend.core.paths import REMOTE_RUNTIME_DIR

DEFAULT_EASYTIER_VERSION = "v2.6.4"
_GITHUB_RELEASE_TAG_API = "https://api.github.com/repos/EasyTier/EasyTier/releases/tags/{tag}"
_PINNED_UPX_VERSION = "v5.3.1"
_PINNED_UPX_WIN64_URL = (
    f"https://github.com/upx/upx/releases/download/{_PINNED_UPX_VERSION}/upx-5.3.1-win64.zip"
)
_PINNED_UPX_WIN64_ZIP_SHA256 = "9ff51d1646153b33e8c595b02a4f042fe76be6e7f0abcb752918373ac1f9af04"
_PINNED_UPX_WIN64_EXE_SHA256 = "ec61b675940c2dae13d1fbff06dfce064f189ec046eb80a2319812f0a13956cb"
_INCOMPATIBLE_ABI_DIRS = frozenset({"armeabi", "armeabi-v7a", "x86", "x86_64", "mips", "mips64"})
_ET_EXEC = 2
_ET_DYN = 3
_EM_AARCH64 = 183
_PT_DYNAMIC = 2
_PT_INTERP = 3
_LOGGER = logging.getLogger("ytavern.remote.setup_easytier")


@dataclass(frozen=True)
class EasyTierTargetSpec:
    target: str
    asset_prefixes: Tuple[str, ...]
    member_names: Tuple[str, ...]
    dest_relpath: str


TARGET_SPECS: Dict[str, EasyTierTargetSpec] = {
    "win64": EasyTierTargetSpec(
        target="win64",
        asset_prefixes=("easytier-windows-x86_64-",),
        member_names=("easytier-core.exe",),
        dest_relpath="easytier-core.exe",
    ),
    "android_arm64": EasyTierTargetSpec(
        target="android_arm64",
        asset_prefixes=(
            "easytier-android-arm64-",
            "easytier-magisk-",
            "easytier-android-",
            "easytier-linux-aarch64-musl-",
        ),
        member_names=("libeasytier_core.so", "libeasytier_android_jni.so", "easytier-core"),
        dest_relpath="android-arm64/libeasytier_core.so",
    ),
}


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as src:
        for chunk in iter(lambda: src.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest().lower()


def verify_sha256(path: Path, expected_sha256: str) -> str:
    expected = str(expected_sha256 or "").strip().lower()
    if len(expected) != 64 or any(c not in "0123456789abcdef" for c in expected):
        raise ValueError(f"无效的 SHA-256 校验值: {expected_sha256!r}")
    actual = sha256_file(path)
    if actual != expected:
        raise ValueError(f"SHA-256 校验失败 ({Path(path).name}): expected={expected}, actual={actual}")
    return actual


def _ensure_safe_zip_member(member_name: str) -> PurePosixPath:
    if "\\" in member_name or "\x00" in member_name:
        raise ValueError(f"压缩包包含非法路径字符: {member_name!r}")
    rel = PurePosixPath(member_name)
    if not rel.parts or rel.is_absolute() or ".." in rel.parts or ":" in member_name:
        raise ValueError(f"压缩包包含不安全的路径穿越条目: {member_name!r}")
    return rel


def _scratch_dir_for(runtime_dir: Path) -> Path:
    scratch = Path(runtime_dir) / ".tmp"
    scratch.mkdir(parents=True, exist_ok=True)
    return scratch


def _is_glibc_linux_aarch64_name(name: str) -> bool:
    low = str(name or "").lower()
    return low.startswith("easytier-linux-aarch64-") and "musl" not in low and "android" not in low


def _asset_match_priority(target: str, asset_name: str, *, allow_linux_glibc: bool = False) -> Optional[int]:
    low = str(asset_name or "").lower()
    if target == "win64":
        return 0 if low.startswith("easytier-windows-x86_64-") and low.endswith(".zip") else None

    if target == "android_arm64":
        if low.startswith("easytier-android-arm64-") and low.endswith((".apk", ".zip")):
            return 0
        if low.startswith("easytier-magisk-") and low.endswith(".zip"):
            return 1
        if ("android" in low or "arm64-v8a" in low) and low.startswith(("easytier", "app")) and low.endswith((".apk", ".zip")):
            return 2
        if low.startswith("easytier") and low.endswith(".apk"):
            return 3
        if "aarch64" in low and "musl" in low and low.endswith(".zip"):
            return 4
        if allow_linux_glibc and _is_glibc_linux_aarch64_name(low) and low.endswith(".zip"):
            return 5
        return None

    return None


def _rank_archive_member(target: str, rel: PurePosixPath) -> Optional[int]:
    if target == "win64":
        return 0 if rel.name == "easytier-core.exe" else None

    if target == "android_arm64":
        lower_parts = {part.lower() for part in rel.parts[:-1]}
        if lower_parts & _INCOMPATIBLE_ABI_DIRS:
            return None
        if len(rel.parts) >= 2 and rel.parts[-2].lower() == "arm64-v8a":
            if rel.name == "libeasytier_core.so":
                return 0
            if rel.name.startswith("libeasytier") and rel.name.endswith(".so"):
                return 1
        if rel.name == "libeasytier_core.so":
            return 2
        if rel.name.startswith("libeasytier") and rel.name.endswith(".so"):
            return 3
        if rel.name == "easytier-core":
            return 4
    return None


def _select_archive_member(archive_path: Path, target: str) -> str:
    best_rank: Optional[int] = None
    best_member: Optional[str] = None
    with zipfile.ZipFile(archive_path, "r") as zf:
        for info in zf.infolist():
            rel = _ensure_safe_zip_member(info.filename)
            if info.is_dir():
                continue
            rank = _rank_archive_member(target, rel)
            if rank is not None and (best_rank is None or rank < best_rank):
                best_rank = rank
                best_member = rel.as_posix()
    if best_member is None:
        raise FileNotFoundError(f"归档 {archive_path.name} 中未找到目标 {target} 组件")
    return best_member


def inspect_android_elf(binary_path: Path) -> Dict[str, Any]:
    """Inspect ELF64 headers, PT_INTERP, UPX status, and ARM64/Android compatibility in pure Python."""
    data = Path(binary_path).read_bytes()
    head = data[:131072]
    is_elf = head.startswith(b"\x7fELF")
    has_glibc_ld = b"ld-linux-aarch64.so" in head
    upx_packed = b"UPX!" in data
    info: Dict[str, Any] = {
        "size": len(data),
        "is_elf": is_elf,
        "elf_class": None,
        "endian": None,
        "e_type": None,
        "e_machine": None,
        "e_entry": None,
        "pt_interp": None,
        "pt_dynamic": False,
        "upx_packed": upx_packed,
        "has_glibc_ld": has_glibc_ld,
        "valid_android_arm64": False,
    }
    if not is_elf or len(data) < 64:
        return info

    ei_class = data[4]
    ei_data = data[5]
    info["elf_class"] = "ELF64" if ei_class == 2 else ("ELF32" if ei_class == 1 else f"UNKNOWN({ei_class})")
    info["endian"] = "LSB" if ei_data == 1 else ("MSB" if ei_data == 2 else f"UNKNOWN({ei_data})")
    if ei_class != 2 or ei_data != 1:
        return info

    e_type, e_machine, _e_ver, e_entry, e_phoff, _e_shoff, _e_flags, _e_ehsz, e_phentsize, e_phnum = struct.unpack(
        "<HHIQQQIHHH", data[16:58]
    )
    info["e_type"] = int(e_type)
    info["e_machine"] = int(e_machine)
    info["e_entry"] = int(e_entry)

    if e_phoff > 0 and e_phentsize >= 56 and e_phoff + e_phnum * e_phentsize <= len(data):
        for i in range(e_phnum):
            off = e_phoff + i * e_phentsize
            p_type, _flags, p_offset, _va, _pa, p_filesz, _memsz, _align = struct.unpack(
                "<IIQQQQQQ", data[off : off + 56]
            )
            if p_type == _PT_DYNAMIC:
                info["pt_dynamic"] = True
            elif p_type == _PT_INTERP and p_offset + p_filesz <= len(data):
                info["pt_interp"] = data[p_offset : p_offset + p_filesz].rstrip(b"\x00").decode("ascii", "replace")

    interp = info["pt_interp"]
    interp_ok = interp is None or interp == "/system/bin/linker64"
    entry_ok = e_type == _ET_EXEC or (e_type == _ET_DYN and e_entry > 0)
    info["valid_android_arm64"] = bool(
        ei_class == 2
        and ei_data == 1
        and e_machine == _EM_AARCH64
        and entry_ok
        and interp_ok
        and not has_glibc_ld
        and not upx_packed
    )
    return info


def _validate_android_elf_abi(binary_path: Path, *, allow_linux_glibc: bool = False) -> None:
    if allow_linux_glibc:
        return
    info = inspect_android_elf(binary_path)
    if not info["is_elf"]:
        return
    if info["has_glibc_ld"] or (info["pt_interp"] and "ld-linux" in str(info["pt_interp"])):
        raise ValueError(
            "检测到 glibc 动态链接的 linux-aarch64 ELF 二进制（依赖 ld-linux-aarch64.so），"
            "无法在 Android Bionic 运行；请改用 Android APK/arm64 包或静态 musl 构建"
        )
    if info["upx_packed"]:
        raise ValueError("检测到尚未脱壳的 UPX 压缩 ELF 二进制，无法在 Android 非 Root 沙盒安全执行")
    if info["size"] >= 64:
        if info["elf_class"] != "ELF64" or info["endian"] != "LSB" or info["e_machine"] != _EM_AARCH64:
            raise ValueError(
                f"Android 二进制架构不匹配: class={info['elf_class']}, endian={info['endian']}, e_machine={info['e_machine']}"
            )
        e_type = info["e_type"]
        e_entry = int(info["e_entry"] or 0)
        if not (e_type == _ET_EXEC or (e_type == _ET_DYN and e_entry > 0)):
            raise ValueError(
                f"Android 二进制缺少可执行入口 (e_type={e_type}, e_entry={e_entry:#x})，拒绝使用非独立可执行共享库"
            )
        interp = info["pt_interp"]
        if interp is not None and interp != "/system/bin/linker64":
            raise ValueError(f"Android 二进制包含非 Bionic 动态链接器: {interp}")


def _resolve_upx_executable(runtime_dir: Path, *, opener: Optional[Callable[..., Any]] = None) -> Path:
    exe_name = "upx.exe" if os.name == "nt" else "upx"
    cached = Path(runtime_dir) / ".tools" / exe_name
    if cached.is_file():
        if os.name == "nt":
            if sha256_file(cached) == _PINNED_UPX_WIN64_EXE_SHA256:
                return cached
            _LOGGER.warning("本地缓存的 upx.exe SHA-256 不匹配固定版本 %s，将重新校验下载", _PINNED_UPX_VERSION)
        else:
            return cached
    on_path = shutil.which("upx")
    if on_path:
        return Path(on_path)
    if os.name != "nt":
        raise FileNotFoundError("未找到 upx 命令，无法解压 UPX 封包的 Android 可执行文件")

    scratch = _scratch_dir_for(runtime_dir)
    zip_cache = scratch / f"upx-{_PINNED_UPX_VERSION}-win64.zip"
    try:
        download_file(
            _PINNED_UPX_WIN64_URL,
            zip_cache,
            expected_sha256=_PINNED_UPX_WIN64_ZIP_SHA256,
            opener=opener,
        )
        safe_extract_zip_member(
            zip_cache,
            lambda posix_name: PurePosixPath(posix_name).name.lower() == "upx.exe",
            cached,
            scratch_dir=scratch,
            expected_sha256=_PINNED_UPX_WIN64_EXE_SHA256,
        )
    finally:
        if zip_cache.exists():
            zip_cache.unlink(missing_ok=True)
    return cached


def _decompress_upx_in_place(
    binary_path: Path,
    runtime_dir: Path,
    *,
    opener: Optional[Callable[..., Any]] = None,
) -> bool:
    target = Path(binary_path)
    raw = target.read_bytes()
    if len(raw) < 64 or not raw.startswith(b"\x7fELF") or b"UPX!" not in raw:
        return False

    upx_exe = _resolve_upx_executable(runtime_dir, opener=opener)
    staged = target.with_name(f".{target.name}.{uuid.uuid4().hex[:8]}.unpacked")
    try:
        shutil.copyfile(target, staged)
        res = subprocess.run(
            [str(upx_exe), "-d", str(staged)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
        )
        if res.returncode != 0:
            raise RuntimeError(f"UPX 解壳失败 (exit={res.returncode}): {res.stderr.strip() or res.stdout.strip()}")
        if b"UPX!" in staged.read_bytes():
            raise RuntimeError("UPX 解壳后仍检测到 UPX! 标记")
        staged.replace(target)
    finally:
        if staged.exists():
            staged.unlink(missing_ok=True)
    return True


def _find_zip_member_ci(archive_path: Path, filename_lower: str) -> Optional[str]:
    with zipfile.ZipFile(archive_path, "r") as zf:
        for info in zf.infolist():
            rel = _ensure_safe_zip_member(info.filename)
            if info.is_dir():
                continue
            if rel.name.lower() == filename_lower:
                return rel.as_posix()
    return None


def safe_extract_zip_member(
    archive_path: Path,
    member_predicate: Callable[[str], bool],
    dest_path: Path,
    *,
    scratch_dir: Optional[Path] = None,
    expected_sha256: Optional[str] = None,
    post_extract_check: Optional[Callable[[Path], None]] = None,
) -> Path:
    """Safely extract a single matched binary from a zip/apk archive with atomic replacement."""
    archive = Path(archive_path)
    dest = Path(dest_path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    if scratch_dir is not None:
        Path(scratch_dir).mkdir(parents=True, exist_ok=True)

    with zipfile.ZipFile(archive, "r") as zf:
        matched_info: Optional[zipfile.ZipInfo] = None
        for info in zf.infolist():
            rel = _ensure_safe_zip_member(info.filename)
            if info.is_dir():
                continue
            if matched_info is None and member_predicate(rel.as_posix()):
                matched_info = info
        if matched_info is None:
            raise FileNotFoundError(f"归档 {archive.name} 中未找到目标组件")

        staged = dest.with_name(f".{dest.name}.{uuid.uuid4().hex[:8]}.tmp")
        try:
            with zf.open(matched_info, "r") as src, staged.open("wb") as dst:
                shutil.copyfileobj(src, dst, length=1024 * 1024)
            if expected_sha256:
                verify_sha256(staged, expected_sha256)
            if post_extract_check is not None:
                post_extract_check(staged)
            staged.replace(dest)
        finally:
            if staged.exists():
                staged.unlink(missing_ok=True)
    return dest


def download_file(
    url: str,
    dest_path: Path,
    *,
    expected_sha256: Optional[str] = None,
    timeout: int = 120,
    opener: Optional[Callable[..., Any]] = None,
) -> Path:
    """Download a file into a sibling temporary path and atomically commit after optional SHA-256 verification."""
    dest = Path(dest_path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    staged = dest.with_name(f".{dest.name}.{uuid.uuid4().hex[:8]}.download")
    open_fn = opener or urllib.request.urlopen
    req = urllib.request.Request(url, headers={"User-Agent": "TavernRemoteSetup/1.0"})
    try:
        with open_fn(req, timeout=timeout) as resp, staged.open("wb") as out:
            shutil.copyfileobj(resp, out, length=1024 * 1024)
        if expected_sha256:
            verify_sha256(staged, expected_sha256)
        staged.replace(dest)
    finally:
        if staged.exists():
            staged.unlink(missing_ok=True)
    return dest


def resolve_release_asset(
    version: str,
    target: str,
    *,
    opener: Optional[Callable[..., Any]] = None,
    allow_linux_glibc: bool = False,
) -> Dict[str, Optional[str]]:
    """Query GitHub release metadata for the specified EasyTier tag and target platform."""
    if target not in TARGET_SPECS:
        raise ValueError(f"不支持的 EasyTier 目标平台: {target}")
    api_url = _GITHUB_RELEASE_TAG_API.format(tag=version)
    open_fn = opener or urllib.request.urlopen
    req = urllib.request.Request(
        api_url,
        headers={"Accept": "application/vnd.github+json", "User-Agent": "TavernRemoteSetup/1.0"},
    )
    with open_fn(req, timeout=30) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
    assets = payload.get("assets") or []

    best_score: Optional[int] = None
    best_asset: Optional[Dict[str, Any]] = None
    saw_glibc_linux = False
    for asset in assets:
        name = str(asset.get("name") or "")
        if target == "android_arm64" and _is_glibc_linux_aarch64_name(name):
            saw_glibc_linux = True
        score = _asset_match_priority(target, name, allow_linux_glibc=allow_linux_glibc)
        if score is not None and (best_score is None or score < best_score):
            best_score = score
            best_asset = asset

    if best_asset is not None:
        if target == "android_arm64" and best_score == 5:
            _LOGGER.warning("已按显式请求选用 glibc linux-aarch64 资产 (%s)，该构建可能无法在 Android Bionic 运行", best_asset.get("name"))
        digest = best_asset.get("digest")
        sha256_hex: Optional[str] = None
        if isinstance(digest, str) and digest.lower().startswith("sha256:"):
            sha256_hex = digest.split(":", 1)[1].strip().lower()
        return {
            "name": str(best_asset.get("name") or ""),
            "url": str(best_asset.get("browser_download_url") or ""),
            "sha256": sha256_hex,
        }

    if target == "android_arm64" and saw_glibc_linux and not allow_linux_glibc:
        raise ValueError(
            "EasyTier 发布资产仅包含 glibc 链接的 linux-aarch64 构建，无法在 Android Bionic 运行；"
            "请使用 Android APK/arm64 包或静态 musl 构建（或显式启用 allow_linux_glibc）"
        )
    raise FileNotFoundError(f"EasyTier {version} 发布资产中未找到目标 {target}")


def target_binary_path(runtime_dir: Path, target: str) -> Path:
    if target not in TARGET_SPECS:
        raise ValueError(f"不支持的 EasyTier 目标平台: {target}")
    return Path(runtime_dir) / "easytier" / TARGET_SPECS[target].dest_relpath


def install_easytier_from_archive(
    archive_path: Path,
    runtime_dir: Path = REMOTE_RUNTIME_DIR,
    target: str = "win64",
    *,
    expected_archive_sha256: Optional[str] = None,
    expected_binary_sha256: Optional[str] = None,
    allow_linux_glibc: bool = False,
    unpack_upx: bool = True,
    opener: Optional[Callable[..., Any]] = None,
) -> Path:
    """Verify and extract an EasyTier binary from a local zip/apk archive into runtime_dir/easytier."""
    if target not in TARGET_SPECS:
        raise ValueError(f"不支持的 EasyTier 目标平台: {target}")
    archive = Path(archive_path)
    if not archive.is_file():
        raise FileNotFoundError(f"未找到 EasyTier 压缩包: {archive}")
    if target == "android_arm64" and _is_glibc_linux_aarch64_name(archive.name):
        if not allow_linux_glibc:
            raise ValueError(
                f"拒绝将 glibc 动态链接构建 ({archive.name}) 直接用于 android_arm64；"
                "请使用 Android APK/arm64 包或静态 musl 构建"
            )
        _LOGGER.warning("正在按显式允许加载非 musl linux-aarch64 构建 (%s)", archive.name)

    if expected_archive_sha256:
        verify_sha256(archive, expected_archive_sha256)

    dest = target_binary_path(runtime_dir, target)
    scratch = _scratch_dir_for(runtime_dir)
    chosen_member = _select_archive_member(archive, target)

    def _android_post_check(staged_path: Path) -> None:
        if unpack_upx and expected_binary_sha256 is None:
            _decompress_upx_in_place(staged_path, Path(runtime_dir), opener=opener)
        _validate_android_elf_abi(staged_path, allow_linux_glibc=allow_linux_glibc)

    installed = safe_extract_zip_member(
        archive,
        lambda posix_name: posix_name == chosen_member,
        dest,
        scratch_dir=scratch,
        expected_sha256=expected_binary_sha256,
        post_extract_check=_android_post_check if target == "android_arm64" else None,
    )

    if target == "win64":
        packet_member = _find_zip_member_ci(archive, "packet.dll")
        if packet_member is not None:
            safe_extract_zip_member(
                archive,
                lambda posix_name: posix_name == packet_member,
                installed.parent / "Packet.dll",
                scratch_dir=scratch,
            )

    return installed


def ensure_easytier_binaries(
    runtime_dir: Path = REMOTE_RUNTIME_DIR,
    targets: Iterable[str] = ("win64", "android_arm64"),
    *,
    version: str = DEFAULT_EASYTIER_VERSION,
    verify_only: bool = False,
    manifests: Optional[Dict[str, Dict[str, str]]] = None,
    opener: Optional[Callable[..., Any]] = None,
    allow_linux_glibc: bool = False,
    unpack_upx: bool = True,
) -> Dict[str, Dict[str, Any]]:
    """Ensure requested EasyTier target binaries exist and pass verification inside runtime_dir."""
    rt_dir = Path(runtime_dir)
    results: Dict[str, Dict[str, Any]] = {}

    for target in targets:
        if target not in TARGET_SPECS:
            raise ValueError(f"不支持的 EasyTier 目标平台: {target}")
        dest = target_binary_path(rt_dir, target)
        spec_manifest = (manifests or {}).get(target, {})
        expected_bin_sha = spec_manifest.get("binary_sha256")
        expected_arc_sha = spec_manifest.get("archive_sha256")

        win64_missing_packet = (
            target == "win64"
            and not verify_only
            and expected_bin_sha is None
            and dest.is_file()
            and not (dest.parent / "Packet.dll").is_file()
        )
        if dest.is_file() and not win64_missing_packet:
            if target == "android_arm64":
                if not verify_only and unpack_upx and expected_bin_sha is None:
                    _decompress_upx_in_place(dest, rt_dir, opener=opener)
                _validate_android_elf_abi(dest, allow_linux_glibc=allow_linux_glibc)
            actual_sha = verify_sha256(dest, expected_bin_sha) if expected_bin_sha else sha256_file(dest)
            entry: Dict[str, Any] = {
                "path": str(dest),
                "available": True,
                "sha256": actual_sha,
            }
            if target == "win64":
                entry["packet_dll"] = (dest.parent / "Packet.dll").is_file()
            elif target == "android_arm64":
                entry["elf"] = inspect_android_elf(dest)
            results[target] = entry
            continue

        if verify_only:
            raise FileNotFoundError(f"缺少 EasyTier 组件 ({target}): {dest}")

        asset_info = (
            {
                "name": spec_manifest.get("name") or f"easytier-{target}.zip",
                "url": spec_manifest["url"],
                "sha256": expected_arc_sha,
            }
            if spec_manifest.get("url")
            else resolve_release_asset(version, target, opener=opener, allow_linux_glibc=allow_linux_glibc)
        )
        if not asset_info.get("url"):
            raise RuntimeError(f"无法获取 EasyTier ({target}) 下载地址")

        scratch = _scratch_dir_for(rt_dir)
        archive_cache = scratch / str(asset_info["name"] or f"easytier-{target}.zip")
        try:
            download_file(
                str(asset_info["url"]),
                archive_cache,
                expected_sha256=asset_info.get("sha256"),
                opener=opener,
            )
            install_easytier_from_archive(
                archive_cache,
                rt_dir,
                target=target,
                expected_archive_sha256=asset_info.get("sha256"),
                expected_binary_sha256=expected_bin_sha,
                allow_linux_glibc=allow_linux_glibc,
                unpack_upx=unpack_upx,
                opener=opener,
            )
        finally:
            if archive_cache.exists():
                archive_cache.unlink(missing_ok=True)

        entry = {
            "path": str(dest),
            "available": dest.is_file(),
            "sha256": sha256_file(dest),
            "asset_name": asset_info.get("name"),
            "asset_sha256": asset_info.get("sha256"),
        }
        if target == "win64":
            entry["packet_dll"] = (dest.parent / "Packet.dll").is_file()
        elif target == "android_arm64":
            entry["elf"] = inspect_android_elf(dest)
        results[target] = entry

    return results


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="准备并校验本地隔离的 EasyTier 组件")
    parser.add_argument("--runtime-dir", type=Path, default=REMOTE_RUNTIME_DIR)
    parser.add_argument("--targets", nargs="+", default=["win64", "android_arm64"], choices=sorted(TARGET_SPECS))
    parser.add_argument("--version", default=DEFAULT_EASYTIER_VERSION)
    parser.add_argument("--verify-only", action="store_true")
    parser.add_argument("--archive", type=Path, default=None, help="从本地离线压缩包或 APK 安装单个目标")
    parser.add_argument("--allow-linux-glibc", action="store_true", help="显式允许回退到 glibc linux-aarch64 构建")
    args = parser.parse_args(argv)

    if args.archive is not None:
        if len(args.targets) != 1:
            raise SystemExit("使用 --archive 时必须只指定一个 --targets")
        installed = install_easytier_from_archive(
            args.archive,
            args.runtime_dir,
            target=args.targets[0],
            allow_linux_glibc=args.allow_linux_glibc,
        )
        print(json.dumps({"target": args.targets[0], "path": str(installed), "sha256": sha256_file(installed)}, ensure_ascii=False))
        return 0

    summary = ensure_easytier_binaries(
        args.runtime_dir,
        targets=tuple(args.targets),
        version=args.version,
        verify_only=args.verify_only,
        allow_linux_glibc=args.allow_linux_glibc,
    )
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
