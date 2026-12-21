# -*- coding: utf-8 -*-
"""纯 NumPy/SciPy 声学后处理与 CosyVoice 3 抽卡异常守卫（兼容 Python 3.9/3.10）。

提供：
1. ITU-R BS.1770-4 K-加权综合响度测量（measure_lufs）与单一固定增益响度对齐（normalize_lufs）
2. 轻度首尾静音裁剪 + 柔滑 Hann 淡入淡出（trim_edge_silence_and_fade）
3. 前置超长静音与异常语速检测守卫（leading_silence_seconds / evaluate_synth_anomaly）
"""
from __future__ import annotations

import math
import re
from functools import lru_cache
from typing import Any, Dict, Tuple

import numpy as np

from backend.voice.zh_text_norm import strip_paralinguistic_tags

_SPEAKABLE_RE = re.compile(r"[\u4e00-\u9fffA-Za-z0-9]")


def normalize_dbfs(audio: np.ndarray, target_dbfs: float = -20.0, sr: int = 32000) -> np.ndarray:
    """活跃语音段门控 RMS 归一化（剔除长气口静音拉低统计的问题，连续信号等同全段 RMS）。"""
    audio = np.asarray(audio, dtype=np.float32)
    if len(audio) == 0:
        return audio
    win = max(1, int(sr * 0.02))
    n_frames = len(audio) // win
    if n_frames >= 2:
        frames = audio[: n_frames * win].reshape(n_frames, win)
        frame_rms = np.sqrt(np.mean(frames ** 2, axis=1))
        gate_thr = max(10.0 ** (-45.0 / 20.0), float(np.percentile(frame_rms, 90)) * 0.12)
        active = frame_rms[frame_rms >= gate_thr]
        rms = float(np.sqrt(np.mean(active ** 2))) + 1e-9 if len(active) > 0 else float(np.sqrt(np.mean(audio ** 2))) + 1e-9
    else:
        rms = float(np.sqrt(np.mean(audio ** 2))) + 1e-9
    peak = float(np.max(np.abs(audio))) + 1e-9
    target_rms = 10.0 ** (target_dbfs / 20.0)
    gain = min(target_rms / rms, 0.92 / peak)
    return np.clip(audio * gain, -0.95, 0.95).astype(np.float32)


def _to_mono_float(audio: np.ndarray) -> np.ndarray:
    x = np.asarray(audio, dtype=np.float32)
    if x.ndim > 1:
        x = x.mean(axis=1).astype(np.float32)
    return np.ascontiguousarray(x, dtype=np.float32)


@lru_cache(maxsize=16)
def _k_weighting_sos(sr: int) -> np.ndarray:
    """生成 ITU-R BS.1770-4 两级 K-加权二阶滤波级联矩阵 (2, 6)。"""
    fs = float(sr)
    if fs <= 4000.0:
        raise ValueError(f"Unsupported sample rate for K-weighting: {sr}")

    # Stage 1: pre-filter high-shelf (+4 dB above ~1.68 kHz)
    f0_1 = 1681.974450955533
    gain_db = 3.999843853973347
    q_1 = 0.7071752369554196
    k1 = math.tan(math.pi * f0_1 / fs)
    vh = 10.0 ** (gain_db / 20.0)
    vb = vh ** 0.4996667741545416
    a0_1 = 1.0 + k1 / q_1 + k1 * k1
    stage1 = np.array(
        [
            (vh + vb * k1 / q_1 + k1 * k1) / a0_1,
            2.0 * (k1 * k1 - vh) / a0_1,
            (vh - vb * k1 / q_1 + k1 * k1) / a0_1,
            1.0,
            2.0 * (k1 * k1 - 1.0) / a0_1,
            (1.0 - k1 / q_1 + k1 * k1) / a0_1,
        ],
        dtype=np.float64,
    )

    # Stage 2: RLB high-pass weighting (~38 Hz)
    f0_2 = 38.13547087602444
    q_2 = 0.5003270373238773
    k2 = math.tan(math.pi * f0_2 / fs)
    a0_2 = 1.0 + k2 / q_2 + k2 * k2
    stage2 = np.array(
        [
            1.0 / a0_2,
            -2.0 / a0_2,
            1.0 / a0_2,
            1.0,
            2.0 * (k2 * k2 - 1.0) / a0_2,
            (1.0 - k2 / q_2 + k2 * k2) / a0_2,
        ],
        dtype=np.float64,
    )

    return np.vstack([stage1, stage2])


