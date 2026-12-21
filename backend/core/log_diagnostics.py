"""Local diagnostics. Only known writers supply filenames and archive members."""
from __future__ import annotations

import ctypes
import heapq
import io
import json
import logging
import os
import platform
import re
import stat
import threading
import time
import zipfile
from collections import deque
from datetime import datetime, timezone
from pathlib import Path

from backend.core.logging_setup import client_logger, setup_logging
from backend.core.paths import APP_ROOT, LOGS_DIR
from backend.core.security import redact_output_line, redact_text


SOURCE_NAMES = {"desktop": "桌面外壳", "frontend": "前端", "backend": "后端与模型",
                "stage": "3D 舞台", "voice_gsv": "GPT-SoVITS", "voice_cosyvoice": "CosyVoice 3"}
_NAMES = {
    "desktop": r"desktop(?:-shell)?", "frontend": r"frontend(?:-errors)?",
    "backend": r"(?:tavern|server-[0-9]+)", "stage": r"yousa_stage_player",
    "voice_gsv": r"gsv-(?:launcher|worker)-[0-9]+", "voice_cosyvoice": r"backend-worker-[0-9]+",
}
_FILES = {key: re.compile(name + r"\.log(?:\.[1-3])?", re.I) for key, name in _NAMES.items()}
_SOURCE_BYTES = 128 * 1024
_FILE_BYTES = 32 * 1024
_MAX_FILES = 16
_LEVELS = {"DEBUG": 10, "INFO": 20, "WARNING": 30, "ERROR": 40, "CRITICAL": 50}
_PREFIX = re.compile(
    r"^\s*(?:(?P<stamp>\d{4}-\d\d-\d\d[ T]\d\d:\d\d:\d\d)(?:[,.]\d+)?\s+)?"
    r"\[?(?P<level>DEBUG|INFO|WARN(?:ING)?|ERROR|CRITICAL|FATAL|EXCEPTION)\b", re.I)
_CONTROLS = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029\ud800-\udfff]+")
CLIENT_REPORT_LIMIT = 30
_client_reports = deque()
_client_lock = threading.Lock()


def _inventory(*, history=False):
    files = {key: [] for key in SOURCE_NAMES}
    # Unity's LocalLow and the shared voice runtime can belong to other profiles.
    # Even explicit history covers only the active data directory.
    try:
        if LOGS_DIR.resolve() != LOGS_DIR or not LOGS_DIR.is_dir():
            return files
        paths = list(LOGS_DIR.iterdir())
    except OSError:
        return files
    for path in paths:
        source = next((s for s, pattern in _FILES.items() if pattern.fullmatch(path.name)), None)
        if source is None:
            continue
        try:
            info = path.lstat()
        except OSError:
            continue
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            continue
        offset = 0 if history else _START_SIZES.get((info.st_dev, info.st_ino), 0)
        if info.st_size < offset:  # Writer truncated its log.
            offset = 0
        if info.st_size > offset:
            files[source].append((path, info, offset))
    return files


def _start_sizes():
    # Rotation renames files. Match the file identity, not its original pathname.
    return {(info.st_dev, info.st_ino): info.st_size
            for files in _inventory(history=True).values() for _, info, _ in files}


RUN_STARTED_AT = datetime.now(timezone.utc).isoformat(timespec="seconds")
_START_SIZES = _start_sizes()


def _tails(files):
    remaining = _SOURCE_BYTES
    newest = heapq.nlargest(_MAX_FILES, files, key=lambda item: (item[1].st_mtime_ns, item[0].name))
    for path, info, offset in newest:
        if not remaining:
            break
        try:
            with path.open("rb") as stream:
                opened = os.fstat(stream.fileno())
                if not os.path.samestat(info, opened) or opened.st_nlink != 1:
                    continue  # Rotated or replaced since discovery.
                size = min(opened.st_size - offset, _FILE_BYTES, remaining)
                if size <= 0:
                    continue
                stream.seek(offset)
                if b"\x00" in stream.read(256):
                    continue
                stream.seek(opened.st_size - size)
                raw = stream.read(size)
            remaining -= len(raw)
            if b"\x00" in raw:
                continue
            if opened.st_size - offset > size:
                raw = raw.partition(b"\n")[2]  # Never expose a credential cut in half.
            decoded = raw.decode("utf-8", errors="replace")
            if _FILES["voice_cosyvoice"].fullmatch(path.name) or _FILES["voice_gsv"].fullmatch(path.name):
                after_transcript = opened.st_size > size
                safe_lines = []
                for line in decoded.splitlines(keepends=True):
                    safe, after_transcript = redact_output_line(line, after_transcript)
                    safe_lines.append(safe)
                yield info.st_mtime, "".join(safe_lines)
            else:
                yield info.st_mtime, redact_text(decoded)
        except OSError:
            continue


def _level(value):
    return {"WARN": "WARNING", "FATAL": "CRITICAL", "EXCEPTION": "ERROR"}.get(value.upper(), value.upper())


def _iso(timestamp):
    return datetime.fromtimestamp(timestamp, timezone.utc).isoformat(timespec="seconds")


def _rows(source, files):
    for modified, tail in _tails(files):
        stamp = modified
        level = "INFO"
        rows = []
        for line in tail.splitlines():
            if not line.strip():
                continue
            match = _PREFIX.match(line)
            if match:
                level = _level(match["level"])
                stamp = modified
                if match["stamp"]:
                    try:
                        stamp = datetime.fromisoformat(match["stamp"]).timestamp()
                    except (ValueError, OSError, OverflowError):
                        pass
            elif not line[:1].isspace():
                level = "INFO"
            rows.append((stamp, {"source": source, "timestamp": _iso(stamp), "level": level,
                                 "message": _CONTROLS.sub(" ", line)[:4096]}))
        yield from reversed(rows)


