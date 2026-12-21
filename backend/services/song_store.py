"""Character-local song metadata, three-track audio and synchronized lyrics."""
from __future__ import annotations

import hashlib
import json
import re
import shutil
import tempfile
import threading
from contextlib import contextmanager
from pathlib import Path, PureWindowsPath
from typing import Literal, Sequence
from uuid import uuid4

import numpy as np
import soundfile as sf

from backend.core.paths import character_songs_dir
from backend.services import song_phrases
from backend.services.bgm_store import MEDIA_TYPES, MAX_AUDIO_BYTES, audio_duration

_lock = threading.RLock()
_readers: dict[Path, int] = {}
_retired: set[Path] = set()

_LINE_TS_RE = re.compile(r"\[(\d{1,4}):([0-5]\d)(?:[.:](\d{1,3}))?\]")
_WORD_TS_RE = re.compile(r"<(\d{1,4}):([0-5]\d)(?:[.:](\d{1,3}))?>")
_GENERIC_TAG_WORDS = ("翻唱", "cover", "纯人声", "清唱", "伴奏")
_CREDIT_LINE_RE = re.compile(
    r"^\s*(?:词|曲|词曲|词/曲|填词|谱曲|原词|原曲|作词|作曲|作词/作曲|作词&作曲|编曲|配器|曲编|"
    r"混音|混音师|混音室|混音棚|母带|母带师|母带处理|母带工程|母带后期|母带工作室|母带棚|混音/母带|混音&母带|"
    r"原唱|翻唱|制作|制作人?|制作团队|制作统筹|出品|出品人?|出品方?|和声|和声编写|和声设计|和音|合音|伴唱|配唱|配唱制作人?|"
    r"人声|人声编辑|人声录音|人声处理|演唱|歌手|主唱|监唱|唱腔|戏腔指导|策划|企划|总策划|监制|总监制|制片人?|统筹|"
    r"吉他|电吉他|木吉他|贝斯|贝司|鼓|架子鼓|打击乐|钢琴|键盘|合成器|笛子|竹笛|箫|萧|洞箫|尺八|古筝|古琴|琵琶|"
    r"二胡|京胡|中胡|马头琴|唢呐|笙|扬琴|柳琴|阮|中阮|大阮|弦乐|弦乐团|弦乐编写|弦乐监制|小提琴|中提琴|大提琴|低音提琴|"
    r"萨克斯|小号|长号|圆号|长笛|单簧管|双簧管|管弦乐|民乐|乐器录音|乐器演奏|"
    r"录音|录音师|录音室|录音棚|后期|后期制作|调校|调音|修音|分轨|缩混|贴混|"
    r"曲绘|画师|封面|美工|视觉|PV|视频|题字|文案|宣发|宣传|营销|发行|发行方?|版权|版权运营|特别鸣谢|鸣谢|OP|SP|ISRC|"
    r"(?:Lyrics|Lyricist|Composed|Composer|Music|Arranged|Arranger|Vocal|Vocals|Chorus|Backing\s+Vocals|Harmony|"
    r"Mixed|Mixing|Mastered|Mastering|Produced|Producer|Recorded|Recording|Engineered|Engineer|Strings|"
    r"Guitar|Bass|Drums|Piano|Violin|Cello|Flute|Copyright|Studio)(?:\s+by)?)\s*(?:[：:]|$)|"
    r"^\s*[\u4e00-\u9fffA-Za-z0-9/&]{1,10}(?:工作室|录音室|录音棚|混音室|混音棚|母带棚|处理|编辑|编写|监制|制作人?|演奏|录音|指导|策划|企划|出品|发行|运营|统筹|工程师)\s*[：:]|"
    r"^\s*[（(【\[]?(?:未经许可|未经授权|版权所有|纯音乐|伴奏|Music|Instrumental)\b",
    re.IGNORECASE,
)
_SPOKEN_CUE_PREFIX_RE = re.compile(r"^\s*(?:男|女|合|合唱|独白|念白|白|旁白|戏白|说白|rap|主唱|副歌|间奏)\s*[：:]", re.IGNORECASE)
_GENERIC_CREDIT_KV_RE = re.compile(r"^\s*[\u4e00-\u9fffA-Za-z0-9/&·\s]{1,12}\s*[：:]\s*\S+")
_TITLE_ARTIST_HEADER_RE = re.compile(
    r"^\s*[^，。！？!?；;：:\n]{1,40}\s+[-－—]\s+[^，。！？!?；;：:\n]{1,40}\s*$"
)
_LYRICS_BACKUP_FILE = "lyrics_backup.lrc"
_LYRICS_PLAIN_FILE = "lyrics_plain.txt"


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


