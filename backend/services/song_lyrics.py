"""Lyrics, title matching and reversible edits within a validated song folder."""
from __future__ import annotations

import re
import shutil
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Sequence
from uuid import uuid4

from backend.services import song_phrases
from backend.services.song_audio_files import _child, _folder, cancel_retirement, pending_retirement

MAX_LYRICS_BYTES = 512 * 1024
_MAX_LINES = 10_000
_MAX_WORDS = 60_000
_MAX_EXPANDED_CHARS = 2 * 1024 * 1024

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


# A dash can also separate the artist from the actual title. Strip only
# complete version labels, and keep these matches below literal filenames.
_VERSION_LABEL = (
    r"(?:live(?: version)?|instrumental|acoustic|remix|现场版?|伴奏版?|翻唱|cover|纯人声|清唱|"
    r"纯享版|钢琴版|原版|完整版)"
)
_MODIFIER_RE = re.compile(
    rf"(?:[【\[（(]\s*{_VERSION_LABEL}\s*[】\]）)]|[-－—–]\s*{_VERSION_LABEL})$", re.I,
)
_COLLABORATION_RE = re.compile(r"([^-－—–]+?)\s+[-－—–]\s+[^&＆、－—–-]+(?:[&＆、][^&＆、－—–-]+)+")


def _core_song_name(name: str) -> str:
    text = (name or "").strip()
    if not text:
        return ""
    while match := _MODIFIER_RE.search(text):
        text = text[:match.start()].rstrip()
    return text.strip("《》「」『』“”\"' ").casefold()


def title_candidates(songs: list[dict], lrc_stem: str, character_names: Sequence[str]) -> tuple[list[dict], bool]:
    """Only a unique, literal filename/title match is safe for automatic replacement."""
    raw = lrc_stem.strip().casefold()
    hits = [item for item in songs if raw and any(
        item.get(field, "").strip().casefold() == raw for field in ("source_stem", "title")
    )]
    if hits:
        return hits, len(hits) == 1
    cores = {_core_song_name(raw), _core_song_name(clean_song_title(lrc_stem, character_names))} - {""}
    return [item for item in songs if any(
        _core_song_name(name) in cores
        for name in (item.get("title", ""), item.get("source_stem", ""), *(item.get("aliases") or []))
    )], False


def match_title(songs: list[dict], lrc_stem: str, character_names: Sequence[str]) -> dict | None:
    hits, _ = title_candidates(songs, lrc_stem, character_names)
    if not hits:
        # Keep the legacy bare-title lookup for "Title - Artist A&Artist B".
        # Never strip credits from the query or use this guess for batch writes.
        raw = lrc_stem.strip().casefold()
        hits = [item for item in songs
                if (credit := _COLLABORATION_RE.fullmatch(item.get("source_stem", "")))
                and credit[1].strip().casefold() == raw]
    return hits[0] if len(hits) == 1 else None


def detect_lyrics_mode(lrc_text: str) -> str:
    if not _LINE_TS_RE.search(lrc_text):
        return "none"
    return "word" if _WORD_TS_RE.search(lrc_text) else "line"


def _parse_ts_match(match: re.Match, offset_s: float = 0.0) -> float:
    frac = match[3] or "0"
    seconds = int(match[1]) * 60 + int(match[2]) + float("0." + frac)
    return round(max(0.0, seconds - offset_s), 3)


def _format_ts(seconds: float) -> str:
    total_cs = round(max(0.0, float(seconds)) * 100)
    mins, rem = divmod(total_cs, 6000)
    return f"{mins:02d}:{rem // 100:02d}.{rem % 100:02d}"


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
    if shift and len(shift[1]) > 12:
        raise ValueError("歌词时间偏移超出有效范围")
    offset_s = int(shift[1]) / 1000 if shift else 0.0
    lyrics: list[dict] = []
    word_count = char_count = 0
    for line in lrc_text.lstrip("\ufeff").splitlines():
        line_matches = list(_LINE_TS_RE.finditer(line))
        if not line_matches:
            continue
        if len(lyrics) + len(line_matches) > _MAX_LINES:
            raise ValueError("歌词展开后行数过多")
        body = _LINE_TS_RE.sub("", line).strip()
        word_matches = list(_WORD_TS_RE.finditer(body))
        word_count += len(word_matches) * len(line_matches)
        char_count += len(body) * len(line_matches)
        if word_count > _MAX_WORDS or char_count > _MAX_EXPANDED_CHARS:
            raise ValueError("歌词展开后字标或文本过多")
        words: list[dict] = []
        end_s: float | None = None
        if word_matches:
            for idx, wm in enumerate(word_matches):
                start_t = _parse_ts_match(wm)
                seg_start = wm.end()
                seg_end = word_matches[idx + 1].start() if idx + 1 < len(word_matches) else len(body)
                token = body[seg_start:seg_end]
                if not token:
                    # Trailing timestamp acts as end_s of the preceding word
                    if words:
                        words[-1]["end_s"] = max(words[-1]["start_s"], start_t)
                    end_s = start_t
                    continue
                next_t = _parse_ts_match(word_matches[idx + 1]) if idx + 1 < len(word_matches) else round(start_t + 0.35, 3)
                words.append({"start_s": start_t, "end_s": max(start_t, next_t), "text": token})
            if words:
                end_s = max(end_s or 0.0, words[-1]["end_s"])
        clean_text = _WORD_TS_RE.sub("", body).strip()
        meta = not clean_text or is_credit_line(clean_text) or song_phrases.is_instrumental_marker(clean_text)
        for match in line_matches:
            seconds = _parse_ts_match(match, offset_s)
            row: dict = {"time_s": seconds, "text": clean_text}
            if meta:
                row["is_meta"] = True
            if words:
                # Shift before clipping so an early first line cannot skew later repeats.
                delta = _parse_ts_match(match) - _parse_ts_match(line_matches[0]) - offset_s
                row["words"] = [
                    {**w, "start_s": round(max(0.0, w["start_s"] + delta), 3),
                     "end_s": round(max(0.0, w["end_s"] + delta), 3)}
                    for w in words
                ]
                row["end_s"] = round(max(0.0, end_s + delta), 3)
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