def measure_lufs(audio: np.ndarray, sr: int) -> float:
    """按 ITU-R BS.1770-4 K-加权门控算法测算单声道综合响度 (LUFS)。"""
    x = _to_mono_float(audio).astype(np.float64)
    if x.size == 0 or not np.isfinite(x).all():
        return -120.0
    if float(np.max(np.abs(x))) < 1e-7:
        return -120.0

    from scipy import signal

    sos = _k_weighting_sos(int(sr))
    y = signal.sosfilt(sos, x)
    sq = y * y

    block_len = int(round(0.4 * sr))
    hop_len = max(1, int(round(0.1 * sr)))

    if len(sq) >= block_len and block_len > 0:
        csum = np.empty(len(sq) + 1, dtype=np.float64)
        csum[0] = 0.0
        np.cumsum(sq, out=csum[1:])
        starts = np.arange(0, len(sq) - block_len + 1, hop_len)
        block_powers = np.maximum(0.0, (csum[starts + block_len] - csum[starts]) / float(block_len))
        valid = block_powers[block_powers > 1e-12]
        if valid.size > 0:
            block_lufs = -0.691 + 10.0 * np.log10(valid)
            abs_mask = block_lufs > -70.0
            if np.any(abs_mask):
                p_abs = valid[abs_mask]
                gamma_a = -0.691 + 10.0 * math.log10(float(np.mean(p_abs)))
                rel_thresh = gamma_a - 10.0
                rel_mask = block_lufs[abs_mask] > rel_thresh
                if np.any(rel_mask):
                    p_rel = p_abs[rel_mask]
                    return float(-0.691 + 10.0 * math.log10(float(np.mean(p_rel))))
                return float(gamma_a)

    # 短于 400ms 或整段无过门限块时的平滑兜底（如超短笑声 [sfx]）
    frame = max(1, int(round(0.02 * sr)))
    n_frames = len(sq) // frame
    if n_frames >= 2:
        frame_p = np.mean(sq[: n_frames * frame].reshape(n_frames, frame), axis=1)
        p_max = float(np.max(frame_p))
        active = frame_p[frame_p >= max(1e-10, p_max * 0.05)]
        mean_p = float(np.mean(active)) if active.size > 0 else float(np.mean(sq))
    else:
        mean_p = float(np.mean(sq))
    if mean_p <= 1e-12:
        return -120.0
    return float(-0.691 + 10.0 * math.log10(mean_p))


def normalize_lufs(
    audio: np.ndarray,
    sr: int,
    target_lufs: float = -20.0,
    peak_limit_db: float = -1.0,
) -> np.ndarray:
    """使用整段单一固定标量增益对齐至目标 LUFS，并叠加峰值安全限幅（不压缩动态、不改音质）。"""
    x = _to_mono_float(audio)
    if x.size == 0 or not np.isfinite(x).all():
        return x
    peak = float(np.max(np.abs(x)))
    if peak < 1e-6:
        return x.copy()

    cur_lufs = measure_lufs(x, sr)
    if cur_lufs <= -70.0:
        return x.copy()

    desired_gain = 10.0 ** ((float(target_lufs) - cur_lufs) / 20.0)
    max_boost_gain = 10.0 ** (18.0 / 20.0)
    peak_ceiling = 10.0 ** (float(peak_limit_db) / 20.0)
    max_safe_gain = peak_ceiling / max(peak, 1e-9)
    gain = min(desired_gain, max_boost_gain, max_safe_gain)
    return np.clip(x * float(gain), -0.98, 0.98).astype(np.float32)


def _find_speech_onset_frame(
    rms_env: np.ndarray,
    thr: float,
    peak_rms: float,
    *,
    max_blip_frames: int = 6,
    min_gap_frames: int = 5,
    max_scan_frames: int = 40,
) -> int:
    """定位真正人声起音帧，自动跳过段首 <=60ms 的孤立声码器爆音（后接 >=50ms 静音）。"""
    hits = np.where(rms_env >= thr)[0]
    if hits.size == 0:
        return 0
    onset = int(hits[0])
    last_hit = int(hits[-1])
    silence_thr = max(10.0 ** (-48.0 / 20.0), peak_rms * 0.015)
    limit = min(len(rms_env), max_scan_frames)

    for _ in range(2):
        if onset >= limit or onset >= last_hit:
            break
        end_burst = onset
        while end_burst + 1 < limit and rms_env[end_burst + 1] >= silence_thr:
            end_burst += 1
        burst_frames = end_burst - onset + 1
        if burst_frames > max_blip_frames:
            break
        gap_end = end_burst + 1
        while gap_end < len(rms_env) and rms_env[gap_end] < silence_thr:
            gap_end += 1
        gap_frames = gap_end - (end_burst + 1)
        if gap_frames < min_gap_frames:
            break
        next_hits = hits[hits >= gap_end]
        if next_hits.size == 0:
            break
        onset = int(next_hits[0])
    return onset