def _normalize_entry(raw: dict) -> dict:
    item = dict(raw)
    item.setdefault("source_stem", "")
    item.setdefault("audio_sha256", "")
    item.setdefault("vocal_audio", "")
    if "vocal_source" not in item:
        item["vocal_source"] = "separated" if item.get("vocal_audio") else "none"
    item.setdefault("vocal_offset_ms", 0)
    item.setdefault("vocal_dereverbed", False)
    item.setdefault("vocal_raw_backup", "")
    item.setdefault("instrumental_audio", "")
    item.setdefault("instrumental_duration_s", 0.0)
    item.setdefault("separator_model", "")
    item.setdefault("lrc_file", "")
    if "lyrics_mode" not in item:
        item["lyrics_mode"] = "line" if item.get("lrc_file") else "none"
    if "lyrics_source" not in item:
        item["lyrics_source"] = "imported" if item.get("lrc_file") else "none"
    item.setdefault("mouth_cache", "")
    item.setdefault("mouth_cache_sig", "")
    return item


def clean_song_title(stem: str, character_names: Sequence[str] = ()) -> str:
    """Strip character-name suffixes and bracketed cover tags without mangling Live/Ver subtitles."""
    raw = (stem or "").strip()
    if not raw:
        return ""
    tokens = sorted(
        {str(n).strip() for n in character_names if str(n).strip()},
        key=len,
        reverse=True,
    )
    cleaned = raw
    if tokens:
        escaped = "|".join(re.escape(t) for t in tokens)
        # Strip trailing " - <character>" only when it references the active character.
        cleaned = re.sub(
            rf"\s*[-－—]\s*(?:{escaped})(?:\s*[&、/+]\s*(?:{escaped}))*\s*$",
            "",
            cleaned,
            flags=re.IGNORECASE,
        ).strip()
        # Strip leading/trailing brackets like 【Character】 / 【Character翻唱】 / （Character翻唱）
        for open_b, close_b in (("【", "】"), ("\\[", "\\]"), ("（", "）"), ("\\(", "\\)")):
            pattern = rf"^\s*{open_b}[^【】\[\]（）()]*?(?:{escaped})[^【】\[\]（）()]*?{close_b}\s*"
            cleaned = re.sub(pattern, "", cleaned, flags=re.IGNORECASE).strip()
            tail_pattern = rf"\s*{open_b}[^【】\[\]（）()]*?(?:{escaped})[^【】\[\]（）()]*?{close_b}\s*$"
            cleaned = re.sub(tail_pattern, "", cleaned, flags=re.IGNORECASE).strip()
    # Also strip trailing standalone generic bracket like 【翻唱】 if present.
    generic = "|".join(_GENERIC_TAG_WORDS)
    for open_b, close_b in (("【", "】"), ("（", "）")):
        cleaned = re.sub(rf"\s*{open_b}\s*(?:{generic})\s*{close_b}\s*$", "", cleaned, flags=re.IGNORECASE).strip()
    return cleaned or raw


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


def list_songs(character_id: str) -> list[dict]:
    with _lock:
        manifest = _child(character_songs_dir(character_id), "manifest.json")
        if not manifest.exists():
            return []
        return [_normalize_entry(row) for row in json.loads(manifest.read_text(encoding="utf-8"))["songs"]]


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


def find_duplicate_song(character: str, *, audio_sha256: str = "", source_stem: str = "") -> dict | None:
    norm_stem = source_stem.strip().casefold()
    for item in list_songs(character):
        if audio_sha256 and item.get("audio_sha256") == audio_sha256:
            return item
        if norm_stem and item.get("source_stem", "").strip().casefold() == norm_stem:
            return item
    return None


_DECOR_BRACKET_RE = re.compile(r"^[【\[（(][^】\]）)]{1,24}[】\]）)]\s*|\s*[【\[（(][^】\]）)]{1,24}[】\]）)]$")


def _core_song_name(name: str) -> str:
    text = (name or "").strip()
    if not text:
        return ""
    prev = None
    while text and text != prev:
        prev = text
        text = _DECOR_BRACKET_RE.sub("", text).strip()
    for sep in (" - ", " – ", " — ", " —", "- "):
        if sep in text:
            head = text.split(sep, 1)[0].strip()
            if len(head) >= 2:
                text = head
                break
    return text.strip("《》「」『』“”\"' ").casefold()


