"""检查本机 YTavern，按档位安装 Python 环境和已校验的发行资产。"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import csv
import hashlib
from html.parser import HTMLParser
import http.client
import importlib.metadata
import json
import ntpath
import os
from pathlib import Path, PureWindowsPath
import platform
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import zipfile

ROOT = Path(__file__).resolve().parents[1]
if __name__ == "__main__":
    # The diagnostic must also leave a source tree without any bytecode untouched.
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(ROOT))

from backend.core.character_pack import (
    CharacterPack, has_pack_gsv_weights, list_character_packs, read_character_pack,
    select_active_character_pack, resolve_pack_lora_dir,
)
from backend.core.instance import user_data_path
from backend.core.paths import (asr_has_install_script, asr_model_candidates, bundled_asr_layout, cosyvoice_runtime_ready,
                                discover_gsv_root, gsv_missing, nonempty_file, resolve_engine_layout,
                                resolve_stage_player_exe)
from tools.voice.prepare_asr import missing_files as missing_asr_files

TIERS = ("minimal", "standard", "full")
CHUNK = 1024 * 1024
CACHE = ROOT / ".runtime/asset-cache"
STAGE_DLL = "YousaStage_Data/Managed/YousaStage.dll"
STAGE_JSON_DLL = "YousaStage_Data/Managed/Newtonsoft.Json.dll"
# Exact source and portable CodeView variants of the stock Unity player.
STOCK_STAGE_SYMBOLS = {
    STAGE_DLL: {
        "source_sha256": "50f7d626dc4daae3a85d1abff5370f6e94bfc4439a53a96bb4e91a88189f0046",
        "archive_sha256": "d1728b0bd8acecd56868876063c3cd982e6a2144d6c36c87dbd80585d3492b4a",
    },
    STAGE_JSON_DLL: {
        "source_sha256": "a56146202232958f46bd6a28b5a7da166aea123ee0d646735a46e5c341dfbf1f",
        "archive_sha256": "3e1bf108aafe4817574e4015a715b9dcc9923aaac2fa9526d5b87a45d4584271",
    },
}


def read_json(path: Path) -> dict:
    value = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(value, dict):
        raise ValueError(f"{path.name} 的顶层应为 JSON 对象")
    return value


def file_hash(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(CHUNK), b""):
            digest.update(block)
    return digest.hexdigest()


def relative_path(name: str, *, allow_root: bool = False) -> Path:
    if allow_root and name == ".":
        return Path()
    if not isinstance(name, str) or not name or PureWindowsPath(name).anchor or "\\" in name:
        raise ValueError(f"无效的相对路径：{name!r}")
    for part in name.split("/"):
        reserved = ntpath.isreserved(part) if hasattr(ntpath, "isreserved") else PureWindowsPath(part).is_reserved()
        if (part in ("", ".", "..") or part.endswith((".", " ")) or reserved
                or re.search(r'[\x00-\x1f<>:"|?*]', part)):
            raise ValueError(f"无效的相对路径：{name!r}")
    return Path(name)


def inside(path: Path) -> Path:
    """Reject symlinks and junctions, including an existing link in any parent."""
    resolved = path.resolve()
    if resolved != path or not resolved.is_relative_to(ROOT):
        raise ValueError(f"安装位置不在项目内的普通目录中：{path.name}")
    return path


def asset_path(relative: Path) -> Path:
    parts = tuple(part.casefold() for part in relative.parts)
    within_data = (len(parts) >= 3 and parts[0] == "data" and parts[1] in
                   {"themes", "characters", "emotions", "soundboard", "models", "stage", "voice_lora"})
    within_live2d = (len(parts) == 4 and parts[:2] == ("data", "live2d")
                     and re.fullmatch(r"[a-z0-9_-]{1,64}", parts[2])
                     and (parts[3] == "live2d.json" or relative.suffix.lower() in {".p2lrt", ".webp", ".png", ".jpg"}))
    within_pack = (len(parts) >= 4 and parts[0] == "characters" and parts[2] in
                   {"themes", "emotions", "soundboard", "voice_lora", "voice_gsv", "stage"})
    if (not (within_data or within_live2d or within_pack or parts[:1] == ("frontend_dist",)
             or parts[:2] == (".runtime", "stage_player")) or ".git" in parts):
        raise ValueError(f"这个位置不属于发行资产目录：{relative}")
    return inside(ROOT / relative)


def manifest_bundles(manifest: dict | None = None) -> list[dict]:
    if manifest is None:
        manifest = read_json(ROOT / "assets_manifest.json")
    rows = manifest.get("bundles")
    if manifest.get("version") != 1 or not isinstance(rows, list):
        raise ValueError("无法识别发行清单版本或资产表")
    ids, filenames = set(), set()
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("发行清单包含无效的资产条目")
        name, filename = row.get("id", ""), row.get("filename", "")
        if not isinstance(name, str) or not re.fullmatch(r"[a-zA-Z0-9_-]+", name) or name.casefold() in ids:
            raise ValueError(f"无效或重复的资产 ID：{name!r}")
        if (relative_path(filename).name != filename or not filename.lower().endswith(".zip")
                or filename.casefold() in filenames):
            raise ValueError(f"无效或重复的压缩包文件名：{filename!r}")
        ids.add(name.casefold())
        filenames.add(filename.casefold())
        if (row.get("tier") not in TIERS or not isinstance(row.get("sha256"), str)
                or not re.fullmatch(r"[a-fA-F0-9]{64}", row["sha256"])):
            raise ValueError(f"{name} 的档位或 SHA256 无效")
        target = relative_path(row["target_dir"], allow_root=True)
        files = row.get("files", [])
        if not isinstance(files, list) or not isinstance(row.get("urls", []), list):
            raise ValueError(f"{name} 的 files 和 urls 应为数组")
        for member in files:
            asset_path(target / relative_path(member))
        if "preserve_existing" in row:
            variants = row["preserve_existing"]
            if (name != "stage_player_win64" or target != Path(".runtime/stage_player") or
                    not isinstance(variants, dict) or not variants or
                    not set(variants).issubset(STOCK_STAGE_SYMBOLS) or not set(variants).issubset(files)):
                raise ValueError("仅可为舞台播放器的已知调试路径差异声明本地等价文件")
            for member, pair in variants.items():
                if (not isinstance(pair, dict) or set(pair) != {"source_sha256", "archive_sha256"} or
                        any(not isinstance(v, str) or not re.fullmatch(r"[0-9a-fA-F]{64}", v) for v in pair.values())):
                    raise ValueError("舞台本地等价文件的 SHA256 声明无效")
                if member == STAGE_JSON_DLL and any(pair[k].lower() != v for k, v in STOCK_STAGE_SYMBOLS[member].items()):
                    raise ValueError("第三方舞台程序集的 SHA256 与已核验版本不符")
    return rows


def receipt_path(row: dict) -> Path:
    return inside(CACHE / "installed" / (row["id"] + ".json"))


def gpu_info() -> dict:
    try:
        result = subprocess.run(["nvidia-smi", "--query-gpu=name,memory.free,memory.total",
                                 "--format=csv,noheader,nounits"], capture_output=True,
                                text=True, errors="replace", check=True, timeout=4)
        name, free, total = next(csv.reader(result.stdout.splitlines(), skipinitialspace=True))
        return {"available": True, "name": name.strip(), "free_mib": int(free), "total_mib": int(total)}
    except (OSError, subprocess.SubprocessError, StopIteration, ValueError):
        return {"available": False, "name": "", "free_mib": 0, "total_mib": 0}


def env_python() -> Path:
    return ROOT / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")


def needs_venv(directory: Path) -> bool:
    return not directory.exists() or (directory.is_dir() and not any(directory.iterdir()))


def venv_issue() -> str:
    """A copied Windows venv can retain its launcher and packages but lose the base Python."""
    directory = ROOT / ".venv"
    if needs_venv(directory):
        return ""
    problem = "缺少解释器或 pyvenv.cfg"
    if (directory / "pyvenv.cfg").is_file() and env_python().is_file():
        probe = (
            "import os, sys\n"
            "if sys.prefix == sys.base_prefix or not os.path.samefile(sys.prefix, sys.argv[1]): sys.exit(10)\n"
            "if sys.maxsize <= 2**32 or not (3, 10) <= sys.version_info[:2] <= (3, 12): sys.exit(11)"
        )
        try:
            result = subprocess.run([str(env_python()), "-I", "-B", "-c", probe, str(directory)],
                                    cwd=ROOT, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                    stderr=subprocess.DEVNULL, timeout=8)
            if result.returncode == 0:
                return ""
            problem = {10: "解释器未使用本项目的虚拟环境", 11: "需使用 64 位 Python 3.10 至 3.12"}.get(
                result.returncode, "解释器无法启动，原 Python 可能已移动或卸载")
        except subprocess.TimeoutExpired:
            problem = "解释器启动超时"
        except OSError:
            problem = "无法运行解释器"
    return (f"轻量环境 .venv 不可用（{problem}）。请退出酒馆，将 .venv 重命名为未占用的备份名，"
            "再用系统 Python 3.11 重新执行原安装命令。请保留 user_data。")


def normalized(name):
    return re.sub(r"[-_.]+", "-", name).lower()


def requirement_names(path: Path) -> set[str]:
    return {normalized(match.group(1)) for line in path.read_text(encoding="utf-8-sig").splitlines()
            if (match := re.match(r"\s*([A-Za-z0-9][A-Za-z0-9._-]*)", line))}


def dependency_status(issues: list[str] | None = None) -> dict:
    env_dir = ROOT / ".venv"
    issue = venv_issue()
    if issue and issues is not None:
        issues.append(issue)
    venv_ready = not issue and env_python().is_file()
    sites = [env_dir / "Lib/site-packages", *env_dir.glob("lib/python*/site-packages")]
    installed = {normalized(dist.metadata["Name"]) for dist in importlib.metadata.distributions(path=sites)
                 if dist.metadata["Name"]}
    groups = {}
    for group in ("core", "desktop", "asr"):
        path = ROOT / ("requirements-" + group + ".txt")
        if group == "desktop" and not path.is_file():
            continue
        requirements = requirement_names(path) if path.is_file() else set()
        absent = sorted(requirements - installed)
        groups[group] = {"ready": venv_ready and path.is_file() and not absent, "missing": absent}
    return groups


def _release_wheels(directory: Path):
    return [path for base in (directory, directory / "wheels")
            for path in sorted(base.glob("*.whl")) if path.is_file()]


def verify_wheel_checksums(directory: Path, wheels: list[Path]) -> tuple[int, list[str]]:
    """If supplied, compare the whole offline wheel inventory before installing anything.

    The optional SHA256 list detects drift within a publisher's kit. It does not
    authenticate its publisher. Paths from that list are never opened directly.
    """
    index = directory / "wheels-sha256.txt"
    if not os.path.lexists(index):
        return 0, []
    if index.resolve() != index or not index.is_file():
        return 0, ["wheels-sha256.txt 无效，请提供原版校验清单。"]
    expected = {}
    issues = []
    for number, line in enumerate(index.read_text(encoding="utf-8-sig").splitlines(), 1):
        if not line.strip():
            continue
        match = re.fullmatch(r"([0-9a-fA-F]{64})[ \t]+\*?((?:wheels[/\\])?[A-Za-z0-9_][A-Za-z0-9._+-]*\.whl)", line.strip())
        if not match:
            issues.append(f"wheels-sha256.txt 第 {number} 行格式或路径无效。")
            continue
        name = match[2].replace("\\", "/")
        if name in expected:
            issues.append(f"wheels-sha256.txt 第 {number} 行重复登记 {name}。")
        expected[name] = match[1].lower()
    if not expected:
        issues.append("wheels-sha256.txt 为空或没有有效条目。")
    count = 0
    for wheel in wheels:
        name = wheel.relative_to(directory).as_posix()
        digest = expected.pop(name, None)
        if not digest:
            issues.append(f"{name} 未登记在 wheels-sha256.txt 中。")
        elif wheel.resolve() != wheel or file_hash(wheel) != digest:
            issues.append(f"{name} 的 SHA256 不符或路径含目录链接。")
        else:
            count += 1
    issues.extend(f"缺少校验清单中的 {name}。" for name in sorted(expected))
    return count, issues


def verify_offline(profile: str, directory: Path) -> dict:
    """Read-only inventory for handing a release to an offline machine. Never run wheel code."""
    if not directory.is_dir():
        raise ValueError("请选择存放发行 ZIP 的目录，目录中应有 wheels 子目录。")
    selected = [b for b in manifest_bundles() if TIERS.index(b["tier"]) <= TIERS.index(profile)]
    issues = [] if selected else ["此档位没有可安装的资源包。"]
    compressed = expanded = 0
    for row in selected:
        path = directory / row["filename"]
        if not path.is_file():
            issues.append("缺少 " + path.name)
            continue
        if file_hash(path) != row["sha256"].lower():
            issues.append(path.name + " 的 SHA256 与当前源码清单不符。")
            continue
        compressed += path.stat().st_size
        with zipfile.ZipFile(path) as archive:
            files = [item for item in archive.infolist() if not item.is_dir()]
            if sorted(f.filename for f in files) != sorted(row["files"]):
                issues.append(path.name + " 内的文件列表与清单不符。")
            expanded += sum(f.file_size for f in files)
    wheels = _release_wheels(directory)
    verified, wheel_issues = verify_wheel_checksums(directory, wheels)
    issues.extend(wheel_issues)
    required = requirement_names(ROOT / "requirements-core.txt")
    missing = required - {normalized(p.name.split("-", 1)[0]) for p in wheels}
    if missing:
        issues.append("wheels 目录缺少核心依赖 " + "、".join(sorted(missing)) + "。请向发布者索取同版 Windows 离线依赖。")
    for path in wheels:
        if not zipfile.is_zipfile(path):
            issues.append(path.name + " 不是可读的 wheel 文件。")
    free = shutil.disk_usage(ROOT).free
    if free < compressed + expanded:
        issues.append("项目所在磁盘空间不足，需为 ZIP 缓存和解压文件留出空间。")
    return {"profile":profile, "bundles":[b["filename"] for b in selected], "wheel_count":len(wheels),
            "verified_wheels": verified,
            "archive_bytes":compressed, "extracted_bytes":expanded, "free_bytes":free, "issues":issues}


def user_dir() -> Path:
    return user_data_path(ROOT, os.environ.get("YTAVERN_USER_DATA", ""))


def cosy_runtime(settings: dict) -> Path:
    return (ROOT / (os.environ.get("YTAVERN_COSYVOICE_RUNTIME") or settings.get("cosyvoice_runtime_dir")
                    or ".runtime/voice")).resolve()


class _WebEntry(HTMLParser):
    """Inspect the current Vite build independently of the release's hashed filenames."""

    def __init__(self):
        super().__init__()
        self.scripts = []
        self.links = []

    def handle_starttag(self, tag, attrs):
        values = dict(attrs)
        if tag == "script" and "src" in values:
            self.scripts.append(values["src"] or "")
        elif tag == "link" and {"stylesheet", "modulepreload"}.intersection((values.get("rel") or "").lower().split()):
            self.links.append(values.get("href") or "")


