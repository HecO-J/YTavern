"""Safe song paths, audio validation and rollback of unpublished track edits."""
from __future__ import annotations

import hashlib
import re
import shutil
from contextlib import ExitStack, contextmanager
from pathlib import Path, PureWindowsPath
from typing import Callable
from uuid import uuid4

import numpy as np
import soundfile as sf

from backend.core.paths import character_songs_dir
from backend.services import song_phrases
from backend.services.bgm_store import MEDIA_TYPES, MAX_AUDIO_BYTES, audio_duration

_readers: dict[Path, int] = {}
_retired: dict[Path, tuple[int, int, int]] = {}


def _identity(path: Path) -> tuple[int, int, int]:
    stat = path.stat()
    # A reader may finish removing a child before its retired parent is removed.
    return (stat.st_ino, 0, 0) if path.is_dir() else (stat.st_ino, stat.st_mtime_ns, stat.st_size)


def pending_retirement(path: Path) -> bool:
    return path in _retired


def cancel_retirement(path: Path, rollback: ExitStack | None = None) -> None:
    """The caller publishes under the store lock and may still roll back its manifest."""
    identity = _retired.pop(path, None)
    if identity is not None and rollback is not None:
        rollback.callback(_retired.__setitem__, path, identity)


def _child(folder: Path, name: str) -> Path:
    if not name or name in (".", "..") or PureWindowsPath(name).name != name or ":" in name:
        raise ValueError("歌库中的文件名无效")
    path = folder / name
    if path.resolve() != path or (path.is_file() and path.stat().st_nlink > 1):
        raise ValueError("歌库文件不能使用链接")
    return path


def _folder(character: str, song: str) -> Path:
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,96}", song) or PureWindowsPath(song).is_reserved():
        raise ValueError("曲目编号无效")
    return _child(character_songs_dir(character), song)


def compute_stream_sha256(file) -> str:
    pos = file.tell()
    file.seek(0)
    digest = hashlib.sha256()
    while True:
        chunk = file.read(1024 * 1024)
        if not chunk:
            break
        digest.update(chunk)
    file.seek(pos)
    return digest.hexdigest()


