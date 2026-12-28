"""Offline persistent worker for Qwen3-ASR lyrics transcription and Qwen3-ForcedAligner word alignment."""
from __future__ import annotations

import argparse
import contextlib
import json
import os
from pathlib import Path
import re
import sys
import tempfile
from typing import Callable, Sequence

ALIGNER_NAME = "Qwen3-ForcedAligner-0.6B"
_TOKEN_SPLIT_RE = re.compile(r"[A-Za-z0-9]+(?:'[A-Za-z0-9]+)?|[\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]|[^\s]")


def install_offline_hook() -> None:
    os.environ["HF_HUB_OFFLINE"] = "1"
    os.environ["TRANSFORMERS_OFFLINE"] = "1"
    os.environ["HF_HUB_DISABLE_TELEMETRY"] = "1"
    os.environ["MODELSCOPE_OFFLINE"] = "1"

    def _offline(event: str, _args) -> None:
        if event in ("socket.connect", "socket.sendto", "socket.getaddrinfo"):
            raise PermissionError("请先通过安装程序准备好本地歌词与对轴模型")
    sys.addaudithook(_offline)


def _detect_aligner_language(text: str) -> str:
    """Choose canonical Qwen3ForcedAligner language tag from the lyric script."""
    if re.search(r"[\u3040-\u30ff]", text):
        return "Japanese"
    if re.search(r"[\uac00-\ud7af]", text):
        return "Korean"
    if re.search(r"[\u4e00-\u9fff]", text):
        return "Chinese"
    return "English"


def _format_ts(seconds: float) -> str:
    total_cs = round(max(0.0, float(seconds)) * 100)
    mins, rem = divmod(total_cs, 6000)
    return f"{mins:02d}:{rem // 100:02d}.{rem % 100:02d}"


def _format_lrc_output(meta_lines: Sequence[dict], aligned_lines: Sequence[dict]) -> str:
    combined = []
    for m in meta_lines:
        combined.append({"time_s": float(m.get("time_s") or 0.0), "text": str(m.get("text") or ""), "is_meta": True})
    for ln in aligned_lines:
        combined.append(ln)
    combined.sort(key=lambda row: float(row.get("time_s", 0.0)))
    out: list[str] = []
    for row in combined:
        ts = _format_ts(float(row.get("time_s", 0.0)))
        words = row.get("words") or []
        if words and not row.get("is_meta"):
            parts = []
            last_end = 0.0
            for w in words:
                st = float(w["start_s"])
                en = max(st, float(w["end_s"]))
                parts.append(f"<{_format_ts(st)}>{w['text']}")
                last_end = max(last_end, en)
            parts.append(f"<{_format_ts(last_end)}>")
            out.append(f"[{ts}]" + "".join(parts))
        else:
            out.append(f"[{ts}]{str(row.get('text') or '').strip()}")
    return "\n".join(out) + ("\n" if out else "")


_OPEN_PUNCT = set("“‘《「『（([【<")
_TRAIL_PUNCT = set(".,!?;:，。！？；：、…~—”’》」』）)]】>")


def _split_display_units(line_text: str) -> list[str]:
    """Split a lyric line into display units while preserving spaces and attaching punctuation."""
    raw = (line_text or "").strip()
    if not raw:
        return []
    units: list[str] = []
    leading_prefix = ""
    idx = 0
    while idx < len(raw):
        ch = raw[idx]
        if ch.isspace():
            if units and not units[-1].endswith(" "):
                units[-1] += " "
            idx += 1
            continue
        if ch in _OPEN_PUNCT:
            leading_prefix += ch
            idx += 1
            continue
        m = re.match(r"[A-Za-z0-9]+(?:['-][A-Za-z0-9]+)*", raw[idx:])
        if m:
            tok = leading_prefix + m.group(0)
            leading_prefix = ""
            idx += len(m.group(0))
            while idx < len(raw) and raw[idx] in _TRAIL_PUNCT:
                tok += raw[idx]
                idx += 1
            units.append(tok)
            continue
        if ch in _TRAIL_PUNCT and units:
            units[-1] = units[-1].rstrip(" ") + ch + (" " if units[-1].endswith(" ") else "")
            idx += 1
            continue
        tok = leading_prefix + ch
        leading_prefix = ""
        idx += 1
        while idx < len(raw) and raw[idx] in _TRAIL_PUNCT:
            tok += raw[idx]
            idx += 1
        units.append(tok)
    if leading_prefix:
        if units:
            units[-1] += leading_prefix
        else:
            units.append(leading_prefix)
    if units:
        units[-1] = units[-1].rstrip(" ")
    return units


def _norm_unit(text: str) -> str:
    return re.sub(r"[\s.,!?;:，。！？；：、…~—\"'“”‘’《》「」『』()（）\[\]【】<>♪♫★☆-]+", "", (text or "").lower())


