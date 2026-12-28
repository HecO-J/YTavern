"""File-backed per-character BGM playlist with zero-copy songbook track references."""
from __future__ import annotations

import io
import json
import shutil
import threading
import uuid
from collections import Counter
from contextlib import contextmanager
from pathlib import Path, PureWindowsPath
from typing import BinaryIO, Literal

import soundfile as sf

from backend.core.paths import character_bgm_dir

MAX_AUDIO_BYTES = 80 * 1024 * 1024
MEDIA_TYPES = {".mp3": "audio/mpeg", ".wav": "audio/wav", ".flac": "audio/flac", ".ogg": "audio/ogg"}
_lock = threading.RLock()
_readers: Counter[Path] = Counter()
_pending_delete: set[Path] = set()


def _normalize_track(raw: dict) -> dict:
    track = dict(raw)
    track.setdefault("source", "upload")
    if track["source"] == "song":
        track.setdefault("song_id", "")
        track.setdefault("song_track", "instrumental")
        track.setdefault("filename", "")
    return track


def list_tracks(bgm_dir: Path) -> list[dict]:
    with _lock:
        manifest = bgm_dir / "manifest.json"
        if not manifest.exists():
            return []
        return [_normalize_track(item) for item in json.loads(manifest.read_text(encoding="utf-8"))["tracks"]]


