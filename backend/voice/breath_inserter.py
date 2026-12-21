# -*- coding: utf-8 -*-
"""真人原声“呼与吸”概率融合管线：按语境节奏与噪底匹配在恰当位置叠入极轻换气声。"""
from __future__ import annotations

import json
import random
import re
import threading
from pathlib import Path
from typing import Dict, List, Tuple

import numpy as np
import soundfile as sf

from backend.core.paths import SOUNDBOARD_DIR

_SPEAKABLE_CHAR_RE = re.compile(r"[\u4e00-\u9fffA-Za-z0-9]")
_BREATH_LOCK = threading.Lock()
_BREATH_CACHE: Dict[Tuple[Path, int], List[Tuple[str, np.ndarray]]] = {}


def _load_breaths(target_sr: int, breaths_dir: Path | None = None) -> List[Tuple[str, np.ndarray]]:
    requested = breaths_dir if breaths_dir is not None else SOUNDBOARD_DIR / "breaths"
    directory = requested.resolve()
    if not directory.is_dir() or not directory.is_relative_to(requested.parent.resolve()):
        return []
    key = (directory, target_sr)
    with _BREATH_LOCK:
        if key in _BREATH_CACHE:
            return _BREATH_CACHE[key]
        manifest_path = directory / "breaths_manifest.json"
        items: List[Tuple[str, np.ndarray]] = []
        names: List[Tuple[str, str]] = []
        if manifest_path.is_file() and manifest_path.resolve().is_relative_to(directory):
            try:
                doc = json.loads(manifest_path.read_text(encoding="utf-8-sig"))
                for clip in doc.get("clips") or []:
                    filename = str(clip.get("filename") or "").strip()
                    if filename:
                        names.append((str(clip.get("kind") or "inhale_soft"), filename))
            except (AttributeError, OSError, TypeError, ValueError):
                names.clear()
        if not names:
            for wav in sorted(directory.glob("*.wav")):
                kind = "sigh" if wav.name.startswith("sigh") else "inhale"
                names.append((kind, wav.name))
        for kind, fn in names:
            try:
                p = (directory / fn).resolve()
                if not p.is_relative_to(directory) or p.suffix.lower() != ".wav" or not p.is_file():
                    continue
                w, sr = sf.read(str(p), dtype="float32")
                if w.ndim > 1:
                    w = w.mean(axis=1)
                if sr != target_sr:
                    from scipy import signal

                    g = int(np.gcd(target_sr, sr))
                    w = signal.resample_poly(w, target_sr // g, sr // g).astype(np.float32)
                items.append((kind, w.astype(np.float32)))
            except (OSError, RuntimeError, ValueError):
                continue
        if len(_BREATH_CACHE) >= 16:
            del _BREATH_CACHE[next(iter(_BREATH_CACHE))]
        _BREATH_CACHE[key] = items
        return items


def _measure_speech_rms(audio: np.ndarray) -> float:
    if len(audio) == 0:
        return 0.08
    abs_a = np.abs(audio)
    voiced = audio[abs_a > 0.02]
    if len(voiced) >= 128:
        return max(0.03, float(np.sqrt(np.mean(voiced ** 2))))
    return max(0.03, float(np.sqrt(np.mean(audio ** 2))))


def maybe_inject_breath(
    audio: np.ndarray,
    sr: int,
    *,
    seg_idx: int,
    text: str,
    emotion_id: str,
    prev_pause_ms: int = 300,
    allow_breath: bool = True,
    seed: int = 42,
    breaths_dir: Path | None = None,
) -> np.ndarray:
    """
    依据语义长度、停顿与情绪拟真决定是否在段前混入原声轻吸气；
    绝对遵循“有时有、有时无”，短句/高语速吐槽少喘，防止机械喘息感。
    """
    if not allow_breath or len(audio) < int(0.35 * sr):
        return audio

    clips = _load_breaths(sr, breaths_dir)
    if not clips:
        return audio

    char_cnt = len(_SPEAKABLE_CHAR_RE.findall(text or ""))
    if char_cnt < 9:
        prob = 0.06 if emotion_id in ("soft_empathy", "soft_gentle") else 0.0
    elif seg_idx <= 1:
        prob = 0.44 if emotion_id in ("soft_empathy", "soft_gentle") else (0.34 if char_cnt >= 14 else 0.16)
    elif emotion_id in ("playful_tease", "playful_laugh"):
        prob = 0.10 if char_cnt >= 18 else 0.0
    elif prev_pause_ms >= 260 and char_cnt >= 12:
        prob = 0.36
    else:
        prob = 0.14 if char_cnt >= 18 else 0.0

    if prob <= 0.0:
        return audio

    rng = random.Random(f"{seed}:{seg_idx}:{char_cnt}")
    if rng.random() > prob:
        return audio

    allow_sigh = emotion_id in ("soft_empathy", "soft_gentle")
    pool = [c for c in clips if allow_sigh or not c[0].startswith("sigh")]
    if not pool:
        pool = clips
    _, raw_breath = rng.choice(pool)
    breath = raw_breath.copy()
    if len(breath) < int(0.06 * sr):
        return audio

    # 对齐正文响度至 -21 dB 并严格限制绝对峰值，保持轻柔真实气口感
    speech_rms = _measure_speech_rms(audio)
    target_rms = speech_rms * 0.088
    cur_rms = float(np.sqrt(np.mean(breath ** 2))) + 1e-8
    breath *= target_rms / cur_rms
    peak = float(np.max(np.abs(breath)))
    if peak > 0.09:
        breath *= 0.09 / peak

    fade_n = min(int(0.025 * sr), len(breath) // 3, len(audio) // 3)
    if fade_n > 4:
        win = (0.5 - 0.5 * np.cos(np.linspace(0.0, np.pi, fade_n, dtype=np.float32))).astype(np.float32)
        breath[:fade_n] *= win
        breath[-fade_n:] *= win[::-1]

    lead_pad = np.zeros(int(0.012 * sr), dtype=np.float32)
    overlap = min(fade_n, len(breath), len(audio))
    if overlap > 0:
        head = breath[:-overlap]
        mix_seg = breath[-overlap:] + audio[:overlap]
        tail = audio[overlap:]
        combined = np.concatenate([lead_pad, head, mix_seg, tail]).astype(np.float32)
    else:
        combined = np.concatenate([lead_pad, breath, audio]).astype(np.float32)

    return np.clip(combined, -0.98, 0.98).astype(np.float32)