def frontend_ready() -> bool:
    try:
        entry = _WebEntry()
        folder = Path("frontend_dist")
        entry.feed(asset_path(folder / "index.html").read_text(encoding="utf-8-sig"))
        entry.close()
        files = [relative_path(url.split("?", 1)[0].removeprefix("/")) for url in entry.scripts + entry.links]
        return bool(entry.scripts) and all(nonempty_file(asset_path(folder / file)) for file in files)
    except (OSError, ValueError):
        return False


def diagnostics(rows: list[dict], issues: list[str]) -> dict:
    user = user_dir()
    try:
        config = read_json(user / "config.json") if (user / "config.json").is_file() else {}
    except (ValueError, OSError) as error:
        issues.append(f"无法读取 config.json：{error}")
        config = {}
    settings = config.get("voice_settings", {})
    if not isinstance(settings, dict):
        issues.append("config.json 中的 voice_settings 应为对象")
        settings = {}
    skipped_plugins = False
    try:
        packs = list_character_packs(ROOT, user)
    except ModuleNotFoundError as error:
        if error.name != "pydantic":
            raise
        packs = list_character_packs(ROOT, user, include_plugins=False)
        skipped_plugins = True
        issues.append("当前 Python 缺少 Pydantic，已跳过启用中的插件角色。可使用酒馆轻量环境检查这些角色。")
    active = select_active_character_pack(config, packs) if packs else None
    if skipped_plugins and active and config.get("active_character_id") not in (None, "", active.id):
        active = None
    gsv = discover_gsv_root(ROOT, settings.get("gsv_root"))
    cosy = cosy_runtime(settings)
    lora = None
    weights = False
    if active:
        try:
            lora = resolve_pack_lora_dir(active)
            weights = has_pack_gsv_weights(active, resolve_engine_layout(gsv_root=gsv) if gsv else None)
        except (ValueError, OSError):
            pass
    override = os.environ.get("YTAVERN_COSYVOICE_LORA_DIR", "")
    if override:
        lora = None if override.lower() == "off" else Path(override)
    dependencies = dependency_status(issues)
    bundles = []
    for bundle in rows:
        target = relative_path(bundle["target_dir"], allow_root=True)
        paths = [asset_path(target / relative_path(name)) for name in bundle.get("files", [])]
        receipt = receipt_path(bundle)
        changed = []
        verified = False
        outdated = False
        if receipt.is_file():
            previous = read_json(receipt)
            outdated = previous.get("sha256") != bundle["sha256"].lower()
            if not outdated:
                paths = [asset_path(relative_path(name)) for name in previous["files"]]
                changed = [p.relative_to(ROOT).as_posix() for p in paths if p.is_file() and
                           file_hash(p) != previous["files"][p.relative_to(ROOT).as_posix()]]
                verified = True
        if not verified:
            for member, pair in bundle.get("preserve_existing", {}).items():
                dll = asset_path(target / member)
                if dll.is_file() and file_hash(dll) not in {v.lower() for v in pair.values()}:
                    changed.append(dll.relative_to(ROOT).as_posix())
        count = sum(p.is_file() for p in paths)
        ready = bool(paths) and count == len(paths) and not changed and not outdated
        bundles.append({"id": bundle["id"], "tier": bundle["tier"], "installed": ready, "needs_update": outdated,
                        "present_files": count, "expected_files": len(paths), "sha256_checked": verified,
                        "changed_files": changed})
    asr_roots = asr_model_candidates(gsv, app_root=ROOT)
    asr_models_ready = any(not asr_has_install_script(path) and not missing_asr_files(path) for path in asr_roots)
    asr_runtime = "venv" if dependencies["asr"]["ready"] else "gsv" if bundled_asr_layout(gsv) else None
    return {
        "python_version": platform.python_version(), "is_ascii_path": str(ROOT).isascii(), "gpu": gpu_info(),
        "issues": issues, "interrupted_install": (CACHE / "pending-install.json").is_file(),
        "venv_ready": dependencies["core"]["ready"],
        "dependencies": dependencies,
        "packs": [{"id": pack.id, "display_name": pack.display_name, "source": pack.source,
                   "is_active": bool(active and pack.id == active.id)} for pack in packs],
        "bundles": bundles, "frontend_ready": frontend_ready(),
        "asr_runtime": asr_runtime, "asr_models_ready": asr_models_ready,
        "asr_ready": bool(asr_runtime and asr_models_ready),
        "tts_engines": {
            "cosyvoice3": {"installed": cosyvoice_runtime_ready(cosy),
                           "lora_available": bool(lora and all((lora / n).is_file() for n in
                                                               ("llm_lora_best.pt", "flow_lora_best.pt")))},
            "gsv": {"installed": bool(gsv and not gsv_missing(gsv)), "weights_available": weights},
        },
        "stage_player_ready": resolve_stage_player_exe(ROOT) is not None,
    }