def find_song_for_lrc(character: str, lrc_stem: str, character_names: Sequence[str] = ()) -> dict | None:
    raw = lrc_stem.strip().casefold()
    cleaned = clean_song_title(lrc_stem, character_names).strip().casefold()
    core = _core_song_name(lrc_stem)
    songs = list_songs(character)
    for item in songs:
        if raw and item.get("source_stem", "").strip().casefold() == raw:
            return item
    for item in songs:
        if cleaned and item.get("title", "").strip().casefold() == cleaned:
            return item
    for item in songs:
        if raw and item.get("title", "").strip().casefold() == raw:
            return item
    if core:
        core_hits = []
        for item in songs:
            candidates = {
                _core_song_name(item.get("title", "")),
                _core_song_name(item.get("source_stem", "")),
                *(_core_song_name(a) for a in (item.get("aliases") or [])),
            }
            if core in candidates or (cleaned and cleaned in candidates):
                core_hits.append(item)
        if len(core_hits) == 1:
            return core_hits[0]
    return None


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


def song_lines(song: dict) -> list[dict]:
    """Sung lines in vocal time. Reading the local LRC never triggers audio analysis."""
    if not song.get("lrc_file"):
        return []
    try:
        path = _child(_folder(song["character_id"], song["id"]), song["lrc_file"])
        return song_phrases.timed_lines(song, parse_lrc(path.read_text(encoding="utf-8")))
    except (OSError, KeyError, ValueError):
        return []


def pick_song_segment(song: dict, request: str = "", avoid_start: float | None = None) -> tuple[float, float]:
    lines = song_lines(song) if request and not song.get("highlight_manual") else []
    return song_phrases.choose(song, lines, request, avoid_start)


def relay_segment(song: dict, line: str) -> tuple[float, float] | None:
    return song_phrases.relay(song_lines(song), line)


def _refresh_highlights(item: dict, *, analyze: bool = False, target_s: float | None = None):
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


def detect_lyrics_mode(lrc_text: str) -> str:
    if not _LINE_TS_RE.search(lrc_text):
        return "none"
    return "word" if _WORD_TS_RE.search(lrc_text) else "line"


def _parse_ts_match(match: re.Match, offset_s: float = 0.0) -> float:
    frac = match[3] or "0"
    seconds = int(match[1]) * 60 + int(match[2]) + float("0." + frac)
    return round(max(0.0, seconds - offset_s), 3)


