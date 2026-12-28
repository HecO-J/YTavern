"""Character-local song metadata, three-track audio and synchronized lyrics."""
from __future__ import annotations

import hashlib
import json
import re
import shutil
import tempfile
import threading
from contextlib import ExitStack, contextmanager
from pathlib import Path, PureWindowsPath
from typing import Literal, NamedTuple, Sequence
from uuid import uuid4

import numpy as np
import soundfile as sf

from backend.core.paths import character_songs_dir
from backend.services import song_audio_files as _audio, song_lyrics as _lyrics, song_phrases
from backend.services.bgm_store import MEDIA_TYPES, MAX_AUDIO_BYTES, audio_duration

# Preserve the original song_store imports used by routes, playback and offline tools.
from backend.services.song_audio_files import (
    _child, _copy_audio, _folder, _readers, _remove, _retired,
    compute_stream_sha256, detect_vocal_highlight,
)
from backend.services.song_lyrics import (
    _LYRICS_PLAIN_FILE, clean_song_title, detect_lyrics_mode, extract_alignment_lines,
    format_enhanced_lrc, is_credit_line, parse_lrc, pick_song_segment, relay_segment, song_lines,
)

_lock = threading.RLock()
# Jobs live only in this process. An explicit edit supersedes all pending work
# for that song, including the alignment chained after transcription.
_lyrics_revisions: dict[tuple[str, str], object] = {}
_audio_revisions: dict[tuple[str, str], object] = {}


def lyrics_revision(character: str, song: str) -> object:
    with _lock:
        return _lyrics_revisions.setdefault((character, song), object())


def audio_revision(character: str, song: str) -> object:
    with _lock:
        return _audio_revisions.setdefault((character, song), object())


def _invalidate_audio_jobs(character: str, song: str) -> None:
    _audio_revisions.pop((character, song), None)
    _lyrics_revisions.pop((character, song), None)


def _normalize_entry(raw: dict) -> dict:
    item = dict(raw)
    item.setdefault("source_stem", "")
    item.setdefault("audio_sha256", "")
    item.setdefault("vocal_audio", "")
    item.setdefault("vocal_source", "separated" if item["vocal_audio"] else "none")
    item.setdefault("vocal_offset_ms", 0)
    item.setdefault("vocal_dereverbed", False)
    item.setdefault("vocal_raw_backup", "")
    item.setdefault("instrumental_audio", "")
    item.setdefault("instrumental_duration_s", 0.0)
    item.setdefault("separator_model", "")
    item.setdefault("lrc_file", "")
    item.setdefault("lyrics_mode", "line" if item["lrc_file"] else "none")
    item.setdefault("lyrics_source", "imported" if item["lrc_file"] else "none")
    item.setdefault("mouth_cache", "")
    item.setdefault("mouth_cache_sig", "")
    return item


def _has_plain_draft(character: str, song: str) -> bool:
    path = _child(_folder(character, song), _LYRICS_PLAIN_FILE)
    return path.is_file() and not _audio.pending_retirement(path)


def list_songs(character_id: str, *, include_drafts: bool = False) -> list[dict]:
    with _lock:
        manifest = _child(character_songs_dir(character_id), "manifest.json")
        if not manifest.exists():
            return []
        songs = [_normalize_entry(row) for row in json.loads(manifest.read_text(encoding="utf-8"))["songs"]]
        if include_drafts:
            for item in songs:
                item["plain_draft"] = _has_plain_draft(character_id, item["id"])
        return songs


def _save(character: str, songs: list[dict]):
    manifest = _child(character_songs_dir(character), "manifest.json")
    manifest.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=manifest.parent,
                                     suffix=".tmp", delete=False) as stream:
        pending = Path(stream.name)
        try:
            json.dump({"songs": songs}, stream, ensure_ascii=False, indent=2, allow_nan=False)
        except BaseException:
            stream.close()
            pending.unlink(missing_ok=True)
            raise
    try:
        pending.replace(manifest)
    finally:
        pending.unlink(missing_ok=True)


def _find(songs, song):
    for item in songs:
        if item["id"] == song:
            return item
    raise FileNotFoundError("歌库中没有这首歌")


def get_song(character_id: str, song_id: str) -> dict:
    _folder(character_id, song_id)
    return _find(list_songs(character_id), song_id)


class SongJobInput(NamedTuple):
    entry: dict
    audio_revision: object
    lyrics_revision: object


def _job_input(character: str, entry: dict) -> SongJobInput:
    return SongJobInput(entry, audio_revision(character, entry["id"]), lyrics_revision(character, entry["id"]))


