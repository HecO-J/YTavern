"""Phrase-aware cuts on the vocal timeline. Decode audio only at import/reanalysis."""
from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections import Counter
import math
from pathlib import Path
import re

import numpy as np
import soundfile as sf


def full_mix_phrases(song: dict) -> list[list[float]] | None:
    """Map indexed stem phrases onto the mix clock. An empty index means silence."""
    if not song.get("vocal_audio") or not isinstance(song.get("vocal_phrases"), list):
        return None
    offset = (song.get("vocal_offset_ms") or 0) / 1000
    end = song["duration_s"]
    return [[max(0, a - offset), min(end, b - offset)] for a, b in song["vocal_phrases"]
            if 0 < b - offset and a - offset < end]


def analyze_vocal(path: Path) -> tuple[list[tuple[float, float]], float | None]:
    """Return voiced phrases and a conservative playback gain. Keep decoding bounded."""
    from backend.voice.audio_post import measure_lufs

    levels, powers = [], []
    peak = 0.0
    with sf.SoundFile(path) as audio:
        rate = audio.samplerate
        hop = max(1, round(rate * .02))
        duration = audio.frames / rate
        meter = rate > 4000
        for block in audio.blocks(blocksize=hop * 400, dtype="float32", always_2d=True):
            peak = max(peak, float(np.max(np.abs(block))))
            energy = np.square(block).mean(axis=1)
            if len(energy) % hop:
                energy = np.pad(energy, (0, hop - len(energy) % hop))
            levels.append(np.sqrt(energy.reshape(-1, hop).mean(axis=1)))
            if meter:
                try:
                    loudness = measure_lufs(block, rate)
                except (ImportError, ValueError, OSError):
                    meter = False
                    continue
                if math.isfinite(loudness) and loudness > -70:
                    powers.append((10 ** (loudness / 10), len(block)))

    gain = None
    if meter and powers and peak > 0 and math.isfinite(peak):
        # Discard quiet blocks between verses. Check peaks across all channels.
        floor = sum(p * n for p, n in powers) / sum(n for _, n in powers) * .1
        active = [(p, n) for p, n in powers if p >= floor]
        mean_power = sum(p * n for p, n in active) / sum(n for _, n in active)
        gain = round(max(-3, min(3, -20 - 10 * math.log10(mean_power), 20 * math.log10(.92 / peak))), 2)

    envelope = np.concatenate(levels) if levels else np.array([])
    if not len(envelope):
        return [], gain
    threshold = max(.001, float(np.percentile(envelope, 93)) * .055)
    voiced = np.flatnonzero(envelope > threshold)
    if not len(voiced):
        return [], gain
    step = hop / rate
    # Merge short consonant gaps, retain rests between lines.
    breaks = np.flatnonzero(np.diff(voiced) * step >= .32)
    starts, ends = voiced[np.r_[0, breaks + 1]], voiced[np.r_[breaks, len(voiced) - 1]]
    phrases = [(round(float(a * step), 3), min(duration, round(float((b + 1) * step), 3)))
               for a, b in zip(starts, ends) if (b + 1 - a) * step >= .12]
    return phrases, gain


def _key(text: str) -> str:
    return re.sub(r"[\W_]", "", text.casefold())


def is_instrumental_marker(text: str) -> bool:
    return _key(text) in {
        "前奏", "间奏", "尾奏", "纯音乐", "伴奏", "纯伴奏", "过门", "音乐",
        "intro", "interlude", "outro", "instrumental", "instrumentalbreak", "music", "solo",
    }


def _pad(rows: list[dict], duration: float) -> list[dict]:
    for i, row in enumerate(rows):
        start, end = row["time_s"], row["end_s"]
        previous = rows[i - 1]["end_s"] if i else 0
        following = rows[i + 1]["time_s"] if i + 1 < len(rows) else duration
        row["clip_start_s"] = max(0, round(start - min(.18, max(0, start - previous) * .65), 3))
        row["clip_end_s"] = min(duration, round(end + min(.32, max(0, following - end) * .65), 3))
    return rows


def timed_lines(song: dict, lyrics: list[dict]) -> list[dict]:
    """Map synchronized lyrics to vocal time, correcting loose line cues against rests."""
    duration = song.get("vocal_duration_s") or song.get("duration_s", 0)
    offset = (song.get("vocal_offset_ms") or 0) / 1000
    phrases = song.get("vocal_phrases") or []
    starts, ends = [a for a, _ in phrases], [b for _, b in phrases]
    lines = []
    refrain_until = -1
    for row in lyrics:
        if row.get("is_meta") or not row["text"].strip():
            continue
        marker = _key(row["text"])
        if is_instrumental_marker(row["text"]) or marker in ("副歌", "chorus", "refrain", "主歌", "verse", "bridge"):
            refrain_until = row["time_s"] + 26 if marker in ("副歌", "chorus", "refrain") else -1
            continue
        words = row.get("words")
        start = (words[0]["start_s"] if words else row["time_s"]) + offset
        if start >= duration or (lines and start <= lines[-1]["time_s"] + .03):
            continue
        lines.append(dict(text=row["text"], time_s=max(0, round(start, 3)),
                          end_s=row.get("end_s", 0) + offset if row.get("end_s") else None))
        if row["time_s"] <= refrain_until:
            lines[-1]["refrain"] = True

    for i, row in enumerate(lines):
        start = row["time_s"]
        following = lines[i + 1]["time_s"] if i + 1 < len(lines) else duration
        explicit_end = row["end_s"]
        end = min(following, explicit_end or following)
        first = bisect_right(ends, start + .05)
        last = bisect_left(starts, min(following - .1, end + .35)) - 1
        if first <= last and starts[first] <= start + 1.0:
            if start - .3 <= starts[first] < following:
                start = max(starts[first], lines[i - 1]["end_s"] if i else 0)
            # An incomplete LRC or a long interlude must not pull later phrases
            # into its last line. Preserve long held notes as a single span.
            if not explicit_end:
                for k in range(first + 1, last + 1):
                    if starts[k] - ends[k - 1] > 2.5 or (following - start > 8 and starts[k] - start >= 3):
                        last = k - 1
                        break
            if ends[last] > start and ends[last] <= following + .3:
                end = min(following, max(ends[last], explicit_end or 0))
        row["time_s"] = start
        row["end_s"] = min(duration, max(start + .01, round(end, 3)))
    # Two consecutive repeated lines are a better chorus clue than a repeated word.
    keys = [_key(row["text"]) for row in lines]
    pairs = list(zip(keys, keys[1:]))
    counts = Counter(pairs)
    for i, pair in enumerate(pairs):
        if counts[pair] > 1 and min(map(len, pair)) >= 2:
            lines[i]["refrain"] = lines[i + 1]["refrain"] = True
    return _pad(lines, duration)


