"""Whole-song pre-computed 3D singing lip-sync curve, cache, and external vocal offset alignment."""
from __future__ import annotations

import asyncio
import hashlib
import logging
import math
import tempfile
from pathlib import Path
from typing import Callable, Sequence

import numpy as np
import soundfile as sf

from backend.avatar.stage_math import CLOSED_FACE, FPS

WINDOW_SECONDS = 6
CACHE_FILENAME = "mouth_v1.npz"
CACHE_ALGO_VERSION = "v4"
LOGGER = logging.getLogger(__name__)

# Same 5-vowel (A I U E O) formant targets (F1, F2 Hz) used across stage curves.
_VOWEL_TARGETS = np.array(
    [(830.0, 1510.0), (350.0, 2550.0), (390.0, 1050.0), (550.0, 2150.0), (530.0, 1120.0)],
    dtype=np.float64,
)
_DEFAULT_PROPORTIONS = np.array([0.45, 0.10, 0.10, 0.23, 0.12], dtype=np.float64)


def _read_mono_audio(path: Path, *, target_rate: int = 12000, start_s: float = 0.0, duration_s: float | None = None) -> tuple[np.ndarray, int]:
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
        if max_frames <= 0:
            return np.zeros(0, dtype=np.float32), target_rate
        # Read in chunks to keep stereo-to-mono memory bounded on long lossless tracks.
        mono_parts: list[np.ndarray] = []
        remaining = max_frames
        chunk_frames = rate * 30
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
            mono_parts.append(mono)
        if not mono_parts:
            return np.zeros(0, dtype=np.float32), target_rate
        mono_full = np.concatenate(mono_parts)
    if rate != target_rate and len(mono_full) > 1:
        step = rate / float(target_rate)
        positions = np.arange(0.0, len(mono_full), step)
        mono_full = np.interp(positions, np.arange(len(mono_full)), mono_full).astype(np.float32)
    return mono_full, target_rate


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
    spec = np.fft.rfft(signal.astype(np.float64))
    freqs = np.fft.rfftfreq(signal.size, d=1.0 / sample_rate)
    spec[(freqs < 280.0) | (freqs > 3400.0)] = 0.0
    return np.fft.irfft(spec, n=signal.size).astype(np.float64)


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
    analysis_sig = _bandpass_vocal_signal(signal, sample_rate) if vocal_band_only else signal.astype(np.float64)
    padded = np.pad(analysis_sig, radius)
    windows = np.lib.stride_tricks.sliding_window_view(padded, 2 * radius)[centres]
    db = 10.0 * np.log10(np.mean(np.square(windows), axis=1) + 1e-12)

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
        frame = windows[i]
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
    faces = 0.58 * (amplitude ** 0.85)[:, None] * proportions
    faces[smoothed < 0.05] = 0.0
    return faces.astype(np.float16)


def _mouth_signature(audio_path: Path, offset_ms: int, lrc_path: Path | None) -> str:
    st = audio_path.stat()
    parts = [CACHE_ALGO_VERSION, audio_path.name, str(st.st_size), str(st.st_mtime_ns), str(int(offset_ms))]
    if lrc_path is not None and lrc_path.is_file():
        lst = lrc_path.stat()
        parts.extend([lrc_path.name, str(lst.st_size), str(lst.st_mtime_ns)])
    return hashlib.sha1("|".join(parts).encode("utf-8")).hexdigest()[:20]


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
        centres = np.clip((np.arange(n_frames) * sr / fps).astype(int), 0, sig.size - 1)
        padded = np.pad(sig.astype(np.float64), hop)
        windows = np.lib.stride_tricks.sliding_window_view(padded, 2 * hop)[centres]
        raw_db = 10.0 * np.log10(np.mean(np.square(windows), axis=1) + 1e-12)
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

    return {
        "beat_s": float(beat_s),
        "phase_s": float(phase_s),
        "energy": energy.astype(np.float16),
        "vocal_act": vocal_act.astype(np.float16),
    }


def _default_music_profile() -> dict:
    empty = np.zeros(0, dtype=np.float16)
    return {"beat_s": 0.58, "phase_s": 0.0, "energy": empty, "vocal_act": empty}