def song_job_input(character: str, song: str) -> SongJobInput:
    # Read the media and its revisions together, before checking the worker runtime.
    with _lock:
        return _job_input(character, get_song(character, song))


def batch_job_inputs(character: str, songs: list[str], *, include_drafts: bool = False) -> dict[str, SongJobInput]:
    selected = set(songs)
    with _lock:
        inputs = {}
        for entry in list_songs(character):
            sid = entry["id"]
            if sid in selected:
                if include_drafts:
                    entry["plain_draft"] = _has_plain_draft(character, sid)
                inputs[sid] = _job_input(character, entry)
        return inputs


def find_duplicate_song(character: str, *, audio_sha256: str = "", source_stem: str = "") -> dict | None:
    return _duplicate(list_songs(character), audio_sha256, source_stem)


def _duplicate(songs: list[dict], audio_sha256: str, source_stem: str) -> dict | None:
    norm_stem = source_stem.strip().casefold()
    for item in songs:
        if audio_sha256 and item.get("audio_sha256") == audio_sha256:
            return item
        if norm_stem and item.get("source_stem", "").strip().casefold() == norm_stem:
            return item
    return None


def find_song_for_lrc(character: str, lrc_stem: str, character_names: Sequence[str] = ()) -> dict | None:
    return _lyrics.match_title(list_songs(character), lrc_stem, character_names)


def _refresh_highlights(item: dict, *, analyze: bool = False, target_s: float | None = None):
    _audio.refresh_highlights(item, song_lines, analyze=analyze, target_s=target_s)


class DuplicateSong(ValueError):
    """A competing batch already published this recording or source name."""


def add_song(
    character: str,
    filename,
    file,
    kind="song",
    title="",
    target_s=20.0,
    *,
    source_stem: str = "",
    character_names: Sequence[str] = (),
    deduplicate: bool = False,
):
    if kind not in ("song", "hum_clip"):
        raise ValueError("请选择歌曲或哼唱片段")
    song = uuid4().hex
    with _audio.import_mix(character, song, filename, file, kind, target_s) as mix:
        digest, path, duration, start, end = mix
        raw_stem = source_stem.strip() or PureWindowsPath(filename).stem
        resolved_title = title.strip() or clean_song_title(raw_stem, character_names) or raw_stem
        entry = {
            "id": song,
            "character_id": character,
            "title": resolved_title,
            "source_stem": raw_stem,
            "audio_sha256": digest,
            "kind": kind,
            "aliases": [],
            "duration_s": duration,
            "full_audio": path.name,
            "vocal_audio": "", "vocal_source": "none", "vocal_offset_ms": 0,
            "vocal_dereverbed": False, "vocal_raw_backup": "", "vocal_status": "none",
            "instrumental_audio": "", "instrumental_duration_s": 0.0, "separator_model": "",
            "lrc_file": "", "lyrics_mode": "none", "lyrics_source": "none",
            "mouth_cache": "", "mouth_cache_sig": "",
            "highlight_start_s": start,
            "highlight_end_s": end,
            "allow_spontaneous": True,
        }
        with _lock:
            current = list_songs(character)
            if deduplicate and _duplicate(current, digest, raw_stem) is not None:
                raise DuplicateSong("已导入相同音频或同名曲目")
            _save(character, [*current, entry])
        return entry


def update_song(character, song, changes, *, target_s=None, expected_vocal: tuple[str, int] | None = None):
    with _lock:
        songs = list_songs(character)
        item = _find(songs, song)
        old_offset = int(item.get("vocal_offset_ms") or 0)
        if expected_vocal is not None and expected_vocal != (item.get("vocal_audio"), old_offset):
            return None
        refresh = bool(changes.get("reanalyze_highlight") or changes.get("resume_auto"))
        if refresh:
            if item["kind"] != "song" or not item.get("vocal_audio"):
                raise ValueError("请先导入或提取纯人声")
            if "highlight_start_s" in changes or "highlight_end_s" in changes:
                raise ValueError("手动选段与自动选段需分开保存")
            if changes.get("resume_auto"):
                item["highlight_manual"] = False
        if "title" in changes:
            title = changes["title"].strip()
            if not title:
                raise ValueError("请填写歌名")
            item["title"] = title
        if "aliases" in changes:
            item["aliases"] = list(dict.fromkeys(s.strip() for s in changes["aliases"] if s.strip()))
        if "allow_spontaneous" in changes:
            item["allow_spontaneous"] = bool(changes["allow_spontaneous"])
        if _audio.update_timing(item, changes, old_offset) or refresh:
            _refresh_highlights(item, analyze=bool(changes.get("reanalyze_highlight")), target_s=target_s)
        if "position" in changes:
            index = changes["position"]
            if not 0 <= index < len(songs):
                raise ValueError("歌库顺序已变化，请刷新")
            songs.remove(item)
            songs.insert(index, item)
        _save(character, songs)
        if old_offset != int(item.get("vocal_offset_ms") or 0):
            _invalidate_audio_jobs(character, song)
        return item


