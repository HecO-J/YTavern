"""Whole-song pre-computed 3D singing lip-sync curve, cache, and external vocal offset alignment."""
from __future__ import annotations

import asyncio
import base64
from contextlib import ExitStack
from dataclasses import dataclass
import hashlib
import logging
import math
import os
import tempfile
import threading
import weakref
from pathlib import Path
from typing import Callable, Sequence

import numpy as np
import soundfile as sf

from backend.avatar.stage_math import CLOSED_FACE, FPS

WINDOW_SECONDS = 6
CACHE_FILENAME = "mouth_v1.npz"
CACHE_ALGO_VERSION = "v5"
MAX_ANALYSIS_SECONDS = 1800
MAX_ANALYSIS_BYTES = 192 * 1024 * 1024
_analysis_slots = threading.BoundedSemaphore(2)
_locks_guard = threading.Lock()
_song_locks = weakref.WeakValueDictionary()
MAX_MOUTH_STRENGTH = 0.58
LOGGER = logging.getLogger(__name__)

# Same 5-vowel (A I U E O) formant targets (F1, F2 Hz) used across stage curves.
_VOWEL_TARGETS = np.array(
    [(830.0, 1510.0), (350.0, 2550.0), (390.0, 1050.0), (550.0, 2150.0), (530.0, 1120.0)],
    dtype=np.float64,
)
_DEFAULT_PROPORTIONS = np.array([0.45, 0.10, 0.10, 0.23, 0.12], dtype=np.float64)


def _read_mono_audio(path: Path, *, target_rate: int = 12000, start_s: float = 0.0,
                     duration_s: float | None = None, min_duration_s: float = 0.0) -> tuple[np.ndarray, int]:
    if duration_s is None and path.stat().st_size > MAX_ANALYSIS_BYTES:
        raise ValueError("音轨过大，无法分析整曲口型")
    with sf.SoundFile(path) as audio:
        rate = int(audio.samplerate)
        if audio.channels > 8 or rate <= 0 or rate > 192000 or len(audio) == 0:
            return np.zeros(0, dtype=np.float32), target_rate
        start_frame = int(round(max(0.0, start_s) * rate))
        if start_frame >= len(audio):
            return np.zeros(0, dtype=np.float32), target_rate
        audio.seek(start_frame)
        max_frames = len(audio) - start_frame
        if duration_s is not None:
            max_frames = min(max_frames, int(round(max(0.0, duration_s) * rate)))
        # Rounding up the resampled length can otherwise turn 44,099 frames
        # at 44.1 kHz into a nominal full second at 8 kHz.
        if max_frames <= 0 or max_frames < rate * min_duration_s:
            return np.zeros(0, dtype=np.float32), target_rate
        if max_frames > rate * MAX_ANALYSIS_SECONDS:
            raise ValueError("音轨过长，无法分析整曲口型")
        # Downsample each whole-second block before retaining it. A small compressed
        # file may otherwise expand to hundreds of millions of multichannel samples.
        # At 12 kHz the 30-minute limit retains at most 86.4 MB. Copy each
        # block into this buffer so even a channel view cannot pin the input.
        result = np.empty(math.ceil(max_frames * target_rate / rate), dtype=np.float32)
        written = 0
        remaining = max_frames
        chunk_frames = rate * 2
        while remaining > 0:
            samples = audio.read(min(remaining, chunk_frames), dtype="float32", always_2d=True)
            if samples.size == 0:
                break
            remaining -= len(samples)
            mono = samples.mean(axis=1)
            if audio.channels > 1:
                # Preserve vocals that would cancel when summing inverted stereo channels.
                power = np.einsum("ij,ij->j", samples, samples)
                loudest = int(np.argmax(power))
                if power[loudest] > 0 and np.dot(mono, mono) < 0.1 * power[loudest]:
                    mono = samples[:, loudest]
            if rate != target_rate:
                positions = np.arange(math.ceil(len(mono) * target_rate / rate)) * (rate / target_rate)
                mono = np.interp(positions, np.arange(len(mono)), mono)
            result[written:written + len(mono)] = mono
            written += len(mono)
        return result[:written], target_rate


def _shift_lrc_lines(lrc_lines: Sequence[dict], delta_s: float) -> list[dict]:
    if not delta_s or not lrc_lines:
        return list(lrc_lines)
    shifted: list[dict] = []
    for line in lrc_lines:
        row = dict(line)
        row["time_s"] = max(0.0, float(row.get("time_s", 0.0)) + delta_s)
        if "end_s" in row and row["end_s"] is not None:
            row["end_s"] = max(row["time_s"], float(row["end_s"]) + delta_s)
        if row.get("words"):
            row["words"] = [
                {
                    **w,
                    "start_s": max(0.0, float(w.get("start_s", 0.0)) + delta_s),
                    "end_s": max(0.0, float(w.get("end_s", 0.0)) + delta_s),
                }
                for w in row["words"]
            ]
        shifted.append(row)
    return shifted