@contextmanager
def install_lock():
    path = inside(ROOT / ".runtime/setup.lock")
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as handle:
        handle.seek(0, os.SEEK_END)
        if not handle.tell():
            handle.write(b"0")
            handle.flush()
        handle.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            raise RuntimeError("已有安装任务在运行。请等它完成再重试。") from error
        yield  # Closing the file releases the OS lock, including on process exit.


def fetch_http(url: str, part: Path, offset: int) -> None:
    if urllib.parse.urlsplit(url).scheme not in ("https", "http"):
        raise ValueError("发行地址必须使用 HTTP 或 HTTPS")
    headers = {"Accept-Encoding": "identity", "User-Agent": "Tavern-Setup/1"}
    if offset:
        headers["Range"] = f"bytes={offset}-"
    with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=30) as response:
        if response.status == 206:
            match = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+|\*)", response.headers.get("Content-Range", ""))
            if not match or int(match.group(1)) != offset:
                raise ValueError("服务器返回的续传位置不匹配")
        elif response.status == 200:
            offset = 0  # A mirror without Range support returns the whole file.
        else:
            raise OSError(f"发行服务器返回 HTTP {response.status}")
        expected = response.headers.get("Content-Length")
        with part.open("ab" if offset else "wb") as dest:
            shutil.copyfileobj(response, dest, CHUNK)
            received = dest.tell() - offset
        if expected is not None and received != int(expected):
            raise OSError("下载中断，已保留下载进度")