def _save(bgm_dir: Path, tracks: list[dict]) -> None:
    bgm_dir.mkdir(parents=True, exist_ok=True)
    manifest = bgm_dir / "manifest.json"
    temp = bgm_dir / "manifest.json.tmp"
    try:
        temp.write_text(json.dumps({"tracks": tracks}, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        temp.replace(manifest)
    finally:
        temp.unlink(missing_ok=True)


def audio_duration(source: BinaryIO, extension: str) -> float:
    header = source.read(12)
    valid = {
        ".wav": header.startswith(b"RIFF") and header[8:12] == b"WAVE",
        ".ogg": header.startswith(b"OggS"),
        ".flac": header.startswith(b"fLaC"),
        ".mp3": header.startswith(b"ID3") or (len(header) >= 2 and header[0] == 0xff and header[1] & 0xe0 == 0xe0),
    }
    if not valid.get(extension):
        raise ValueError("请选择有效的 MP3、WAV、FLAC 或 OGG 音频文件")
    source.seek(0)
    try:
        with sf.SoundFile(source) as audio:
            if audio.frames <= 0 or not audio.buffer_read(1, dtype="int16"):
                raise ValueError("这首音乐没有可播放的内容")
            duration = audio.frames / audio.samplerate
    except sf.SoundFileError as exc:
        raise ValueError("无法读取这首音乐，请检查文件是否完整") from exc
    source.seek(0)
    return duration


def add_track(bgm_dir: Path, filename: str, raw: bytes | BinaryIO, title: str = "", mood_tag: str = "") -> dict:
    name = PureWindowsPath(filename)
    extension = name.suffix.lower()
    source = io.BytesIO(raw) if isinstance(raw, bytes) else raw
    if source.seek(0, io.SEEK_END) > MAX_AUDIO_BYTES:
        raise ValueError("每首音乐最大为 80 MB")
    source.seek(0)
    duration = audio_duration(source, extension)
    track_id = uuid.uuid4().hex
    track = {
        "id": track_id,
        "title": title.strip() or name.stem,
        "filename": track_id + extension,
        "mood_tag": mood_tag.strip(),
        "duration_s": duration,
        "source": "upload",
    }
    bgm_dir.mkdir(parents=True, exist_ok=True)
    path = bgm_dir / track["filename"]
    output = path.open("xb")
    try:
        with output:
            shutil.copyfileobj(source, output)
        with _lock:
            _save(bgm_dir, [*list_tracks(bgm_dir), track])
    except Exception:
        path.unlink(missing_ok=True)
        raise
    return track


def add_song_track(
    character_id: str,
    song_id: str,
    track: Literal["instrumental", "full"],
    *,
    mood_tag: str = "",
) -> tuple[dict, bool]:
    if track not in ("instrumental", "full"):
        raise ValueError("只能将纯伴奏或原曲加入背景音乐")
    from backend.services import song_store

    bgm_dir = character_bgm_dir(character_id)
    with _lock:
        # Serialize validation and insertion with remove_song_references.
        song = song_store.get_song(character_id, song_id)
        song_store.resolve_audio_path(character_id, song_id, track)
        tracks = list_tracks(bgm_dir)
        for existing in tracks:
            if existing.get("source") == "song" and existing.get("song_id") == song_id and existing.get("song_track") == track:
                return existing, False
        suffix_label = "（伴奏）" if track == "instrumental" else "（原曲）"
        default_mood = "伴奏" if track == "instrumental" else "原曲"
        duration = float(song.get("instrumental_duration_s") or song["duration_s"]) if track == "instrumental" else float(song["duration_s"])
        entry = {
            "id": uuid.uuid4().hex,
            "title": f"{song['title']}{suffix_label}",
            "filename": "",
            "mood_tag": mood_tag.strip() or default_mood,
            "duration_s": duration,
            "source": "song",
            "song_id": song_id,
            "song_track": track,
        }
        _save(bgm_dir, [*tracks, entry])
        return entry, True


def remove_song_references(character_id: str, song_id: str, track: str | None = None) -> list[str]:
    bgm_dir = character_bgm_dir(character_id)
    with _lock:
        tracks = list_tracks(bgm_dir)
        if not tracks:
            return []
        removed: list[str] = []
        kept: list[dict] = []
        for item in tracks:
            is_match = (
                item.get("source") == "song"
                and item.get("song_id") == song_id
                and (track is None or item.get("song_track") == track)
            )
            if is_match:
                removed.append(item["id"])
            else:
                kept.append(item)
        if removed:
            _save(bgm_dir, kept)
        return removed


def _find(tracks: list[dict], track_id: str) -> dict:
    for track in tracks:
        if track["id"] == track_id:
            return track
    raise FileNotFoundError("找不到这首音乐")


def update_track(bgm_dir: Path, track_id: str, *, title: str | None = None,
                 mood_tag: str | None = None, position: int | None = None) -> dict:
    with _lock:
        tracks = list_tracks(bgm_dir)
        track = _find(tracks, track_id)
        if title is not None:
            if not title.strip():
                raise ValueError("曲名不能为空")
            track["title"] = title.strip()
        if mood_tag is not None:
            track["mood_tag"] = mood_tag.strip()
        if position is not None:
            if not 0 <= position < len(tracks):
                raise ValueError("歌单顺序已变化，请刷新后重试")
            tracks.remove(track)
            tracks.insert(position, track)
        _save(bgm_dir, tracks)
        return track


def _audio_path(bgm_dir: Path, track: dict) -> Path:
    filename = track["filename"]
    extension = Path(filename).suffix
    track_id = track["id"]
    if (len(track_id) != 32 or any(c not in "0123456789abcdef" for c in track_id)
            or extension not in MEDIA_TYPES or filename != track_id + extension):
        raise ValueError("歌单中的文件名无效")
    path = bgm_dir / filename
    if path.is_symlink():
        raise ValueError("歌单中的文件路径无效")
    return path


def resolve_track_audio_path(bgm_dir: Path, track_id: str, *, character_id: str = "") -> Path:
    with _lock:
        track = _find(list_tracks(bgm_dir), track_id)
        if track.get("source") == "song":
            from backend.services import song_store
            cid = character_id or bgm_dir.parent.name
            return song_store.resolve_audio_path(cid, track["song_id"], track["song_track"])
        path = _audio_path(bgm_dir, track)
        if not path.is_file():
            raise FileNotFoundError("找不到音乐文件")
        return path


@contextmanager
def open_track_for_stream(bgm_dir: Path, track_id: str, *, character_id: str = ""):
    # Windows holds the file open until FileResponse finishes its range request.
    with _lock:
        track = _find(list_tracks(bgm_dir), track_id)
    if track.get("source") == "song":
        from backend.services import song_store
        cid = character_id or bgm_dir.parent.name
        with song_store.stream_audio(cid, track["song_id"], track["song_track"]) as path:
            yield path
        return
    with _lock:
        path = _audio_path(bgm_dir, track)
        if not path.is_file():
            raise FileNotFoundError("找不到音乐文件")
        _readers[path] += 1
    try:
        yield path
    finally:
        with _lock:
            _readers[path] -= 1
            if not _readers[path]:
                del _readers[path]
                if path in _pending_delete:
                    path.unlink(missing_ok=True)
                    _pending_delete.remove(path)


def delete_track(bgm_dir: Path, track_id: str) -> bool:
    with _lock:
        tracks = list_tracks(bgm_dir)
        try:
            track = _find(tracks, track_id)
        except FileNotFoundError:
            return False
        if track.get("source") == "song":
            _save(bgm_dir, [item for item in tracks if item != track])
            return True
        path = _audio_path(bgm_dir, track)
        _save(bgm_dir, [item for item in tracks if item != track])
        if _readers[path]:
            _pending_delete.add(path)
        else:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                _save(bgm_dir, tracks)
                raise
        return True