def _format_ts(seconds: float) -> str:
    s = max(0.0, float(seconds))
    mins = int(s // 60)
    rem = s - mins * 60
    return f"{mins:02d}:{rem:05.2f}"


def is_credit_line(text: str) -> bool:
    t = (text or "").strip()
    if not t:
        return False
    if _SPOKEN_CUE_PREFIX_RE.match(t):
        return False
    return bool(_CREDIT_LINE_RE.match(t))


def _is_generic_boundary_credit(text: str) -> bool:
    t = (text or "").strip()
    if not t or _SPOKEN_CUE_PREFIX_RE.match(t):
        return False
    if is_credit_line(t):
        return True
    return bool(_GENERIC_CREDIT_KV_RE.match(t))


def _mark_boundary_credits(rows: list[dict]) -> None:
    """Mark contiguous intro/outro credit blocks (including 'Title - Artist' and 'Role: Name' lines) as is_meta."""
    if not rows:
        return
    # 1. Leading header block: handle 'Title - Artist' at the top and any contiguous 'Role: Name' credit lines.
    has_top_credit = any(
        bool(r.get("is_meta") or is_credit_line(str(r.get("text") or "")))
        for r in rows[:20]
    )
    in_header = True
    for idx, row in enumerate(rows):
        if not in_header:
            break
        txt = str(row.get("text") or "").strip()
        ts = row.get("time_s")
        if not txt:
            row["is_meta"] = True
            continue
        if row.get("is_meta") or is_credit_line(txt):
            row["is_meta"] = True
            continue
        # 'Title - Artist' at the very top (before credits or within first 3s of the song)
        if idx <= 2 and _TITLE_ARTIST_HEADER_RE.match(txt) and (has_top_credit or ts is None or float(ts) <= 3.0):
            row["is_meta"] = True
            continue
        # Generic 'ShortLabel: Value' inside the leading credit zone (e.g. uncommon instrument/studio credits)
        if _is_generic_boundary_credit(txt) and (has_top_credit or ts is None or float(ts) <= 15.0):
            row["is_meta"] = True
            continue
        in_header = False

    # 2. Trailing outro credit block (contiguous 'Role: Name' / known credits at the very end)
    has_tail_credit = any(
        bool(r.get("is_meta") or is_credit_line(str(r.get("text") or "")))
        for r in rows[-12:]
    )
    if has_tail_credit:
        for row in reversed(rows):
            txt = str(row.get("text") or "").strip()
            if not txt:
                row["is_meta"] = True
                continue
            if row.get("is_meta") or _is_generic_boundary_credit(txt):
                row["is_meta"] = True
                continue
            break


def parse_lrc(lrc_text: str) -> list[dict]:
    shift = re.search(r"\[offset:\s*([+-]?\d+)\s*\]", lrc_text, re.I)
    offset_s = int(shift[1]) / 1000 if shift else 0.0
    lyrics: list[dict] = []
    for line in lrc_text.lstrip("\ufeff").splitlines():
        line_matches = list(_LINE_TS_RE.finditer(line))
        if not line_matches:
            continue
        body = _LINE_TS_RE.sub("", line).strip()
        word_matches = list(_WORD_TS_RE.finditer(body))
        words: list[dict] = []
        end_s: float | None = None
        if word_matches:
            for idx, wm in enumerate(word_matches):
                start_t = _parse_ts_match(wm, offset_s)
                seg_start = wm.end()
                seg_end = word_matches[idx + 1].start() if idx + 1 < len(word_matches) else len(body)
                token = body[seg_start:seg_end]
                if not token:
                    # Trailing timestamp acts as end_s of the preceding word
                    if words:
                        words[-1]["end_s"] = max(words[-1]["start_s"], start_t)
                    end_s = start_t
                    continue
                next_t = _parse_ts_match(word_matches[idx + 1], offset_s) if idx + 1 < len(word_matches) else round(start_t + 0.35, 3)
                words.append({"start_s": start_t, "end_s": max(start_t, next_t), "text": token})
            if words:
                end_s = max(end_s or 0.0, words[-1]["end_s"])
        clean_text = _WORD_TS_RE.sub("", body).strip()
        meta = is_credit_line(clean_text)
        for match in line_matches:
            seconds = _parse_ts_match(match, offset_s)
            row: dict = {"time_s": seconds, "text": clean_text}
            if meta:
                row["is_meta"] = True
            if words:
                row["words"] = [dict(w) for w in words]
                row["end_s"] = end_s if end_s is not None else words[-1]["end_s"]
            lyrics.append(row)
    ordered = sorted(lyrics, key=lambda item: item["time_s"])
    _mark_boundary_credits(ordered)
    return ordered


def format_enhanced_lrc(lines: Sequence[dict]) -> str:
    """Serialize structured lines (with optional word timings) into standard/Enhanced LRC text."""
    out: list[str] = []
    for line in sorted(lines, key=lambda item: float(item.get("time_s", 0.0))):
        ts = _format_ts(float(line.get("time_s", 0.0)))
        words = line.get("words") or []
        if words and not line.get("is_meta"):
            parts = []
            last_end = 0.0
            for w in words:
                st = float(w.get("start_s", 0.0))
                en = float(w.get("end_s", st))
                parts.append(f"<{_format_ts(st)}>{w.get('text', '')}")
                last_end = max(last_end, en)
            parts.append(f"<{_format_ts(last_end)}>")
            out.append(f"[{ts}]" + "".join(parts))
        else:
            out.append(f"[{ts}]{str(line.get('text', '')).strip()}")
    return "\n".join(out) + ("\n" if out else "")


def extract_alignment_lines(text: str) -> tuple[list[dict], list[dict]]:
    """Split raw LRC or plain-text lyrics into (meta_credit_lines, sung_lines) for forced alignment."""
    parsed = parse_lrc(text)
    if parsed:
        meta_lines = [ln for ln in parsed if ln.get("is_meta") or not ln.get("text")]
        sung_lines = [{"time_s": ln["time_s"], "text": ln["text"]} for ln in parsed if not ln.get("is_meta") and ln.get("text")]
        return meta_lines, sung_lines
    raw_rows: list[dict] = []
    for raw_ln in text.lstrip("\ufeff").splitlines():
        clean = raw_ln.strip()
        if not clean:
            continue
        row: dict = {"time_s": None, "text": clean}
        if is_credit_line(clean):
            row["is_meta"] = True
        raw_rows.append(row)
    _mark_boundary_credits(raw_rows)
    meta_lines = [{"time_s": 0.0, "text": r["text"], "is_meta": True} for r in raw_rows if r.get("is_meta")]
    sung_lines = [{"time_s": None, "text": r["text"]} for r in raw_rows if not r.get("is_meta")]
    return meta_lines, sung_lines


def _copy_audio(folder, stem, filename, file, *, generated=False):
    suffix = PureWindowsPath(filename).suffix.lower()
    if not generated and file.seek(0, 2) > MAX_AUDIO_BYTES:
        raise ValueError("每首音乐最大为 80 MB")
    file.seek(0)
    duration = audio_duration(file, suffix)
    output = _child(folder, stem + suffix)
    dest = output.open("xb")
    try:
        with dest:
            shutil.copyfileobj(file, dest)
    except BaseException:
        output.unlink(missing_ok=True)
        raise
    return output, duration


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
):
    if kind not in ("song", "hum_clip"):
        raise ValueError("请选择歌曲或哼唱片段")
    song = uuid4().hex
    folder = _folder(character, song)
    folder.mkdir(parents=True, exist_ok=False)
    try:
        digest = compute_stream_sha256(file)
        path, duration = _copy_audio(folder, "full", filename, file)
        start, end = (0, duration) if kind == "hum_clip" else detect_vocal_highlight(path, target_s)
        raw_stem = source_stem.strip() or PureWindowsPath(filename).stem
        resolved_title = title.strip() or clean_song_title(raw_stem, character_names) or raw_stem
        entry = _normalize_entry({
            "id": song,
            "character_id": character,
            "title": resolved_title,
            "source_stem": raw_stem,
            "audio_sha256": digest,
            "kind": kind,
            "aliases": [],
            "duration_s": duration,
            "full_audio": path.name,
            "vocal_audio": "",
            "vocal_source": "none",
            "vocal_offset_ms": 0,
            "vocal_dereverbed": False,
            "vocal_raw_backup": "",
            "vocal_status": "none",
            "instrumental_audio": "",
            "instrumental_duration_s": 0.0,
            "separator_model": "",
            "lrc_file": "",
            "lyrics_mode": "none",
            "lyrics_source": "none",
            "mouth_cache": "",
            "mouth_cache_sig": "",
            "highlight_start_s": start,
            "highlight_end_s": end,
            "allow_spontaneous": True,
        })
        with _lock:
            _save(character, [*list_songs(character), entry])
        return entry
    except BaseException:
        shutil.rmtree(folder)
        raise