def ensure_mouth_bundle(character_id: str, song_id: str, track: str = "vocal") -> tuple[np.ndarray, int, dict]:
    """Load or build mouth curve + beat/energy profile cache with strict priority: vocal stem -> reliable lyrics -> full mix."""
    from backend.services import song_store

    entry = song_store.get_song(character_id, song_id)
    chosen_track = track if (track == "vocal" and entry.get("vocal_audio")) else "full"
    folder = song_store.song_folder(character_id, song_id)
    # Priority 1: vocal/acapella stem drives lip-sync directly without being muted by potentially drifted lyrics.
    use_lyrics_gate = chosen_track == "full" and bool(entry.get("lrc_file"))
    lrc_path = (folder / entry["lrc_file"]) if use_lyrics_gate else None
    offset_ms = int(entry.get("vocal_offset_ms") or 0) if chosen_track == "vocal" else 0

    with song_store.stream_audio(character_id, song_id, chosen_track) as audio_path:
        sig = _mouth_signature(audio_path, offset_ms, lrc_path)
        cache_path = folder / (entry.get("mouth_cache") or CACHE_FILENAME)
        if entry.get("mouth_cache") and entry.get("mouth_cache_sig") == sig and cache_path.is_file():
            try:
                with np.load(cache_path) as data:
                    faces = np.asarray(data["faces"], dtype=np.float16)
                    if faces.ndim == 2 and faces.shape[1] == 5:
                        music = {
                            "beat_s": float(data["beat_s"]) if "beat_s" in data else 0.58,
                            "phase_s": float(data["phase_s"]) if "phase_s" in data else 0.0,
                            "energy": np.asarray(data["energy"], dtype=np.float16) if "energy" in data else np.zeros(0, dtype=np.float16),
                            "vocal_act": np.asarray(data["vocal_act"], dtype=np.float16) if "vocal_act" in data else np.zeros(0, dtype=np.float16),
                        }
                        return faces, offset_ms, music
            except Exception:
                LOGGER.debug("Invalid mouth cache %s; rebuilding", cache_path)

        lrc_lines: list[dict] = []
        if use_lyrics_gate:
            raw_lrc = song_store.lyrics(character_id, song_id)
            duration_s = float(entry.get("duration_s") or 0.0)
            if is_lyrics_reliable_for_mouth(raw_lrc, duration_s):
                lrc_lines = raw_lrc
            else:
                LOGGER.info("歌词对轴质量未达口型门控标准，降级使用原唱人声频段驱动口型 (%s/%s)", character_id, song_id)
        faces = compute_song_mouth_curve(
            audio_path,
            lrc_lines=lrc_lines,
            fps=FPS,
            vocal_band_only=(chosen_track == "full"),
        )
        # Prefer full mix for beat tracking (percussion punch) and vocal stem for vocal activity.
        beat_path = song_store.resolve_audio_path(character_id, song_id, "full") if entry.get("full_audio") else None
        music = compute_song_music_profile(beat_path or audio_path, audio_path, fps=FPS)
    target = folder / CACHE_FILENAME
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(dir=folder, prefix="mouth-", suffix=".npz", delete=False) as tmp:
            tmp_path = Path(tmp.name)
        np.savez_compressed(
            tmp_path,
            faces=faces,
            fps=np.int32(FPS),
            beat_s=np.float32(music["beat_s"]),
            phase_s=np.float32(music["phase_s"]),
            energy=music["energy"],
            vocal_act=music["vocal_act"],
        )
        tmp_path.replace(target)
        song_store.set_mouth_cache(character_id, song_id, target.name, sig)
    except Exception:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)
        LOGGER.debug("Unable to persist mouth cache for %s/%s", character_id, song_id)
    return faces, offset_ms, music


def ensure_mouth_cache(character_id: str, song_id: str, track: str = "vocal") -> tuple[np.ndarray, int]:
    """Load or build the pre-computed mouth_v1.npz cache (backward-compatible 2-tuple)."""
    faces, offset_ms, _ = ensure_mouth_bundle(character_id, song_id, track)
    return faces, offset_ms


def _vocal_band_envelope(path: Path, *, env_rate: int = 200, max_seconds: float = 90.0) -> np.ndarray:
    """Extract a 300-3000 Hz vocal-band RMS envelope at env_rate Hz for offset cross-correlation."""
    sample_rate = 8000
    mono, sample_rate = _read_mono_audio(path, target_rate=sample_rate, start_s=0.0, duration_s=max_seconds)
    if mono.size < sample_rate // 2:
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
    if std < 1e-8:
        return np.zeros_like(env, dtype=np.float32)
    return (env / std).astype(np.float32)


