# -*- coding: utf-8 -*-
"""Provision an isolated D-drive Android toolchain, run unit tests, and build/verify the release APK."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
import urllib.request
import uuid
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path, PurePosixPath
from typing import Any, Dict, List, Optional, Sequence

APP_ROOT = Path(__file__).resolve().parents[2]
if str(APP_ROOT) not in sys.path:
    sys.path.insert(0, str(APP_ROOT))

from backend.core.paths import REMOTE_RUNTIME_DIR
from tools.remote.setup_easytier import (
    download_file,
    ensure_easytier_binaries,
    inspect_android_elf,
    sha256_file,
    verify_sha256,
)

ANDROID_PROJECT_DIR = APP_ROOT / "mobile" / "android"
DEFAULT_ANDROID_RUNTIME = APP_ROOT / ".runtime" / "android"
DEFAULT_OUTPUT_APK = APP_ROOT / "dist" / "tavern-mobile-arm64.apk"

_ADOPTIUM_JDK17_API = (
    "https://api.adoptium.net/v3/assets/latest/17/hotspot"
    "?architecture=x64&image_type=jdk&os=windows&vendor=eclipse"
)
_GRADLE_VERSION = "8.9"
_GRADLE_ZIP_URL = f"https://services.gradle.org/distributions/gradle-{_GRADLE_VERSION}-bin.zip"
_GRADLE_SHA_URL = f"{_GRADLE_ZIP_URL}.sha256"
_ANDROID_REPO_XML_URL = "https://dl.google.com/android/repository/repository2-1.xml"
_ANDROID_REPO_BASE = "https://dl.google.com/android/repository/"
_KEYSTORE_ALIAS = "tavern-local"
_BUILD_TOOLS_VER = "34.0.0"
_PLATFORM_PKG = "platforms;android-34"
_BUILD_TOOLS_PKG = f"build-tools;{_BUILD_TOOLS_VER}"

_REQUIRED_PERMISSIONS = (
    "android.permission.RECORD_AUDIO",
    "android.permission.POST_NOTIFICATIONS",
    "android.permission.CAMERA",
    "android.permission.FOREGROUND_SERVICE",
    "android.permission.FOREGROUND_SERVICE_DATA_SYNC",
)


def _http_get_bytes(url: str, *, timeout: int = 60) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "TavernAndroidBuild/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def _safe_extract_zip_tree(archive_path: Path, dest_dir: Path, *, strip_single_top_dir: bool = False) -> Path:
    archive = Path(archive_path)
    dest = Path(dest_dir)
    staging = dest.with_name(f".{dest.name}.{uuid.uuid4().hex[:8]}.extract")
    if staging.exists():
        shutil.rmtree(staging, ignore_errors=True)
    staging.mkdir(parents=True, exist_ok=True)
    try:
        with zipfile.ZipFile(archive, "r") as zf:
            top_dirs = set()
            members: List[tuple[zipfile.ZipInfo, PurePosixPath]] = []
            for info in zf.infolist():
                if "\\" in info.filename or "\x00" in info.filename:
                    raise ValueError(f"压缩包包含非法路径: {info.filename!r}")
                rel = PurePosixPath(info.filename)
                if not rel.parts or rel.is_absolute() or ".." in rel.parts or ":" in info.filename:
                    raise ValueError(f"压缩包包含不安全路径: {info.filename!r}")
                top_dirs.add(rel.parts[0])
                members.append((info, rel))

            strip_prefix = len(top_dirs) == 1 if strip_single_top_dir else False
            for info, rel in members:
                parts = rel.parts[1:] if strip_prefix else rel.parts
                if not parts:
                    continue
                target = staging.joinpath(*parts)
                if info.is_dir():
                    target.mkdir(parents=True, exist_ok=True)
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(info, "r") as src, target.open("wb") as dst:
                    shutil.copyfileobj(src, dst, length=1024 * 1024)

        if dest.exists():
            shutil.rmtree(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        staging.replace(dest)
        return dest
    finally:
        if staging.exists():
            shutil.rmtree(staging, ignore_errors=True)


def _find_subdir_containing(root: Path, rel_marker: str) -> Path:
    if (root / rel_marker).is_file():
        return root
    for child in sorted(root.iterdir()):
        if child.is_dir() and (child / rel_marker).is_file():
            return child
    raise FileNotFoundError(f"在 {root} 中未找到预期文件 {rel_marker}")


def ensure_jdk17(android_runtime: Path) -> Dict[str, Any]:
    jdk_dir = android_runtime / "jdk-17"
    java_exe = jdk_dir / "bin" / "java.exe"
    keytool_exe = jdk_dir / "bin" / "keytool.exe"
    if java_exe.is_file() and keytool_exe.is_file():
        ver = subprocess.run(
            [str(java_exe), "-version"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
        )
        return {"jdk_dir": str(jdk_dir), "version": (ver.stderr or ver.stdout).splitlines()[0].strip()}

    payload = json.loads(_http_get_bytes(_ADOPTIUM_JDK17_API, timeout=30).decode("utf-8"))
    if not payload:
        raise RuntimeError("未能从 Adoptium API 获取 JDK 17 下载信息")
    pkg = payload[0]["binary"]["package"]
    url = str(pkg["link"])
    expected_sha = str(pkg["checksum"]).strip().lower()
    zip_name = str(pkg.get("name") or "temurin-jdk17-win64.zip")

    downloads = android_runtime / "downloads"
    zip_path = downloads / zip_name
    tmp_extract = android_runtime / "tmp" / f"jdk17-{uuid.uuid4().hex[:8]}"
    try:
        download_file(url, zip_path, expected_sha256=expected_sha, timeout=300)
        _safe_extract_zip_tree(zip_path, tmp_extract, strip_single_top_dir=False)
        inner = _find_subdir_containing(tmp_extract, "bin/java.exe")
        if jdk_dir.exists():
            shutil.rmtree(jdk_dir)
        inner.replace(jdk_dir)
    finally:
        if tmp_extract.exists():
            shutil.rmtree(tmp_extract, ignore_errors=True)
        if zip_path.exists():
            zip_path.unlink(missing_ok=True)

    ver = subprocess.run(
        [str(java_exe), "-version"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=15,
    )
    return {
        "jdk_dir": str(jdk_dir),
        "sha256": expected_sha,
        "version": (ver.stderr or ver.stdout).splitlines()[0].strip(),
    }


def ensure_gradle(android_runtime: Path) -> Dict[str, Any]:
    gradle_dir = android_runtime / f"gradle-{_GRADLE_VERSION}"
    gradle_bat = gradle_dir / "bin" / "gradle.bat"
    if gradle_bat.is_file():
        return {"gradle_dir": str(gradle_dir), "version": _GRADLE_VERSION}

    expected_sha = _http_get_bytes(_GRADLE_SHA_URL, timeout=30).decode("utf-8").strip().split()[0].lower()
    downloads = android_runtime / "downloads"
    zip_path = downloads / f"gradle-{_GRADLE_VERSION}-bin.zip"
    tmp_extract = android_runtime / "tmp" / f"gradle-{uuid.uuid4().hex[:8]}"
    try:
        download_file(_GRADLE_ZIP_URL, zip_path, expected_sha256=expected_sha, timeout=300)
        _safe_extract_zip_tree(zip_path, tmp_extract, strip_single_top_dir=False)
        inner = _find_subdir_containing(tmp_extract, "bin/gradle.bat")
        if gradle_dir.exists():
            shutil.rmtree(gradle_dir)
        inner.replace(gradle_dir)
    finally:
        if tmp_extract.exists():
            shutil.rmtree(tmp_extract, ignore_errors=True)
        if zip_path.exists():
            zip_path.unlink(missing_ok=True)

    return {"gradle_dir": str(gradle_dir), "version": _GRADLE_VERSION, "sha256": expected_sha}


def _resolve_cmdline_tools_win_archive() -> Dict[str, str]:
    xml_bytes = _http_get_bytes(_ANDROID_REPO_XML_URL, timeout=30)
    root = ET.fromstring(xml_bytes)
    best: Optional[Dict[str, str]] = None
    best_rev = (-1, -1, -1)
    for pkg in root.iter("remotePackage"):
        if pkg.attrib.get("path") != "cmdline-tools;latest":
            continue
        rev_el = pkg.find("revision")
        rev = (
            int(rev_el.findtext("major") or 0) if rev_el is not None else 0,
            int(rev_el.findtext("minor") or 0) if rev_el is not None else 0,
            int(rev_el.findtext("micro") or 0) if rev_el is not None else 0,
        )
        archives = pkg.find("archives")
        if archives is None:
            continue
        for arc in archives.findall("archive"):
            if (arc.findtext("host-os") or "").strip().lower() != "windows":
                continue
            comp = arc.find("complete")
            if comp is None:
                continue
            checksum_el = comp.find("checksum")
            url_rel = (comp.findtext("url") or "").strip()
            if not url_rel or checksum_el is None:
                continue
            cs_type = (checksum_el.attrib.get("type") or "sha1").strip().lower()
            cs_val = (checksum_el.text or "").strip().lower()
            if rev > best_rev:
                best_rev = rev
                best = {
                    "url": _ANDROID_REPO_BASE + url_rel.lstrip("/"),
                    "filename": PurePosixPath(url_rel).name,
                    "checksum_type": cs_type,
                    "checksum": cs_val,
                }
    if best is None:
        raise RuntimeError("未能从 Google Android Repository XML 解析 Windows Command-line Tools")
    return best


def _verify_digest_any(path: Path, digest_type: str, expected_hex: str) -> None:
    if digest_type == "sha256":
        verify_sha256(path, expected_hex)
        return
    h = hashlib.new(digest_type)
    with Path(path).open("rb") as src:
        for chunk in iter(lambda: src.read(1024 * 1024), b""):
            h.update(chunk)
    actual = h.hexdigest().lower()
    if actual != expected_hex.lower():
        raise ValueError(f"{digest_type} 校验失败 ({path.name}): expected={expected_hex}, actual={actual}")


def _batch_command(script: Path | str, *args: str) -> str:
    """Pass cmd /s a quoted command with its own outer pair of quotes."""
    parts = [str(Path(script).resolve()), *args]
    if any(any(ch in arg for ch in '"%\r\n\0') for arg in parts):
        raise ValueError("Android 工具路径或参数包含不支持的命令行字符")
    command = " ".join(f'"{part}"' for part in parts)
    return f'cmd.exe /d /v:off /s /c "{command}"'


def _isolated_tool_env(android_runtime: Path) -> Dict[str, str]:
    android_runtime = Path(android_runtime).resolve()
    jdk_dir = android_runtime / "jdk-17"
    gradle_dir = android_runtime / f"gradle-{_GRADLE_VERSION}"
    sdk_dir = android_runtime / "sdk"
    android_home = android_runtime / "android-home"
    gradle_home = android_runtime / "gradle-home"
    tmp_dir = android_runtime / "tmp"

    for d in (sdk_dir, android_home, gradle_home, tmp_dir):
        d.mkdir(parents=True, exist_ok=True)

    env = os.environ.copy()
    env.pop("ANDROID_SDK_HOME", None)
    env.pop("ANDROID_PREFS_ROOT", None)
    env["JAVA_HOME"] = str(jdk_dir)
    env["ANDROID_HOME"] = str(sdk_dir)
    env["ANDROID_SDK_ROOT"] = str(sdk_dir)
    env["ANDROID_USER_HOME"] = str(android_home)
    env["GRADLE_USER_HOME"] = str(gradle_home)
    env["TMP"] = str(tmp_dir)
    env["TEMP"] = str(tmp_dir)
    env["GRADLE_OPTS"] = f'"-Djava.io.tmpdir={tmp_dir}"'
    env["JAVA_TOOL_OPTIONS"] = env["GRADLE_OPTS"]
    env["PATH"] = os.pathsep.join(
        [
            str(jdk_dir / "bin"),
            str(gradle_dir / "bin"),
            str(sdk_dir / "platform-tools"),
            str(sdk_dir / "cmdline-tools" / "latest" / "bin"),
            env.get("PATH", ""),
        ]
    )
    return env


def ensure_android_sdk(android_runtime: Path) -> Dict[str, Any]:
    android_runtime = Path(android_runtime).resolve()
    sdk_dir = android_runtime / "sdk"
    cmdline_latest = sdk_dir / "cmdline-tools" / "latest"
    sdkmanager_bat = cmdline_latest / "bin" / "sdkmanager.bat"

    if not sdkmanager_bat.is_file():
        arc_info = _resolve_cmdline_tools_win_archive()
        zip_path = android_runtime / "downloads" / arc_info["filename"]
        tmp_extract = android_runtime / "tmp" / f"cmdline-{uuid.uuid4().hex[:8]}"
        try:
            download_file(arc_info["url"], zip_path, timeout=240)
            _verify_digest_any(zip_path, arc_info["checksum_type"], arc_info["checksum"])
            _safe_extract_zip_tree(zip_path, tmp_extract, strip_single_top_dir=False)
            inner = _find_subdir_containing(tmp_extract, "bin/sdkmanager.bat")
            cmdline_latest.parent.mkdir(parents=True, exist_ok=True)
            if cmdline_latest.exists():
                shutil.rmtree(cmdline_latest)
            inner.replace(cmdline_latest)
        finally:
            if tmp_extract.exists():
                shutil.rmtree(tmp_extract, ignore_errors=True)
            if zip_path.exists():
                zip_path.unlink(missing_ok=True)

    env = _isolated_tool_env(android_runtime)
    aapt2_exe = sdk_dir / "build-tools" / _BUILD_TOOLS_VER / "aapt2.exe"
    apksigner_bat = sdk_dir / "build-tools" / _BUILD_TOOLS_VER / "apksigner.bat"
    zipalign_exe = sdk_dir / "build-tools" / _BUILD_TOOLS_VER / "zipalign.exe"
    android_jar = sdk_dir / "platforms" / "android-34" / "android.jar"
    adb_exe = sdk_dir / "platform-tools" / "adb.exe"

    if not (aapt2_exe.is_file() and apksigner_bat.is_file() and zipalign_exe.is_file() and android_jar.is_file() and adb_exe.is_file()):
        lic = subprocess.run(
            _batch_command(sdkmanager_bat, f"--sdk_root={sdk_dir}", "--licenses"),
            input="y\n" * 40,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            timeout=120,
        )
        if lic.returncode != 0:
            raise RuntimeError(f"接受 Android SDK 许可失败 (exit={lic.returncode}): {lic.stderr or lic.stdout}")

        inst = subprocess.run(
            _batch_command(
                sdkmanager_bat,
                f"--sdk_root={sdk_dir}",
                "platform-tools",
                _PLATFORM_PKG,
                _BUILD_TOOLS_PKG,
            ),
            input="y\n" * 10,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            timeout=600,
        )
        if inst.returncode != 0:
            raise RuntimeError(f"安装 Android SDK 组件失败 (exit={inst.returncode}): {inst.stderr or inst.stdout}")

    return {
        "sdk_dir": str(sdk_dir),
        "aapt2": str(aapt2_exe),
        "apksigner": str(apksigner_bat),
        "zipalign": str(zipalign_exe),
        "android_jar": str(android_jar),
    }


def ensure_local_keystore(android_runtime: Path) -> Dict[str, Path]:
    android_runtime = Path(android_runtime).resolve()
    ks_dir = android_runtime / "keystore"
    ks_dir.mkdir(parents=True, exist_ok=True)
    ks_path = ks_dir / "tavern-local.jks"
    cred_path = ks_dir / "tavern-local.cred"

    if all(p.is_file() and not p.is_symlink() and p.stat().st_size for p in (ks_path, cred_path)):
        return {"keystore": ks_path, "cred_file": cred_path}

    if any(p.exists() or p.is_symlink() for p in (ks_path, cred_path)):
        raise RuntimeError("Android 签名密钥或凭据缺失或无效。已保留原文件，请从备份恢复配套的 .jks 和 .cred。")
    with tempfile.TemporaryDirectory(dir=ks_dir, prefix=".new-") as tmp:
        staged_key, staged_cred = Path(tmp) / ks_path.name, Path(tmp) / cred_path.name
        _generate_signing_pair(android_runtime, staged_key, staged_cred)
        # Exclusive creation also protects a pair initialized by a concurrent build.
        os.link(staged_cred, cred_path)
        try:
            os.link(staged_key, ks_path)
        except BaseException:
            if cred_path.samefile(staged_cred):
                cred_path.unlink()
            raise
    return {"keystore": ks_path, "cred_file": cred_path}


def _generate_signing_pair(android_runtime: Path, ks_path: Path, cred_path: Path) -> None:
    keytool_exe = android_runtime / "jdk-17" / "bin" / "keytool.exe"
    with cred_path.open("xb") as credential:
        credential.write(secrets.token_urlsafe(24).encode("ascii"))

    cmd = [
        str(keytool_exe),
        "-genkeypair",
        "-v",
        "-keystore",
        str(ks_path),
        "-storetype",
        "PKCS12",
        "-alias",
        _KEYSTORE_ALIAS,
        "-keyalg",
        "RSA",
        "-keysize",
        "2048",
        "-validity",
        "3650",
        f"-storepass:file",
        str(cred_path),
        f"-keypass:file",
        str(cred_path),
        "-dname",
        "CN=TavernRemote, OU=LocalBuild, O=Tavern, L=Local, ST=Local, C=US",
    ]
    res = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=_isolated_tool_env(android_runtime),
        timeout=60,
    )
    if res.returncode != 0 or not ks_path.is_file() or not ks_path.stat().st_size:
        raise RuntimeError(f"生成本地签名证书失败 (exit={res.returncode}): {res.stderr or res.stdout}")


def stage_easytier_jnilib(android_runtime: Path, remote_runtime: Path) -> Dict[str, Any]:
    et_summary = ensure_easytier_binaries(remote_runtime, targets=("android_arm64",))
    src_so = Path(et_summary["android_arm64"]["path"])
    elf_info = inspect_android_elf(src_so)
    if not elf_info["valid_android_arm64"]:
        raise RuntimeError(f"Android ARM64 EasyTier ELF 校验未通过: {elf_info}")

    jni_arm64_dir = android_runtime / "jniLibs" / "arm64-v8a"
    jni_arm64_dir.mkdir(parents=True, exist_ok=True)
    dest_so = jni_arm64_dir / "libeasytier_core.so"
    staged = dest_so.with_name(f".{dest_so.name}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        shutil.copyfile(src_so, staged)
        staged.replace(dest_so)
    finally:
        if staged.exists():
            staged.unlink(missing_ok=True)
    return {
        "source_so": str(src_so),
        "staged_so": str(dest_so),
        "sha256": sha256_file(dest_so),
        "elf": elf_info,
    }


def clean_android_source_tree(project_dir: Path = ANDROID_PROJECT_DIR) -> List[str]:
    removed: List[str] = []
    for rel in (".gradle", ".kotlin", "build", "app/build", "app/.cxx"):
        target = project_dir / rel
        if target.exists():
            shutil.rmtree(target, ignore_errors=True)
            removed.append(rel)
    return removed


def _collect_unit_test_summary(project_dir: Path, archive_report_dir: Path) -> Dict[str, Any]:
    xml_dir = project_dir / "app" / "build" / "test-results" / "testDebugUnitTest"
    if archive_report_dir.exists():
        shutil.rmtree(archive_report_dir, ignore_errors=True)
    archive_report_dir.mkdir(parents=True, exist_ok=True)
    total_tests = 0
    total_failures = 0
    total_errors = 0
    total_skipped = 0
    suites: List[Dict[str, Any]] = []
    if xml_dir.is_dir():
        for xml_file in sorted(xml_dir.glob("*.xml")):
            shutil.copy2(xml_file, archive_report_dir / xml_file.name)
            root = ET.parse(xml_file).getroot()
            t = int(root.attrib.get("tests", 0))
            f = int(root.attrib.get("failures", 0))
            e = int(root.attrib.get("errors", 0))
            s = int(root.attrib.get("skipped", 0))
            total_tests += t
            total_failures += f
            total_errors += e
            total_skipped += s
            suites.append(
                {
                    "suite": root.attrib.get("name", xml_file.stem),
                    "tests": t,
                    "failures": f,
                    "errors": e,
                    "skipped": s,
                }
            )
    return {
        "total_tests": total_tests,
        "failures": total_failures,
        "errors": total_errors,
        "skipped": total_skipped,
        "suites": suites,
        "archived_xml_dir": str(archive_report_dir),
    }


def _find_built_release_apk(project_dir: Path) -> Path:
    apk_dir = project_dir / "app" / "build" / "outputs" / "apk" / "release"
    candidates = sorted(apk_dir.glob("*.apk"))
    if not candidates:
        raise FileNotFoundError(f"未在 {apk_dir} 找到已编译的 Release APK")
    return candidates[0]


def verify_apk(apk_path: Path, android_runtime: Path) -> Dict[str, Any]:
    apk = Path(apk_path).resolve()
    android_runtime = Path(android_runtime).resolve()
    if not apk.is_file():
        raise FileNotFoundError(f"APK 文件不存在: {apk}")

    sdk_dir = android_runtime / "sdk"
    aapt2_exe = sdk_dir / "build-tools" / _BUILD_TOOLS_VER / "aapt2.exe"
    apksigner_bat = sdk_dir / "build-tools" / _BUILD_TOOLS_VER / "apksigner.bat"
    env = _isolated_tool_env(android_runtime)

    sig = subprocess.run(
        _batch_command(apksigner_bat, "verify", "--verbose", str(apk)),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        timeout=60,
    )
    if sig.returncode != 0:
        raise RuntimeError(f"apksigner 签名校验失败: {sig.stderr or sig.stdout}")

    badging = subprocess.run(
        [str(aapt2_exe), "dump", "badging", str(apk)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        timeout=60,
    )
    if badging.returncode != 0:
        raise RuntimeError(f"aapt2 dump badging 失败: {badging.stderr or badging.stdout}")
    if "package: name='com.tavern.remote'" not in badging.stdout:
        raise AssertionError("aapt2 dump badging 未包含 package: name='com.tavern.remote'")
    for perm in _REQUIRED_PERMISSIONS:
        if f"uses-permission: name='{perm}'" not in badging.stdout:
            raise AssertionError(f"APK 缺少必要权限声明: {perm}")
    if "BIND_VPN_SERVICE" in badging.stdout:
        raise AssertionError("APK 非法包含 BIND_VPN_SERVICE 权限")

    manifest_tree = subprocess.run(
        [str(aapt2_exe), "dump", "xmltree", str(apk), "--file", "AndroidManifest.xml"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        timeout=60,
    )
    if manifest_tree.returncode != 0:
        raise RuntimeError(f"aapt2 dump xmltree 失败: {manifest_tree.stderr or manifest_tree.stdout}")
    tree_out = manifest_tree.stdout
    if "extractNativeLibs" not in tree_out or ("extractNativeLibs(0x010104ea)=true" not in tree_out and "extractNativeLibs\"=true" not in tree_out and "=true" not in tree_out):
        if "extractNativeLibs" not in tree_out:
            raise AssertionError("AndroidManifest.xml 缺少 extractNativeLibs 属性")
    extract_line = next((ln.strip() for ln in tree_out.splitlines() if "extractNativeLibs" in ln), "")
    if "true" not in extract_line.lower() and "0xffffffff" not in extract_line.lower():
        raise AssertionError(f"extractNativeLibs 未启用为 true: {extract_line!r}")
    if "BIND_VPN_SERVICE" in tree_out:
        raise AssertionError("AndroidManifest.xml 非法包含 BIND_VPN_SERVICE")
    if "com.google.android.gms" in tree_out or "com.google.android.gms" in badging.stdout:
        raise AssertionError("APK 清单中检测到禁止的 com.google.android.gms 引用")

    with zipfile.ZipFile(apk, "r") as zf:
        names = zf.namelist()
        so_entries = [n for n in names if n.startswith("lib/") and n.endswith(".so")]
        if "lib/arm64-v8a/libeasytier_core.so" not in so_entries:
            raise AssertionError(f"APK 缺少 lib/arm64-v8a/libeasytier_core.so (actual={so_entries})")
        non_arm64_so = [n for n in so_entries if not n.startswith("lib/arm64-v8a/")]
        if non_arm64_so:
            raise AssertionError(f"APK 包含非 arm64-v8a 原生库: {non_arm64_so}")

        tmp_so = android_runtime / "tmp" / f"verify-{uuid.uuid4().hex[:8]}.so"
        try:
            tmp_so.parent.mkdir(parents=True, exist_ok=True)
            tmp_so.write_bytes(zf.read("lib/arm64-v8a/libeasytier_core.so"))
            elf_info = inspect_android_elf(tmp_so)
        finally:
            if tmp_so.exists():
                tmp_so.unlink(missing_ok=True)
        if not elf_info["valid_android_arm64"]:
            raise AssertionError(f"APK 内嵌 libeasytier_core.so ELF ABI 校验失败: {elf_info}")

        gms_hits: List[str] = []
        allowed_androidx_pick_strings = (
            b"com.google.android.gms.provider.action.PICK_IMAGES",
            b"com.google.android.gms.provider.extra.PICK_IMAGES_MAX",
        )
        for entry_name in names:
            if entry_name.endswith(".dex"):
                raw_dex = zf.read(entry_name)
                if b"Lcom/google/android/gms/" in raw_dex or b"com/google/android/gms/" in raw_dex:
                    gms_hits.append(entry_name)
                else:
                    scrubbed = raw_dex
                    for allowed in allowed_androidx_pick_strings:
                        scrubbed = scrubbed.replace(allowed, b"")
                    if b"com.google.android.gms" in scrubbed:
                        gms_hits.append(entry_name)
            elif entry_name.endswith((".xml", ".properties", ".txt")) or entry_name.startswith("META-INF/"):
                raw_entry = zf.read(entry_name)
                if b"com.google.android.gms" in raw_entry or b"com/google/android/gms" in raw_entry:
                    gms_hits.append(entry_name)
        if gms_hits:
            raise AssertionError(f"APK 字节码/资源检测到 com.google.android.gms: {gms_hits}")

    return {
        "apk_path": str(apk),
        "apk_size_bytes": apk.stat().st_size,
        "apk_sha256": sha256_file(apk),
        "apksigner_stdout": sig.stdout.strip(),
        "extract_native_libs_line": extract_line,
        "native_libs": so_entries,
        "embedded_elf": elf_info,
        "gms_references": 0,
        "vpn_permission_absent": True,
    }


def build_and_verify_apk(
    *,
    android_runtime: Path = DEFAULT_ANDROID_RUNTIME,
    remote_runtime: Path = REMOTE_RUNTIME_DIR,
    output_apk: Path = DEFAULT_OUTPUT_APK,
    skip_tests: bool = False,
) -> Dict[str, Any]:
    android_rt = Path(android_runtime).resolve()
    remote_runtime = Path(remote_runtime).resolve()
    output_apk = Path(output_apk).absolute()
    output_apk = output_apk.parent.resolve() / output_apk.name
    android_rt.mkdir(parents=True, exist_ok=True)

    jdk_info = ensure_jdk17(android_rt)
    gradle_info = ensure_gradle(android_rt)
    sdk_info = ensure_android_sdk(android_rt)
    ks_info = ensure_local_keystore(android_rt)
    et_info = stage_easytier_jnilib(android_rt, Path(remote_runtime))

    env = _isolated_tool_env(android_rt)
    gradle_bat = Path(gradle_info["gradle_dir"]) / "bin" / "gradle.bat"
    project_cache_dir = android_rt / "gradle-project-cache"
    project_cache_dir.mkdir(parents=True, exist_ok=True)
    jni_libs_dir = android_rt / "jniLibs"

    common_args = [
        "--no-daemon",
        "--console=plain",
        "--project-cache-dir",
        str(project_cache_dir),
        "-Pkotlin.compiler.execution.strategy=in-process",
        f"-PexternalJniLibsDir={jni_libs_dir}",
        "-PtavernAbiFilters=arm64-v8a",
    ]

    clean_android_source_tree(ANDROID_PROJECT_DIR)
    test_summary: Optional[Dict[str, Any]] = None
    try:
        if not skip_tests:
            test_res = subprocess.run(
                _batch_command(gradle_bat, *common_args, "testDebugUnitTest"),
                cwd=str(ANDROID_PROJECT_DIR),
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=900,
            )
            test_summary = _collect_unit_test_summary(
                ANDROID_PROJECT_DIR, android_rt / "reports" / "testDebugUnitTest"
            )
            if test_res.returncode != 0:
                raise RuntimeError(
                    f"Gradle testDebugUnitTest 失败 (exit={test_res.returncode}):\n"
                    f"{test_res.stdout[-3000:]}\n{test_res.stderr[-2000:]}"
                )
            if test_summary["total_tests"] <= 0 or test_summary["failures"] != 0 or test_summary["errors"] != 0:
                raise RuntimeError(f"Android 单元测试结果异常: {test_summary}")

        build_res = subprocess.run(
            _batch_command(gradle_bat, *common_args, "assembleRelease"),
            cwd=str(ANDROID_PROJECT_DIR),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=900,
        )
        if build_res.returncode != 0:
            raise RuntimeError(
                f"Gradle assembleRelease 失败 (exit={build_res.returncode}):\n"
                f"{build_res.stdout[-3000:]}\n{build_res.stderr[-2000:]}"
            )

        unsigned_apk = _find_built_release_apk(ANDROID_PROJECT_DIR)
        aligned_apk = android_rt / "tmp" / f"aligned-{uuid.uuid4().hex[:8]}.apk"
        staged_signed = Path(output_apk).with_name(f".{Path(output_apk).name}.{uuid.uuid4().hex[:8]}.apk")
        Path(output_apk).parent.mkdir(parents=True, exist_ok=True)
        try:
            align_res = subprocess.run(
                [sdk_info["zipalign"], "-f", "-p", "4", str(unsigned_apk), str(aligned_apk)],
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=120,
            )
            if align_res.returncode != 0:
                raise RuntimeError(f"zipalign 失败: {align_res.stderr or align_res.stdout}")

            sign_res = subprocess.run(
                _batch_command(
                    sdk_info["apksigner"],
                    "sign",
                    "--ks",
                    str(ks_info["keystore"]),
                    "--ks-key-alias",
                    _KEYSTORE_ALIAS,
                    "--ks-pass",
                    f"file:{ks_info['cred_file']}",
                    "--v1-signing-enabled",
                    "true",
                    "--v2-signing-enabled",
                    "true",
                    "--v3-signing-enabled",
                    "true",
                    "--v4-signing-enabled",
                    "false",
                    "--out",
                    str(staged_signed),
                    str(aligned_apk),
                ),
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=120,
            )
            if sign_res.returncode != 0:
                raise RuntimeError(f"apksigner sign 失败: {sign_res.stderr or sign_res.stdout}")
            verify_summary = verify_apk(staged_signed, android_rt)
            staged_signed.replace(output_apk)
            verify_summary["apk_path"] = str(output_apk)
        finally:
            if aligned_apk.exists():
                aligned_apk.unlink(missing_ok=True)
            if staged_signed.exists():
                staged_signed.unlink(missing_ok=True)
    finally:
        cleaned = clean_android_source_tree(ANDROID_PROJECT_DIR)

    return {
        "jdk": jdk_info,
        "gradle": gradle_info,
        "sdk": sdk_info,
        "easytier_arm64": et_info,
        "unit_tests": test_summary,
        "verification": verify_summary,
        "cleaned_android_dirs": cleaned,
    }


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="在隔离工具链中运行 Android 单元测试并构建签名 APK")
    parser.add_argument("--android-runtime", type=Path, default=DEFAULT_ANDROID_RUNTIME)
    parser.add_argument("--remote-runtime", type=Path, default=REMOTE_RUNTIME_DIR)
    parser.add_argument("--output-apk", type=Path, default=DEFAULT_OUTPUT_APK)
    parser.add_argument("--skip-tests", action="store_true")
    parser.add_argument("--verify-only", action="store_true")
    args = parser.parse_args(argv)

    if args.verify_only:
        summary = verify_apk(args.output_apk, args.android_runtime)
    else:
        summary = build_and_verify_apk(
            android_runtime=args.android_runtime,
            remote_runtime=args.remote_runtime,
            output_apk=args.output_apk,
            skip_tests=args.skip_tests,
        )
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