def update_song(character, song, changes, *, target_s=None):
    with _lock:
        songs = list_songs(character)
        item = _find(songs, song)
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
        if "vocal_offset_ms" in changes:
            raw_offset = changes["vocal_offset_ms"]
            if isinstance(raw_offset, bool) or not isinstance(raw_offset, (int, float)):
                raise ValueError("人声偏移必须为整数毫秒")
            offset_ms = int(round(raw_offset))
            if not -2000 <= offset_ms <= 2000:
                raise ValueError("人声偏移应在 -2000 到 2000 毫秒之间")
            if offset_ms != int(item.get("vocal_offset_ms", 0)):
                item["vocal_offset_ms"] = offset_ms
                item["mouth_cache_sig"] = ""
                refresh = True
        if "highlight_start_s" in changes or "highlight_end_s" in changes:
            start = changes.get("highlight_start_s", item["highlight_start_s"])
            end = changes.get("highlight_end_s", item["highlight_end_s"])
            if not 0 <= start < end <= item.get("vocal_duration_s", item["duration_s"]):
                raise ValueError("清唱片段的起止时间应在音轨时长内")
            item.update(highlight_start_s=start, highlight_end_s=end, highlight_manual=True)
        if refresh:
            _refresh_highlights(item, analyze=bool(changes.get("reanalyze_highlight")), target_s=target_s)
        if "position" in changes:
            index = changes["position"]
            if not 0 <= index < len(songs):
                raise ValueError("歌库顺序已变化，请刷新")
            songs.remove(item)
            songs.insert(index, item)
        _save(character, songs)
        return item


def set_mouth_cache(character: str, song: str, filename: str, sig: str) -> dict:
    with _lock:
        songs = list_songs(character)
        item = _find(songs, song)
        item["mouth_cache"] = filename
        item["mouth_cache_sig"] = sig
        _save(character, songs)
        return item


