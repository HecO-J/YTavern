"""R05's conversational mouth, blink, gaze and head curves, shared with stage authoring."""
from __future__ import annotations

import math
import wave
from pathlib import Path

import numpy as np


# Native vowel blendshapes in the order A I U E O. M is a lip closure, N a narrow neutral mouth.
_SHAPES = dict(zip("AIUEO", np.eye(5) * [0.62, 0.42, 0.40, 0.50, 0.55]))
_SHAPES.update(M=np.zeros(5), N=np.array([0.025, 0.02, 0.005, 0.03, 0.0]))


def speech_rows(wav: Path, fps: int):
    """Fit the five Mandarin vowel targets to the actual output WAV on the CPU.

    Use the same 40 ms LPC analysis as the archived Blender renders. For runtime
    playback, bound allocation before reading any samples. Longer recordings can
    still use the live audio meter, without blocking playback or the camera.
    """
    with wave.open(str(wav), "rb") as source:
        rate = source.getframerate()
        channels = source.getnchannels()
        count = source.getnframes()
        if not count or not 8000 <= rate <= 96000 or channels not in (1, 2):
            raise ValueError("Unsupported speech track")
        if source.getsampwidth() != 2 or count / rate > 120 or count * channels * 2 > 24 * 1024 ** 2:
            raise ValueError("Use the live meter for this recording")
        pcm = np.frombuffer(source.readframes(count), dtype="<i2")
    if pcm.size != count * channels:
        raise ValueError("Incomplete speech recording")

    duration = count / rate
    original = pcm.reshape(-1, channels).mean(axis=1) / 32768.0
    sample_rate = 12000
    signal = np.interp(np.arange(0, count, rate / sample_rate), np.arange(count), original)
    centres = (np.arange(math.ceil(duration * fps)) * sample_rate / fps).astype(int)
    radius = 240
    padded = np.pad(signal, radius)
    windows = np.lib.stride_tricks.sliding_window_view(padded, 2 * radius)[centres]
    db = 10 * np.log10(np.mean(np.square(windows), axis=1) + 1e-12)
    floor = np.clip(np.percentile(db, 12) + 3, -53, -30)
    ceiling = max(np.percentile(db, 90), floor + 13)
    strength = np.clip((db - floor) / (ceiling - floor), 0, 1)
    targets = np.array([(830, 1510), (350, 2550), (390, 1050), (550, 2150), (530, 1120)])
    weights = np.zeros((len(centres), 5))
    previous = np.array([0.45, 0.10, 0.10, 0.23, 0.12])
    order = 14
    index = np.abs(np.arange(order)[:, None] - np.arange(order))
    diagonal = np.eye(order) * 1e-6
    hamming = np.hamming(2 * radius)
    for i in np.flatnonzero(strength >= 0.06):
        frame = windows[i]
        filtered = np.r_[frame[0], frame[1:] - 0.97 * frame[:-1]] * hamming
        corr = np.correlate(filtered, filtered, "full")[len(frame) - 1:len(frame) + order]
        if corr[0] < 1e-9:
            continue
        coeff = np.linalg.solve(corr[index] + corr[0] * diagonal, -corr[1:])
        roots = np.roots(np.r_[1.0, coeff])
        roots = roots[(roots.imag > 0) & (np.abs(roots) > 0.84)]
        frequencies = np.sort(np.angle(roots) * sample_rate / (2 * np.pi))
        vowels = frequencies[(frequencies > 230) & (frequencies < 3400)]
        if len(vowels) >= 2:
            error = np.sum(np.square((vowels[:2] - targets) / [190, 440]), axis=1)
            score = np.exp(-0.5 * (error - error.min()))
            previous = 0.42 * previous + 0.58 * score / score.sum()
        weights[i] = strength[i] ** 0.85 * previous
    # The WAV determines the lips. A new line of dialogue is not evidence for a nod or a blink.
    # Live attention, independently timed blinks and semantic cues are applied by WarudoPerformance.
    still = {"head_degrees": [(0.0, 0.0, 0.0, 0.0)], "eyelid_closure": [(0.0, 0.0)]}
    return conversation_rows(weights, strength, duration, fps, still), duration


def _curve(cues, key, times, width, bound):
    """Interpolate sparse observations at their actual times; hold the endpoints."""
    rows = cues.get(key)
    if not rows:
        return None
    marks = np.asarray(rows, dtype=float)
    if (marks.ndim != 2 or marks.shape[1] != 1 + width or not np.isfinite(marks).all()
            or marks[0, 0] < 0 or marks[-1, 0] > times[-1] or (np.diff(marks[:, 0]) <= 0).any()
            or (marks[:, 1:] < bound[0]).any() or (marks[:, 1:] > bound[1]).any()):
        raise ValueError(f"Invalid {key} keyframes")
    return np.column_stack([np.interp(times, marks[:, 0], values) for values in marks[:, 1:].T])