def decode_lyrics(raw: bytes) -> str:
    if len(raw) > MAX_LYRICS_BYTES:
        raise ValueError("歌词文件最大为 512 KB")
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16")
    for enc in ("utf-8-sig", "utf-8", "gb18030"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def stage_lyrics(folder: Path, text: str, backup: bool, rollback: ExitStack) -> tuple[str, list[Path]]:
    """Keep the old lyrics and draft recoverable until the caller commits its manifest."""
    target = _child(folder, "lyrics.lrc")
    backup_path = _child(folder, _LYRICS_BACKUP_FILE)
    draft = _child(folder, _LYRICS_PLAIN_FILE)
    discard = []
    pending = folder / f"{uuid4().hex}.tmp"
    rollback.callback(pending.unlink, missing_ok=True)
    pending.write_text(text, encoding="utf-8")
    if target.is_file():
        keep = (backup and not pending_retirement(target)
                and (not backup_path.exists() or pending_retirement(backup_path)))
        previous = backup_path if keep else folder / f"{uuid4().hex}.tmp"
        target.replace(previous)
        if keep:
            cancel_retirement(backup_path, rollback)
        rollback.callback(previous.replace, target)
        if previous != backup_path:
            discard.append(previous)
    else:
        rollback.callback(target.unlink, missing_ok=True)
    pending.replace(target)
    cancel_retirement(target, rollback)
    if draft.is_file():
        saved_draft = folder / f"{uuid4().hex}.tmp"
        draft.replace(saved_draft)
        cancel_retirement(draft, rollback)
        rollback.callback(saved_draft.replace, draft)
        discard.append(saved_draft)
    return target.name, discard


def validate_draft(text: str) -> bytes:
    raw = text.encode("utf-8")
    if len(raw) > MAX_LYRICS_BYTES:
        raise ValueError("歌词文本最大为 512 KB")
    _meta, sung = extract_alignment_lines(text)
    if not sung:
        raise ValueError("请输入至少一行有效歌词文本")
    return raw


def write_draft(folder: Path, item: dict, raw: bytes) -> Path:
    target = _child(folder, _LYRICS_PLAIN_FILE)
    with ExitStack() as rollback:
        pending = folder / f"{uuid4().hex}.tmp"
        rollback.callback(pending.unlink, missing_ok=True)
        pending.write_bytes(raw)
        if item.get("lrc_file"):
            old_lrc = _child(folder, item["lrc_file"])
            backup_path = _child(folder, _LYRICS_BACKUP_FILE)
            if old_lrc.is_file() and (not backup_path.exists() or pending_retirement(backup_path)):
                copy = folder / f"{uuid4().hex}.tmp"
                rollback.callback(copy.unlink, missing_ok=True)
                shutil.copyfile(old_lrc, copy)
                copy.replace(backup_path)
                cancel_retirement(backup_path, rollback)
                rollback.callback(backup_path.unlink, missing_ok=True)
        pending.replace(target)
        cancel_retirement(target, rollback)
        rollback.pop_all()
    return target


def read_for_alignment(folder: Path, item: dict) -> str:
    # An uncommitted plain-text draft takes precedence over old LRC so forced alignment aligns the new draft.
    plain = _child(folder, _LYRICS_PLAIN_FILE)
    if plain.is_file() and not pending_retirement(plain):
        return plain.read_text(encoding="utf-8")
    if item.get("lrc_file"):
        p = _child(folder, item["lrc_file"])
        if p.is_file():
            return p.read_text(encoding="utf-8")
    return ""


def backup_path(folder: Path) -> Path:
    return _child(folder, _LYRICS_BACKUP_FILE)


@contextmanager
def restoring_backup(folder: Path):
    path = backup_path(folder)
    if not path.is_file() or pending_retirement(path):
        raise FileNotFoundError("没有可还原的歌词备份")
    yield path.read_bytes()
    path.unlink(missing_ok=True)


def remove_lyrics(folder: Path, item: dict) -> list[Path]:
    to_retire = []
    if item.get("lrc_file"):
        to_retire.append(_child(folder, item["lrc_file"]))
    for extra_name in (_LYRICS_BACKUP_FILE, _LYRICS_PLAIN_FILE):
        extra = _child(folder, extra_name)
        if extra.is_file():
            to_retire.append(extra)
    item.update(lrc_file="", lyrics_mode="none", lyrics_source="none", mouth_cache_sig="")
    return to_retire


def shift_worker_lyrics(lrc_text: str, vocal_offset_s: float) -> str:
    """Convert word and line timings from manual vocal time to mix time."""
    if not vocal_offset_s:
        return lrc_text
    lines = parse_lrc(lrc_text)
    for line in lines:
        line["time_s"] = round(max(0.0, float(line["time_s"]) - vocal_offset_s), 3)
        for word in line.get("words", []):
            word["start_s"] = round(max(0.0, float(word["start_s"]) - vocal_offset_s), 3)
            word["end_s"] = round(max(word["start_s"], float(word["end_s"]) - vocal_offset_s), 3)
        if line.get("words"):
            line["end_s"] = line["words"][-1]["end_s"]
    return format_enhanced_lrc(lines) if lines else lrc_text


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