def song_folder(character_id: str, song_id: str) -> Path:
    return _folder(character_id, song_id)


def resolve_audio_path(character_id: str, song_id: str, track: str) -> Path:
    folder = _folder(character_id, song_id)
    if track == "vocal_raw":
        entry = get_song(character_id, song_id)
        name = entry.get("vocal_raw_backup") or entry.get("vocal_audio") or ""
    elif track in ("full", "vocal", "instrumental"):
        name = get_song(character_id, song_id)[track + "_audio"]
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


def _retire(path):
    # On Windows the browser or antivirus may briefly hold the file open.
    if any(reader == path or path in reader.parents for reader in _readers):
        _retired.add(path)
    else:
        try:
            _remove(path)
        except OSError:
            _retired.add(path)


@contextmanager
def stream_audio(character, song, track):
    with _lock:
        path = resolve_audio_path(character, song, track)
        _readers[path] = _readers.get(path, 0) + 1
    try:
        yield path
    finally:
        with _lock:
            _readers[path] -= 1
            if not _readers[path]:
                del _readers[path]
            for pending in tuple(_retired):
                _retired.discard(pending)
                try:
                    _retire(pending)
                except OSError:
                    _retired.add(pending)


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
    from backend.services import bgm_store
    bgm_store.remove_song_references(character, song)


def delete_subtrack(character: str, song: str, track: Literal["vocal", "instrumental", "lrc"]) -> dict:
    if track not in ("vocal", "instrumental", "lrc"):
        raise ValueError("仅支持删除纯人声、纯伴奏或歌词")
    with _lock:
        folder = _folder(character, song)
        songs = list_songs(character)
        item = _find(songs, song)
        to_retire: list[Path] = []
        if track == "vocal":
            if item.get("vocal_audio"):
                to_retire.append(_child(folder, item["vocal_audio"]))
            if item.get("vocal_raw_backup"):
                to_retire.append(_child(folder, item["vocal_raw_backup"]))
            if item.get("mouth_cache"):
                to_retire.append(_child(folder, item["mouth_cache"]))
            item.update(
                vocal_audio="",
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
        elif track == "instrumental":
            if item.get("instrumental_audio"):
                to_retire.append(_child(folder, item["instrumental_audio"]))
            item.update(instrumental_audio="", instrumental_duration_s=0.0)
        elif track == "lrc":
            if item.get("lrc_file"):
                to_retire.append(_child(folder, item["lrc_file"]))
            for extra_name in (_LYRICS_BACKUP_FILE, _LYRICS_PLAIN_FILE):
                extra = _child(folder, extra_name)
                if extra.is_file():
                    to_retire.append(extra)
            item.update(lrc_file="", lyrics_mode="none", lyrics_source="none", mouth_cache_sig="")
            _refresh_highlights(item)
        _save(character, songs)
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
        current = get_song(character, song)
        if generated and current["vocal_audio"]:
            return current
        if current["kind"] != "song":
            raise ValueError("哼唱片段无需另配人声")
        stem = "vocals" if not current["vocal_audio"] else "vocals-" + uuid4().hex
        path, duration = _copy_audio(folder, stem, filename, file, generated=generated)
        try:
            songs = list_songs(character)
            item = _find(songs, song)
            if item.get("highlight_manual"):
                if item["highlight_end_s"] > duration:
                    raise ValueError("人声轨短于已选清唱片段，请先调整选段")
            old = item["vocal_audio"]
            old_backup = item.get("vocal_raw_backup", "")
            item.update(
                vocal_audio=path.name,
                vocal_duration_s=duration,
                vocal_status="ready",
                vocal_source="separated" if generated else "manual",
                vocal_offset_ms=0 if generated else int(item.get("vocal_offset_ms", 0)),
                vocal_dereverbed=False,
                vocal_raw_backup="",
                mouth_cache_sig="",
            )
            _refresh_highlights(item, analyze=True, target_s=target_s)
            _save(character, songs)
        except BaseException:
            path.unlink(missing_ok=True)
            raise
        if old:
            _retire(_child(folder, old))
        if old_backup and old_backup != old:
            _retire(_child(folder, old_backup))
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
) -> dict:
    folder = _folder(character, song)
    with _lock:
        current = get_song(character, song)
        if current["kind"] != "song":
            raise ValueError("哼唱片段无需分离人声")
        if current["vocal_audio"] and not overwrite:
            return current
        if current.get("vocal_source") == "manual" and protect_manual:
            return current
        v_stem = "vocals" if not current["vocal_audio"] else "vocals-" + uuid4().hex
        i_stem = "instrumental" if not current.get("instrumental_audio") else "instrumental-" + uuid4().hex
        v_path, v_duration = _copy_audio(folder, v_stem, vocal_name, vocal_file, generated=True)
        i_path: Path | None = None
        try:
            i_path, i_duration = _copy_audio(folder, i_stem, inst_name, inst_file, generated=True)
            songs = list_songs(character)
            item = _find(songs, song)
            if item.get("highlight_manual"):
                if item["highlight_end_s"] > v_duration:
                    item["highlight_end_s"] = v_duration
                    item["highlight_start_s"] = min(item["highlight_start_s"], max(0.0, v_duration - 1.0))
            old_v = item.get("vocal_audio", "")
            old_v_backup = item.get("vocal_raw_backup", "")
            old_i = item.get("instrumental_audio", "")
            item.update(
                vocal_audio=v_path.name,
                vocal_duration_s=v_duration,
                vocal_source="separated",
                vocal_offset_ms=0,
                vocal_dereverbed=False,
                vocal_raw_backup="",
                vocal_status="ready",
                instrumental_audio=i_path.name,
                instrumental_duration_s=i_duration,
                separator_model=separator_model,
                mouth_cache_sig="",
            )
            _refresh_highlights(item, analyze=True, target_s=target_s)
            _save(character, songs)
        except BaseException:
            v_path.unlink(missing_ok=True)
            if i_path is not None:
                i_path.unlink(missing_ok=True)
            raise
        if old_v:
            _retire(_child(folder, old_v))
        if old_v_backup and old_v_backup != old_v:
            _retire(_child(folder, old_v_backup))
        if old_i:
            _retire(_child(folder, old_i))
        return item