def detect_vocal_highlight(audio_path: Path, target_s: float = 20.0) -> tuple[float, float]:
    """Legacy window for full mixes and vocal tracks with no usable phrase boundaries."""
    with sf.SoundFile(audio_path) as audio:
        duration = audio.frames / audio.samplerate
        length = min(duration, max(15.0, min(25.0, target_s)))
        if duration <= length:
            return 0.0, duration
        hop = max(1, audio.samplerate // 4)
        energies = [float(np.square(block).mean())
                    for block in audio.blocks(blocksize=hop, dtype="float32", always_2d=True)]
        span = min(len(energies), max(1, round(length * audio.samplerate / hop)))
        prefix = np.cumsum([0.0, *energies])
        start = min(duration - length, np.argmax(prefix[span:] - prefix[:-span]) * hop / audio.samplerate)
        return float(start), float(start + length)


def _copy_audio(folder, stem, filename, file, *, generated=False):
    suffix = PureWindowsPath(filename).suffix.lower()
    if not generated and file.seek(0, 2) > MAX_AUDIO_BYTES:
        raise ValueError("每首音乐最大为 80 MB")
    file.seek(0)
    duration = audio_duration(file, suffix)
    output = _child(folder, stem + suffix)
    # A removed track may still be playing. Its reader owns the old path
    # until it releases the file, including the pending cleanup of that path.
    if output in _retired or output.exists():
        output = _child(folder, f"{stem}-{uuid4().hex}{suffix}")
    dest = output.open("xb")
    try:
        with dest:
            shutil.copyfileobj(file, dest)
    except BaseException:
        output.unlink(missing_ok=True)
        raise
    return output, duration


@contextmanager
def import_mix(character: str, song: str, filename: str, file, kind: str, target_s: float):
    """Remove the entire new folder if analysis or manifest publication fails."""
    folder = _folder(character, song)
    folder.mkdir(parents=True, exist_ok=False)
    try:
        digest = compute_stream_sha256(file)
        path, duration = _copy_audio(folder, "full", filename, file)
        start, end = (0, duration) if kind == "hum_clip" else detect_vocal_highlight(path, target_s)
        yield digest, path, duration, start, end
    except BaseException:
        shutil.rmtree(folder)
        raise


def resolve_track(folder: Path, track: str, entry: dict) -> Path:
    if track == "vocal_raw":
        name = entry.get("vocal_raw_backup") or entry.get("vocal_audio") or ""
    elif track in ("full", "vocal", "instrumental"):
        name = entry[track + "_audio"]
    else:
        raise ValueError("音轨类型无效")
    if not name:
        raise FileNotFoundError("此音轨尚未导入")
    path = _child(folder, name)
    if path.suffix.lower() not in MEDIA_TYPES or not path.is_file():
        raise FileNotFoundError("找不到该音轨")
    return path


def _remove(path):
    if path.is_dir():
        shutil.rmtree(path)
    else:
        path.unlink(missing_ok=True)


def remove_track(folder: Path, item: dict, track: str) -> list[Path]:
    if track == "instrumental":
        name = item.get("instrumental_audio")
        paths = [_child(folder, name)] if name else []
        item.update(instrumental_audio="", instrumental_duration_s=0.0)
        return paths
    paths = [_child(folder, item[key]) for key in ("vocal_audio", "vocal_raw_backup", "mouth_cache") if item.get(key)]
    item.update(
        vocal_audio="",
        vocal_revision="",
        vocal_source="none",
        vocal_offset_ms=0,
        vocal_dereverbed=False,
        vocal_raw_backup="",
        vocal_status="none",
        mouth_cache="",
        mouth_cache_sig="",
    )
    item.pop("vocal_duration_s", None)
    for key in ("vocal_phrases", "vocal_gain_db", "highlight_candidates"):
        item.pop(key, None)
    return paths


class TrackEdit:
    """Stage new files under unique names. Only the manifest makes them visible."""

    def __init__(self, folder: Path, item: dict, rollback: ExitStack):
        self.folder = folder
        self.item = item
        self.rollback = rollback
        self.obsolete: list[str] = []

    def _copy(self, stem: str, filename: str, file, generated: bool) -> tuple[Path, float]:
        path, duration = _copy_audio(self.folder, stem, filename, file, generated=generated)
        self.rollback.callback(path.unlink, missing_ok=True)
        return path, duration

    def _set_vocal(self, name: str, duration: float, *, backup: str = "") -> None:
        self.item.update(
            vocal_audio=name,
            vocal_revision=uuid4().hex,
            vocal_duration_s=duration,
            vocal_dereverbed=bool(backup),
            vocal_raw_backup=backup,
            mouth_cache_sig="",
        )

    def replace_vocal(self, filename: str, file, *, generated: bool, trim_highlight: bool = False) -> None:
        item = self.item
        old = item["vocal_audio"]
        stem = "vocals-" + uuid4().hex if old else "vocals"
        path, duration = self._copy(stem, filename, file, generated)
        if item.get("highlight_manual") and item["highlight_end_s"] > duration:
            if not trim_highlight:
                raise ValueError("人声轨短于已选清唱片段，请先调整选段")
            item["highlight_end_s"] = duration
            item["highlight_start_s"] = min(item["highlight_start_s"], max(0.0, duration - 1.0))
        self.obsolete.extend((old, item.get("vocal_raw_backup", "")))
        self._set_vocal(path.name, duration)
        item.update(
            vocal_status="ready",
            vocal_source="separated" if generated else "manual",
            vocal_offset_ms=0 if generated else int(item.get("vocal_offset_ms", 0)),
        )

    def replace_instrumental(self, filename: str, file, model: str) -> None:
        old = self.item.get("instrumental_audio", "")
        stem = "instrumental-" + uuid4().hex if old else "instrumental"
        path, duration = self._copy(stem, filename, file, True)
        self.obsolete.append(old)
        self.item.update(instrumental_audio=path.name, instrumental_duration_s=duration, separator_model=model)

    def install_dry(self, filename: str, file) -> None:
        path, duration = self._copy("vocals-dry-" + uuid4().hex, filename, file, True)
        old = self.item["vocal_audio"]
        # Repeated de-reverb must preserve the very first raw vocal.
        backup = self.item.get("vocal_raw_backup") or old
        if old != backup:
            self.obsolete.append(old)
        self._set_vocal(path.name, duration, backup=backup)

    def restore_raw(self) -> None:
        item, folder = self.item, self.folder
        backup_name = item.get("vocal_raw_backup", "")
        if not backup_name:
            raise FileNotFoundError("没有可还原的去混响前人声备份")
        backup_path = _child(folder, backup_name)
        if not backup_path.is_file():
            raise FileNotFoundError("去混响前的人声备份文件已丢失")
        old_dry = item.get("vocal_audio", "")
        self._set_vocal(backup_name, sf.info(backup_path).duration)
        if old_dry != backup_name:
            self.obsolete.append(old_dry)


@contextmanager
def edit_tracks(folder: Path, item: dict, retire: Callable[[Path], None]):
    """Caller holds the store lock and saves its manifest before leaving the block."""
    with ExitStack() as rollback:
        edit = TrackEdit(folder, item, rollback)
        yield edit
        rollback.pop_all()
    for name in dict.fromkeys(edit.obsolete):
        if name:
            retire(_child(folder, name))


def retire(path: Path, remove: Callable[[Path], None]) -> None:
    # On Windows the browser or antivirus may briefly hold the file open.
    try:
        identity = _identity(path)
    except FileNotFoundError:
        _retired.pop(path, None)
        return
    except OSError:
        # Never schedule blind deletion of an unidentified file.
        return
    if _retired.setdefault(path, identity) != identity:
        _retired.pop(path)
        return
    if any(reader == path or path in reader.parents for reader in _readers):
        return
    try:
        remove(path)
    except OSError:
        return
    _retired.pop(path, None)


def acquire_reader(path: Path) -> None:
    _readers[path] = _readers.get(path, 0) + 1


def release_reader(path: Path, remove: Callable[[Path], None]) -> None:
    _readers[path] -= 1
    if not _readers[path]:
        del _readers[path]
    for pending in tuple(_retired):
        retire(pending, remove)


def update_timing(item: dict, changes: dict, old_offset: int) -> bool:
    """Validate manual timing edits and report whether highlights need recalculation."""
    refresh = False
    if "vocal_offset_ms" in changes:
        raw_offset = changes["vocal_offset_ms"]
        if isinstance(raw_offset, bool) or not isinstance(raw_offset, (int, float)):
            raise ValueError("人声偏移必须为整数毫秒")
        offset_ms = int(round(raw_offset))
        if not -2000 <= offset_ms <= 2000:
            raise ValueError("人声偏移应在 -2000 到 2000 毫秒之间")
        if offset_ms != old_offset:
            item["vocal_offset_ms"] = offset_ms
            item["mouth_cache_sig"] = ""
            refresh = True
    if "highlight_start_s" in changes or "highlight_end_s" in changes:
        start = changes.get("highlight_start_s", item["highlight_start_s"])
        end = changes.get("highlight_end_s", item["highlight_end_s"])
        if not 0 <= start < end <= item.get("vocal_duration_s", item["duration_s"]):
            raise ValueError("清唱片段的起止时间应在音轨时长内")
        item.update(highlight_start_s=start, highlight_end_s=end, highlight_manual=True)
    return refresh


def refresh_highlights(item: dict, song_lines: Callable[[dict], list[dict]], *,
                       analyze: bool = False, target_s: float | None = None):
    if item["kind"] != "song" or not item.get("vocal_audio"):
        return
    path = _child(_folder(item["character_id"], item["id"]), item["vocal_audio"])
    if analyze or "vocal_phrases" not in item:
        phrases, gain = song_phrases.analyze_vocal(path)
        item["vocal_phrases"] = phrases
        item.pop("vocal_gain_db", None)
        if gain is not None:
            item["vocal_gain_db"] = gain
    target = item["highlight_target_s"] = target_s or item.get("highlight_target_s", 20)
    options = song_phrases.candidates(song_lines(item), target)
    if not options:
        options = song_phrases.candidates(song_phrases.phrases(item), target)
    if not options:
        start, end = detect_vocal_highlight(path, target)
        options = [dict(start_s=start, end_s=end, label="音量选段")]
    item["highlight_candidates"] = options
    if not item.get("highlight_manual"):
        item.update(highlight_start_s=options[0]["start_s"], highlight_end_s=options[0]["end_s"])