def fetch_archive(bundle: dict, local: Path | None, *, external=False) -> Path:
    expected = bundle["sha256"].lower()
    # An external pack may use the same filename as a framework release.
    archive = inside(CACHE / (f"pack-{expected}.zip" if external else bundle["filename"]))
    part = inside(archive.with_suffix(archive.suffix + ".part"))
    if archive.is_file() and file_hash(archive) == expected:
        return archive
    if part.is_file() and file_hash(part) == expected:
        part.replace(archive)
        return archive
    sources = [local / bundle["filename"]] if local is not None else [
        url for url in bundle.get("urls", []) if isinstance(url, str) and "<" not in urllib.parse.unquote(url)
    ]
    if not sources:
        raise ValueError(f"此版本需要本地资源包 {bundle['filename']}。请把同版 ZIP 放在同一个文件夹，"
                         r'在安装命令后加 --local-dir ".\release-assets"（换成 ZIP 所在的文件夹）。')
    reason = ""
    for source in sources:
        if local is not None and source.resolve() != source:
            raise ValueError("发行 ZIP 不能经过目录链接")
        offset = part.stat().st_size if part.is_file() else 0
        # A saved prefix can belong to an earlier release. Retry that mirror from
        # byte zero only when the prefix itself proves unusable.
        for attempt in range(2 if offset else 1):
            if attempt:
                part.unlink(missing_ok=True)
                offset = 0
            try:
                if local is not None:
                    with source.open("rb") as supplied:
                        if offset > source.stat().st_size:
                            offset = 0
                        supplied.seek(offset)
                        with part.open("ab" if offset else "wb") as output:
                            shutil.copyfileobj(supplied, output, CHUNK)
                else:
                    fetch_http(source, part, offset)
                if file_hash(part) == expected:
                    part.replace(archive)
                    return archive
                reason = "SHA256 与发行清单不符"
                part.unlink(missing_ok=True)
            except urllib.error.HTTPError as error:
                reason = f"HTTP {error.code}"
                if error.code != 416:
                    break
                part.unlink(missing_ok=True)
            except ValueError as error:
                reason = str(error)
            except (OSError, http.client.HTTPException) as error:
                reason = str(error)
                break
    raise RuntimeError(f"{bundle['id']} 下载失败：{reason}")


def stage_archive(archive: Path, bundle: dict, staging: Path) -> dict[str, str]:
    target = relative_path(bundle["target_dir"], allow_root=True)
    digests = {}
    seen = set()
    files = set()
    with zipfile.ZipFile(archive) as source:
        for entry in source.infolist():
            if entry.orig_filename != entry.filename:
                raise ValueError("压缩包成员路径含有非法分隔符或空字符")
            name = relative_path(entry.filename.removesuffix("/"))
            mode = stat.S_IFMT(entry.external_attr >> 16)
            if mode not in (0, stat.S_IFREG, stat.S_IFDIR) or entry.external_attr & 0x400:
                raise ValueError(f"压缩包含有链接或特殊文件：{name}")
            key = name.as_posix().casefold()
            if key in seen:
                raise ValueError(f"压缩包包含重名路径：{name}")
            seen.add(key)
            if entry.is_dir():
                continue
            if "files" in bundle and name.as_posix() not in bundle["files"]:
                raise ValueError(f"{bundle['id']} 的压缩内容与文件清单不符")
            relative = target / name
            asset_path(relative)
            files.add(name.as_posix())
            output = staging / relative
            output.parent.mkdir(parents=True, exist_ok=True)
            digest = hashlib.sha256()
            with source.open(entry) as src, output.open("xb") as dest:
                for block in iter(lambda: src.read(CHUNK), b""):
                    digest.update(block)
                    dest.write(block)
            digests[relative.as_posix()] = digest.hexdigest()
    if not files or ("files" in bundle and files != set(bundle["files"])):
        raise ValueError(f"{bundle['id']} 的压缩内容与文件清单不符")
    return digests