def install_dereverbed_vocal(character: str, song: str, filename: str, file) -> dict:
    """Install a dry (de-reverbed) vocal track while preserving the original vocal as reversible backup."""
    folder = _folder(character, song)
    with _lock:
        current = get_song(character, song)
        if not current.get("vocal_audio"):
            raise ValueError("这首歌还没有纯人声轨，请先提取或导入纯人声")
        path, duration = _copy_audio(folder, "vocals-dry-" + uuid4().hex, filename, file, generated=True)
        try:
            songs = list_songs(character)
            item = _find(songs, song)
            old_v = item.get("vocal_audio", "")
            existing_backup = item.get("vocal_raw_backup", "")
            # Preserve the very first pre-dereverb vocal track as backup.
            backup_name = existing_backup if existing_backup else old_v
            retire_old = old_v if (existing_backup and old_v and old_v != existing_backup) else ""
            item.update(
                vocal_audio=path.name,
                vocal_duration_s=duration,
                vocal_dereverbed=True,
                vocal_raw_backup=backup_name,
                mouth_cache_sig="",
            )
            _refresh_highlights(item, analyze=True)
            _save(character, songs)
        except BaseException:
            path.unlink(missing_ok=True)
            raise
        if retire_old:
            _retire(_child(folder, retire_old))
        return item


def restore_vocal_backup(character: str, song: str) -> dict:
    """Restore the pre-dereverb vocal track and retire the dry vocal file."""
    folder = _folder(character, song)
    with _lock:
        songs = list_songs(character)
        item = _find(songs, song)
        backup_name = item.get("vocal_raw_backup", "")
        if not backup_name:
            raise FileNotFoundError("没有可还原的去混响前人声备份")
        backup_path = _child(folder, backup_name)
        if not backup_path.is_file():
            raise FileNotFoundError("去混响前的人声备份文件已丢失")
        old_dry = item.get("vocal_audio", "")
        item.update(
            vocal_audio=backup_name,
            vocal_duration_s=sf.info(backup_path).duration,
            vocal_dereverbed=False,
            vocal_raw_backup="",
            mouth_cache_sig="",
        )
        _refresh_highlights(item, analyze=True)
        _save(character, songs)
        if old_dry and old_dry != backup_name:
            _retire(_child(folder, old_dry))
        return item


def mark_separation_failed(character, song):
    with _lock:
        songs = list_songs(character)
        item = _find(songs, song)
        if not item["vocal_audio"]:
            item["vocal_status"] = "error"
            _save(character, songs)
            return True
        return False