def _articulation(weights, strength, times, cues):
    amplitude = np.clip((strength - 0.12) / 0.88, 0, 1)
    proportions = weights / np.maximum(weights.sum(axis=1, keepdims=True), 1e-8)
    targets = 0.58 * amplitude[:, None] * proportions
    syllables = cues.get("syllables", [])
    if syllables:
        # These boundaries belong to the actual WAV. The intervals between marked words are rests.
        targets.fill(0)
        previous_end = 0.0
        for start, end, label, shapes in syllables:
            if not (previous_end <= start < end <= times[-1] and label and shapes
                    and all(symbol in _SHAPES for symbol in shapes)):
                raise ValueError(f"Invalid aligned syllable: {label!r}, {shapes!r}, {start}–{end}")
            previous_end = end
            sel = (times[:-1] >= start) & (times[:-1] < end)
            phases = (times[:-1][sel] - start) / (end - start)
            # Give a lip closure at the onset time to release into the following vowel.
            positions = np.linspace(0.05, 0.84, len(shapes))
            if len(shapes) == 2 and shapes[0] in "MN":
                positions[1] = 0.44
            sequence = np.stack([_SHAPES[shape] for shape in shapes])
            for channel, values in enumerate(sequence.T):
                targets[sel, channel] = amplitude[sel] ** 0.72 * np.interp(phases, positions, values)
    observed = _curve(cues, "mouth_open", times, 1, (0, 1))
    if observed is not None:
        # The source mouth can stay shut over music or between words. Its measured aperture wins.
        opening = 0.64 * observed[:-1]
        total = targets.sum(axis=1, keepdims=True)
        neutral = np.array([0.54, 0.04, 0.10, 0.14, 0.18])
        targets = opening * np.where(total > 0.025, targets / np.maximum(total, 1e-8), neutral)
    return targets


def _ease_mouth(targets, fps):
    padded = np.pad(targets, ((1, 1), (0, 0)), mode="edge")
    averaged = 0.20 * padded[:-2] + 0.60 * padded[1:-1] + 0.20 * padded[2:]
    previous = averaged[0]
    result = np.empty_like(averaged)
    for frame, target in enumerate(averaged):
        delta = target - previous
        # Limit the combined change across all shapes, including a transition from A into I.
        fraction = min(1.0, (5.4 / fps) / max(float(np.abs(delta).sum()), 1e-8))
        previous = previous + fraction * delta
        result[frame] = previous
    # The file may end halfway through a vowel. Leave enough frames to reach the final neutral pose.
    following = np.zeros(5)
    for frame in range(len(result) - 1, -1, -1):
        delta = result[frame] - following
        distance = float(np.abs(delta).sum())
        if distance <= 5.4 / fps:
            break
        result[frame] = following + delta * ((5.4 / fps) / distance)
        following = result[frame]
    return result


def _phrases(activity, fps):
    voiced = np.flatnonzero(activity)
    if not len(voiced):
        return []
    groups = np.split(voiced, np.flatnonzero(np.diff(voiced) > 0.26 * fps) + 1)
    return [(group[0] / fps, (group[-1] + 1) / fps) for group in groups if len(group) >= 0.10 * fps]


def _gesture(times, start, hold, end):
    """Ease into a pose, let it settle, then release."""
    rise = np.clip((times - start) / max(0.01, hold - start), 0, 1)
    fall = np.clip((end - times) / max(0.01, end - hold), 0, 1)
    phase = np.minimum(rise, fall)
    return phase ** 2 * (3 - 2 * phase)


def conversation_rows(weights, strength, duration, fps, cues):
    times = np.r_[np.arange(len(strength)) / fps, duration]
    mouth = _ease_mouth(_articulation(weights, strength, times, cues), fps)
    mouth = np.vstack([mouth, np.zeros(5)])
    phrases = _phrases(np.asarray(strength) > 0.38, fps)
    head = _curve(cues, "head_degrees", times, 3, (-65, 65))
    if head is None:
        head = np.zeros((len(times), 3))
        if phrases:
            start, end = phrases[0]
            head[:, 2] += 1.9 * _gesture(times, start, start + 0.21, max(start + 0.53, end + 0.12))
        for first, second in zip(phrases, phrases[1:]):
            gap = second[0] - first[1]
            # A pause creates room for one glance. Long replies can settle between gestures.
            if gap >= 0.32:
                shift = _gesture(times, first[1] - 0.05, second[0] + 0.13, second[1] + 0.32)
                head[:, 0] -= 3.1 * shift
                head[:, 1] += 1.8 * shift
                head[:, 2] += 0.6 * shift
    gaze = _curve(cues, "gaze_degrees", times, 2, (-25, 25))
    if gaze is None:
        # Use the intended direction just before the head reaches it. Avoid continuous pendulum motion.
        gaze = np.column_stack([np.interp(times + 0.12, times, head[:, axis]) * gain
                                - head[:, axis] * 0.22 for axis, gain in ((0, 0.36), (2, 0.29))])
        gaze = np.clip(gaze, -5, 5)
    lids = _curve(cues, "eyelid_closure", times, 1, (0, 1))
    if lids is None:
        lids = np.zeros((len(times), 1))
        last = -2.3
        for first, second in zip(phrases, phrases[1:]):
            at = (first[1] + second[0]) * 0.5
            if second[0] - first[1] >= 0.23 and at - last >= 3.4:
                lids[:, 0] = np.maximum(lids[:, 0], 0.91 * _gesture(times, at - 0.085, at, at + 0.13))
                last = at
    smile = _curve(cues, "smile", times, 1, (0, 1))
    if smile is None:
        smile = np.full((len(times), 1), 0.11)
    rows = []
    for face, (yaw, tilt, nod), (look, look_down) in zip(np.column_stack([mouth, lids, smile]), head, gaze):
        eye = (look, 0.0, look_down)
        angles = [(yaw, tilt, nod), (0.12 * yaw, 0.12 * tilt, 0.12 * nod), eye, eye,
                  (0.0, 38.0, 0.0), (0.0, -38.0, 0.0)]
        rows.append((np.round(face, 6).tolist(), angles))
    return rows