def _word_activity_mask(lrc_lines: Sequence[dict], frame_count: int, fps: int, start_s: float) -> np.ndarray | None:
    """Build a smooth [0.06..1.0] mouth envelope multiplier from word-level LRC timestamps when available."""
    sung_lines = [line for line in lrc_lines if not line.get("is_meta") and str(line.get("text") or "").strip()]
    has_any_words = any(line.get("words") for line in sung_lines)
    if not has_any_words:
        return None
    intervals: list[tuple[float, float]] = []
    for idx, line in enumerate(sung_lines):
        words = line.get("words") or ()
        if words:
            for w in words:
                st = float(w.get("start_s", 0.0))
                en = max(st + 0.05, float(w.get("end_s", st + 0.25)))
                intervals.append((st, en))
        else:
            # Preserve non-word-timed lines in mixed LRC files instead of silencing them.
            st = float(line.get("time_s", 0.0))
            next_t = float(sung_lines[idx + 1].get("time_s", st + 4.0)) if idx + 1 < len(sung_lines) else (st + 4.0)
            en = float(line.get("end_s") or max(st + 0.5, min(st + 8.0, next_t)))
            intervals.append((st, max(st + 0.2, en)))
    if not intervals:
        return None
    mask = np.full(frame_count, 0.06, dtype=np.float64)
    times = start_s + np.arange(frame_count, dtype=np.float64) / float(fps)
    pad_pre, pad_post, ramp = 0.06, 0.10, 0.09
    for st, en in intervals:
        a = st - pad_pre
        b = en + pad_post
        sel = (times >= a - ramp) & (times <= b + ramp)
        if not np.any(sel):
            continue
        t_sel = times[sel]
        val = np.ones_like(t_sel)
        rise = t_sel < a
        if np.any(rise):
            val[rise] = np.clip((t_sel[rise] - (a - ramp)) / ramp, 0.06, 1.0)
        fall = t_sel > b
        if np.any(fall):
            val[fall] = np.clip(((b + ramp) - t_sel[fall]) / ramp, 0.06, 1.0)
        mask[sel] = np.maximum(mask[sel], val)
    return mask
def _first_lyric_time(lrc_lines: Sequence[dict]) -> float | None:
    """Return timestamp of first non-credit sung lyric line, if available."""
    credit_prefixes = ("词", "曲", "作词", "作曲", "编曲", "混音", "母带", "原唱", "翻唱", "制作", "出品", "和声", "演唱", "歌手")
    for line in lrc_lines:
        if line.get("is_meta"):
            continue
        text = str(line.get("text") or "").strip()
        if not text:
            continue
        if any(text.startswith(p + "：") or text.startswith(p + ":") for p in credit_prefixes):
            continue
        t = float(line.get("time_s", 0.0))
        if t > 0.0:
            return t
    return None


def is_lyrics_reliable_for_mouth(lrc_lines: Sequence[dict], duration_s: float) -> bool:
    """Verify whether LRC timing is clean enough to gate a full-mix track when no vocal stem exists."""
    sung_lines = [line for line in lrc_lines if not line.get("is_meta") and str(line.get("text") or "").strip()]
    min_lines = 2 if duration_s <= 25.0 else 4
    if len(sung_lines) < min_lines:
        return False

    times = [float(line.get("time_s", 0.0)) for line in sung_lines]
    if any(times[i] < times[i - 1] - 0.05 for i in range(1, len(times))):
        return False
    span = times[-1] - times[0]
    if duration_s >= 30.0 and span < max(8.0, duration_s * 0.25):
        return False

    total_words = 0
    collapsed_words = 0
    cliff_lines = 0
    word_lines = 0
    for line in sung_lines:
        words = line.get("words") or ()
        if not words:
            continue
        word_lines += 1
        line_has_cliff = False
        for idx, w in enumerate(words):
            st = float(w.get("start_s", 0.0))
            en = float(w.get("end_s", st))
            total_words += 1
            if (en - st) <= 0.055:
                collapsed_words += 1
            if idx + 1 < len(words):
                nxt_st = float(words[idx + 1].get("start_s", en))
                if (nxt_st - en) >= 2.5:
                    line_has_cliff = True
        if line_has_cliff:
            cliff_lines += 1

    if total_words >= 8 and (collapsed_words / total_words) > 0.25:
        return False
    if word_lines >= 4 and (cliff_lines / word_lines) > 0.20:
        return False
    return True


def _bandpass_vocal_signal(signal: np.ndarray, sample_rate: int) -> np.ndarray:
    """Keep 280-3400 Hz vocal band so drums and sub-bass in full mixes do not open the mouth."""
    if signal.size < 64:
        return signal
    # Keep FFT workspace bounded even on long mixes. Discard the overlap
    # on each side to avoid spurious mouth movements at block boundaries.
    result = np.empty_like(signal)
    block, overlap = 30 * sample_rate, sample_rate // 4
    for start in range(0, signal.size, block):
        end = min(signal.size, start + block)
        left = max(0, start - overlap)
        part = signal[left:end + overlap]
        spec = np.fft.rfft(part.astype(np.float64))
        freqs = np.fft.rfftfreq(part.size, d=1.0 / sample_rate)
        spec[(freqs < 280.0) | (freqs > 3400.0)] = 0.0
        result[start:end] = np.fft.irfft(spec, n=part.size)[start-left:end-left]
    return result


def _window_db(windows: np.ndarray, centres: np.ndarray) -> np.ndarray:
    """Index a bounded batch of the strided view, never a whole medley's windows."""
    db = np.empty(len(centres), dtype=np.float64)
    for start in range(0, len(centres), 1024):
        batch = windows[centres[start:start + 1024]]
        power = np.mean(np.square(batch, dtype=np.float64), axis=1)
        db[start:start + len(batch)] = 10.0 * np.log10(power + 1e-12)
    return db