@contextmanager
def mouth_cache_transaction(character: str, song: str):
    """Serialize input snapshots and cache publication with track edits. Never decode under this lock."""
    with _lock:
        yield song_job_input(character, song)


def set_mouth_cache(character: str, song: str, filename: str, sig: str) -> dict:
    with _lock:
        songs = list_songs(character)
        item = _find(songs, song)
        item["mouth_cache"] = filename
        item["mouth_cache_sig"] = sig
        _audio.cancel_retirement(_child(_folder(character, song), filename))
        _save(character, songs)
        return item


def song_folder(character_id: str, song_id: str) -> Path:
    return _folder(character_id, song_id)


def resolve_audio_path(character_id: str, song_id: str, track: str) -> Path:
    folder = _folder(character_id, song_id)
    if track not in ("vocal_raw", "full", "vocal", "instrumental"):
        raise ValueError("音轨类型无效")
    return _audio.resolve_track(folder, track, get_song(character_id, song_id))


def _retire(path):
    _audio.retire(path, _remove)


@contextmanager
def stream_audio(character, song, track):
    with _lock:
        path = resolve_audio_path(character, song, track)
        _audio.acquire_reader(path)
    try:
        yield path
    finally:
        with _lock:
            _audio.release_reader(path, _remove)


def delete_song(character, song):
    with _lock:
        folder = _folder(character, song)
        songs = list_songs(character)
        item = _find(songs, song)
        _save(character, [row for row in songs if row != item])
        try:
            _retire(folder)
        except OSError:
            _save(character, songs)
            raise
        _invalidate_audio_jobs(character, song)
    from backend.services import bgm_store
    bgm_store.remove_song_references(character, song)


def delete_subtrack(character: str, song: str, track: Literal["vocal", "instrumental", "lrc"]) -> dict:
    if track not in ("vocal", "instrumental", "lrc"):
        raise ValueError("仅支持删除纯人声、纯伴奏或歌词")
    with _lock:
        folder = _folder(character, song)
        songs = list_songs(character)
        item = _find(songs, song)
        if track == "lrc":
            to_retire = _lyrics.remove_lyrics(folder, item)
            _refresh_highlights(item)
        else:
            to_retire = _audio.remove_track(folder, item, track)
        _save(character, songs)
        if track == "vocal":
            _invalidate_audio_jobs(character, song)
        elif track == "instrumental":
            _audio_revisions.pop((character, song), None)
        else:
            _lyrics_revisions.pop((character, song), None)
        for path in to_retire:
            if path.exists():
                _retire(path)
    if track == "instrumental":
        from backend.services import bgm_store
        bgm_store.remove_song_references(character, song, "instrumental")
    return item


def install_vocal(character, song, filename, file, target_s=20.0, *, generated=False):
    folder = _folder(character, song)
    with _lock:
        songs = list_songs(character)
        item = _find(songs, song)
        if generated and item["vocal_audio"]:
            return item
        if item["kind"] != "song":
            raise ValueError("哼唱片段无需另配人声")
        with _audio.edit_tracks(folder, item, _retire) as edit:
            edit.replace_vocal(filename, file, generated=generated)
            _refresh_highlights(item, analyze=True, target_s=target_s)
            _save(character, songs)
            _invalidate_audio_jobs(character, song)
        return item


def install_separated_tracks(
    character: str,
    song: str,
    vocal_name: str,
    vocal_file,
    inst_name: str,
    inst_file,
    target_s: float = 20.0,
    *,
    separator_model: str = "",
    overwrite: bool = False,
    protect_manual: bool = True,
    expected_revision: object | None = None,
) -> dict | None:
    folder = _folder(character, song)
    with _lock:
        if expected_revision is not None and _audio_revisions.get((character, song)) is not expected_revision:
            return None
        songs = list_songs(character)
        item = _find(songs, song)
        if item["kind"] != "song":
            raise ValueError("哼唱片段无需分离人声")
        if item["vocal_audio"] and not overwrite:
            return item
        if item.get("vocal_source") == "manual" and protect_manual:
            return item
        with _audio.edit_tracks(folder, item, _retire) as edit:
            edit.replace_vocal(vocal_name, vocal_file, generated=True, trim_highlight=True)
            edit.replace_instrumental(inst_name, inst_file, separator_model)
            _refresh_highlights(item, analyze=True, target_s=target_s)
            _save(character, songs)
        return item