def map_aligned_tokens_to_lines(
    sung_lines: Sequence[dict],
    aligned_tokens: Sequence[dict],
    *,
    min_start_s: float = 0.0,
) -> list[dict]:
    """Map flat forced-aligned tokens back onto known lyric lines without dropping characters or spaces."""
    flat_tokens: list[dict] = []
    for tok in aligned_tokens:
        txt = str(tok.get("text") or "").strip()
        st = round(max(0.0, float(tok.get("start_s", 0.0))), 3)
        en = round(max(st + 0.04, float(tok.get("end_s", st + 0.25))), 3)
        norm = _norm_unit(txt)
        if not norm:
            continue
        # If aligner merged multiple CJK characters into one token, split evenly by character.
        if len(norm) > 1 and all("\u4e00" <= c <= "\u9fff" for c in norm):
            step = (en - st) / len(norm)
            for k, ch in enumerate(norm):
                flat_tokens.append({"norm": ch, "start_s": round(st + k * step, 3), "end_s": round(st + (k + 1) * step, 3)})
        else:
            flat_tokens.append({"norm": norm, "start_s": st, "end_s": en})

    cursor = 0
    last_time = max(0.0, float(min_start_s))
    results: list[dict] = []
    for line in sung_lines:
        text = str(line.get("text") or "").strip()
        if not text:
            continue
        units = _split_display_units(text)
        line_hint = line.get("time_s")
        words: list[dict] = []
        for u in units:
            unorm = _norm_unit(u)
            if not unorm:
                # Non-sung symbol/punctuation unit: carry current timeline without consuming a sung token.
                st = float(line_hint) if (not words and line_hint is not None and float(line_hint) >= last_time) else last_time
                en = round(st + 0.04, 3)
                words.append({"start_s": round(st, 3), "end_s": en, "text": u})
                last_time = en
                continue
            matched = None
            # Search within a bounded lookahead window so one skipped token never desyncs the whole song.
            for probe in range(cursor, min(len(flat_tokens), cursor + 8)):
                tnorm = flat_tokens[probe]["norm"]
                if tnorm == unorm or unorm.startswith(tnorm) or tnorm.startswith(unorm):
                    matched = flat_tokens[probe]
                    cursor = probe + 1
                    break
            if matched is None and cursor < len(flat_tokens):
                matched = flat_tokens[cursor]
                cursor += 1
            if matched is not None:
                st = max(last_time, matched["start_s"])
                en = max(st + 0.04, matched["end_s"])
            else:
                st = max(last_time, float(line_hint)) if (not words and line_hint is not None) else last_time
                en = round(st + 0.28, 3)
            words.append({"start_s": round(st, 3), "end_s": round(en, 3), "text": u})
            last_time = en
        if words:
            results.append({
                "time_s": words[0]["start_s"],
                "end_s": words[-1]["end_s"],
                "text": text,
                "words": words,
            })
    return results