def compute_song_mouth_curve(
    audio_path: Path,
    *,
    lrc_lines: Sequence[dict] = (),
    fps: int = FPS,
    start_s: float = 0.0,
    duration_s: float | None = None,
    vocal_band_only: bool = False,
) -> np.ndarray:
    """Compute a whole-song 5-vowel (AIUEO) viseme matrix of shape (N, 5), float16."""
    sample_rate = 12000
    signal, sample_rate = _read_mono_audio(audio_path, target_rate=sample_rate, start_s=start_s, duration_s=duration_s)
    if signal.size == 0:
        return np.zeros((0, 5), dtype=np.float16)

    duration = signal.size / float(sample_rate)
    frame_count = max(1, math.ceil(duration * fps))
    centres = np.clip((np.arange(frame_count) * sample_rate / fps).astype(int), 0, signal.size - 1)
    radius = 240  # 40 ms analysis window at 12 kHz
    if vocal_band_only:
        signal = _bandpass_vocal_signal(signal, sample_rate)
    windows = np.lib.stride_tricks.sliding_window_view(np.pad(signal, radius), 2 * radius)
    del signal
    db = _window_db(windows, centres)

    peak_db = float(np.max(db))
    if peak_db < -48.0:
        return np.zeros((frame_count, 5), dtype=np.float16)

    # Whole-song dB ceiling & absolute noise floor so silent/low-bleed interludes stay shut.
    active_mask = db >= max(-40.0, peak_db - 32.0)
    if np.any(active_mask):
        ceiling = float(np.percentile(db[active_mask], 92))
    else:
        ceiling = peak_db
    ceiling = max(ceiling, -24.0)
    open_thresh = max(-34.0, ceiling - 24.0)
    close_thresh = max(-40.0, open_thresh - 6.0)
    floor = close_thresh

    # Optional LRC intro gate: tighten threshold before first sung lyric line (leaving strong hums audible).
    first_lyric = _first_lyric_time(lrc_lines)
    intro_frames = int(max(0.0, (first_lyric - 1.5)) * fps) if (first_lyric is not None and first_lyric >= 2.0 and start_s == 0.0) else 0

    # Hysteresis vocal gate + smooth 120 ms closing release so reverb tails close cleanly.
    gate = np.zeros(frame_count, dtype=np.float64)
    is_open = False
    release_step = 1.0 / max(1.0, 0.12 * fps)
    env = 0.0
    for i in range(frame_count):
        level = db[i]
        o_th = open_thresh + 6.0 if i < intro_frames else open_thresh
        c_th = close_thresh + 6.0 if i < intro_frames else close_thresh
        if not is_open:
            if level >= o_th:
                is_open = True
        else:
            if level < c_th:
                is_open = False
        if is_open:
            env = min(1.0, env + 0.5)
        else:
            env = max(0.0, env - release_step)
        gate[i] = env

    raw_strength = np.clip((db - floor) / max(10.0, ceiling - floor), 0.0, 1.0)
    strength = raw_strength * gate
    word_mask = _word_activity_mask(lrc_lines, frame_count, fps, start_s)
    if word_mask is not None:
        strength = strength * word_mask
    # Smooth singing amplitude gently to avoid rapid jitter on vibrato while keeping phrasing responsive.
    smoothed = np.zeros_like(strength)
    cur = 0.0
    for i in range(frame_count):
        target = strength[i]
        alpha = 0.55 if target >= cur else 0.35
        cur = (1.0 - alpha) * cur + alpha * target
        smoothed[i] = cur

    # LPC formant estimation on active frames (step=2 for speed, interpolated to 30 FPS).
    proportions = np.tile(_DEFAULT_PROPORTIONS, (frame_count, 1))
    order = 14
    index = np.abs(np.arange(order)[:, None] - np.arange(order))
    diagonal = np.eye(order) * 1e-6
    hamming = np.hamming(2 * radius)
    previous = _DEFAULT_PROPORTIONS.copy()

    active_indices = np.flatnonzero(smoothed >= 0.06)
    sampled_idx = active_indices[::2]
    last_i = -1
    for i in sampled_idx:
        frame = windows[centres[i]].astype(np.float64)
        filtered = np.r_[frame[0], frame[1:] - 0.97 * frame[:-1]] * hamming
        corr = np.correlate(filtered, filtered, "full")[len(frame) - 1:len(frame) + order]
        if corr[0] >= 1e-9:
            try:
                coeff = np.linalg.solve(corr[index] + corr[0] * diagonal, -corr[1:])
                roots = np.roots(np.r_[1.0, coeff])
                roots = roots[(roots.imag > 0) & (np.abs(roots) > 0.84)]
                frequencies = np.sort(np.angle(roots) * sample_rate / (2.0 * np.pi))
                vowels = frequencies[(frequencies > 230.0) & (frequencies < 3400.0)]
                if len(vowels) >= 2:
                    error = np.sum(np.square((vowels[:2] - _VOWEL_TARGETS) / [190.0, 440.0]), axis=1)
                    score = np.exp(-0.5 * (error - error.min()))
                    previous = 0.52 * previous + 0.48 * (score / score.sum())
            except np.linalg.LinAlgError:
                pass
        proportions[i] = previous
        if last_i >= 0 and i - last_i <= 3:
            for mid in range(last_i + 1, i):
                ratio = (mid - last_i) / float(i - last_i)
                proportions[mid] = (1.0 - ratio) * proportions[last_i] + ratio * previous
        last_i = int(i)
    if last_i >= 0 and last_i + 1 < frame_count:
        proportions[last_i + 1] = proportions[last_i]

    amplitude = np.clip((smoothed - 0.06) / 0.94, 0.0, 1.0)
    faces = MAX_MOUTH_STRENGTH * (amplitude ** 0.85)[:, None] * proportions
    faces[smoothed < 0.05] = 0.0
    return faces.astype(np.float16)


def _mix_lyrics_path(folder: Path, entry: dict) -> Path | None:
    from backend.services.song_audio_files import _child

    return _child(folder, entry["lrc_file"]) if entry.get("lrc_file") else None