def plan_changes(bundle: dict, digests: dict, staged: Path, new_receipt: Path) -> list:
    path = receipt_path(bundle)
    previous = read_json(path) if path.is_file() else {}
    old_files = previous.get("files", {})
    preexisting = set(previous.get("preexisting", []))
    changes = []
    installed = dict(digests)
    variants = {(Path(bundle["target_dir"]) / member).as_posix(): pair
                for member, pair in bundle.get("preserve_existing", {}).items()}
    for member, pair in variants.items():
        if digests.get(member) != pair["archive_sha256"].lower():
            raise ValueError(f"舞台等价声明与已校验压缩包中的文件不符：{member}")
    for name in sorted(set(old_files) | set(digests)):
        relative = relative_path(name)
        dest = asset_path(relative)
        current = file_hash(dest) if dest.is_file() else None
        if dest.exists() and not dest.is_file():
            raise ValueError(f"应为文件的位置已被目录占用：{name}")
        new_hash = digests.get(name)
        old_hash = old_files.get(name)
        pair = variants.get(name)
        # A receipt owns its exact previous bytes. A known source DLL supplied locally remains user-owned.
        if pair and current == pair["source_sha256"].lower() and (current != old_hash or name in preexisting):
            preexisting.add(name)
            installed[name] = current
            continue
        if current == new_hash:
            if new_hash and old_hash is None:
                preexisting.add(name)  # A pre-existing source/user file is not owned by this installer.
            continue
        if new_hash is None and name in preexisting:
            continue
        if current is not None and (current != old_hash or name in preexisting):
            raise ValueError(f"已有文件的内容与原发行版本不同，已保留本地文件：{name}")
        changes.append((dest, staged / relative if new_hash is not None else None, new_hash))
    info = {"sha256": bundle["sha256"].lower(), "files": installed, "preexisting": sorted(preexisting & installed.keys())}
    new_receipt.write_text(json.dumps(info, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if info != previous:
        changes.append((path, new_receipt, file_hash(new_receipt)))
    return changes


def recover_interrupted() -> None:
    pending = inside(CACHE / "pending-install.json")
    if not pending.is_file():
        return
    record = read_json(pending)
    if record.get("version") != 1 or not re.fullmatch(r"install-[A-Za-z0-9_]+", record.get("directory", "")):
        raise ValueError("无法识别中断的安装记录，请检查 .runtime/asset-cache/pending-install.json")
    scratch = inside(CACHE / record["directory"])
    for index, item in reversed(list(enumerate(record["changes"]))):
        relative = relative_path(item["dest"])
        if record.get("pack_id"):
            if item["existed"] or item["source"] != (Path("assets") / relative).as_posix():
                raise ValueError("外部角色安装记录无效")
            dest = pack_destination(relative, record["pack_id"])
        elif relative.parent == Path(".runtime/asset-cache/installed") and re.fullmatch(r"[\w-]+\.json", relative.name):
            dest = inside(ROOT / relative)
        else:
            dest = asset_path(relative)
        source = inside(scratch / relative_path(item["source"])) if item["source"] else None
        backup = inside(scratch / "backups" / str(index))
        # A file still in staging has not been published. A deletion without a
        # backup has not started. This also makes an interrupted rollback retryable.
        if source and source.exists():
            continue
        if item["existed"] and not backup.is_file():
            continue
        if dest.is_file():
            if backup.is_file() and file_hash(dest) == file_hash(backup):
                continue
            if file_hash(dest) != item["sha256"]:
                raise ValueError(f"恢复前发现用户改动，已保留原文件及安装备份：{relative}")
        if backup.is_file():
            backup.replace(dest)
        elif not item["existed"]:
            dest.unlink(missing_ok=True)
    pending.unlink()
    shutil.rmtree(scratch)


def apply_changes(changes: list, scratch: Path, *, pack_id: str = "") -> None:
    backups = scratch / "backups"
    backups.mkdir()
    pending = inside(CACHE / "pending-install.json")
    records = [{"dest": dest.relative_to(ROOT).as_posix(),
                "source": source.relative_to(scratch).as_posix() if source else None,
                "existed": dest.is_file(), "sha256": digest} for dest, source, digest in changes]
    if pack_id and any(item["existed"] for item in records):
        raise ValueError("安装期间出现同名文件，已保留本地文件")
    journal = scratch / "journal.json"
    with journal.open("w", encoding="utf-8") as output:
        json.dump({"version": 1, "directory": scratch.name, "changes": records, "pack_id": pack_id}, output)
        output.flush()
        os.fsync(output.fileno())
    journal.replace(pending)
    try:
        for index, (dest, staged, _) in enumerate(changes):
            inside(dest)
            dest.parent.mkdir(parents=True, exist_ok=True)
            if pack_id and os.path.lexists(dest):
                raise ValueError(f"安装期间出现同名文件，已保留本地文件：{dest.name}")
            if dest.is_file():
                backup = backups / str(index)
                try:
                    os.link(dest, backup)
                except OSError:
                    shutil.copy2(dest, backup)
            if staged is not None:
                staged.replace(dest)
            else:
                dest.unlink()
        pending.unlink()
    except BaseException:
        recover_interrupted()
        raise


@contextmanager
def staging_directory():
    recover_interrupted()
    scratch = Path(tempfile.mkdtemp(prefix="install-", dir=CACHE))
    try:
        yield scratch
    finally:
        if scratch.is_dir() and not (CACHE / "pending-install.json").exists():
            shutil.rmtree(inside(scratch))


PACK_IMAGES = {".png", ".jpg", ".jpeg", ".webp", ".avif", ".svg"}
PACK_MEDIA = {
    "themes": PACK_IMAGES | {".json"},
    "emotions": {".json", ".wav"},
    "soundboard": {".json", ".wav"},
    "stage": {".vrm", ".yousapack", ".json", ".png"},
    "live2d": {".p2lrt", ".json", ".webp", ".jpg", ".png"},
    "voice_lora": {".pt", ".json"},
    "voice_gsv": {".ckpt", ".pth"},
    "models": {".ckpt", ".pth"},
}


def pack_destination(relative: Path, pack_id: str) -> Path:
    """Apply the same restricted destination policy at publication and recovery."""
    from backend.plugins.paths import RESERVED_CHARACTERS
    if (not isinstance(pack_id, str) or not re.fullmatch(r"[a-z][a-z0-9_-]{0,47}", pack_id)
            or pack_id in RESERVED_CHARACTERS or relative_path(pack_id).name != pack_id):
        raise ValueError("无效或保留的角色 ID，不能安装到模板或系统目录")
    if any(p.startswith(".") or p.casefold() == "user_data" or p.casefold().startswith("secrets")
           for p in relative.parts):
        raise ValueError(f"角色包中不能包含个人资料或隐藏路径：{relative}")
    own = relative.parts[:2] == ("characters", pack_id)
    if own and relative.suffix.lower() in PACK_IMAGES | {".json"}:
        dest = inside(ROOT / relative)
    else:
        dest = asset_path(relative)
        if not own and relative.parts[:1] != ("data",):
            raise ValueError(f"角色资源不能修改框架或其他角色：{relative}")
        group = relative.parts[2 if own else 1]
        if relative.suffix.lower() not in PACK_MEDIA.get(group, ()):
            raise ValueError(f"角色资源类型或位置无效：{relative}")
    if dest.is_relative_to(user_dir()):
        raise ValueError("不能安装到用户资料目录")
    return dest


def stage_character(directory: Path, staged: Path) -> tuple[CharacterPack, dict[str, str]]:
    """Copy only named files. Legacy media references are ZIP targets, never source paths."""
    from backend.plugins.paths import safe_path
    from backend.prompt.card_loader import normalize_card_to_ccv3, read_card_from_png
    roles = safe_path(directory, "characters")
    candidates = list(roles.glob("*/pack.json"))
    if len(candidates) != 1:
        raise ValueError("请提供只含一个 characters/<角色 ID>/pack.json 的角色包仓库目录")
    role = candidates[0].parent
    prefix = Path("characters") / role.name
    digests = {}

    def stage(name: str, *, optional=False, suffixes=(".json",)):
        relative = prefix / relative_path(name)
        pack_destination(relative, role.name)
        if relative.suffix.lower() not in suffixes:
            raise ValueError(f"角色声明文件的类型无效：{name}")
        src = safe_path(role, name)
        if optional and not src.exists():
            return
        if not src.is_file():
            raise ValueError(f"缺少角色声明文件：{name}")
        dest = staged / relative
        if relative.as_posix() not in digests:
            dest.parent.mkdir(parents=True, exist_ok=True)
            with src.open("rb") as source, dest.open("xb") as output:
                shutil.copyfileobj(source, output, CHUNK)
            digests[relative.as_posix()] = file_hash(dest)
        if dest.suffix.lower() == ".json":
            return json.loads(dest.read_text(encoding="utf-8-sig"))
        return dest

    stage("pack.json")
    manifest = staged / prefix / "pack.json"
    try:
        pack = read_character_pack(manifest, "builtin", ROOT, user_dir())
    except (TypeError, IndexError, re.error, OverflowError, RecursionError) as exc:
        raise ValueError("角色清单字段无效") from exc
    for name in (pack.default_preset_id, pack.gsv_gpt_weight, pack.gsv_sovits_weight,
                 pack.default_live2d_model_id, pack.default_stage_outfit_id, pack.reference_stage_outfit_id):
        if name and relative_path(name).name != name:
            raise ValueError("角色预设、模型及权重名称不能包含路径")
    card = stage(pack.card_file, suffixes=(".json", ".png"))
    if isinstance(card, Path):
        read_card_from_png(card.read_bytes(), validate=True)
    else:
        normalize_card_to_ccv3(card, validate=True)
    # Accept both ST dictionaries and legacy arrays without requiring the regex engine at bootstrap.
    book = stage(pack.world_info_file)
    entries = book.get("entries") if isinstance(book, dict) else book
    if isinstance(entries, dict):
        entries = list(entries.values())
    if not isinstance(entries, list) or not all(isinstance(item, dict) for item in entries):
        raise ValueError("角色包的世界书缺少有效的词条列表")
    stage(f"{pack.presets_dir}/{pack.default_preset_id}.json", optional=True)
    if pack.seed_memory_dir:
        seeds = stage(f"{pack.seed_memory_dir}/seed_memories.json")
        if not isinstance(seeds, list) or not all(isinstance(item, dict) for item in seeds):
            raise ValueError("角色包的背景记忆应为列表")
    for name, group, suffixes in (
            (pack.cover_image, "themes", PACK_IMAGES), (pack.cutout_image, "themes", PACK_IMAGES),
            (pack.themes_manifest, "themes", (".json",)), (pack.emotions_file, "emotions", (".json",)),
            (pack.soundboard_dir, "soundboard", None), (pack.stage_outfits_dir, "stage/outfits", None),
            (pack.cosyvoice3_lora_dir, "voice_lora", None)):
        if not name:
            continue
        if pack.legacy_data_fallback and name.startswith("../../data/"):
            target = relative_path(name.removeprefix("../../"))
            if not target.is_relative_to(Path("data") / group):
                raise ValueError(f"角色的旧版素材路径无效：{name}")
        elif suffixes:
            stage(name, optional=True, suffixes=suffixes)
        else:
            relative_path(name)
    return pack, digests


def pack_bundles(directory: Path, pack: CharacterPack, digests: dict) -> list[dict]:
    from backend.plugins.paths import safe_path
    manifest = read_json(safe_path(directory, "assets_manifest.json"))
    meta = read_json(pack.pack_root / "pack.json")
    if meta.get("version") and manifest.get("tag") and meta["version"] != manifest["tag"]:
        raise ValueError("角色与资产清单的版本不一致")
    rows = manifest_bundles(manifest)
    seen = {name.casefold() for name in digests}
    for row in rows:
        if row.get("character_id") != pack.id or not row.get("files") or "preserve_existing" in row:
            raise ValueError("角色资源必须声明相同的 character_id 和完整的文件清单")
        target = relative_path(row["target_dir"], allow_root=True)
        for member in row["files"]:
            relative = target / relative_path(member)
            pack_destination(relative, pack.id)
            parts = relative.parts
            if parts[0] == "data":
                if not pack.legacy_data_fallback:
                    raise ValueError("此角色未声明旧版素材目录")
                if parts[1] == "models" and parts[2:] not in (("gpt", pack.gsv_gpt_weight),
                                                             ("sovits", pack.gsv_sovits_weight)):
                    raise ValueError("只能安装角色声明的配音权重")
                if parts[1] == "live2d" and parts[2] != pack.default_live2d_model_id:
                    raise ValueError("只能安装角色声明的 Live2D 模型")
            else:
                # asset_path has already limited ZIP members to the pack's media directories.
                if relative.suffix.lower() not in PACK_MEDIA.get(parts[2], ()):
                    raise ValueError(f"角色包内的媒体类型无效：{relative}")
            key = relative.as_posix().casefold()
            if key in seen:
                raise ValueError(f"角色资源路径重复：{relative}")
            seen.add(key)
    return rows


def install_pack(directory: Path, profile: str, local: Path | None) -> None:
    directory = Path(os.path.abspath(directory))
    if directory.resolve() != directory or not directory.is_dir():
        raise ValueError("请选择不经过目录链接的角色包仓库目录")
    if local is not None:
        local = local.resolve()
        if not local.is_dir():
            raise ValueError("请选择存放角色资源 ZIP 的本地目录")
    with install_lock():
        inside(CACHE).mkdir(parents=True, exist_ok=True)
        with staging_directory() as scratch:
            staged = scratch / "assets"
            pack, digests = stage_character(directory, staged)
            target = inside(ROOT / "characters" / pack.id)
            existing = (target / "pack.json").is_file()
            personal = user_dir() / "characters" / pack.id
            if (os.path.lexists(personal / "pack.json") or
                    (not existing and (os.path.lexists(personal) or os.path.lexists(user_dir() / "overrides" / pack.id)))):
                raise ValueError("已有同 ID 的用户角色资料，已保留原文件")
            if existing and file_hash(target / "pack.json") != file_hash(pack.pack_root / "pack.json"):
                raise ValueError("已有同 ID 的其他角色包，请先核对来源和版本")
            if not existing and target.exists():
                # Interrupted installs can leave empty subdirectories after rollback.
                if not target.is_dir() or any(not inside(p).is_dir() for p in target.rglob("*")):
                    raise ValueError("目标角色目录已有其他文件，已保留原文件")
            rows = pack_bundles(directory, pack, digests)
            for row in rows:
                if TIERS.index(row["tier"]) <= TIERS.index(profile):
                    print(f"校验角色资源 {row['id']}", flush=True)
                    archive = fetch_archive(row, local, external=True)
                    digests.update(stage_archive(archive, row, staged))
            # Additive only: do not adopt framework receipts or retire another pack's shared media.
            changes = []
            for name, digest in digests.items():
                relative = relative_path(name)
                dest = pack_destination(relative, pack.id)
                if os.path.lexists(dest):
                    if not dest.is_file() or file_hash(dest) != digest:
                        raise ValueError(f"角色安装冲突，已保留本地文件：{name}")
                else:
                    changes.append((dest, staged / relative, digest))
            if changes:
                # Only make a new pack discoverable after all its files are in place.
                changes.sort(key=lambda change: change[0] == target / "pack.json")
                apply_changes(changes, scratch, pack_id=pack.id)
    print(f"已安装角色 {pack.id}（{profile}）。重启酒馆后，可在设置的角色档案中切换。")


def ensure_python(args, *, verified_offline=False) -> Path:
    env_dir = inside(ROOT / ".venv")
    python = env_python()
    env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1", "PIP_DISABLE_PIP_VERSION_CHECK": "1"}
    env.pop("PYTHONHOME", None)
    env.pop("PYTHONPATH", None)
    if verified_offline:
        # A global find-links directory or target can silently replace a checked wheel
        # or redirect installation outside this project's virtual environment.
        env = {key: value for key, value in env.items() if not key.upper().startswith("PIP_")}
        env.update(PIP_CONFIG_FILE=os.devnull, PIP_DISABLE_PIP_VERSION_CHECK="1")
    else:
        env.setdefault("PIP_CACHE_DIR", str(CACHE / "pip"))
    if needs_venv(env_dir):
        bundled = ROOT / ".runtime/python311/python.exe"
        host = bundled if bundled.is_file() else sys.executable
        subprocess.run([str(host), "-I", "-B", "-m", "venv", str(env_dir)], cwd=ROOT, env=env, check=True)
    issue = venv_issue()
    if issue:
        raise RuntimeError(issue)
    pip = subprocess.run([str(python), "-I", "-B", "-m", "pip", "--version"], cwd=ROOT, env=env,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if pip.returncode:
        subprocess.run([str(python), "-I", "-B", "-m", "ensurepip", "--upgrade"], cwd=ROOT, env=env, check=True)
    command = [str(python), "-B", "-m", "pip", "install", "--disable-pip-version-check", "--no-input", "--no-compile"]
    if verified_offline:
        command.insert(1, "-I")
        command.extend(["--only-binary=:all:", "--no-cache-dir"])
    if args.pip_index:
        command.extend(["--index-url", args.pip_index])
    if args.local_dir:
        if not args.pip_index:
            command.append("--no-index")
        command.extend(["--find-links", str(args.local_dir)])
        if (args.local_dir / "wheels").is_dir():
            command.extend(["--find-links", str(args.local_dir / "wheels")])
    required = [ROOT / "requirements-core.txt"]
    if getattr(args, "install_desktop", False) and (ROOT / "requirements-desktop.txt").is_file():
        required.append(ROOT / "requirements-desktop.txt")
    if args.install_asr:
        required.append(ROOT / "requirements-asr.txt")
    for path in required:
        command.extend(["-r", str(path)])
    try:
        subprocess.run(command, cwd=ROOT, env=env, check=True)
    except subprocess.CalledProcessError as exc:
        if args.local_dir and not args.pip_index:
            raise RuntimeError("离线依赖安装失败。请确认 wheels 目录含当前 Python 和 Windows 架构的全部依赖，"
                               "包括间接依赖。允许联网安装依赖时，可在原命令后加 --pip-index https://pypi.org/simple。") from exc
        raise RuntimeError("Python 依赖安装失败，请检查上方 pip 提示、网络和 Python 版本。") from exc
    if os.name == "nt" and shutil.which("compact.exe"):
        # Wheels contain large DLLs. NTFS compression preserves their bytes.
        subprocess.run(["compact.exe", "/C", "/S", "/I", "/Q"], cwd=env_dir,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
    return python


def bind_gsv(directory: Path) -> None:
    path = user_dir() / "config.json"
    config = read_json(path) if path.is_file() else {}
    voice = config.setdefault("voice_settings", {})
    if not isinstance(voice, dict):
        raise ValueError("config.json 中的 voice_settings 应为对象，请先修复现有配置")
    if voice.get("gsv_root") == str(directory):
        return
    voice["gsv_root"] = str(directory)
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix="config-", suffix=".tmp", delete=False,
                                     mode="w", encoding="utf-8") as handle:
        temporary = Path(handle.name)
        try:
            json.dump(config, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
        except BaseException:
            handle.close()
            temporary.unlink(missing_ok=True)
            raise
    try:
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def prepare_cosyvoice(offline: bool) -> None:
    config_path = user_dir() / "config.json"
    config = read_json(config_path) if config_path.is_file() else {}
    runtime = cosy_runtime(config.get("voice_settings", {}))
    key = hashlib.sha256(os.fsencode(os.path.normcase(runtime))).hexdigest()
    marker = inside(CACHE / ("cosy-" + key + ".state"))
    managed = marker.read_text(encoding="ascii") if marker.is_file() else None
    preexisting = runtime.is_dir() and any(runtime.iterdir()) and managed is None
    command = [sys.executable, "-B", str(ROOT / "tools/voice/prepare.py"), "--runtime", str(runtime)]
    if offline or preexisting or managed == "ready":
        command.append("--verify")
    else:
        marker.write_text("preparing", encoding="ascii")
    subprocess.run(command, cwd=ROOT, env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}, check=True)
    if "--verify" not in command:
        marker.write_text("ready", encoding="ascii")


def install(args, rows: list[dict]) -> None:
    verified_offline = False
    wanted = set()
    for item in args.bundle:
        wanted.update(item.strip() for item in item.split(","))
    unknown = wanted - {row["id"] for row in rows}
    if unknown:
        raise ValueError("未知的发行资产 ID：" + "、".join(sorted(unknown)))
    selected = [row for row in rows if row["id"] in wanted or
                (args.profile and TIERS.index(row["tier"]) <= TIERS.index(args.profile))]
    if args.gsv_root:
        args.gsv_root = args.gsv_root.resolve()
        missing = gsv_missing(args.gsv_root)
        if missing:
            raise ValueError("GPT-SoVITS 整合包缺少 " + "、".join(missing))
    if args.local_dir:
        args.local_dir = args.local_dir.resolve()
        if not args.local_dir.is_dir():
            raise FileNotFoundError(f"本地发行目录不存在：{args.local_dir}")
        if selected or args.profile or args.install_desktop or args.install_asr:
            count, problems = verify_wheel_checksums(args.local_dir, _release_wheels(args.local_dir))
            if problems:
                raise ValueError("\n".join(problems))
            if count:
                verified_offline = not args.pip_index
                print(f"同版离线依赖校验通过，共 {count} 个 wheel。", flush=True)

    with install_lock():
        inside(CACHE).mkdir(parents=True, exist_ok=True)
        python = env_python()
        with staging_directory() as scratch:
            staged = scratch / "assets"
            changes = []
            for row in selected:
                print(f"校验资产 {row['id']}", flush=True)
                archive = fetch_archive(row, args.local_dir)
                digests = stage_archive(archive, row, staged)
                changes.extend(plan_changes(row, digests, staged, scratch / (row["id"] + ".json")))
            if selected or args.profile or args.install_desktop or args.install_asr:
                python = ensure_python(args, verified_offline=verified_offline)
            if changes:
                apply_changes(changes, scratch)
        if args.gsv_root:
            bind_gsv(args.gsv_root)
        if args.install_asr:
            # Import the selected native backend only during explicit ASR setup.
            smoke = ("import torch; from torchaudio.compliance.kaldi import fbank; "
                     "features = fbank(torch.zeros(1, 1600, device='cpu'), num_mel_bins=80, sample_frequency=16000); "
                     "assert features.shape[1] == 80 and features.shape[0] > 0")
            subprocess.run([str(python), "-I", "-B", "-c", smoke], cwd=ROOT, check=True)
            command = [str(python), "-B", str(ROOT / "tools/voice/prepare_asr.py")]
            if args.local_dir:
                command.append("--verify")
            subprocess.run(command, cwd=ROOT, check=True)
        if args.install_cosyvoice3:
            prepare_cosyvoice(bool(args.local_dir))
    print("YTavern 安装步骤已完成。运行 --check 可查看各项状态。")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="只读体检，默认动作")
    parser.add_argument("--verify-offline", action="store_true", help="只清点本地 ZIP 和核心 wheel，不安装或联网")
    parser.add_argument("--json", action="store_true", help="输出机器可读的体检结果")
    parser.add_argument("--profile", choices=TIERS, help="安装本档与所有较低档的发行资产")
    parser.add_argument("--install-pack", type=Path, metavar="DIR", help="从外部角色仓库目录加装一个角色，默认 minimal")
    parser.add_argument("--bundle", default=[], action="append", metavar="ID[,ID...]", help="仅选定资产，可重复")
    parser.add_argument("--pip-index", metavar="URL", help="Python 依赖索引，例如本地镜像")
    parser.add_argument("--gsv-root", type=Path, metavar="DIR", help="验证并绑定已有的 GPT-SoVITS 整合包")
    parser.add_argument("--install-cosyvoice3", action="store_true", help="准备独立语音运行时，已有运行时走校验")
    parser.add_argument("--install-desktop", action="store_true", help="安装 Windows 桌面窗口与托盘依赖")
    parser.add_argument("--install-asr", action="store_true", help="安装离线识别依赖并准备模型")
    parser.add_argument("--local-dir", type=Path, metavar="DIR",
                        help="离线资产 zip 和可选 wheels/ 目录，支持已有的 PIP_FIND_LINKS")
    args = parser.parse_args(argv)
    if args.install_pack and (args.check or args.verify_offline or args.json or args.bundle or args.pip_index
                              or args.gsv_root or args.install_desktop or args.install_asr or args.install_cosyvoice3):
        parser.error("--install-pack 只可搭配 --profile 和 --local-dir")
    if args.verify_offline:
        if (not args.profile or not args.local_dir or args.check or args.bundle or args.pip_index or args.gsv_root
                or args.install_desktop or args.install_asr or args.install_cosyvoice3):
            parser.error("--verify-offline 需同时指定 --profile 和 --local-dir，只可另加 --json")
        try:
            report = verify_offline(args.profile, args.local_dir.resolve())
        except (OSError, ValueError, KeyError, zipfile.BadZipFile) as error:
            report = {"issues":[f"无法读取发行材料：{error}"]}
        if args.json:
            print(json.dumps(report, indent=2))
        elif "bundles" in report:
            print("本档需要 " + "、".join(report["bundles"]))
            print(f"发现 {report['wheel_count']} 个 wheel，其中 {report['verified_wheels']} 个与随包 SHA256 一致。"
                  f"已核验的 ZIP 和解压文件共需 "
                  f"{(report['archive_bytes']+report['extracted_bytes'])/CHUNK:.1f} MiB，"
                  f"磁盘可用 {report['free_bytes']/CHUNK:.1f} MiB。另需预留 Python 环境和升级备份空间。")
        if not args.json:
            for issue in report["issues"]:
                print(issue, file=sys.stderr)
            if not report["issues"]:
                print("资源包和核心依赖名称清点通过。版本兼容与间接依赖请在空环境实际安装验证。")
        return int(bool(report["issues"]))
    mutate = args.profile or args.bundle or args.gsv_root or args.install_desktop or args.install_asr or args.install_cosyvoice3
    if mutate and (args.check or args.json):
        parser.error("--check 和 --json 只能用于只读体检，请将安装命令分开运行")
    try:
        if args.install_pack:
            install_pack(args.install_pack, args.profile or "minimal", args.local_dir)
        elif mutate:
            rows = manifest_bundles() if args.profile or args.bundle else []
            install(args, rows)
        else:
            issues = []
            try:
                available = manifest_bundles()
            except (OSError, ValueError, KeyError) as error:
                available = []
                issues.append(f"无法读取发行清单：{error}")
            state = diagnostics(available, issues)
            if args.json:
                print(json.dumps(state, indent=2))
            else:
                print(f"Python {state['python_version']}，轻量环境{'已就绪' if state['venv_ready'] else '尚未就绪'}。")
                source = {"gsv": "GPT-SoVITS 整合包", "venv": "轻量环境"}.get(state["asr_runtime"], "")
                asr = f"已就绪（{source}）" if state["asr_ready"] else "尚未就绪"
                print(f"本机网页入口{'已就绪' if state['frontend_ready'] else '不完整'}，离线语音识别{asr}。")
                print("角色包 " + "、".join(p["display_name"] or p["id"] for p in state["packs"]))
                for row in state["bundles"]:
                    suffix = "，需要更新" if row["needs_update"] else ""
                    print(f"{row['id']}  {row['present_files']}/{row['expected_files']} 个文件在位{suffix}")
                    if row["changed_files"]:
                        print("  已改动：" + "、".join(row["changed_files"]))
                for issue in state["issues"]:
                    print(issue)
                if state["interrupted_install"]:
                    print("发现中断的安装，再次运行原安装命令即可恢复。")
        return 0
    except (OSError, ValueError, RuntimeError, KeyError, subprocess.SubprocessError, zipfile.BadZipFile) as error:
        print(f"未能完成：{error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