def list_log_sources(*, history=False):
    sources = []
    for source, files in _inventory(history=history).items():
        sources.append({"id": source, "name": SOURCE_NAMES[source], "exists": bool(files),
                        "file_count": len(files), "total_bytes": sum(s.st_size - offset for _, s, offset in files),
                        "last_updated": _iso(max(s.st_mtime for _, s, _ in files)) if files else None,
                        "recent_errors": sum(1 for _, row in _rows(source, files)
                                             if _LEVELS[row["level"]] >= logging.ERROR)})
    return sources


def query_log_entries(source="all", level="INFO", keyword="", limit=200, offset=0, *, history=False):
    level = _level(level)
    if source != "all" and source not in SOURCE_NAMES:
        raise ValueError("未知日志来源")
    if level not in _LEVELS or not 1 <= limit <= 500 or not 0 <= offset <= 5000:
        raise ValueError("无效的日志筛选范围")
    needle = keyword.casefold()
    candidates = ((stamp, row) for key, files in _inventory(history=history).items() if source in ("all", key)
                  for stamp, row in _rows(key, files)
                  if _LEVELS[row["level"]] >= _LEVELS[level] and needle in row["message"].casefold())
    page = heapq.nlargest(offset + limit, candidates, key=lambda item: item[0])
    return [row for _, row in page[offset:]]


def read_log_entries(source="all", level="INFO", query="", limit=200):
    return query_log_entries(source, level, query, limit)


class ClientRateLimit(ValueError):
    pass


def append_client_log(entry):
    if not isinstance(entry, dict) or entry.keys() - {"level", "module", "message", "detail", "stack"}:
        raise ValueError("日志字段无效")
    if any(not isinstance(value, str) for value in entry.values()) or not entry.get("message", "").strip():
        raise ValueError("日志内容应为非空文本")
    level = _level(entry.get("level", "ERROR"))
    if level not in _LEVELS:
        raise ValueError("日志级别无效")
    with _client_lock:
        now = time.monotonic()
        while _client_reports and _client_reports[0] <= now - 60:
            _client_reports.popleft()
        if len(_client_reports) >= CLIENT_REPORT_LIMIT:
            raise ClientRateLimit("上报过于频繁")
        _client_reports.append(now)

    def clean(value, limit):
        return redact_text(_CONTROLS.sub(" ", value))[:limit]

    detail = " ".join(entry[k] for k in ("detail", "stack") if entry.get(k))
    if not client_logger.handlers:
        setup_logging()
    client_logger.log(_LEVELS[level], "[%s] %s %s", clean(entry.get("module", "frontend"), 64),
                      clean(entry["message"], 1024), clean(detail, 3072))


def _number(value):
    if type(value) in (int, float) and 0 <= value <= 65535:
        return value
    return None


def service_summary(app=None):
    state = getattr(app, "state", None)
    stage = getattr(state, "unity_stage", None)
    stats = stage.stats() if stage else {}
    rt = getattr(state, "rt", None)
    voice = "stopped"
    if getattr(rt, "tts_loading", False):
        voice = "loading"
    elif getattr(rt, "tts_ready", False):
        voice = "ready"
    elif getattr(rt, "tts_error", ""):
        voice = "error"
    running = bool(stats.get("running"))
    quality = stats.get("quality_preset")
    return {"backend": "ready", "voice": voice,
            "desktop": "detected" if (LOGS_DIR.parent / "desktop_wake.json").is_file() else "inactive",
            "stage": {"status": "ready" if running and stats.get("ready") else "starting" if running else "stopped",
                      "fps": _number(stats.get("player_stats", {}).get("fps")) if running else None,
                      "quality_preset": quality if quality in ("hd60", "eco30", "uhd2k") else None,
                      **{k: _number(stats.get("viewport", {}).get(k)) for k in ("width", "height")}}}


def _display():
    if os.name == "nt":
        try:
            user32 = ctypes.windll.user32
            return {"width": user32.GetSystemMetrics(0), "height": user32.GetSystemMetrics(1),
                    "dpi": user32.GetDpiForSystem()}
        except (AttributeError, OSError):
            pass
    return {"width": None, "height": None, "dpi": None}


def build_diagnostics_zip(app=None, *, history=False) -> bytes:
    try:
        frontend_version = json.loads((APP_ROOT / "frontend/package.json").read_text(encoding="utf-8"))["version"]
    except (OSError, ValueError, KeyError):
        frontend_version = None
    summary = {"os": platform.system() + " " + platform.release(), "python_version": platform.python_version(),
               "logs_since": "profile_history" if history else RUN_STARTED_AT,
               "app_version": getattr(app, "version", None), "services": service_summary(app), "display": _display(),
               "frontend_version": frontend_version if re.fullmatch(r"\d+\.\d+\.\d+", str(frontend_version)) else None}
    safe_summary = redact_text(json.dumps(summary, ensure_ascii=False, indent=2))
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
        for source, files in _inventory(history=history).items():
            tails = [tail for _, tail in _tails(files) if tail]
            if tails:
                content = "\n".join(reversed(tails)).encode("utf-8")
                if len(content) > _SOURCE_BYTES:
                    content = content[-_SOURCE_BYTES:].partition(b"\n")[2]
                archive.writestr(f"logs/{source}.log", content)
        for name in ("diagnostics_summary.json", "environment_summary.json"):
            archive.writestr(name, safe_summary)
    return output.getvalue()


build_diagnostic_zip = build_diagnostics_zip