def _mouth_signature(audio_path: Path, offset_ms: int, lrc_path: Path | None, beat_path: Path | None = None) -> str:
    st = audio_path.stat()
    parts = [CACHE_ALGO_VERSION, audio_path.name, str(st.st_ino), str(st.st_size), str(st.st_mtime_ns), str(int(offset_ms))]
    if beat_path is not None and beat_path != audio_path:
        mix = beat_path.stat()
        parts.extend([beat_path.name, str(mix.st_size), str(mix.st_mtime_ns)])
    if lrc_path is not None and lrc_path.is_file():
        lst = lrc_path.stat()
        parts.extend([lrc_path.name, str(lst.st_ino), str(lst.st_size), str(lst.st_mtime_ns)])
    return hashlib.sha1("|".join(parts).encode("utf-8")).hexdigest()[:20]


def _motion_markers(music: dict, fps: int) -> dict:
    """Derive motion tracks from both new and signed legacy envelopes off the render thread."""
    energy = np.asarray(music["energy"], dtype=np.float32)
    vocal = np.asarray(music["vocal_act"], dtype=np.float32)
    if (energy.ndim != 1 or vocal.ndim != 1 or not np.isfinite(energy).all() or not np.isfinite(vocal).all()
            or not .35 <= music["beat_s"] <= .95 or not math.isfinite(music.get("phase_s", 0.))):
        raise ValueError("Invalid motion envelopes")
    if not len(energy) or not len(vocal):
        return music

    def smooth(values, radius):
        padded = np.pad(values, radius, mode="edge")
        return np.convolve(padded, np.full(2 * radius + 1, 1 / (2 * radius + 1)), mode="valid")

    baseline = smooth(energy, fps)
    lag = max(1, round(music["beat_s"] * fps))
    onset = np.maximum(0, np.diff(energy, prepend=energy[0]))
    previous = np.pad(onset, (lag, 0))[:len(onset)]
    # Local normalized overlap of rising edges one beat apart. Silence has no pulse.
    confidence = smooth(2 * onset * previous, 2 * lag) / (smooth(onset**2 + previous**2, 2 * lag) + 1e-6)
    music.update(energy_base=baseline, beat_confidence=confidence,
                 swell=np.clip((energy - baseline) * 4, 0, 1))

    # Bridge syllabic gaps before deriving look-ahead breath and trailing release.
    active = smooth(vocal, max(1, fps // 8)) > .22
    edges = np.diff(np.r_[False, active, False].astype(np.int8))
    phrases = []
    for start, end in zip(np.flatnonzero(edges == 1), np.flatnonzero(edges == -1)):
        if phrases and start - phrases[-1][1] < .36 * fps:
            phrases[-1][1] = end
        elif end - start >= .16 * fps:
            phrases.append([start, end])
    markers = {k: np.zeros_like(vocal) for k in ("breath", "release", "phrase_accent", "phrase_id", "phrase_age", "quiet")}
    markers["quiet"].fill(1)
    for index, (start, end) in enumerate(phrases, 1):
        markers["phrase_id"][start:end] = index
        markers["phrase_age"][start:end] = np.arange(end - start) / fps
        markers["quiet"][start:end] = np.clip((.58 - vocal[start:end].mean()) / .32, 0, 1)
        for key, center, width in (("breath", start - .14 * fps, .23), ("phrase_accent", start + .16 * fps, .32),
                                   ("release", end + .14 * fps, .36)):
            lo, hi = max(0, int(center - width * fps)), min(len(vocal), int(center + width * fps) + 1)
            u = np.clip((np.arange(lo, hi) - center) / (width * fps), -1, 1)
            markers[key][lo:hi] = np.maximum(markers[key][lo:hi], .5 + .5 * np.cos(np.pi * u))
    markers["quiet"] = smooth(markers["quiet"], max(1, fps // 6))
    music.update(markers)
    return music


def compute_song_music_profile(
    beat_audio_path: Path,
    vocal_audio_path: Path | None = None,
    *,
    fps: int = FPS,
) -> dict:
    """Compute lightweight whole-song beat period, beat phase, and 30 FPS energy/vocal envelopes."""
    sample_rate = 8000
    full_sig, sr = _read_mono_audio(beat_audio_path, target_rate=sample_rate)
    if full_sig.size < sr // 2:
        empty = np.zeros(0, dtype=np.float16)
        return {"beat_s": 0.58, "phase_s": 0.0, "energy": empty, "vocal_act": empty}

    if vocal_audio_path is not None and vocal_audio_path != beat_audio_path and vocal_audio_path.is_file():
        vocal_sig, _ = _read_mono_audio(vocal_audio_path, target_rate=sample_rate)
        if vocal_sig.size == 0:
            vocal_sig = full_sig
    else:
        vocal_sig = full_sig

    n_frames = max(1, math.ceil((full_sig.size / float(sr)) * fps))
    hop = max(1, sr // fps)

    def env_curve(sig: np.ndarray, floor_db: float, ceil_pct: float, up: float, dn: float) -> tuple[np.ndarray, np.ndarray]:
        if sig.size == 0:
            z = np.zeros(n_frames, dtype=np.float64)
            return z, z
        count = max(1, math.ceil(sig.size * fps / sr))
        centres = np.clip((np.arange(count) * sr / fps).astype(int), 0, sig.size - 1)
        windows = np.lib.stride_tricks.sliding_window_view(np.pad(sig, hop), 2 * hop)
        raw_db = _window_db(windows, centres)
        hi = max(floor_db + 12.0, float(np.percentile(raw_db, ceil_pct)))
        norm = np.clip((raw_db - floor_db) / max(8.0, hi - floor_db), 0.0, 1.0)
        sm = np.zeros_like(norm)
        cur = 0.0
        for i, v in enumerate(norm):
            a = up if v >= cur else dn
            cur = (1.0 - a) * cur + a * v
            sm[i] = cur
        return norm, sm

    _, energy = env_curve(full_sig, -38.0, 92.0, 0.18, 0.12)
    _, vocal_act = env_curve(vocal_sig, -42.0, 92.0, 0.22, 0.15)

    # Estimate beat period & phase on up to 90s of low-mid rhythmic punch (40-420 Hz) for speed & accuracy.
    beat_len = min(full_sig.size, sr * 90)
    beat_slice = full_sig[:beat_len].astype(np.float64)
    spec = np.fft.rfft(beat_slice)
    freqs = np.fft.rfftfreq(beat_slice.size, d=1.0 / sr)
    spec[(freqs < 40.0) | (freqs > 420.0)] = 0.0
    beat_sig = np.fft.irfft(spec, n=beat_slice.size)
    beat_frames = max(1, math.ceil((beat_sig.size / float(sr)) * fps))
    b_centres = np.clip((np.arange(beat_frames) * sr / fps).astype(int), 0, beat_sig.size - 1)
    b_win = np.lib.stride_tricks.sliding_window_view(np.pad(beat_sig, hop), 2 * hop)[b_centres]
    b_db = 10.0 * np.log10(np.mean(np.square(b_win), axis=1) + 1e-12)
    b_hi = max(-30.0, float(np.percentile(b_db, 95)))
    b_norm = np.clip((b_db + 42.0) / max(8.0, b_hi + 42.0), 0.0, 1.0)

    onset = np.maximum(0.0, np.diff(b_norm, prepend=b_norm[0]))
    onset_z = onset - float(np.mean(onset))
    beat_s = 0.58
    phase_s = 0.0
    if float(np.std(onset_z)) > 1e-5:
        ac = np.correlate(onset_z, onset_z, mode="full")[len(onset_z) - 1:]
        lo = max(1, int(round(0.40 * fps)))
        hi = min(len(ac) - 1, int(round(0.80 * fps)))
        if hi > lo:
            best_lag = lo + int(np.argmax(ac[lo:hi + 1]))
            beat_s = round(best_lag / float(fps), 4)
        times = np.arange(len(onset), dtype=np.float64) / float(fps)
        best_score = -1e9
        for step in range(24):
            cand_phi = (step / 24.0) * beat_s
            pulses = np.maximum(0.0, np.cos(2.0 * np.pi * (times - cand_phi) / beat_s)) ** 4
            score = float(np.dot(onset, pulses))
            if score > best_score:
                best_score = score
                phase_s = round(cand_phi, 4)

    return _motion_markers({
        "beat_s": float(beat_s),
        "phase_s": float(phase_s),
        "energy": energy.astype(np.float16),
        "vocal_act": vocal_act.astype(np.float16),
    }, fps)


def _default_music_profile() -> dict:
    empty = np.zeros(0, dtype=np.float16)
    return {"beat_s": 0.58, "phase_s": 0.0, "energy": empty, "vocal_act": empty}


def _load_bundle(path: Path, sig: str) -> tuple[np.ndarray, dict] | None:
    try:
        with np.load(path, allow_pickle=False) as data:
            # The manifest is a hint. A crash between the two atomic replaces,
            # a legacy file or a stale restore must never authenticate other samples.
            if data["audio_sig"].item() != sig or data["fps"].item() != FPS:
                return None
            faces = np.asarray(data["faces"], dtype=np.float16)
            max_frames = MAX_ANALYSIS_SECONDS * FPS
            if (faces.ndim != 2 or not 0 < len(faces) <= max_frames
                    or faces.shape[1] != 5 or not np.isfinite(faces).all()):
                return None
            energy = np.asarray(data["energy"], dtype=np.float16)
            vocal = np.asarray(data["vocal_act"], dtype=np.float16)
            if energy.size > max_frames or vocal.size > max_frames:
                return None
            return faces, _motion_markers({
                "beat_s": float(data["beat_s"]),
                "phase_s": float(data["phase_s"]),
                "energy": energy,
                "vocal_act": vocal,
            }, FPS)
    except Exception:
        LOGGER.debug("Invalid mouth cache %s; rebuilding", path)
        return None


def ensure_mouth_bundle(character_id: str, song_id: str, track: str = "vocal") -> tuple[np.ndarray, int, dict]:
    """Serialize each song's cache misses, including requests from the Unity reader."""
    from backend.services import song_store

    key = character_id, song_id
    with _locks_guard:
        lock = _song_locks.setdefault(key, threading.Lock())
    with lock, ExitStack() as streams:
        with song_store.mouth_cache_transaction(*key) as job:
            entry = job.entry
            vocal = track == "vocal" and bool(entry.get("vocal_audio"))
            folder = song_store.song_folder(*key)
            target = folder / CACHE_FILENAME
            audio_path = streams.enter_context(song_store.stream_audio(*key, "vocal" if vocal else "full"))
            beat_path = streams.enter_context(song_store.stream_audio(*key, "full")) if vocal else audio_path
            offset_ms = int(entry.get("vocal_offset_ms") or 0) if vocal else 0
            lrc_path = None if vocal else _mix_lyrics_path(folder, entry)
            sig = _mouth_signature(audio_path, offset_ms, lrc_path, beat_path)

        if entry.get("mouth_cache") == target.name and entry.get("mouth_cache_sig") == sig:
            cached = _load_bundle(target, sig)
            if cached is not None:
                return cached[0], offset_ms, cached[1]

        with _analysis_slots:
            lrc_lines = []
            if lrc_path:
                raw_lrc = song_store.lyrics(*key)
                if is_lyrics_reliable_for_mouth(raw_lrc, float(entry.get("duration_s") or 0)):
                    lrc_lines = raw_lrc
            faces = compute_song_mouth_curve(audio_path, lrc_lines=lrc_lines, fps=FPS, vocal_band_only=not vocal)
            if not len(faces):
                raise ValueError("音轨没有可分析的口型帧")
            music = compute_song_music_profile(beat_path, audio_path, fps=FPS)

        pending = None
        try:
            with tempfile.NamedTemporaryFile(dir=folder, prefix="mouth-", suffix=".npz", delete=False) as tmp:
                pending = Path(tmp.name)
                np.savez_compressed(
                    tmp, audio_sig=sig, faces=faces, fps=np.int32(FPS),
                    beat_s=np.float32(music["beat_s"]), phase_s=np.float32(music["phase_s"]),
                    energy=music["energy"], vocal_act=music["vocal_act"],
                )
            with song_store.mouth_cache_transaction(*key) as current:
                if (current.audio_revision is not job.audio_revision
                        or current.entry.get("vocal_revision") != entry.get("vocal_revision")
                        or current.entry.get("vocal_audio") != entry.get("vocal_audio")
                        or current.entry.get("full_audio") != entry.get("full_audio")
                        or (not vocal and (current.lyrics_revision is not job.lyrics_revision
                                           or current.entry.get("lrc_file") != entry.get("lrc_file")))
                        or _mouth_signature(audio_path, offset_ms, lrc_path, beat_path) != sig):
                    raise ValueError("音轨或歌词已更换，丢弃过期口型")
                os.replace(pending, target)
                song_store.set_mouth_cache(*key, target.name, sig)
        except OSError:
            LOGGER.debug("Unable to persist mouth cache for %s/%s", *key, exc_info=True)
        finally:
            if pending is not None:
                pending.unlink(missing_ok=True)
        return faces, offset_ms, music


def ensure_mouth_cache(character_id: str, song_id: str, track: str = "vocal") -> tuple[np.ndarray, int]:
    """Load or build the pre-computed mouth_v1.npz cache (backward-compatible 2-tuple)."""
    faces, offset_ms, _ = ensure_mouth_bundle(character_id, song_id, track)
    return faces, offset_ms


# Rows are A I U E O. Columns are spread, rounding and tongue position.
# Use relative vowel weights, attenuating indistinct shapes near silence.
_VOWEL_SHAPES = np.array([
    [.12, .00, .18], [.92, .00, .76], [-.34, .94, -.55],
    [.62, .04, .48], [-.24, .73, -.38],
], dtype=np.float32)


def vocal_mouth_frames(character_id: str, song_id: str) -> tuple[list[int], str]:
    """8-bit jaw plus three interleaved signed bytes per frame, all from the stem."""
    try:
        faces, _ = ensure_mouth_cache(character_id, song_id, "vocal")
        strength = faces.sum(axis=1, dtype=np.float32) / MAX_MOUTH_STRENGTH
        if np.isfinite(strength).all():
            levels = np.rint(np.clip(strength, 0, 1) * 255).astype(np.uint8)
            shapes = (faces @ _VOWEL_SHAPES) / (MAX_MOUTH_STRENGTH * np.maximum(strength[:, None], .18))
            packed = np.rint(np.clip(shapes, -1, 1) * 127).astype(np.int8)
            packed[levels == 0] = 0
            return levels.tolist(), base64.b64encode(packed.tobytes()).decode("ascii")
    except Exception as exc:
        LOGGER.debug("Vocal curve unavailable (%s)", type(exc).__name__)
    return [], ""


def _vocal_band_envelope(path: Path, *, env_rate: int = 200, max_seconds: float = 90.0) -> np.ndarray:
    """Extract a 300-3000 Hz vocal-band RMS envelope at env_rate Hz for offset cross-correlation."""
    sample_rate = 8000
    mono, sample_rate = _read_mono_audio(path, target_rate=sample_rate, duration_s=max_seconds, min_duration_s=1.0)
    if mono.size < sample_rate or not np.isfinite(mono).all():
        return np.zeros(0, dtype=np.float32)
    # Band-pass 300-3000 Hz in frequency domain to suppress bass/kick drum while keeping voice energy.
    spec = np.fft.rfft(mono.astype(np.float64))
    freqs = np.fft.rfftfreq(mono.size, d=1.0 / sample_rate)
    spec[(freqs < 300.0) | (freqs > 3000.0)] = 0.0
    filtered = np.fft.irfft(spec, n=mono.size)
    hop = max(1, sample_rate // env_rate)
    usable = (filtered.size // hop) * hop
    blocks = filtered[:usable].reshape(-1, hop)
    env = np.sqrt(np.mean(np.square(blocks), axis=1))
    env = env - np.mean(env)
    std = float(np.std(env))
    if not math.isfinite(std) or std < 1e-8:
        return np.zeros(0, dtype=np.float32)
    return (env / std).astype(np.float32)


def estimate_vocal_offset_ms(full_path: Path, vocal_path: Path, *, max_offset_ms: int = 2000) -> tuple[int, float]:
    """Estimate millisecond offset so vocal(t + offset) aligns with full(t). Returns (offset_ms, confidence)."""
    env_rate = 200  # 5 ms resolution
    full_env = _vocal_band_envelope(full_path, env_rate=env_rate)
    vocal_env = _vocal_band_envelope(vocal_path, env_rate=env_rate)
    n = min(full_env.size, vocal_env.size)
    if n < env_rate:
        raise ValueError("自动对齐需要至少一秒有效音频，请检查混音和人声轨")
    a = full_env[:n].astype(np.float64)
    b = vocal_env[:n].astype(np.float64)
    for signal in (a, b):
        std = signal.std()
        if not math.isfinite(std) or std < 1e-8:
            raise ValueError("音轨缺少可用于对齐的音量变化")
        signal -= signal.mean()
        signal /= std
    fft_len = 1 << (2 * n - 1).bit_length()
    # Cross-correlation: lag > 0 means vocal occurs later than full -> positive vocal_offset_ms.
    corr = np.fft.irfft(np.fft.rfft(b, n=fft_len) * np.conj(np.fft.rfft(a, n=fft_len)), n=fft_len)
    max_lag = min(n - 1, int(round(max_offset_ms * env_rate / 1000.0)))
    pos_lags = corr[:max_lag + 1]
    neg_lags = corr[-max_lag:] if max_lag > 0 else np.zeros(0)
    combined = np.concatenate([neg_lags, pos_lags])
    lags = np.arange(-max_lag, max_lag + 1)
    best_idx = int(np.argmax(combined))
    best_lag = int(lags[best_idx])
    peak = float(combined[best_idx]) / max(1.0, float(n - abs(best_lag)))
    if not math.isfinite(peak) or round(peak, 3) <= 0:
        raise ValueError("未能可靠估算人声偏移，请手动调整")
    confidence = min(1.0, peak)
    offset_ms = int(round(best_lag * 1000.0 / env_rate))
    offset_ms = max(-max_offset_ms, min(max_offset_ms, offset_ms))
    return offset_ms, round(confidence, 3)


def _read_window(resolve: Callable[[str], Path | None], clip: str, block: int):
    """Backward-compatible single-window analyzer used by unit tests."""
    try:
        path = resolve(clip)
        if not path:
            return []
        faces = compute_song_mouth_curve(path, fps=FPS, start_s=block * WINDOW_SECONDS, duration_s=WINDOW_SECONDS)
        return [tuple(float(v) for v in row) for row in faces]
    except Exception as error:
        LOGGER.debug("Song mouth window unavailable (%s)", type(error).__name__)
        return []


def _read_clip_once(resolve: Callable[[str], Path | None], clip: str) -> tuple[np.ndarray, int, dict]:
    try:
        path = resolve(clip)
        if not path or not path.is_file():
            return np.zeros((0, 5), dtype=np.float16), 0, _default_music_profile()
        parts = clip.split(":")
        if len(parts) == 4 and parts[0] == "song":
            from backend.services import song_store

            _, cid, song_id, track = parts
            # A replaced stem may still exist as a reversible backup. Only
            # standalone files outside the song's folder bypass the store.
            if path.parent == song_store.song_folder(cid, song_id):
                if song_store.resolve_audio_path(cid, song_id, track) != path:
                    raise ValueError("音轨已更换，重新解析口型音源")
                return ensure_mouth_bundle(cid, song_id, track)
        with _analysis_slots:
            faces = compute_song_mouth_curve(path, fps=FPS)
            music = compute_song_music_profile(path, path, fps=FPS)
        return faces, 0, music
    except Exception as error:
        LOGGER.debug("Song mouth curve unavailable (%s)", type(error).__name__)
        return np.zeros((0, 5), dtype=np.float16), 0, _default_music_profile()


def _load_clip_curve(resolve: Callable[[str], Path | None], clip: str) -> tuple[np.ndarray, int, dict]:
    # Resolve again after a rejected publication or transient read failure.
    # Never keep retrying a corrupt or oversized track on the render clock.
    bundle = _read_clip_once(resolve, clip)
    return bundle if len(bundle[0]) else _read_clip_once(resolve, clip)


def _fingerprint(path: Path) -> tuple[int, int, int]:
    st = path.stat()
    return st.st_ino, st.st_mtime_ns, st.st_size


@dataclass
class _ClipVersion:
    path: Path
    fingerprint: tuple[int, int, int]
    key: tuple[str, str] | None = None
    track: str = ""
    revision: str = ""
    offset: int = 0
    lyrics: tuple[Path, tuple[int, int, int]] | None = None
    manifest: tuple[int, int, int] | None = None

    @classmethod
    def capture(cls, clip: str, path: Path):
        from backend.services import song_store

        stamp = cls(path, _fingerprint(path))
        parts = clip.split(":")
        if len(parts) == 4 and parts[0] == "song" and parts[3] in ("vocal", "full"):
            key = parts[1], parts[2]
            if path.parent == song_store.song_folder(*key):
                with song_store.mouth_cache_transaction(*key) as job:
                    stamp.track = parts[3]
                    if job.entry.get(stamp.track + "_audio") != path.name:
                        raise ValueError("音轨已更换")
                    stamp.key = key
                    if stamp.track == "vocal":
                        stamp.revision = job.entry.get("vocal_revision", "")
                        stamp.offset = int(job.entry.get("vocal_offset_ms") or 0)
                    elif lrc := _mix_lyrics_path(path.parent, job.entry):
                        stamp.lyrics = lrc, _fingerprint(lrc)
                    stamp.manifest = _fingerprint(path.parent.parent / "manifest.json")
        return stamp

    def current(self, offset: int) -> bool:
        from backend.services import song_store

        try:
            if _fingerprint(self.path) != self.fingerprint:
                return False
            if self.key is None:
                return True
            if offset != self.offset:
                return False
            # Background ASR and alignment can replace the same LRC without
            # changing the queue revision. Also catch edits outside the store.
            if self.lyrics and _fingerprint(self.lyrics[0]) != self.lyrics[1]:
                return False
            # Atomic manifest replacement is the change signal. Avoid parsing the
            # whole library on the render clock, including for unrelated edits.
            manifest = self.path.parent.parent / "manifest.json"
            if _fingerprint(manifest) != self.manifest:
                with song_store.mouth_cache_transaction(*self.key) as job:
                    entry = job.entry
                    if entry.get(self.track + "_audio") != self.path.name:
                        return False
                    if self.track == "vocal":
                        if (entry.get("vocal_revision", "") != self.revision
                                or int(entry.get("vocal_offset_ms") or 0) != self.offset):
                            return False
                    elif entry.get("lrc_file") != (self.lyrics[0].name if self.lyrics else ""):
                        return False
                    self.manifest = _fingerprint(manifest)
            return True
        except (OSError, ValueError, KeyError):
            return False


def _load_versioned_curve(resolve: Callable[[str], Path | None], clip: str):
    version = None
    failure_marker = None
    parts = clip.split(":")
    if len(parts) == 4 and parts[0] == "song" and parts[3] in ("vocal", "full"):
        from backend.services import song_store

        try:
            manifest = song_store.song_folder(parts[1], parts[2]).parent / "manifest.json"
            failure_marker = manifest, _fingerprint(manifest) if manifest.exists() else None
        except (OSError, ValueError):
            pass

    def snapshot(name):
        nonlocal version
        path = resolve(name)
        # A cold analysis can retry with a new stem. Stamp the actual attempt.
        version = _ClipVersion.capture(name, path) if path else None
        return path

    return _load_clip_curve(snapshot, clip), version, failure_marker


class SongMouthReader:
    def __init__(self, resolver: Callable[[str], Path | None]):
        self.resolver = resolver
        self._lock = threading.RLock()
        self._version: _ClipVersion | None = None
        self._failed_input: tuple[Path, tuple[int, int, int] | None] | None = None
        self.ready: dict[str, tuple[np.ndarray, int, dict]] = {}
        self.pending = None
        self.loading: str | None = None
        # The request budget belongs to this playback, not the clip cache.
        # A switch or stop (clear) allows a fresh load even for the same key.
        self._attempted: str | None = None

    def _poll_pending(self) -> None:
        if self.pending is not None and self.pending.done():
            try:
                bundle, version, failure_marker = self.pending.result()
                if self.loading is not None and len(bundle[0]) and version is not None:
                    if version.current(bundle[1]):
                        self.ready = {self.loading: bundle}
                        self._version = version
                    else:
                        self._attempted = None
                elif self.loading:
                    # Do not retry a broken file every frame. A background separation
                    # can still supply a new stem after a failed/missing initial one.
                    self._failed_input = failure_marker
            except (Exception, asyncio.CancelledError):
                pass
            self.pending = None
            self.loading = None

    def _cached(self, clip: str):
        self._poll_pending()
        if self._failed_input and self._attempted == clip:
            manifest, previous = self._failed_input
            try:
                current = _fingerprint(manifest)
            except OSError:
                current = None
            if current != previous:
                self._attempted = None
        cached = self.ready.get(clip)
        if cached is not None and self._version and not self._version.current(cached[1]):
            self.ready.clear()
            self._version = self._attempted = None
            return None
        return cached

    def frame(self, clip: str, position: float, *, apply_offset: bool = True):
        with self._lock:
            return self._frame(clip, position, apply_offset)

    def _frame(self, clip, position, apply_offset):
        if self._attempted != clip:
            self._attempted = None
        cached = self._cached(clip)
        if cached is None:
            if self.pending is None and self._attempted is None:
                self.loading = self._attempted = clip
                self._failed_input = None
                self.pending = asyncio.get_running_loop().run_in_executor(None, _load_versioned_curve, self.resolver, clip)
            return CLOSED_FACE

        curve, offset_ms, _ = cached
        sampled_s = position + (offset_ms / 1000.0 if apply_offset else 0.0)
        if sampled_s < 0.0:
            return CLOSED_FACE
        idx = round(sampled_s * FPS)
        if idx >= len(curve):
            return CLOSED_FACE
        row = curve[idx]
        return tuple(float(v) for v in row) + CLOSED_FACE[5:]

    def music_at(self, clip: str, position: float, *, apply_offset: bool = True) -> dict | None:
        """Return instantaneous beat_s, phase_s, energy, and vocal_act for natural beat-locked singing motion."""
        with self._lock:
            cached = self._cached(clip)
        if cached is None:
            return None
        _, offset_ms, music = cached
        full = max(0, round(position * FPS))
        stem_s = position + (offset_ms / 1000.0 if apply_offset else 0.0)
        stem = round(stem_s * FPS) if stem_s >= 0 else -1

        def sample(key, index, fallback=0.0):
            values = music.get(key)
            if values is None or not len(values):
                return fallback
            return float(values[index]) if 0 <= index < len(values) else 0.0

        energy = sample("energy", full, .55)
        # Preserve sub-frame position so a phrase near the middle of a beat
        # cannot flip between adjacent anchors on successive render ticks.
        phrase_age = sample("phrase_age", stem) + stem_s - stem / FPS if sample("phrase_id", stem) else 0.
        return {
            "phrase_age": phrase_age,
            "beat_s": max(.35, min(.95, float(music.get("beat_s", .58)))),
            "phase_s": float(music.get("phase_s", 0)),
            "energy": energy, "energy_base": sample("energy_base", full, energy),
            "beat_confidence": sample("beat_confidence", full), "swell": sample("swell", full),
            "vocal_act": sample("vocal_act", stem, .55),
            **{key: sample(key, stem) for key in ("breath", "release", "phrase_accent", "phrase_id", "quiet")},
        }

    def invalidate(self, character_id: str | None = None, song_id: str | None = None) -> None:
        def matches(clip):
            if character_id is None and song_id is None:
                return True
            parts = (clip or "").split(":")
            return (len(parts) == 4 and parts[0] == "song"
                    and (character_id is None or parts[1] == character_id)
                    and (song_id is None or parts[2] == song_id))

        with self._lock:
            for clip in tuple(self.ready):
                if matches(clip):
                    del self.ready[clip]
                    self._version = None
            if matches(self._attempted):
                self._attempted = None
                self._failed_input = None
            if matches(self.loading):
                # Routes may run on another thread. Detach the future so a late
                # completion cannot republish, without touching its event loop.
                self.pending = self.loading = None

    def clear(self):
        self.invalidate()