def trim_edge_silence_and_fade(
    audio: np.ndarray,
    sr: int,
    thr_db: float = -46.0,
    keep_head_s: float = 0.025,
    keep_tail_s: float = 0.070,
    fade_ms: int = 12,
) -> np.ndarray:
    """轻度裁掉首尾冗余空白与开头孤立爆音（保 25ms 起音 + 70ms 气音尾韵），叠柔滑 Hann 淡入淡出。"""
    x = _to_mono_float(audio)
    if x.size == 0 or not np.isfinite(x).all():
        return x

    win = max(1, int(round(0.01 * sr)))
    n_frames = len(x) // win
    if n_frames >= 2:
        frames = x[: n_frames * win].reshape(n_frames, win)
        rms_env = np.sqrt(np.mean(frames * frames, axis=1))
        peak_rms = float(np.max(rms_env))
        thr = max(10.0 ** (float(thr_db) / 20.0), peak_rms * 0.02)
        hits = np.where(rms_env >= thr)[0]
        if hits.size > 0:
            onset = _find_speech_onset_frame(rms_env, thr, peak_rms)
            start = max(0, onset * win - int(round(keep_head_s * sr)))
            end = min(len(x), int(hits[-1] + 1) * win + int(round(keep_tail_s * sr)))
            x = x[start:end].copy()
        else:
            x = x.copy()
    else:
        x = x.copy()

    fade = min(int(round(fade_ms * sr / 1000.0)), len(x) // 6)
    if fade > 1:
        ramp = (0.5 * (1.0 - np.cos(np.pi * np.linspace(0.0, 1.0, fade, dtype=np.float32)))).astype(np.float32)
        x[:fade] *= ramp
        x[-fade:] *= ramp[::-1]
    return x


def clean_stream_first_chunk(
    audio: np.ndarray,
    sr: int,
    *,
    thr_db: float = -46.0,
    keep_head_s: float = 0.020,
    fade_ms: int = 12,
) -> np.ndarray:
    """清理流式首块的开头空白与孤立声码器爆音并叠柔滑淡入（不裁尾部，保与后续块无缝衔接）。"""
    x = _to_mono_float(audio)
    if x.size == 0 or not np.isfinite(x).all():
        return x

    win = max(1, int(round(0.01 * sr)))
    n_frames = len(x) // win
    if n_frames >= 2:
        frames = x[: n_frames * win].reshape(n_frames, win)
        rms_env = np.sqrt(np.mean(frames * frames, axis=1))
        peak_rms = float(np.max(rms_env))
        thr = max(10.0 ** (float(thr_db) / 20.0), peak_rms * 0.02)
        hits = np.where(rms_env >= thr)[0]
        if hits.size > 0:
            onset = _find_speech_onset_frame(rms_env, thr, peak_rms)
            start = max(0, onset * win - int(round(keep_head_s * sr)))
            x = x[start:].copy()
        else:
            x = x.copy()
    else:
        x = x.copy()

    fade = min(int(round(fade_ms * sr / 1000.0)), len(x) // 6)
    if fade > 1:
        ramp = (0.5 * (1.0 - np.cos(np.pi * np.linspace(0.0, 1.0, fade, dtype=np.float32)))).astype(np.float32)
        x[:fade] *= ramp
    return x


def leading_silence_seconds(audio: np.ndarray, sr: int, thr_db: float = -42.0) -> float:
    """测量段首静音时长（秒），用于识别合成卡顿抽风。"""
    x = _to_mono_float(audio)
    if x.size == 0 or sr <= 0 or not np.isfinite(x).all():
        return 0.0
    dur = len(x) / float(sr)
    win = max(1, int(round(0.02 * sr)))
    n_frames = len(x) // win
    if n_frames < 1:
        rms = float(np.sqrt(np.mean(x * x)))
        return 0.0 if rms >= 10.0 ** (float(thr_db) / 20.0) else dur

    frames = x[: n_frames * win].reshape(n_frames, win)
    frame_rms = np.sqrt(np.mean(frames * frames, axis=1))
    peak_rms = float(np.max(frame_rms))
    if peak_rms < 1e-6:
        return dur
    thr = max(10.0 ** (float(thr_db) / 20.0), peak_rms * 0.05)
    hits = np.where(frame_rms >= thr)[0]
    if hits.size == 0:
        return dur
    return float(int(hits[0]) * win) / float(sr)


def compress_internal_pauses(
    audio: np.ndarray,
    sr: int,
    *,
    min_silence_s: float = 0.35,
    keep_ratio: float = 0.78,
    max_silence_s: float = 0.50,
    thr_db: float = -44.0,
    fade_ms: int = 10,
) -> np.ndarray:
    """温和压缩句内超过 min_silence_s 的明显发呆停顿，不抢正常逗号换气，绝不裁切有人声的片段。"""
    x = _to_mono_float(audio)
    if x.size == 0 or sr <= 0 or not np.isfinite(x).all():
        return x

    win = max(1, int(round(0.01 * sr)))
    n_frames = len(x) // win
    if n_frames < 4:
        return x.copy()

    frames = x[: n_frames * win].reshape(n_frames, win)
    rms_env = np.sqrt(np.mean(frames * frames, axis=1))
    peak_rms = float(np.max(rms_env))
    if peak_rms < 1e-6:
        return x.copy()

    # 自适应门限：轻声耳语整体幅值低时自动下调门限，防止把气声/轻叹误判为静音
    thr = min(10.0 ** (float(thr_db) / 20.0), max(1e-5, peak_rms * 0.03))
    active = rms_env >= thr
    hits = np.where(active)[0]
    if hits.size < 2:
        return x.copy()

    first_act = int(hits[0])
    last_act = int(hits[-1])
    min_frames = max(2, int(round(float(min_silence_s) / 0.01)))
    fade_samples = max(1, int(round(float(fade_ms) * sr / 1000.0)))

    pieces: list[np.ndarray] = []
    cursor = 0
    idx = first_act
    changed = False

    while idx < last_act:
        if active[idx]:
            idx += 1
            continue
        run_start = idx
        while idx < last_act and not active[idx]:
            idx += 1
        run_end = idx
        run_frames = run_end - run_start
        if run_frames < min_frames:
            continue

        s_start = run_start * win
        s_end = run_end * win
        orig_len = s_end - s_start
        target_s = min(float(max_silence_s), max(float(min_silence_s) * 0.75, (orig_len / float(sr)) * float(keep_ratio)))
        target_len = int(round(target_s * sr))
        if target_len >= orig_len - win:
            continue

        changed = True
        if s_start > cursor:
            pieces.append(x[cursor:s_start])

        left_len = target_len // 2
        right_len = target_len - left_len
        left_part = x[s_start : s_start + left_len].copy()
        right_part = x[s_end - right_len : s_end].copy()
        cf = min(fade_samples, len(left_part), len(right_part))
        if cf > 1:
            alpha = (0.5 * (1.0 - np.cos(np.pi * np.linspace(0.0, 1.0, cf, dtype=np.float32)))).astype(np.float32)
            seam = left_part[-cf:] * (1.0 - alpha) + right_part[:cf] * alpha
            pause_seg = np.concatenate([left_part[:-cf], seam, right_part[cf:]])
        else:
            pause_seg = np.concatenate([left_part, right_part])
        pieces.append(pause_seg)
        cursor = s_end

    if not changed:
        return x.copy()
    if cursor < len(x):
        pieces.append(x[cursor:])
    return np.concatenate(pieces).astype(np.float32, copy=False)


def time_stretch_wsola(
    audio: np.ndarray,
    sr: int,
    speed: float,
    *,
    deadzone: float = 0.015,
    frame_ms: float = 30.0,
    hop_ms: float = 15.0,
    search_ms: float = 8.0,
) -> np.ndarray:
    """纯 NumPy WSOLA 波形级变速不变调：死区内零改动透传，调速不改音高、不糊频谱。"""
    x = _to_mono_float(audio)
    rate = float(speed)
    if not math.isfinite(rate) or rate <= 0.0:
        raise ValueError("语速必须是正的有限数值。")
    rate = max(0.75, min(1.30, rate))
    if x.size == 0 or sr <= 0 or not np.isfinite(x).all():
        return x
    if abs(rate - 1.0) < float(deadzone):
        return x.copy()

    from scipy import signal

    frame_len = max(64, int(round(float(frame_ms) * sr / 1000.0)))
    if frame_len % 2 == 1:
        frame_len += 1
    syn_hop = max(32, min(frame_len // 2, int(round(float(hop_ms) * sr / 1000.0))))
    if len(x) <= frame_len * 2:
        return x.copy()

    search_tol = max(16, int(round(float(search_ms) * sr / 1000.0)))
    ana_hop = float(syn_hop) * rate
    window = (0.5 * (1.0 - np.cos(2.0 * np.pi * np.arange(frame_len, dtype=np.float32) / float(frame_len)))).astype(np.float32)
    out_len = max(frame_len, int(round(len(x) / rate)))
    out = np.zeros(out_len + frame_len, dtype=np.float32)
    wsum = np.zeros(out_len + frame_len, dtype=np.float32)

    out[:frame_len] += x[:frame_len] * window
    wsum[:frame_len] += window

    prev_ana_pos = 0
    syn_pos = syn_hop
    step_idx = 1

    while syn_pos + frame_len <= out_len + frame_len // 2:
        nom_pos = int(round(step_idx * ana_hop))
        if nom_pos + frame_len > len(x):
            break

        nat_pos = prev_ana_pos + syn_hop
        best_pos = nom_pos
        if nat_pos + frame_len <= len(x):
            ref = x[nat_pos : nat_pos + frame_len]
            ref_norm = float(np.sqrt(np.dot(ref, ref)))
            if ref_norm > 1e-6:
                lo = max(0, nom_pos - search_tol)
                hi = min(len(x) - frame_len, nom_pos + search_tol)
                if hi > lo:
                    seg = x[lo : hi + frame_len]
                    corr = signal.correlate(seg, ref, mode="valid", method="auto")
                    csum = np.empty(len(seg) + 1, dtype=np.float64)
                    csum[0] = 0.0
                    np.cumsum(seg.astype(np.float64) ** 2, out=csum[1:])
                    win_energy = np.maximum(1e-12, csum[frame_len:] - csum[:-frame_len])
                    scores = corr / (np.sqrt(win_energy) * ref_norm)
                    best_pos = lo + int(np.argmax(scores))

        frame = x[best_pos : best_pos + frame_len]
        out[syn_pos : syn_pos + frame_len] += frame * window
        wsum[syn_pos : syn_pos + frame_len] += window
        prev_ana_pos = best_pos
        syn_pos += syn_hop
        step_idx += 1

    valid_end = min(out_len, syn_pos + frame_len - syn_hop)
    out = out[:valid_end]
    wsum = wsum[:valid_end]
    mask = wsum > 1e-6
    out[mask] /= wsum[mask]

    fade = min(max(1, int(round(0.004 * sr))), len(out) // 8)
    if fade > 1:
        ramp = (0.5 * (1.0 - np.cos(np.pi * np.linspace(0.0, 1.0, fade, dtype=np.float32)))).astype(np.float32)
        out[:fade] *= ramp
        out[-fade:] *= ramp[::-1]

    return np.clip(out, -0.99, 0.99).astype(np.float32, copy=False)


def evaluate_synth_anomaly(audio: np.ndarray, sr: int, text: str) -> Tuple[bool, float, Dict[str, Any]]:
    """检查单句合成是否存在极端长空白/语速抽风/空噪等异常，返回 (是否异常, 排序罚分, 指标)。"""
    x = _to_mono_float(audio)
    clean_txt = strip_paralinguistic_tags(text or "")
    n_chars = len(_SPEAKABLE_RE.findall(clean_txt))
    if x.size == 0 or sr <= 0 or not np.isfinite(x).all():
        return True, 100.0, {
            "dur_s": 0.0,
            "active_dur_s": 0.0,
            "leading_silence_s": 0.0,
            "cps": 0.0,
            "n_chars": n_chars,
            "peak": 0.0,
        }

    dur = len(x) / float(sr)
    peak = float(np.max(np.abs(x)))
    lead_sil = leading_silence_seconds(x, sr)
    trimmed = trim_edge_silence_and_fade(x, sr)
    active_dur = max(0.25, len(trimmed) / float(sr))
    cps = (n_chars / active_dur) if n_chars > 0 else 0.0

    anomalous = False
    if peak < 1e-4 or dur < 0.20 or lead_sil > 1.50:
        anomalous = True
    elif n_chars >= 5:
        if active_dur < 0.55 or cps < 1.5 or cps > 9.0:
            anomalous = True
    elif 1 <= n_chars <= 4:
        if active_dur > max(4.5, n_chars * 1.4):
            anomalous = True

    penalty = max(0.0, lead_sil - 1.50) * 5.0
    if peak < 1e-4 or dur < 0.20:
        penalty += 50.0
    elif n_chars >= 5:
        penalty += abs(cps - 3.8)
    else:
        penalty += max(0.0, active_dur - 3.0)

    metrics = {
        "dur_s": round(dur, 3),
        "active_dur_s": round(active_dur, 3),
        "leading_silence_s": round(lead_sil, 3),
        "cps": round(cps, 2),
        "n_chars": n_chars,
        "peak": round(peak, 4),
    }
    return anomalous, float(penalty), metrics