def _decode_lyrics_bytes(raw: bytes) -> str:
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16")
    for enc in ("utf-8-sig", "utf-8", "gb18030"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def set_lyrics(character, song, raw: bytes, *, source: str = "imported", backup: bool = False):
    if len(raw) > 512 * 1024:
        raise ValueError("歌词文件最大为 512 KB")
    text = _decode_lyrics_bytes(raw)
    if not parse_lrc(text):
        raise ValueError("歌词里没有可用的时间标签")
    mode = detect_lyrics_mode(text)
    with _lock:
        songs = list_songs(character)
        item = _find(songs, song)
        folder = _folder(character, song)
        target = _child(folder, "lyrics.lrc")
        backup_path = _child(folder, _LYRICS_BACKUP_FILE)
        # Preserve the original pre-AI/pre-edit lyrics backup instead of clobbering it on repeated saves/aligns.
        if backup and target.is_file() and not backup_path.is_file():
            shutil.copyfile(target, backup_path)
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=folder, delete=False) as stream:
            stream.write(text)
        pending = Path(stream.name)
        try:
            pending.replace(target)
            _child(folder, _LYRICS_PLAIN_FILE).unlink(missing_ok=True)
            item["lrc_file"] = target.name
            item["lyrics_mode"] = mode
            item["lyrics_source"] = source
            item["mouth_cache_sig"] = ""
            _refresh_highlights(item)
            _save(character, songs)
        finally:
            pending.unlink(missing_ok=True)
        return item


def import_lyrics_bytes(character, song, raw: bytes, *, source: str = "imported", backup: bool = True) -> dict:
    """Import either a timed .lrc file or a plain-text .txt lyrics draft, preserving backup."""
    if len(raw) > 512 * 1024:
        raise ValueError("歌词文件最大为 512 KB")
    text = _decode_lyrics_bytes(raw)
    if parse_lrc(text):
        entry = set_lyrics(character, song, text.encode("utf-8"), source=source, backup=backup)
        return {**entry, "plain_draft": False}
    save_plain_lyrics_draft(character, song, text)
    entry = get_song(character, song)
    return {**entry, "plain_draft": True}


def save_plain_lyrics_draft(character: str, song: str, text: str) -> Path:
    raw = text.encode("utf-8")
    if len(raw) > 512 * 1024:
        raise ValueError("歌词文本最大为 512 KB")
    _meta, sung = extract_alignment_lines(text)
    if not sung:
        raise ValueError("请输入至少一行有效歌词文本")
    with _lock:
        folder = _folder(character, song)
        item = _find(list_songs(character), song)
        if item.get("lrc_file"):
            old_lrc = _child(folder, item["lrc_file"])
            backup_path = _child(folder, _LYRICS_BACKUP_FILE)
            if old_lrc.is_file() and not backup_path.is_file():
                shutil.copyfile(old_lrc, backup_path)
        target = _child(folder, _LYRICS_PLAIN_FILE)
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=folder, delete=False) as stream:
            stream.write(text)
        pending = Path(stream.name)
        try:
            pending.replace(target)
        finally:
            pending.unlink(missing_ok=True)
        return target


def read_raw_lyrics(character: str, song: str) -> str:
    with _lock:
        item = get_song(character, song)
        folder = _folder(character, song)
        # An uncommitted plain-text draft takes precedence over old LRC so forced alignment aligns the new draft.
        plain = _child(folder, _LYRICS_PLAIN_FILE)
        if plain.is_file():
            return plain.read_text(encoding="utf-8")
        if item.get("lrc_file"):
            p = _child(folder, item["lrc_file"])
            if p.is_file():
                return p.read_text(encoding="utf-8")
        return ""


def has_lyrics_backup(character: str, song: str) -> bool:
    with _lock:
        folder = _folder(character, song)
        return _child(folder, _LYRICS_BACKUP_FILE).is_file()


def restore_lyrics_backup(character: str, song: str) -> dict:
    with _lock:
        folder = _folder(character, song)
        backup_path = _child(folder, _LYRICS_BACKUP_FILE)
        if not backup_path.is_file():
            raise FileNotFoundError("没有可还原的歌词备份")
        raw = backup_path.read_bytes()
        entry = set_lyrics(character, song, raw, source="imported", backup=False)
        backup_path.unlink(missing_ok=True)
        return entry


def lyrics(character, song):
    with _lock:
        item = get_song(character, song)
        if not item.get("lrc_file"):
            return []
        return parse_lrc(_child(_folder(character, song), item["lrc_file"]).read_text(encoding="utf-8"))