def phrases(song: dict) -> list[dict]:
    rows = [{"time_s": a, "end_s": b} for a, b in song.get("vocal_phrases", [])]
    return _pad(rows, song.get("vocal_duration_s") or song["duration_s"])


def candidates(rows: list[dict], target: float) -> list[dict]:
    """Score whole phrases around a soft target, preferring rests and coherent refrains."""
    target = min(25, max(15, target))
    ranked = []
    for i, first in enumerate(rows):
        start = first["clip_start_s"]
        before = first["time_s"] - rows[i - 1]["end_s"] if i else 1
        repeated = 0
        voiced = 0.0
        for j in range(i, min(i + 12, len(rows))):
            last = rows[j]
            end = last["clip_end_s"]
            length = end - start
            if length > target + 7 or (j > i and last["time_s"] - rows[j - 1]["end_s"] > 3):
                break
            repeated += bool(last.get("refrain"))
            voiced += last["end_s"] - last["time_s"]
            if length < 4 or voiced / length < .45:
                continue
            after = rows[j + 1]["time_s"] - last["end_s"] if j + 1 < len(rows) else 1
            refrain = repeated >= 2 and first.get("refrain") and repeated / (j - i + 1) >= .6
            onset = refrain and (not i or not rows[i - 1].get("refrain"))
            score = (min(1, before) + min(1, after) + voiced / length
                     - abs(length - target) * .22 + (1.8 if refrain else 0) + (.8 if onset else 0))
            ranked.append((score, start, end, "副歌候选" if refrain else "完整乐句" if "text" in first else "人声段落"))
    selected = []
    for _, start, end, label in sorted(ranked, key=lambda r: -r[0]):
        if any(min(end, c["end_s"]) - max(start, c["start_s"]) >
               .25 * min(end - start, c["end_s"] - c["start_s"]) for c in selected):
            continue
        selected.append(dict(start_s=start, end_s=end, label=label))
        if len(selected) == 3:
            break
    return selected


def match_lyric(lines: list[dict], request: str, *, relay: bool = False) -> int | None:
    # A quoted fragment can be shorter than the full line. Ignore quoted song titles.
    request = re.sub(r"《[^》]+》", "", request)
    quote = re.search(r"""[“‘「『"']([^”’」』"']{3,240})[”’」』"']""", request)
    query = _key(quote[1] if quote else request)
    matches = []
    for i, row in enumerate(lines):
        text = _key(row["text"])
        length = min(len(query), len(text))
        if length >= (3 if query == text else 4) and (text in query or query in text):
            matches.append((length, i))
    if not matches:
        return None
    best = max(length for length, _ in matches)
    indices = [i for length, i in matches if length == best]
    if relay:
        following = {_key(lines[i + 1]["text"]) for i in indices if i + 1 < len(lines)}
        if len(following) != 1:
            return None
    return indices[0]


def _excerpt(rows: list[dict], start: int, count: int) -> tuple[float, float] | None:
    if not 0 <= start < len(rows):
        return None
    first = rows[start]["clip_start_s"]
    end = rows[start]["clip_end_s"]
    for row in rows[start + 1:start + count]:
        if row["clip_start_s"] - end > 2.5 or row["clip_end_s"] - first > 25:
            break
        end = row["clip_end_s"]
    return first, end


def relay(lines: list[dict], line: str) -> tuple[float, float] | None:
    match = match_lyric(lines, line, relay=True)
    if match is None or match + 1 >= len(lines):
        return None
    return _excerpt(lines, match + 1, 4)


def choose(song: dict, lines: list[dict], request: str, avoid_start: float | None) -> tuple[float, float]:
    saved = song["highlight_start_s"], song["highlight_end_s"]
    if song.get("highlight_manual"):
        return saved
    options = song.get("highlight_candidates") or []
    if re.search(r"副歌|高潮|chorus", request, re.I):
        options = [c for c in options if c["label"] == "副歌候选"] or options
    choice = saved
    if options:
        option = next((c for c in options if avoid_start is None or abs(c["start_s"] - avoid_start) > 1),
                      options[0])
        choice = option["start_s"], option["end_s"]
    short = re.search(r"两句|二句|2句|几句|一小段|短一点|短短|一点点", request)
    match = match_lyric(lines, request) if request else None
    if match is not None:
        return _excerpt(lines, match, 2 if short else 4) or choice
    if short:
        rows = lines or phrases(song)
        if rows:
            index = min(range(len(rows)), key=lambda i: abs(rows[i]["clip_start_s"] - choice[0]))
            return _excerpt(rows, index, 2) or choice
    return choice