def detect_vocal_regions(
    audio_path: Path,
    duration_s: float,
    *,
    max_region_s: float = 28.0,
    min_silence_s: float = 0.75,
) -> list[tuple[float, float]]:
    """Detect active vocal phrase regions via RMS energy VAD, skipping silent intros and interludes."""
    import numpy as np
    import soundfile as sf

    total = max(1.0, float(duration_s))
    try:
        with sf.SoundFile(audio_path) as audio:
            sr = int(audio.samplerate)
            frames = len(audio)
            if sr <= 0 or frames <= 0:
                return [(0.0, total)]
            total = max(total, frames / float(sr))
            hop = max(1, int(round(sr * 0.05)))  # 50 ms frame step
            db_list: list[float] = []
            for block in audio.blocks(blocksize=hop * 40, dtype="float32", always_2d=True):
                mono = block.mean(axis=1)
                if block.shape[1] > 1:
                    power = np.einsum("ij,ij->j", block, block)
                    loudest = int(np.argmax(power))
                    if power[loudest] > 0 and float(np.dot(mono, mono)) < 0.1 * float(power[loudest]):
                        mono = block[:, loudest]
                usable = (len(mono) // hop) * hop
                if usable <= 0:
                    continue
                chunks = mono[:usable].reshape(-1, hop)
                rms_sq = np.mean(np.square(chunks), axis=1)
                db_list.extend((10.0 * np.log10(rms_sq + 1e-12)).tolist())
    except Exception:
        return [(0.0, total)]

    if not db_list:
        return [(0.0, total)]
    db = np.asarray(db_list, dtype=np.float64)
    peak_db = float(np.percentile(db, 98))
    if peak_db < -48.0:
        return [(0.0, total)]

    # Adaptive voice activity threshold: ignore low reverb tail & quiet instrumental bleed.
    thresh = max(-40.0, peak_db - 26.0)
    voiced = db >= thresh
    step_s = 0.05

    # Extract raw voiced spans.
    raw_spans: list[tuple[float, float]] = []
    in_span = False
    s_idx = 0
    for i, flag in enumerate(voiced):
        if flag and not in_span:
            in_span = True
            s_idx = i
        elif not flag and in_span:
            in_span = False
            if (i - s_idx) * step_s >= 0.20:
                raw_spans.append((s_idx * step_s, i * step_s))
    if in_span and (len(voiced) - s_idx) * step_s >= 0.20:
        raw_spans.append((s_idx * step_s, len(voiced) * step_s))

    if not raw_spans:
        return [(0.0, total)]

    # Merge spans separated by short pauses (< min_silence_s) while keeping each phrase <= max_region_s.
    merged: list[tuple[float, float]] = []
    for st, en in raw_spans:
        if merged and (st - merged[-1][1]) < min_silence_s and (en - merged[-1][0]) <= max_region_s:
            merged[-1] = (merged[-1][0], en)
        else:
            merged.append((st, en))

    # Split any overly long continuous region (> max_region_s) at its quietest internal energy dip.
    final_regions: list[tuple[float, float]] = []
    for st, en in merged:
        cur_st = st
        while (en - cur_st) > max_region_s:
            lo = int((cur_st + max_region_s * 0.45) / step_s)
            hi = min(len(db) - 1, int((cur_st + max_region_s * 0.95) / step_s))
            if hi > lo:
                dip = lo + int(np.argmin(db[lo:hi + 1]))
                cut = dip * step_s
            else:
                cut = cur_st + max_region_s
            final_regions.append((cur_st, cut))
            cur_st = cut
        final_regions.append((cur_st, en))

    # Pad each region slightly without crossing neighbors.
    pad = 0.28
    padded: list[tuple[float, float]] = []
    for idx, (st, en) in enumerate(final_regions):
        prev_end = final_regions[idx - 1][1] if idx > 0 else 0.0
        next_start = final_regions[idx + 1][0] if idx + 1 < len(final_regions) else total
        p_st = max(0.0, prev_end, st - pad) if idx > 0 else max(0.0, st - pad)
        p_en = min(total, next_start, en + pad) if idx + 1 < len(final_regions) else min(total, en + pad)
        if p_en - p_st >= 0.35:
            padded.append((round(p_st, 3), round(p_en, 3)))
    return padded or [(0.0, total)]


def split_asr_phrase_lines(raw_text: str, *, max_chars: int = 20) -> list[str]:
    """Split ASR output cleanly into readable lyric lines (breaking long comma-joined clauses too)."""
    primary = [p.strip() for p in re.split(r"[。！？!?；;\n]+", str(raw_text or "")) if p.strip()]
    lines: list[str] = []
    for seg in primary:
        if len(seg) <= max_chars:
            lines.append(seg)
            continue
        clauses = [c.strip() for c in re.split(r"[，,、]+", seg) if c.strip()]
        if len(clauses) <= 1:
            lines.append(seg)
            continue
        buf = ""
        for cl in clauses:
            if not buf:
                buf = cl
            elif len(buf) + 1 + len(cl) <= max_chars:
                buf = f"{buf}，{cl}"
            else:
                lines.append(buf)
                buf = cl
        if buf:
            lines.append(buf)
    return lines


def sanitize_aligned_lines(
    lines: Sequence[dict],
    *,
    win_start_s: float = 0.0,
    win_end_s: float | None = None,
) -> list[dict]:
    """Repair ForcedAligner collapse (0.04s bursts) and interlude smearing (>2.6s per non-final char)."""
    cleaned: list[dict] = []
    prev_end = max(0.0, float(win_start_s))
    for ln_idx, ln in enumerate(lines):
        words = [dict(w) for w in (ln.get("words") or [])]
        if not words:
            cleaned.append(dict(ln))
            continue

        # 1. Detect collapsed runs (>= 3 consecutive words, or all words in a >=2-char line, all <= 0.065s).
        n = len(words)
        i = 0
        while i < n:
            j = i
            while j < n and (float(words[j]["end_s"]) - float(words[j]["start_s"])) <= 0.065:
                j += 1
            run_len = j - i
            if run_len >= 3 or (run_len == n and n >= 2):
                run_start = float(words[i]["start_s"])
                # If the word immediately after the burst is followed by a huge blank (>1.5s), absorb that blank too.
                end_idx = j
                while (
                    end_idx < n
                    and (end_idx - j) <= 2
                    and end_idx + 1 < n
                    and (float(words[end_idx + 1]["start_s"]) - float(words[end_idx]["start_s"])) >= 1.5
                ):
                    end_idx += 1
                next_anchor = (
                    float(words[end_idx]["start_s"])
                    if end_idx < n
                    else (
                        float(lines[ln_idx + 1]["words"][0]["start_s"])
                        if (ln_idx + 1 < len(lines) and lines[ln_idx + 1].get("words"))
                        else (float(win_end_s) if win_end_s is not None else run_start + (end_idx - i) * 0.35)
                    )
                )
                if win_end_s is not None:
                    next_anchor = min(next_anchor, float(win_end_s))
                span_count = end_idx - i
                avail = max(0.0, next_anchor - run_start)
                target_span = min(avail, span_count * 0.38)
                if target_span > span_count * 0.075:
                    step = target_span / span_count
                    for k in range(span_count):
                        st = round(run_start + k * step, 3)
                        en = round(run_start + (k + 1) * step, 3)
                        words[i + k]["start_s"] = st
                        words[i + k]["end_s"] = max(st + 0.05, en)
                elif i == 0 and end_idx == n and (run_start - prev_end) >= span_count * 0.25:
                    # Collapsed at the very tail of a window before silence: pull backward into the preceding gap.
                    tail_end = min(next_anchor, max(run_start + 0.12, float(words[-1]["end_s"])))
                    back_span = min(tail_end - prev_end, span_count * 0.38)
                    if back_span > span_count * 0.075:
                        base_st = max(prev_end, tail_end - back_span)
                        step = back_span / span_count
                        for k in range(span_count):
                            st = round(base_st + k * step, 3)
                            en = round(base_st + (k + 1) * step, 3)
                            words[k]["start_s"] = st
                            words[k]["end_s"] = max(st + 0.05, en)
            i = max(j, i + 1)

        # 1b. Repair intra-line interlude cliffs (1-3 orphan words stranded or stretched >= 2.1s away from line body).
        if n >= 4:
            # Leading orphan(s) stranded or stretched before a long gap
            for split_k in range(1, min(4, n - 2)):
                gap = float(words[split_k]["start_s"]) - float(words[split_k - 1]["end_s"])
                step_span = float(words[split_k]["start_s"]) - float(words[split_k - 1]["start_s"])
                if gap >= 2.2 or step_span >= 2.1:
                    body_start = float(words[split_k]["start_s"])
                    cadence = 0.28
                    new_first = max(prev_end, body_start - split_k * cadence)
                    step = max(0.06, (body_start - new_first) / split_k)
                    for m in range(split_k):
                        st = round(new_first + m * step, 3)
                        en = round(min(body_start, st + step), 3)
                        words[m]["start_s"] = st
                        words[m]["end_s"] = max(st + 0.05, en)
                    break
            # Trailing orphan(s) flung past a long interlude gap
            for tail_len in range(1, min(4, n - 2)):
                split_k = n - tail_len
                gap = float(words[split_k]["start_s"]) - float(words[split_k - 1]["end_s"])
                step_span = float(words[split_k]["start_s"]) - float(words[split_k - 1]["start_s"])
                if gap >= 2.5 or step_span >= 2.5:
                    anchor = min(float(words[split_k - 1]["end_s"]), float(words[split_k - 1]["start_s"]) + 0.65)
                    words[split_k - 1]["end_s"] = round(max(float(words[split_k - 1]["start_s"]) + 0.05, anchor), 3)
                    cadence = 0.28
                    for m in range(tail_len):
                        st = round(anchor + m * cadence, 3)
                        en = round(st + cadence, 3)
                        words[split_k + m]["start_s"] = st
                        words[split_k + m]["end_s"] = en
                    break

        # 2. Repair severe uniform interlude smearing (entire line stretched > 1.05s/char on >= 6 chars).
        total_span = float(words[-1]["end_s"]) - float(words[0]["start_s"])
        if n >= 6 and (total_span / n) > 1.05:
            durs = [float(w["end_s"]) - float(w["start_s"]) for w in words]
            long_count = sum(1 for d in durs if d >= 0.95)
            if long_count >= int(n * 0.7):
                # Keep anchor at start and compact smeared syllables to natural singing cadence (~0.45s/char).
                base_st = max(prev_end, float(words[0]["start_s"]))
                capped_total = min(total_span, n * 0.48)
                step = capped_total / n
                for k, w in enumerate(words):
                    w["start_s"] = round(base_st + k * step, 3)
                    w["end_s"] = round(base_st + (k + 1) * step, 3)

        # 3. Enforce strict monotonicity and cap non-final mid-line gap stretches (> 3.0s on single char).
        for k, w in enumerate(words):
            st = max(prev_end, float(w["start_s"]))
            en = max(st + 0.04, float(w["end_s"]))
            max_dur = 4.2 if k == n - 1 else 2.6
            if en - st > max_dur:
                en = round(st + max_dur, 3)
            w["start_s"] = round(st, 3)
            w["end_s"] = round(en, 3)
            prev_end = w["end_s"]

        row = dict(ln)
        row["words"] = words
        row["time_s"] = words[0]["start_s"]
        row["end_s"] = words[-1]["end_s"]
        cleaned.append(row)
    return cleaned


def _has_vad_silence_between(
    t_prev: float,
    t_curr: float,
    vocal_regions: Sequence[tuple[float, float]] | None,
    *,
    min_silence_s: float = 0.95,
) -> bool:
    if not vocal_regions or len(vocal_regions) < 2 or t_curr <= t_prev:
        return False
    for idx in range(len(vocal_regions) - 1):
        r0_end = float(vocal_regions[idx][1])
        r1_start = float(vocal_regions[idx + 1][0])
        if (r1_start - r0_end) >= min_silence_s and t_prev <= r0_end + 0.65 and r1_start - 0.65 <= t_curr:
            return True
    return False


def chunk_alignment_windows(
    sung_lines: Sequence[dict],
    duration_s: float,
    *,
    max_window_s: float = 45.0,
    vocal_regions: Sequence[tuple[float, float]] | None = None,
) -> list[dict]:
    """Split songs into compact gap- and repeat-aware audio slices so Qwen3-ForcedAligner never collapses."""
    lines = list(sung_lines)
    if not lines:
        return []
    total = max(1.0, float(duration_s))
    has_ts = all(ln.get("time_s") is not None for ln in lines)

    if has_ts:
        ts_vals = [max(0.0, min(total, float(ln["time_s"]))) for ln in lines]
        norm_texts = [_norm_unit(str(ln.get("text") or "")) for ln in lines]
        has_dup_text = len([t for t in norm_texts if t]) != len({t for t in norm_texts if t})
        max_gap = max((ts_vals[k] - ts_vals[k - 1] for k in range(1, len(ts_vals))), default=0.0)
        if total <= max_window_s and len(lines) <= 6 and not has_dup_text and max_gap < 5.0:
            first_t = ts_vals[0]
            w_start = max(0.0, first_t - 1.8) if first_t >= 2.5 else 0.0
            w_end = min(total, float(vocal_regions[-1][1]) + 0.8) if vocal_regions else total
            return [{"start_s": round(w_start, 3), "end_s": round(max(w_start + 1.0, w_end), 3), "lines": lines}]

        windows: list[dict] = []
        target_span = max(12.0, min(max_window_s - 6.0, 22.0))
        bucket: list[dict] = []
        bucket_texts: set[str] = set()
        b_start_t = ts_vals[0]
        prev_t = b_start_t
        vocal_end_cap = (min(total, float(vocal_regions[-1][1]) + 0.8) if vocal_regions else total)

        def flush_bucket(next_line_t: float | None) -> None:
            if not bucket:
                return
            first_t = max(0.0, float(bucket[0]["time_s"]))
            last_t = max(first_t, float(bucket[-1]["time_s"]))
            w_start = max(0.0, first_t - (1.4 if len(bucket) == 1 else 2.0))
            est_tail = max(4.2, min(12.0, len(str(bucket[-1].get("text") or "")) * 0.55 + 2.2))
            if next_line_t is not None:
                natural_end = min(next_line_t + 0.65, last_t + est_tail)
            else:
                natural_end = min(vocal_end_cap, last_t + est_tail + 4.0)
            w_end = min(total, w_start + max_window_s, max(w_start + 2.5, natural_end))

            if vocal_regions:
                if len(bucket) == 1:
                    # Single isolated line (e.g. repeated chorus burst): hug its own VAD phrase tightly.
                    best_region = None
                    best_dist = 999.0
                    for r_st, r_en in vocal_regions:
                        if r_en < first_t - 1.0 or r_st > (next_line_t if next_line_t is not None else total) + 0.5:
                            continue
                        dist = abs(r_st - first_t)
                        if dist <= 2.2 and (r_en - r_st) <= 12.0 and dist < best_dist:
                            best_region = (r_st, r_en)
                            best_dist = dist
                    if best_region is not None:
                        r_st, r_en = best_region
                        w_start = max(0.0, r_st - 0.3)
                        cap_end = min(total, next_line_t + 0.4) if next_line_t is not None else vocal_end_cap
                        w_end = min(cap_end, w_start + max_window_s, max(w_start + 1.2, r_en + 0.35))
                else:
                    for r_st, r_en in vocal_regions:
                        if r_st <= first_t <= r_en and (first_t - r_st) <= 3.0:
                            w_start = max(0.0, min(w_start, r_st - 0.3))
                            break
                    for r_st, r_en in vocal_regions:
                        if r_st <= w_end <= r_en and (r_en - w_start) <= max_window_s:
                            ext_cap = min(total, next_line_t + 0.8) if next_line_t is not None else vocal_end_cap
                            w_end = min(ext_cap, r_en + 0.35)
                            break
                    # Before a long interlude (>= 5s to next line), cap w_end tightly to the last voiced phrase end.
                    if next_line_t is not None and (next_line_t - last_t) >= 5.0:
                        for r_st, r_en in vocal_regions:
                            if r_st <= last_t + 1.0 and r_en >= last_t and r_en < next_line_t - 1.5:
                                w_end = min(w_end, r_en + 0.35)
                                break
            windows.append({"start_s": round(w_start, 3), "end_s": round(max(w_start + 0.8, w_end), 3), "lines": list(bucket)})

        for idx, ln in enumerate(lines):
            t = ts_vals[idx]
            nt = norm_texts[idx]
            gap = t - prev_t
            span = t - b_start_t
            should_break = bool(bucket) and (
                span >= target_span
                or (span >= 10.0 and gap >= 4.0)
                or (gap >= 7.0)
                or (bool(nt) and nt in bucket_texts)
                or (gap >= 2.8 and _has_vad_silence_between(prev_t, t, vocal_regions, min_silence_s=0.95))
            )
            if should_break:
                flush_bucket(t)
                bucket = [ln]
                bucket_texts = {nt} if nt else set()
                b_start_t = t
            else:
                bucket.append(ln)
                if nt:
                    bucket_texts.add(nt)
            prev_t = t
        flush_bucket(None)
        return windows

    # Plain-text lyrics without timestamps: anchor over detected active vocal span to skip silent intro/outro.
    active_start = 0.0
    active_end = total
    if vocal_regions:
        active_start = max(0.0, float(vocal_regions[0][0]) - 0.5)
        active_end = min(total, float(vocal_regions[-1][1]) + 0.8)
    active_span = max(1.0, active_end - active_start)
    plain_win = max(max_window_s, 75.0)
    if active_span <= plain_win:
        return [{"start_s": round(active_start, 3), "end_s": round(active_end, 3), "lines": lines}]

    overlap = min(3.0, plain_win * 0.05)
    core_span = max(15.0, plain_win - 2.0 * overlap)
    n_win = max(2, int((active_span + core_span - 1e-6) // core_span) + 1)
    while (active_span / n_win) + 2.0 * overlap > plain_win:
        n_win += 1
    span = active_span / n_win
    # Weight line distribution by character count for more balanced plain-text chunks.
    weights = [max(1, len(str(ln.get("text") or "").strip())) for ln in lines]
    total_w = sum(weights)
    windows = []
    line_cursor = 0
    cum_w = 0
    for idx in range(n_win):
        target_w = total_w * (idx + 1) / n_win
        chunk: list[dict] = []
        while line_cursor < len(lines) and (idx == n_win - 1 or cum_w < target_w or not chunk):
            chunk.append(lines[line_cursor])
            cum_w += weights[line_cursor]
            line_cursor += 1
        if not chunk:
            continue
        w_start = max(0.0, active_start + idx * span - (overlap if idx > 0 else 0.0))
        w_end = min(total, w_start + plain_win, active_start + (idx + 1) * span + (overlap if idx + 1 < n_win else 0.0))
        windows.append({"start_s": round(w_start, 3), "end_s": round(w_end, 3), "lines": chunk})
    return windows


def _write_audio_slice(source: Path, start_s: float, end_s: float, dest: Path) -> None:
    import numpy as np
    import soundfile as sf

    with sf.SoundFile(source) as audio:
        rate = int(audio.samplerate)
        total_frames = len(audio)
        if total_frames <= 0:
            sf.write(dest, np.zeros(max(1, rate // 10), dtype=np.float32), max(8000, rate), subtype="PCM_16")
            return
        i0 = max(0, min(total_frames - 1, int(round(start_s * rate))))
        i1 = max(i0 + 1, min(total_frames, int(round(end_s * rate))))
        audio.seek(i0)
        data = audio.read(i1 - i0, dtype="float32", always_2d=True)
    mono = data.mean(axis=1)
    if data.shape[1] > 1:
        power = np.einsum("ij,ij->j", data, data)
        loudest = int(np.argmax(power))
        if power[loudest] > 0 and float(np.dot(mono, mono)) < 0.1 * float(power[loudest]):
            mono = data[:, loudest]
    sf.write(dest, mono, rate, subtype="PCM_16")


def _estimate_global_hint_offset(aligned_lines: Sequence[dict], sung_lines: Sequence[dict]) -> float:
    """Estimate a consistent global offset between imported LRC line hints and aligned timestamps."""
    diffs = [
        float(aln["time_s"]) - float(src["time_s"])
        for aln, src in zip(aligned_lines, sung_lines)
        if src.get("time_s") is not None and aln.get("words")
    ]
    if len(diffs) < 3:
        return 0.0
    ordered = sorted(diffs)
    med = ordered[len(ordered) // 2]
    if abs(med) > 4.0:
        return 0.0
    consistent = sum(1 for d in diffs if abs(d - med) <= 1.4)
    return round(med, 3) if (consistent / len(diffs)) >= 0.55 else 0.0


def _line_alignment_issues(
    line: dict,
    expected_t: float | None,
    next_expected_t: float | None,
    vocal_end_s: float | None,
) -> list[str]:
    issues: list[str] = []
    words = line.get("words") or []
    if not words:
        return issues
    st = float(line.get("time_s", words[0]["start_s"]))
    en = float(line.get("end_s", words[-1]["end_s"]))
    if expected_t is not None and abs(st - expected_t) > 2.4:
        issues.append("drift")
    if next_expected_t is not None and st > next_expected_t + 1.0:
        issues.append("slot_overflow")
    if vocal_end_s is not None and en > vocal_end_s + 0.9:
        issues.append("silence_overflow")
    slot_avail = (next_expected_t - expected_t) if (expected_t is not None and next_expected_t is not None) else 2.0
    short_run = 0
    max_short_run = 0
    for w in words:
        if (float(w["end_s"]) - float(w["start_s"])) <= 0.065:
            short_run += 1
            max_short_run = max(max_short_run, short_run)
        else:
            short_run = 0
    if slot_avail >= 0.8 and (max_short_run >= 3 or (len(words) >= 2 and max_short_run == len(words))):
        issues.append("collapsed")
    for k in range(len(words) - 1):
        if (float(words[k + 1]["start_s"]) - float(words[k]["start_s"])) >= 2.2:
            issues.append("word_cliff")
            break
    return issues


def _voiced_subspan_in_slot(
    vocal_regions: Sequence[tuple[float, float]] | None,
    slot_start: float,
    slot_end: float,
) -> tuple[float, float]:
    s0 = max(0.0, float(slot_start))
    s1 = max(s0 + 0.35, float(slot_end))
    if not vocal_regions:
        return s0, s1
    overlaps: list[tuple[float, float]] = []
    for r_st, r_en in vocal_regions:
        ov0 = max(s0, float(r_st))
        ov1 = min(s1, float(r_en))
        if ov1 - ov0 >= 0.2:
            overlaps.append((ov0, ov1))
    if not overlaps:
        return s0, s1
    v0 = overlaps[0][0]
    v1 = overlaps[-1][1]
    if v1 - v0 < 0.35:
        return s0, s1
    return round(v0, 3), round(v1, 3)


def _distribute_line_over_slot(text: str, slot_start: float, slot_end: float) -> dict:
    units = _split_display_units(text)
    if not units:
        units = [text.strip() or " "]
    s0 = max(0.0, float(slot_start))
    s1 = max(s0 + max(0.35, len(units) * 0.08), float(slot_end))
    step = (s1 - s0) / len(units)
    words: list[dict] = []
    for k, u in enumerate(units):
        st = round(s0 + k * step, 3)
        en = round(s0 + (k + 1) * step, 3)
        words.append({"start_s": st, "end_s": max(st + 0.04, en), "text": u})
    return {
        "time_s": words[0]["start_s"],
        "end_s": words[-1]["end_s"],
        "text": text.strip(),
        "words": words,
    }


def repair_drifted_lines(
    aligned_lines: Sequence[dict],
    sung_lines: Sequence[dict],
    vocal_regions: Sequence[tuple[float, float]] | None,
    duration_s: float,
    *,
    align_single_fn: Callable[[dict, float, float], dict | None] | None = None,
) -> list[dict]:
    """Detect drifted/collapsed/overflowing lines against imported LRC hints and locally re-align or voiced-fit."""
    if not aligned_lines or len(aligned_lines) != len(sung_lines):
        return [dict(ln) for ln in aligned_lines]
    total = max(1.0, float(duration_s))
    vocal_end_s = min(total, float(vocal_regions[-1][1])) if vocal_regions else total
    hints = [ln.get("time_s") for ln in sung_lines]
    has_hints = all(h is not None for h in hints) and (max(float(h) for h in hints) - min(float(h) for h in hints)) >= 2.0
    if not has_hints:
        return [dict(ln) for ln in aligned_lines]

    global_offset = _estimate_global_hint_offset(aligned_lines, sung_lines)
    out: list[dict] = []
    for idx, (aln, src) in enumerate(zip(aligned_lines, sung_lines)):
        prev_end = float(out[-1]["end_s"]) if out else 0.0
        expected_t = max(0.0, float(src["time_s"]) + global_offset)
        next_expected_t = (
            max(expected_t + 0.5, float(sung_lines[idx + 1]["time_s"]) + global_offset)
            if idx + 1 < len(sung_lines)
            else None
        )
        issues = _line_alignment_issues(aln, expected_t, next_expected_t, vocal_end_s)
        if not issues:
            # Keep clean line, just enforce strict monotonicity if an earlier line shifted.
            if float(aln["time_s"]) >= prev_end:
                out.append(dict(aln))
            else:
                out.extend(sanitize_aligned_lines([aln], win_start_s=prev_end, win_end_s=min(total, vocal_end_s + 0.5)))
            continue

        slot_start = max(prev_end, expected_t - 1.1)
        if next_expected_t is not None:
            slot_end = min(total, vocal_end_s + 0.35, max(slot_start + 0.9, next_expected_t + 0.55))
        else:
            slot_end = min(total, max(slot_start + 0.9, vocal_end_s + 0.35))

        repaired: dict | None = None
        if align_single_fn is not None and slot_end - slot_start >= 0.6:
            cand = align_single_fn(src, slot_start, slot_end)
            if cand and cand.get("words"):
                cand = sanitize_aligned_lines([cand], win_start_s=prev_end, win_end_s=slot_end)[0]
                cand_issues = _line_alignment_issues(cand, expected_t, next_expected_t, vocal_end_s)
                if not cand_issues and float(cand["end_s"]) <= slot_end + 0.25:
                    repaired = cand

        if repaired is None:
            fb_start = max(prev_end, expected_t - 0.35)
            fb_end = min(vocal_end_s, next_expected_t - 0.08) if next_expected_t is not None else vocal_end_s
            if fb_end <= fb_start + 0.35:
                fb_end = min(total, fb_start + max(0.6, len(_split_display_units(src["text"])) * 0.32))
            v_st, v_en = _voiced_subspan_in_slot(vocal_regions, fb_start, fb_end)
            # Keep voiced span bounded to reasonable singing cadence (avoid stretching 3 chars across 8s).
            n_u = max(1, len(_split_display_units(src["text"])))
            v_en = min(v_en, v_st + max(1.2, n_u * 1.15))
            repaired = _distribute_line_over_slot(src["text"], v_st, v_en)
        out.append(repaired)
    return out


class _QwenAlignerBackend:
    def __init__(self, device: str, models_dir: Path):
        import torch
        from qwen_asr import Qwen3ForcedAligner

        use_cuda = device == "cuda" and torch.cuda.is_available()
        dtype = torch.bfloat16 if (use_cuda and torch.cuda.is_bf16_supported()) else (torch.float16 if use_cuda else torch.float32)
        model_path = models_dir / "lyrics" / ALIGNER_NAME
        self.model = Qwen3ForcedAligner.from_pretrained(
            str(model_path),
            dtype=dtype,
            device_map="cuda:0" if use_cuda else "cpu",
            local_files_only=True,
        )

    def _align_slice(self, audio_path: Path, slice_wav: Path, start_s: float, end_s: float, lines: Sequence[dict]) -> list[dict]:
        _write_audio_slice(audio_path, start_s, end_s, slice_wav)
        text_blob = "\n".join(str(ln["text"]) for ln in lines)
        lang = _detect_aligner_language(text_blob)
        raw_res = self.model.align(audio=str(slice_wav), text=text_blob, language=lang)
        tokens: list[dict] = []
        seq = raw_res[0] if isinstance(raw_res, (list, tuple)) and raw_res else raw_res
        for item in (seq or []):
            if hasattr(item, "text"):
                t_text = item.text or ""
            elif isinstance(item, dict):
                t_text = item.get("text") or ""
            else:
                t_text = ""
            st = getattr(item, "start_time", None)
            if st is None and isinstance(item, dict):
                st = item.get("start_time", item.get("start_s", 0.0))
            en = getattr(item, "end_time", None)
            if en is None and isinstance(item, dict):
                en = item.get("end_time", item.get("end_s", st))
            tokens.append({
                "text": str(t_text),
                "start_s": float(st or 0.0) + start_s,
                "end_s": float(en or st or 0.0) + start_s,
            })
        return tokens

    def align(self, audio_path: Path, sung_lines: Sequence[dict], duration_s: float, on_progress: Callable[[int], None]) -> list[dict]:
        regions = detect_vocal_regions(audio_path, duration_s)
        windows = chunk_alignment_windows(sung_lines, duration_s, max_window_s=45.0, vocal_regions=regions)
        all_lines: list[dict] = []
        min_start_s = 0.0
        with tempfile.TemporaryDirectory(prefix="qwen-align-") as tmp:
            for idx, win in enumerate(windows):
                slice_wav = Path(tmp) / f"win_{idx}.wav"
                tokens = self._align_slice(audio_path, slice_wav, win["start_s"], win["end_s"], win["lines"])
                mapped = map_aligned_tokens_to_lines(win["lines"], tokens, min_start_s=min_start_s)
                mapped = sanitize_aligned_lines(mapped, win_start_s=min_start_s, win_end_s=win["end_s"])
                if mapped:
                    min_start_s = max(min_start_s, float(mapped[-1]["end_s"]))
                    all_lines.extend(mapped)
                on_progress(min(94, round((idx + 1) * 94 / max(1, len(windows)))))

            repair_counter = [0]

            def _realign_single(src_line: dict, slot_st: float, slot_en: float) -> dict | None:
                repair_counter[0] += 1
                rep_wav = Path(tmp) / f"repair_{repair_counter[0]}.wav"
                toks = self._align_slice(audio_path, rep_wav, slot_st, slot_en, [src_line])
                res = map_aligned_tokens_to_lines([src_line], toks, min_start_s=slot_st)
                return res[0] if res else None

            all_lines = repair_drifted_lines(
                all_lines,
                sung_lines,
                regions,
                duration_s,
                align_single_fn=_realign_single,
            )
        on_progress(100)
        return all_lines


class _QwenTranscriberBackend:
    def __init__(self, device: str, models_dir: Path, asr_model: str):
        import torch
        from qwen_asr import Qwen3ASRModel

        use_cuda = device == "cuda" and torch.cuda.is_available()
        dtype = torch.bfloat16 if (use_cuda and torch.cuda.is_bf16_supported()) else (torch.float16 if use_cuda else torch.float32)
        model_path = models_dir / "lyrics" / asr_model
        self.model = Qwen3ASRModel.from_pretrained(
            str(model_path),
            dtype=dtype,
            device_map="cuda:0" if use_cuda else "cpu",
            local_files_only=True,
        )

    def transcribe(self, audio_path: Path, duration_s: float, on_progress: Callable[[int], None]) -> list[dict]:
        regions = detect_vocal_regions(audio_path, duration_s, max_region_s=26.0, min_silence_s=0.75)
        lines: list[dict] = []
        n_steps = max(1, len(regions))
        with tempfile.TemporaryDirectory(prefix="qwen-asr-") as tmp:
            for idx, (t0, t1) in enumerate(regions):
                if t1 - t0 < 0.45:
                    continue
                wav = Path(tmp) / f"seg_{idx}.wav"
                _write_audio_slice(audio_path, t0, t1, wav)
                res = self.model.transcribe(audio=str(wav))
                item = res[0] if isinstance(res, (list, tuple)) and res else res
                if hasattr(item, "text"):
                    raw_text = item.text or ""
                elif isinstance(item, dict):
                    raw_text = item.get("text") or ""
                else:
                    raw_text = str(item or "")
                parts = split_asr_phrase_lines(raw_text, max_chars=20)
                if parts:
                    weights = [max(1, len(p)) for p in parts]
                    total_w = float(sum(weights))
                    cursor_w = 0.0
                    span = t1 - t0
                    for txt, w in zip(parts, weights):
                        lines.append({"time_s": round(t0 + span * (cursor_w / total_w), 2), "text": txt})
                        cursor_w += w
                on_progress(min(99, round((idx + 1) * 100 / n_steps)))
        on_progress(100)
        return lines


def _load_task_backend(task: str, device: str, models_dir: Path, asr_model: str):
    if task == "transcribe":
        return _QwenTranscriberBackend(device, models_dir, asr_model)
    if task == "align":
        return _QwenAlignerBackend(device, models_dir)
    raise ValueError(f"不支持的歌词任务类型: {task}")


def run_batch_stdio(task: str, device: str, models_dir: Path, asr_model: str, *, stdin=None, stdout=None) -> None:
    inp = stdin if stdin is not None else sys.stdin
    protocol_out = stdout if stdout is not None else sys.stdout

    def emit(payload: dict) -> None:
        protocol_out.write(json.dumps(payload, ensure_ascii=False) + "\n")
        protocol_out.flush()

    with contextlib.redirect_stdout(sys.stderr):
        backend = _load_task_backend(task, device, models_dir, asr_model)
        model_label = asr_model if task == "transcribe" else ALIGNER_NAME
        emit({"event": "ready", "model": model_label})
        for raw_line in inp:
            line = raw_line.strip()
            if not line:
                continue
            try:
                job = json.loads(line)
            except ValueError as exc:
                emit({"event": "error", "id": "", "error": f"无效任务消息: {exc}"})
                continue
            job_id = str(job.get("id") or "")
            try:
                source = Path(job["source"])
                duration_s = float(job.get("duration_s") or 180.0)
                cb = lambda pct, jid=job_id: emit({"event": "progress", "id": jid, "progress": int(pct)})
                if task == "transcribe":
                    lines = backend.transcribe(source, duration_s, cb)
                    lrc = _format_lrc_output([], lines)
                else:
                    meta_lines = job.get("meta_lines") or []
                    sung_lines = job.get("sung_lines") or []
                    aligned = backend.align(source, sung_lines, duration_s, cb)
                    lrc = _format_lrc_output(meta_lines, aligned)
                emit({"event": "done", "id": job_id, "lrc": lrc, "model": model_label})
            except Exception as exc:
                emit({"event": "error", "id": job_id, "error": f"{type(exc).__name__}: {exc}"})


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--batch-stdio", action="store_true", required=True)
    parser.add_argument("--task", choices=("transcribe", "align"), required=True)
    parser.add_argument("--device", choices=("cpu", "cuda"), default="cpu")
    parser.add_argument("--models-dir", type=Path, default=None)
    parser.add_argument("--asr-model", default="Qwen3-ASR-1.7B")
    args = parser.parse_args()
    install_offline_hook()
    models = args.models_dir or Path(os.environ.get("AUDIO_SEPARATOR_MODEL_DIR", "")) or (Path(__file__).resolve().parents[2] / ".runtime/songs/models")
    run_batch_stdio(args.task, args.device, models, args.asr_model)