def estimate_vocal_offset_ms(full_path: Path, vocal_path: Path, *, max_offset_ms: int = 2000) -> tuple[int, float]:
    """Estimate millisecond offset so vocal(t + offset) aligns with full(t). Returns (offset_ms, confidence)."""
    env_rate = 200  # 5 ms resolution
    full_env = _vocal_band_envelope(full_path, env_rate=env_rate)
    vocal_env = _vocal_band_envelope(vocal_path, env_rate=env_rate)
    n = min(full_env.size, vocal_env.size)
    if n < env_rate:
        return 0, 0.0
    a = full_env[:n].astype(np.float64)
    b = vocal_env[:n].astype(np.float64)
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
    confidence = max(0.0, min(1.0, peak))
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


def _load_clip_curve(resolve: Callable[[str], Path | None], clip: str) -> tuple[np.ndarray, int, dict]:
    try:
        path = resolve(clip)
        if not path or not path.is_file():
            return np.zeros((0, 5), dtype=np.float16), 0, _default_music_profile()
        parts = clip.split(":")
        if len(parts) == 4 and parts[0] == "song":
            _, cid, song_id, track = parts
            try:
                from backend.services import song_store
                if song_store.resolve_audio_path(cid, song_id, track) == path:
                    return ensure_mouth_bundle(cid, song_id, track)
            except Exception:
                pass
        faces = compute_song_mouth_curve(path, fps=FPS)
        music = compute_song_music_profile(path, path, fps=FPS)
        return faces, 0, music
    except Exception as error:
        LOGGER.debug("Song mouth curve unavailable (%s)", type(error).__name__)
        return np.zeros((0, 5), dtype=np.float16), 0, _default_music_profile()


class SongMouthReader:
    def __init__(self, resolver: Callable[[str], Path | None]):
        self.resolver = resolver
        self.ready: dict[str, tuple[np.ndarray, int, dict]] = {}
        self.pending = None
        self.loading: str | None = None

    def _poll_pending(self) -> None:
        if self.pending is not None and self.pending.done():
            try:
                if self.loading is not None:
                    self.ready = {self.loading: self.pending.result()}
            except Exception:
                pass
            self.pending = None
            self.loading = None

    def frame(self, clip: str, position: float, *, apply_offset: bool = True):
        self._poll_pending()

        cached = self.ready.get(clip)
        if cached is None:
            if self.pending is None:
                self.loading = clip
                self.pending = asyncio.get_running_loop().run_in_executor(None, _load_clip_curve, self.resolver, clip)
            return CLOSED_FACE

        curve, offset_ms, _ = cached
        if curve.size == 0:
            return CLOSED_FACE
        sampled_s = position + (offset_ms / 1000.0 if apply_offset else 0.0)
        if sampled_s < 0.0:
            return CLOSED_FACE
        idx = round(sampled_s * FPS)
        if idx >= len(curve):
            return CLOSED_FACE
        row = curve[idx]
        return tuple(float(v) for v in row) + CLOSED_FACE[5:]

    def music_at(self, clip: str, position: float) -> dict | None:
        """Return instantaneous beat_s, phase_s, energy, and vocal_act for natural beat-locked singing motion."""
        self._poll_pending()
        cached = self.ready.get(clip)
        if cached is None:
            return None
        _, _, music = cached
        energy_arr = music.get("energy")
        vocal_arr = music.get("vocal_act")
        idx = max(0, round(max(0.0, position) * FPS))
        e_val = float(energy_arr[min(idx, len(energy_arr) - 1)]) if energy_arr is not None and len(energy_arr) else 0.55
        v_val = float(vocal_arr[min(idx, len(vocal_arr) - 1)]) if vocal_arr is not None and len(vocal_arr) else 0.55
        return {
            "beat_s": max(0.35, min(0.95, float(music.get("beat_s", 0.58)))),
            "phase_s": float(music.get("phase_s", 0.0)),
            "energy": max(0.0, min(1.0, e_val)),
            "vocal_act": max(0.0, min(1.0, v_val)),
        }

    def clear(self):
        self.ready.clear()
        if self.pending is not None:
            self.pending.cancel()
            self.pending = None
            self.loading = None
