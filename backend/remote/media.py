# -*- coding: utf-8 -*-
"""On-demand cached audio transcoding for low-bandwidth remote mobile playback."""
from __future__ import annotations

import hashlib
import logging
import os
import re
import shutil
import subprocess
import threading
import uuid
import weakref
from collections import Counter
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Optional

from backend.core import paths

LOGGER = logging.getLogger("ytavern.remote.media")

_TRANSCODE_EXTS = frozenset({".flac", ".wav"})
_TRANSCODE_MIN_BYTES = 8 * 1024 * 1024
_MAX_CACHE_FILES = 60
_MAX_CACHE_BYTES = 400 * 1024 * 1024

_LOCKS_GUARD = threading.Lock()
_KEY_LOCKS = weakref.WeakValueDictionary()
_CACHE_GUARD = threading.Lock()
_READERS: Counter[Path] = Counter()


def _find_ffmpeg() -> Optional[Path]:
    candidates = [
        paths.APP_ROOT / ".runtime" / "songs" / "bin" / "ffmpeg.exe",
        paths.APP_ROOT / ".runtime" / "stage" / "ffmpeg-win-x86_64-v7.1.exe",
    ]
    for cand in candidates:
        if cand.is_file():
            return cand
    found = shutil.which("ffmpeg")
    return Path(found) if found else None


def _get_key_lock(key: str) -> threading.Lock:
    with _LOCKS_GUARD:
        lock = _KEY_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _KEY_LOCKS[key] = lock
        return lock


def _prune_cache(cache_dir: Path, newest: Path | None = None) -> None:
    """Called under _CACHE_GUARD. Never include in-progress *.tmp.mp3 files."""
    entries = []
    try:
        for path in cache_dir.iterdir():
            if re.fullmatch(r"[0-9a-f]{24}\.mp3", path.name) and not path.is_symlink():
                with suppress(OSError):
                    stat = path.stat()
                    entries.append((stat.st_mtime_ns, stat.st_size, path))
    except OSError:
        return
    count = len(entries)
    total_bytes = sum(size for _, size, _ in entries)
    for _, size, victim in sorted(entries):
        if count <= _MAX_CACHE_FILES and total_bytes <= _MAX_CACHE_BYTES:
            break
        if victim == newest or _READERS[victim]:
            continue
        with suppress(OSError):
            victim.unlink(missing_ok=True)
            count -= 1
            total_bytes -= size


@contextmanager
def audio_for_stream(source_path: Path, *, remote: bool):
    """Keep the converted file alive through FileResponse's last read."""
    served = transcode_for_remote_audio(source_path, _pin=True) if remote else source_path
    try:
        yield served
    finally:
        if served != source_path:
            with _CACHE_GUARD:
                _READERS[served] -= 1
                if not _READERS[served]:
                    del _READERS[served]
                    _prune_cache(served.parent)


def transcode_for_remote_audio(source_path: Path, *, _pin: bool = False) -> Path:
    """Return a cached 160 kbps MP3 for lossless/oversized audio when served remotely.

    Small compressed files (.mp3/.ogg <= 8 MB) pass through unchanged. If ffmpeg is
    unavailable or transcoding fails, falls back gracefully to source_path.
    Only audio_for_stream requests a pin. Reserve its reader under the same lock
    as the lookup or publication, before a concurrent eviction can run.
    """
    try:
        st = source_path.stat()
    except OSError:
        return source_path

    ext = source_path.suffix.lower()
    if ext not in _TRANSCODE_EXTS and st.st_size <= _TRANSCODE_MIN_BYTES:
        return source_path

    ffmpeg = _find_ffmpeg()
    if ffmpeg is None:
        return source_path

    raw_key = f"{source_path.resolve()}|{st.st_size}|{st.st_mtime_ns}|mp3-160k"
    cache_key = hashlib.sha256(raw_key.encode("utf-8")).hexdigest()[:24]
    cache_dir = paths.USER_DATA_DIR / ".cache" / "remote_audio"
    cache_path = cache_dir / f"{cache_key}.mp3"

    lock = _get_key_lock(cache_key)
    with lock:
        with _CACHE_GUARD, suppress(OSError):
            if cache_path.is_file() and cache_path.stat().st_size > 0:
                with suppress(OSError):
                    os.utime(cache_path, None)
                if _pin:
                    _READERS[cache_path] += 1
                return cache_path
        tmp_path = cache_dir / f"{cache_key}.{uuid.uuid4().hex[:8]}.tmp.mp3"
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
        try:
            cache_dir.mkdir(parents=True, exist_ok=True)
            res = subprocess.run(
                [
                    str(ffmpeg),
                    "-y",
                    "-v",
                    "error",
                    "-i",
                    str(source_path),
                    "-vn",
                    "-c:a",
                    "libmp3lame",
                    "-b:a",
                    "160k",
                    "-ac",
                    "2",
                    "-ar",
                    "44100",
                    str(tmp_path),
                ],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                timeout=45,
                creationflags=creationflags,
            )
            if res.returncode == 0 and tmp_path.is_file() and tmp_path.stat().st_size > 0:
                if tmp_path.stat().st_size > _MAX_CACHE_BYTES:
                    return source_path
                with _CACHE_GUARD:
                    tmp_path.replace(cache_path)
                    _prune_cache(cache_dir, cache_path)
                    if _pin:
                        _READERS[cache_path] += 1
                return cache_path
            LOGGER.warning("远程音频转码失败，回退原文件 (%s): rc=%s", source_path.name, res.returncode)
        except Exception as exc:
            LOGGER.warning("远程音频转码异常，回退原文件 (%s): %s", source_path.name, exc)
        finally:
            with suppress(OSError):
                tmp_path.unlink(missing_ok=True)
        return source_path