def install_dereverbed_vocal(character: str, song: str, filename: str, file, *,
                             expected_revision: object | None = None) -> dict | None:
    """Install a dry (de-reverbed) vocal track while preserving the original vocal as reversible backup."""
    folder = _folder(character, song)
    with _lock:
        if expected_revision is not None and _audio_revisions.get((character, song)) is not expected_revision:
            return None
        songs = list_songs(character)
        item = _find(songs, song)
        if not item.get("vocal_audio"):
            raise ValueError("这首歌还没有纯人声轨，请先提取或导入纯人声")
        with _audio.edit_tracks(folder, item, _retire) as edit:
            edit.install_dry(filename, file)
            _refresh_highlights(item, analyze=True)
            _save(character, songs)
        return item


def restore_vocal_backup(character: str, song: str) -> dict:
    """Restore the pre-dereverb vocal track and retire the dry vocal file."""
    folder = _folder(character, song)
    with _lock:
        songs = list_songs(character)
        item = _find(songs, song)
        with _audio.edit_tracks(folder, item, _retire) as edit:
            edit.restore_raw()
            _refresh_highlights(item, analyze=True)
            _save(character, songs)
            _invalidate_audio_jobs(character, song)
        return item


def mark_separation_failed(character, song, *, expected_revision: object | None = None):
    """Only mark a missing track unusable. The queue records the job outcome separately."""
    with _lock:
        if expected_revision is not None and _audio_revisions.get((character, song)) is not expected_revision:
            raise FileNotFoundError("音轨已更换")
        songs = list_songs(character)
        item = _find(songs, song)
        if not item["vocal_audio"]:
            item["vocal_status"] = "error"
            _save(character, songs)


def set_lyrics(character, song, raw: bytes, *, source: str = "imported", backup: bool = False,
               expected_revision: object | None = None):
    text = _lyrics.decode_lyrics(raw)
    if not parse_lrc(text):
        raise ValueError("歌词里没有可用的时间标签")
    mode = detect_lyrics_mode(text)
    with _lock:
        if expected_revision is not None and _lyrics_revisions.get((character, song)) is not expected_revision:
            return None
        songs = list_songs(character)
        item = _find(songs, song)
        folder = _folder(character, song)
        # Keep files reversible through both highlight analysis and the manifest commit.
        with ExitStack() as rollback:
            name, discard = _lyrics.stage_lyrics(folder, text, backup, rollback)
            item["lrc_file"] = name
            item["lyrics_mode"] = mode
            item["lyrics_source"] = source
            item["mouth_cache_sig"] = ""
            _refresh_highlights(item)
            _save(character, songs)
            rollback.pop_all()
        if expected_revision is None:
            _lyrics_revisions.pop((character, song), None)
        for old in discard:
            _retire(old)
        return item


def import_lyrics_bytes(character, song, raw: bytes, *, source: str = "imported", backup: bool = True,
                        overwrite: bool = True) -> dict | None:
    """Import either a timed .lrc file or a plain-text .txt lyrics draft, preserving backup."""
    text = _lyrics.decode_lyrics(raw)
    with _lock:
        if not overwrite and (get_song(character, song).get("lrc_file") or _has_plain_draft(character, song)):
            return None
        if parse_lrc(text):
            entry = set_lyrics(character, song, raw, source=source, backup=backup)
            return {**entry, "plain_draft": False}
        save_plain_lyrics_draft(character, song, text)
        return {**get_song(character, song), "plain_draft": True}


def save_plain_lyrics_draft(character: str, song: str, text: str) -> Path:
    raw = _lyrics.validate_draft(text)
    with _lock:
        folder = _folder(character, song)
        item = _find(list_songs(character), song)
        target = _lyrics.write_draft(folder, item, raw)
        _lyrics_revisions.pop((character, song), None)
        return target


def read_raw_lyrics(character: str, song: str) -> str:
    with _lock:
        item = get_song(character, song)
        return _lyrics.read_for_alignment(_folder(character, song), item)


def has_lyrics_backup(character: str, song: str) -> bool:
    with _lock:
        path = _lyrics.backup_path(_folder(character, song))
        return path.is_file() and not _audio.pending_retirement(path)


def restore_lyrics_backup(character: str, song: str) -> dict:
    with _lock:
        with _lyrics.restoring_backup(_folder(character, song)) as raw:
            return set_lyrics(character, song, raw, source="imported", backup=False)


def lyrics(character, song):
    with _lock:
        item = get_song(character, song)
        if not item.get("lrc_file"):
            return []
        return parse_lrc(_child(_folder(character, song), item["lrc_file"]).read_text(encoding="utf-8"))
