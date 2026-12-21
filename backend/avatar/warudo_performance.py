"""Small, time-based R05 head, eye and expression changes above the existing speech track."""

from __future__ import annotations

import math
import random
import wave
from dataclasses import dataclass
from pathlib import Path

from backend.avatar.base import PERFORMANCE_INTENTS

# Strictly 17 pure-realistic mesh morph targets matching backend/avatar/warudo_rig.json.
EXPRESSIONS = (
    "あ",
    "い",
    "う",
    "え",
    "お",
    "まばたき",
    "笑い",
    "なごみ",
    "上",
    "下",
    "にこり",
    "困る",
    "怒り",
    "眉頭",
    "口角上げ",
    "口角下げ",
    "ん",
)
BANNED_MORPHS = frozenset({
    "照れ", "じと目", "じと目2", "ウィンク", "ウィンク右", "ウィンク２", "ｳｨﾝｸ２右",
    "びっくり", "星目", "はぁと", "汗", "怒", "黑线", "黑化", "涙", "涙左", "涙右",
    "邪笑", "邪笑左", "邪笑右", "ω", "=",
})
assert len(EXPRESSIONS) == 17 and set(EXPRESSIONS).isdisjoint(BANNED_MORPHS)


@dataclass(frozen=True)
class ToneProfile:
    """Pure-realistic baseline morph weights and head liveliness for one vocal tone."""

    warai: float = 0.0
    nagomi: float = 0.0
    brow_up: float = 0.0
    brow_down: float = 0.0
    nikori: float = 0.0
    komaru: float = 0.0
    brow_pinch: float = 0.0
    corner_up: float = 0.0
    corner_down: float = 0.0
    squeeze: float = 0.0
    head_amp: float = 1.0
    pitch_bias: float = 0.0
    roll_bias: float = 0.0
    pause_eye_pulse: float = 0.08


# Positive R05 pitch looks down; negative pitch lifts the chin.
TONES = {
    "default_warm": ToneProfile(nagomi=0.06, nikori=0.05, corner_up=0.14, head_amp=1.0, pause_eye_pulse=0.09),
    "soft_gentle": ToneProfile(nagomi=0.18, nikori=0.14, corner_up=0.16, squeeze=0.025, head_amp=0.90, pause_eye_pulse=0.11),
    "story_calm": ToneProfile(nagomi=0.06, brow_down=0.08, corner_up=0.07, head_amp=0.65, pause_eye_pulse=0.05),
    "bright_smile": ToneProfile(warai=0.22, nikori=0.20, corner_up=0.26, squeeze=0.030, head_amp=1.10, pause_eye_pulse=0.18),
    "playful_laugh": ToneProfile(warai=0.34, nikori=0.24, corner_up=0.32, squeeze=0.055, head_amp=1.18, pitch_bias=-0.6, pause_eye_pulse=0.24),
    "playful_tease": ToneProfile(warai=0.16, nikori=0.18, corner_up=0.22, squeeze=0.040, head_amp=1.08, roll_bias=2.0, pause_eye_pulse=0.12),
    "curious_light": ToneProfile(warai=0.04, brow_up=0.24, corner_up=0.11, head_amp=1.05, pitch_bias=-0.4, pause_eye_pulse=0.06),
    "soft_empathy": ToneProfile(nagomi=0.20, komaru=0.20, brow_pinch=0.06, corner_down=0.06, squeeze=0.030, head_amp=0.80, pitch_bias=0.7, pause_eye_pulse=0.06),
    "excited_hype": ToneProfile(warai=0.24, brow_up=0.18, nikori=0.18, corner_up=0.28, squeeze=0.020, head_amp=1.25, pause_eye_pulse=0.16),
}
CHIN_PITCH = -2.3
# Livestream calibration bounds (calibration.json) around CHIN_PITCH.
HEAD_YAW_MAX_DEG = 10.0
HEAD_ROLL_MAX_DEG = 12.0
HEAD_PITCH_MIN_DELTA = -7.0
HEAD_PITCH_MAX_DELTA = 8.0
TAIL_TILT_BASE_DEG = 9.2
LONG_BLINK_ATTACK = 0.09
LONG_BLINK_HOLD = 0.31
LONG_BLINK_RELEASE = 0.14
TOUCH_ZONES = ("head", "cheek", "shoulder", "collar")
TOUCH_PHASES = ("tap", "start", "hold", "end")
ZONE_TAP_HOLD = {"head": 0.82, "cheek": 0.62, "shoulder": 0.65, "collar": 0.56}
HOLD_TIMEOUT = 0.60
HOLD_STEP_CAP = 0.25
CHEEK_FATIGUE_MULTIPLIER = 1.3
PET_COOLDOWN = 0.18
FREQUENT_TAP_INTERVAL = 1.65
MIN_REST_DELAY = 2.0
FATIGUE_SECONDS = 420.0
REST_DELAY = 12.0
RECOVERY_SECONDS = 48.0
MIFFED_THRESHOLD = 0.94
RECOVERED_THRESHOLD = 0.30
REACTION_RELEASE = 0.72
LISTEN_SECONDS = 0.62


def _ease(value):
    u = min(1.0, max(0.0, value))
    return u * u * (3 - 2 * u)


def _pulse(age, attack, hold, release):
    return _ease(age / attack) * (1 - _ease((age - attack - hold) / release))


@dataclass
class Reaction:
    kind: str
    x: float
    y: float
    gain: float
    start: float
    zone: str = "head"
    phase: str = "tap"
    last_update: float = 0.0
    hold_until: float = 0.0
    turn_at: float = 0.0
    previous_x: float = 0.0
    previous_y: float = 0.0

    def head_direction(self, now):
        follow = _ease((now - self.turn_at) / 0.18)
        return (self.previous_x + (self.x - self.previous_x) * follow,
                self.previous_y + (self.y - self.previous_y) * follow)

    def extend(self, x, y, gain, now, hold, zone="head", phase="tap"):
        self.last_update = now
        self.zone = zone
        self.phase = phase
        # Cheek/shoulder/collar long presses hold a steady light posture instead of chasing pointer drift.
        if not (phase == "hold" and zone != "head"):
            if phase in ("start", "hold") or (x - self.x) ** 2 + (y - self.y) ** 2 > 0.06 ** 2:
                self.previous_x, self.previous_y = self.head_direction(now)
                self.turn_at = now
                self.x, self.y = x, y
        self.gain = gain
        self.hold_until = now + hold


@dataclass(frozen=True)
class InteractionOutcome:
    """Structured result of one touch/pet interaction dispatch."""

    accepted: bool
    kind: str
    zone: str
    phase: str


@dataclass
class SpeechProsody:
    pause: float | None
    voiced_end: float
    phrases: tuple[tuple[float, float], ...]
    accents: tuple[float, ...]


def speech_prosody(wav: Path) -> SpeechProsody:
    """Extract interior pause, voiced end, phrase intervals, and local energy accent peaks from a WAV."""
    import numpy as np

    with wave.open(str(wav), "rb") as source:
        rate, channels, count = source.getframerate(), source.getnchannels(), source.getnframes()
        if not count or source.getsampwidth() != 2 or count * channels * 2 > 24 * 1024**2:
            raise ValueError("Unsupported timing input")
        mono = (
            np.frombuffer(source.readframes(count), dtype="<i2").reshape(-1, channels).mean(axis=1) / 32768.0
        )
    hop = max(1, round(rate * 0.02))
    frame_dt = hop / rate
    padded = np.pad(mono, (0, (-len(mono)) % hop))
    level = 10 * np.log10(np.mean(padded.reshape(-1, hop) ** 2, axis=1) + 1e-12)
    voiced = level > np.clip(np.percentile(level, 90) - 21.0, -49.0, -31.0)
    hits = np.flatnonzero(voiced)
    duration = count / rate
    if not len(hits):
        return SpeechProsody(pause=None, voiced_end=duration, phrases=(), accents=())
    first, last = int(hits[0]), int(hits[-1])
    end = min(duration, (last + 1) * frame_dt)
    # A pause must have speech on both sides. Ignore short consonant closures and leading/trailing padding.
    gaps = [
        ((int(a) + 1) * frame_dt, int(b) * frame_dt)
        for a, b in zip(hits, hits[1:])
        if (int(b) - int(a) - 1) * frame_dt >= 0.13
        and (int(a) - first) * frame_dt >= 0.18
        and (last - int(b)) * frame_dt >= 0.18
    ]
    pause = min(gaps, key=lambda g: abs(g[0] - 0.38 * end))[0] if gaps else None

    phrases: list[tuple[float, float]] = []
    phrase_start = first
    for a, b in zip(hits, hits[1:]):
        ia, ib = int(a), int(b)
        if (ib - ia - 1) * frame_dt >= 0.22:
            phrases.append((phrase_start * frame_dt, min(end, (ia + 1) * frame_dt)))
            phrase_start = ib
    phrases.append((phrase_start * frame_dt, end))

    half = max(2, round(0.40 / frame_dt))
    candidates: list[tuple[float, int]] = []
    for idx in hits:
        i = int(idx)
        lo = max(0, i - half)
        hi = min(len(level), i + half + 1)
        window_voiced = level[lo:hi][voiced[lo:hi]]
        if len(window_voiced) < 5:
            continue
        prominence = float(level[i] - np.median(window_voiced))
        if prominence >= 2.5:
            candidates.append((prominence, i))

    accents: list[float] = []
    for _, i in sorted(candidates, key=lambda item: (-item[0], item[1])):
        peak_time = min(end, (i + 0.5) * frame_dt)
        if all(abs(peak_time - kept) >= 0.45 for kept in accents):
            accents.append(peak_time)
    accents.sort()

    return SpeechProsody(
        pause=pause,
        voiced_end=end,
        phrases=tuple(phrases),
        accents=tuple(accents),
    )


def voice_timing(wav: Path) -> tuple[float | None, float]:
    """Find an interior pause and the last voiced sample region of this exact generated WAV."""
    prosody = speech_prosody(wav)
    return prosody.pause, prosody.voiced_end


@dataclass
class _PoseDraft:
    """Mutable per-frame pose and non-vowel expression targets before smoothing."""

    yaw: float = 0.0
    roll: float = 0.0
    pitch: float = 0.0
    gx: float = 0.0
    gp: float = 0.0
    spine_yaw: float = 0.0
    spine_roll: float = 0.0
    spine_pitch: float = 0.0
    chest_yaw: float = 0.0
    chest_roll: float = 0.0
    chest_pitch: float = 0.0
    left_shoulder_yaw: float = 0.0
    left_shoulder_roll: float = 0.0
    left_shoulder_pitch: float = 0.0
    right_shoulder_yaw: float = 0.0
    right_shoulder_roll: float = 0.0
    right_shoulder_pitch: float = 0.0
    squeeze: float = 0.0
    warai: float = 0.0
    nagomi: float = 0.0
    brow_up: float = 0.0
    brow_down: float = 0.0
    nikori: float = 0.0
    komaru: float = 0.0
    angry: float = 0.0
    brow_pinch: float = 0.0
    corner_up: float = 0.0
    corner_down: float = 0.0
    purse: float = 0.0
    pause_blink: float = 0.0


def _clamp(value: float, lo: float, hi: float) -> float:
    """Clamp scalar value inclusively into [lo, hi]."""
    return min(hi, max(lo, value))


def _normalize_base_face(base_face) -> tuple[float, ...]:
    """Expand legacy 7/8-channel face rows into the 17 realistic mesh channels."""
    if len(base_face) == 17:
        return tuple(float(v) for v in base_face)
    out = [0.0] * 17
    out[:5] = (float(v) for v in base_face[:5])
    if len(base_face) >= 6:
        out[5] = float(base_face[5])
    if len(base_face) == 7:
        # Legacy 7-channel curves place neutral smile at 0.11; forward only positive delta.
        out[14] = max(0.0, float(base_face[6]) - 0.11)
    elif len(base_face) >= 8:
        out[14] = float(base_face[6])
        out[12] = float(base_face[7])
    return tuple(out)


def _normalize_base_angles(base) -> tuple[tuple[float, float, float], ...]:
    """Map legacy 6-bone or 8-bone tuples onto POSE_BONES, dropping legacy arm offsets."""
    if len(base) == 8:
        return tuple((float(a), float(b), float(c)) for a, b, c in base)
    if len(base) == 6:
        zero = (0.0, 0.0, 0.0)
        return (
            tuple(float(v) for v in base[0]),
            zero,
            tuple(float(v) for v in base[1]),
            zero,
            tuple(float(v) for v in base[2]),
            tuple(float(v) for v in base[3]),
            zero,
            zero,
        )
    raise ValueError(f"Unsupported bone angle count: {len(base)}")


class WarudoPerformance:
    """One physical character. Its fatigue survives tab changes and decays on the monotonic clock."""

    def __init__(self, rng=None):
        self._rng = rng or random.Random()
        self.last_pet = self.last_miffed = -math.inf
        self._last_contact = -math.inf
        self._pet_level = 0.0
        self._miffed_armed = True
        self.reaction = None
        self.last_emotion = self.last_intent = self.last_reaction = ""
        self.intents = dict.fromkeys(PERFORMANCE_INTENTS, 0)
        self.pets = self.looks = self.miffed = 0
        self.reset()

    def reset(self):
        self.state = self.attention = "off"
        self.clip = self.emotion = self.intent = ""
        self.position = 0.0
        self.duration = self.voiced_end = self.pause = None
        self.prosody: SpeechProsody | None = None
        self.cue_time = None
        self.cue_source = ""
        self.invite_until = -math.inf
        self.curious_until = -math.inf
        self.amused_until = -math.inf
        self.listen_until = -math.inf
        self._typing = False
        self._tail_sign = -1.0
        self._center_head_sign = -1.0
        self._curious_roll = 0.0
        self._next_glance = math.inf
        self._glance = self.reaction = None
        self._habit = None
        self._habit_cooldown_until = -math.inf
        self._next_lip_purse = None
        self._next_weight_shift = None
        self._next_long_tilt = None
        self._blink_at = -math.inf
        self._next_blink = None
        self._blink_long = False
        self._last_long_blink = None
        self.head = (0.0, 0.0, CHIN_PITCH)
        self.eye = (0.0, 0.0, 0.0)
        self.neck = (0.0, 0.0, 0.0)
        self.spine = (0.0, 0.0, 0.0)
        self.chest = (0.0, 0.0, 0.0)
        self.left_shoulder = (0.0, 0.0, 0.0)
        self.right_shoulder = (0.0, 0.0, 0.0)
        self.joy = self.squeeze = self.eyelid = 0.0
        self.warai = self.nagomi = self.brow_up = self.brow_down = 0.0
        self.nikori = self.komaru = self.angry = self.brow_pinch = 0.0
        self.corner_up = self.corner_down = self.purse = 0.0
        self.reaction_strength = 0.0

    def _interrupt_long_blink(self, now: float | None) -> None:
        if self._blink_long and now is not None:
            age = now - self._blink_at
            hold_end = LONG_BLINK_ATTACK + LONG_BLINK_HOLD
            total = hold_end + LONG_BLINK_RELEASE
            if age < hold_end:
                self._blink_at = now - 0.115
            elif age < total:
                progress = (age - hold_end) / LONG_BLINK_RELEASE
                self._blink_at = now - (0.115 + 0.105 * progress)
        self._blink_long = False

    def _defer_idle_schedule(self, now: float, *, reset_long_tilt: bool = False) -> None:
        self._next_glance = max(self._next_glance if math.isfinite(self._next_glance) else now, now + self._rng.uniform(2.5, 5.2))
        if self._next_lip_purse is not None:
            self._next_lip_purse = max(self._next_lip_purse, now + self._rng.uniform(6.0, 12.0))
        if self._next_weight_shift is not None:
            self._next_weight_shift = max(self._next_weight_shift, now + self._rng.uniform(9.0, 16.0))
        if reset_long_tilt or self._next_long_tilt is not None:
            base = now + self._rng.uniform(18.0, 28.0)
            self._next_long_tilt = base if reset_long_tilt else max(self._next_long_tilt, base)

    def set_typing(self, typing: bool, now: float | None = None) -> None:
        """Update composer typing look-back state; clears idle wander/habits immediately."""
        flag = bool(typing)
        if flag == self._typing:
            return
        self._typing = flag
        if flag:
            self._glance = None
            self._habit = None
            self._interrupt_long_blink(now)
        elif now is not None:
            self._defer_idle_schedule(now, reset_long_tilt=True)

    def speech(self, clip, emotion, intent, now, duration=None):
        if self.clip != clip:
            self.clip, self.emotion, self.intent = clip, "default_warm", ""
            self.last_emotion = self.emotion
            self.listen_until = -math.inf
            self.invite_until = -math.inf
            self.curious_until = -math.inf
            self.amused_until = -math.inf
            self._typing = False
            self._glance = None
            self._habit = None
            self._interrupt_long_blink(now)
            self._defer_idle_schedule(now, reset_long_tilt=True)
            self.duration = self.voiced_end = self.pause = self.cue_time = None
            self.prosody = None
            self.cue_source = ""
            self._tail_sign = -self._tail_sign
            self.position = 0.0
        if duration is not None:
            self.duration = duration
        if isinstance(emotion, str) and emotion in TONES:
            self.last_emotion = self.emotion = emotion
        if isinstance(intent, str) and intent in self.intents and intent != self.intent:
            self.last_intent = self.intent = intent
            self.intents[intent] += 1

    def end_speech(self, now=None, position=0.0):
        end = self.voiced_end if self.voiced_end is not None else self.duration
        if now is not None and end is not None:
            if self.intent == "invite" and position >= max(0.0, end - 0.22):
                self.invite_until = now + 1.8
            elif self.intent == "curious" and position >= max(0.0, end - 0.28):
                self.curious_until = now + 1.25
                self._curious_roll = self._tail_sign * 8.5
            elif self.intent == "amused" and position >= max(0.0, end - 0.28):
                self.amused_until = now + 0.95
        if now is not None:
            self._defer_idle_schedule(now, reset_long_tilt=True)
        self.clip = self.emotion = self.intent = ""

    def fatigue(self, now):
        # A few casual taps wear off quickly. After sustained contact the rest begins more gradually.
        delay = MIN_REST_DELAY + (REST_DELAY - MIN_REST_DELAY) * self._pet_level
        quiet = max(0.0, now - self._last_contact - delay)
        return max(0.0, self._pet_level - quiet / RECOVERY_SECONDS)

    def listen(self, now):
        """A newly submitted message takes the character's gaze back from either viewer."""
        self.cancel_interaction()
        self._typing = False
        self._glance = None
        self._habit = None
        self._interrupt_long_blink(now)
        self._defer_idle_schedule(now, reset_long_tilt=True)
        self.listen_until = now + LISTEN_SECONDS
        self.invite_until = -math.inf
        self.curious_until = -math.inf
        self.amused_until = -math.inf

    def interact_outcome(
        self,
        kind: str,
        x: float,
        y: float,
        distance: float,
        now: float,
        zone: str = "head",
        phase: str = "tap",
    ) -> InteractionOutcome:
        """Apply a touch interaction and return its structured acceptance/kind outcome."""
        safe_zone = zone if type(zone) is str else ""
        safe_phase = phase if type(phase) is str else ""
        if kind != "pet" or zone not in TOUCH_ZONES or phase not in TOUCH_PHASES:
            return InteractionOutcome(False, "", safe_zone, safe_phase)
        previous = self.reaction
        if phase == "end":
            if previous and previous.kind == "pet" and previous.phase in ("start", "hold"):
                previous.phase = "end"
                previous.last_update = now
                previous.hold_until = min(previous.hold_until, now)
            end_kind = (
                previous.kind
                if previous and previous.kind == "miffed" and now < previous.hold_until + REACTION_RELEASE
                else "pet"
            )
            return InteractionOutcome(True, end_kind, zone, "end")

        continuing_hold = (
            phase == "hold"
            and previous is not None
            and (
                (previous.kind == "pet" and previous.phase in ("start", "hold"))
                or (previous.kind == "miffed" and now < previous.hold_until + REACTION_RELEASE)
            )
        )
        if not continuing_hold:
            if now - self.last_pet < PET_COOLDOWN:
                return InteractionOutcome(False, "", zone, phase)
            self.last_pet = now
            self.pets += 1
            if zone == "head" and abs(x) < 0.25:
                self._center_head_sign = -self._center_head_sign

        self._glance = None
        self._habit = None
        self.invite_until = -math.inf
        self.curious_until = -math.inf
        self.amused_until = -math.inf
        self._interrupt_long_blink(now)
        self._defer_idle_schedule(now, reset_long_tilt=True)

        rate = CHEEK_FATIGUE_MULTIPLIER if zone == "cheek" else 1.0
        gap = max(0.0, now - self._last_contact) if self._last_contact != -math.inf else math.inf
        if phase == "hold":
            credit = 0.0 if gap == math.inf else min(gap, HOLD_STEP_CAP)
        else:
            tap_duration = min(gap, FREQUENT_TAP_INTERVAL)
            credit = 0.28 + (tap_duration - 0.28) * math.exp(-max(0.0, gap - FREQUENT_TAP_INTERVAL))

        rested = self.fatigue(now)
        if rested <= RECOVERED_THRESHOLD:
            self._miffed_armed = True
        self._pet_level = min(1.0, rested + credit * rate / FATIGUE_SECONDS)
        self._last_contact = now
        gain = (0.53 + 0.19 * min(1.0, math.hypot(x, y))) * (1.0 - 0.66 * self._pet_level)
        hold = HOLD_TIMEOUT if phase in ("start", "hold") else ZONE_TAP_HOLD[zone]

        if self._miffed_armed and self._pet_level >= MIFFED_THRESHOLD:
            self._miffed_armed = False
            self.last_miffed = now
            self.miffed += 1
            self.last_reaction = "miffed"
            self.reaction = Reaction("miffed", x, y, 0.63, now, zone=zone, phase="tap", last_update=now, hold_until=now + 0.48, turn_at=now, previous_x=x, previous_y=y)
            return InteractionOutcome(True, "miffed", zone, phase)
        if previous and previous.kind == "miffed" and now < previous.hold_until + REACTION_RELEASE:
            return InteractionOutcome(True, "pet" if phase == "hold" else "miffed", zone, phase)
        if previous and previous.kind == "pet" and now < previous.hold_until + REACTION_RELEASE and (
            previous.zone == zone or phase == "hold"
        ):
            previous.extend(x, y, gain, now, hold, zone=zone, phase=phase)
            return InteractionOutcome(True, "pet", zone, phase)
        self.last_reaction = "pet"
        self.reaction = Reaction("pet", x, y, gain, now, zone=zone, phase=phase, last_update=now, hold_until=now + hold, turn_at=now, previous_x=x, previous_y=y)
        return InteractionOutcome(True, "pet", zone, phase)

    def interact(self, kind, x, y, distance, now, zone="head", phase="tap") -> bool:
        return self.interact_outcome(kind, x, y, distance, now, zone=zone, phase=phase).accepted

    def cancel_interaction(self):
        self.reaction = None
        self.reaction_strength = 0.0

    def _glance_at(self, state, now, reduced, typing=False):
        if state != self.state:
            self._glance = None
            if state == "thinking":
                self._typing = False
                self._habit = None
                if self.listen_until == -math.inf:
                    self.listen(now)
                self._next_glance = max(now, self.listen_until)
            else:
                if state == "idle":
                    self.listen_until = -math.inf
                self._next_glance = now + self._rng.uniform(3.5, 6.8)
            self.state = state
        if state == "idle" and typing:
            self._glance = None
            self._next_glance = max(self._next_glance, now + self._rng.uniform(2.5, 5.0))
            return None
        if self.reaction and now < self.reaction.hold_until + REACTION_RELEASE:
            self._glance = None
            settle = 0.2 if state == "thinking" else 1.0
            self._next_glance = max(self._next_glance, self.reaction.hold_until + REACTION_RELEASE + settle)
            return None
        if self._glance is not None:
            max_age = 1.35 if self._glance.kind in ("thinking", "wander") else 0.80
            if now - self._glance.start >= max_age:
                self._glance = None
        if self._habit and self._habit[0] in ("long_tilt", "weight_shift"):
            self._glance = None
            self._next_glance = max(self._next_glance, now + 1.2)
            return None
        if state != "speaking" and now >= self._next_glance:
            thinking = state == "thinking"
            wander = not thinking and self._rng.random() < 0.19
            direction = self._rng.choice((-1.0, 1.0))
            self._glance = Reaction(
                "thinking" if thinking else "wander" if wander else "glance",
                direction * self._rng.uniform(0.48, 0.95),
                self._rng.uniform(0.50, 0.88) if thinking or wander else self._rng.uniform(-0.32, 0.32),
                1.0,
                now,
            )
            self._next_glance = now + self._rng.uniform(4.0, 8.0) * (2.4 if reduced else 1.0)
        return self._glance

    def _apply_prosody(self, draft: _PoseDraft, tone: ToneProfile, now: float) -> float | None:
        pos = self.position
        end = self.voiced_end if self.voiced_end is not None else self.duration
        phrases = self.prosody.phrases if (self.prosody and self.prosody.phrases) else (((0.0, end),) if end else ())
        accents = self.prosody.accents if self.prosody else ()
        pause = self.prosody.pause if self.prosody is not None else self.pause

        # Layer 2a: Phrase-start subtle brow raise & upward head lift.
        for p_start, _ in phrases:
            lift = _pulse(pos - max(0.0, p_start - 0.11), 0.10, 0.12, 0.26)
            draft.brow_up += 0.14 * lift
            draft.pitch -= 1.35 * tone.head_amp * lift

        # Layer 2b: Energy-accent downward nod.
        for peak in accents:
            nod = _pulse(pos - (peak - 0.08), 0.085, 0.06, 0.20)
            draft.pitch += 2.5 * tone.head_amp * nod
            draft.brow_up += 0.05 * nod

        # Layer 2c: Natural interior pause blink & eye-smile pulse.
        if pause is not None:
            draft.pause_blink = 0.86 * _pulse(pos - (pause + 0.02), 0.070, 0.040, 0.105)
            pause_smile = _pulse(pos - (pause - 0.03), 0.10, 0.08, 0.22)
            draft.warai += tone.pause_eye_pulse * pause_smile
            draft.nikori += 0.06 * pause_smile
            if self._next_blink is not None and abs(pos - pause) < 0.25:
                self._next_blink = max(self._next_blink, now + 1.8)

        # Layer 2d: Calibrated tail head-tilt (6-12 deg envelope) and curious_light end gaze lift.
        if self.emotion == "curious_light" and not self.intent and end is not None:
            tail_eye_age = pos - max(0.0, end - 0.58)
            draft.gp -= 1.4 * _pulse(tail_eye_age, 0.20, 0.18, 0.32)
        if end is not None and end > 0.20:
            tail_gain = min(1.0, end / 0.55)
            tail_start = max(0.22 * end, end - 0.62)
            tail_roll = _pulse(pos - tail_start, 0.22, 0.40, 0.55)
            intent_scale = 1.0 if self.intent in ("", "tease", "curious") else 0.50
            roll_amp = TAIL_TILT_BASE_DEG * _clamp(tone.head_amp, 0.85, 1.12) * tail_gain * intent_scale
            draft.roll += self._tail_sign * roll_amp * tail_roll
        return pause

    def _apply_intent(self, draft: _PoseDraft, pause: float | None, end: float | None) -> None:
        pos = self.position
        if self.intent == "recall":
            self.cue_time = (
                pause if pause is not None else min(1.25, max(0.18, 0.36 * end)) if end else 0.62
            )
            self.cue_source = (
                "wav_pause" if pause is not None else "wav_fallback" if self.voiced_end is not None else "buffer_fallback"
            )
            accent = _pulse(pos - self.cue_time, 0.13, 0.51, 0.68)
            if accent > 0.01:
                self.attention = "recall"
                draft.gx -= 3.3 * accent
                draft.gp -= 2.7 * accent
                draft.yaw -= 2.2 * _pulse(pos - self.cue_time - 0.14, 0.23, 0.32, 0.62)
                draft.brow_down += 0.10 * accent
                draft.brow_pinch += 0.08 * accent
        elif self.intent == "invite":
            self.cue_time = max(0.0, end - 0.62) if end is not None else None
            self.cue_source = "wav_tail" if self.voiced_end is not None else "buffer_tail" if end else ""
            accent = _pulse(pos - self.cue_time, 0.13, 0.51, 0.68) if self.cue_time is not None else 0.0
            if accent > 0.01:
                self.attention = "invite"
                draft.gx *= 1.0 - accent
                draft.gp *= 1.0 - accent
                draft.yaw *= 1.0 - 0.6 * accent
                draft.pitch += 1.35 * accent
                draft.nikori += 0.14 * accent
                draft.warai += 0.08 * accent
                draft.corner_up += 0.10 * accent
        elif self.intent == "tease":
            self.cue_time = 0.0
            self.cue_source = "speech_start"
            accent = _pulse(pos, 0.13, 0.51, 0.68)
            if accent > 0.01:
                self.attention = "tease"
                draft.warai += 0.16 * accent
                draft.nikori += 0.14 * accent
                draft.corner_up += 0.12 * accent
                draft.squeeze += 0.06 * accent
                draft.roll += self._tail_sign * 2.4 * _pulse(pos - 0.14, 0.22, 0.28, 0.55)
        elif self.intent == "curious":
            self.cue_time = max(0.0, end - 0.45) if end is not None else 0.0
            self.cue_source = "wav_tail" if self.voiced_end is not None else "buffer_tail" if end else "speech_start"
            early = _pulse(pos, 0.10, max(0.35, (end or 1.4) - 0.10), 0.35)
            tail_pulse = _pulse(pos - self.cue_time, 0.16, 0.60, 0.72)
            env = max(early, tail_pulse)
            if env > 0.01:
                self.attention = "curious"
                draft.brow_up += 0.22 * early + 0.24 * tail_pulse
                draft.gx *= 1.0 - 0.75 * env
                draft.gp = draft.gp * (1.0 - 0.65 * env) - 0.75 * tail_pulse
                draft.pitch -= 0.9 * tail_pulse
        elif self.intent == "amused":
            early_end = pause if pause is not None else (0.52 * end if end is not None else 0.55)
            burst_at = (pause + 0.04) if pause is not None else (max(0.25, end - 0.28) if end is not None else 0.45)
            self.cue_time = burst_at
            self.cue_source = "wav_pause" if pause is not None else "wav_tail" if end is not None else "buffer_fallback"
            early_env = _pulse(pos, 0.10, max(0.10, early_end - 0.14), 0.16)
            burst = _pulse(pos - burst_at, 0.10, 0.42, 0.58)
            env = max(early_env, burst)
            if env > 0.01:
                self.attention = "amused"
                draft.brow_up *= 0.30
                draft.nikori += 0.20 * early_env + 0.16 * burst
                draft.corner_up += 0.22 * early_env + 0.18 * burst
                draft.warai += 0.06 * early_env + 0.40 * burst
                draft.squeeze += 0.04 * early_env + 0.12 * burst
                draft.pitch += 3.0 * burst
                draft.yaw += 2.8 * burst
                draft.gx += 1.4 * burst
        elif self.intent == "empathy":
            self.cue_time = pause if pause is not None else (0.35 * end if end is not None else 0.45)
            self.cue_source = (
                "wav_pause" if pause is not None else "wav_fallback" if self.voiced_end is not None else "buffer_fallback"
            )
            accent = _pulse(pos - self.cue_time, 0.18, 0.48, 0.72)
            if accent > 0.01:
                self.attention = "empathy"
                draft.komaru += 0.24 * accent
                draft.brow_pinch += 0.08 * accent
                draft.nagomi += 0.24 * accent
                draft.squeeze += 0.20 * accent
                draft.corner_up *= 1.0 - 0.55 * accent
                draft.corner_down += 0.06 * accent
                draft.pitch += 3.6 * accent
                draft.roll += self._tail_sign * 2.8 * accent
                draft.gp += 1.8 * accent

    def _apply_speaking(self, draft: _PoseDraft, now: float) -> None:
        tone = TONES[self.emotion or "default_warm"]
        draft.warai += tone.warai
        draft.nagomi += tone.nagomi
        draft.brow_up += tone.brow_up
        draft.brow_down += tone.brow_down
        draft.nikori += tone.nikori
        draft.komaru += tone.komaru
        draft.brow_pinch += tone.brow_pinch
        draft.corner_up += tone.corner_up
        draft.corner_down += tone.corner_down
        draft.squeeze += tone.squeeze
        draft.pitch += tone.pitch_bias
        draft.roll += self._tail_sign * tone.roll_bias
        end = self.voiced_end if self.voiced_end is not None else self.duration
        pause = self._apply_prosody(draft, tone, now)
        if self.intent:
            self._apply_intent(draft, pause, end)

    def _apply_idle_breathing_and_habits(self, draft: _PoseDraft, state: str, now: float, typing: bool) -> None:
        # Continuous non-periodic breathing & micro-sway keep the seated posture alive without moving hands off lap.
        breath_scale = 0.55 if state == "speaking" else (0.75 if state == "thinking" or typing else 1.0)
        breath = math.sin(now * 1.52 + 0.28 * math.sin(now * 0.53)) + 0.30 * math.sin(now * 3.04 - 0.6)
        sway_roll = 0.34 * math.sin(now * 0.71 + 0.4) + 0.20 * math.sin(now * 1.19 + 1.7)
        sway_yaw = 0.26 * math.sin(now * 0.47 + 2.1) + 0.16 * math.sin(now * 0.89 + 0.5)
        draft.chest_pitch -= 0.55 * breath_scale * breath
        draft.spine_pitch -= 0.35 * breath_scale * breath
        draft.spine_roll += breath_scale * sway_roll
        draft.chest_roll += 0.65 * breath_scale * sway_roll
        draft.spine_yaw += breath_scale * sway_yaw
        draft.chest_yaw += 0.70 * breath_scale * sway_yaw

        calm_idle = (
            state == "idle"
            and not typing
            and not self.reaction
            and now >= self.listen_until
            and now >= self.invite_until
            and now >= self.curious_until
            and now >= self.amused_until
        )
        if not calm_idle:
            self._habit = None
            return

        if self._next_lip_purse is None:
            self._next_lip_purse = now + self._rng.uniform(7.0, 14.0)
            self._next_weight_shift = now + self._rng.uniform(11.0, 19.0)
            self._next_long_tilt = now + self._rng.uniform(18.0, 28.0)

        if self._habit is not None:
            _, start, attack, hold, release, _, _ = self._habit
            if now >= start + attack + hold + release:
                self._habit = None
                self._habit_cooldown_until = now + self._rng.uniform(2.0, 4.0)

        if self._habit is None and self._glance is None and now >= self._habit_cooldown_until:
            if now >= self._next_long_tilt:
                amp = self._rng.uniform(6.8, 9.2)
                sign = self._rng.choice((-1.0, 1.0))
                hold = self._rng.uniform(2.0, 2.8)
                self._habit = ("long_tilt", now, 0.65, hold, 0.75, sign, amp)
                self._next_long_tilt = now + self._rng.uniform(22.0, 34.0)
                self._next_glance = max(self._next_glance, now + 0.65 + hold + 0.75 + 0.8)
            elif now >= self._next_weight_shift:
                amp = self._rng.uniform(2.60, 2.95)
                sign = self._rng.choice((-1.0, 1.0))
                hold = self._rng.uniform(1.8, 2.6)
                self._habit = ("weight_shift", now, 0.85, hold, 0.95, sign, amp)
                self._next_weight_shift = now + self._rng.uniform(14.0, 23.0)
                self._next_glance = max(self._next_glance, now + 0.85 + hold + 0.95 + 0.8)
            elif now >= self._next_lip_purse:
                amp = self._rng.uniform(0.24, 0.34)
                hold = self._rng.uniform(0.85, 1.35)
                self._habit = ("lip_purse", now, 0.22, hold, 0.32, 1.0, amp)
                self._next_lip_purse = now + self._rng.uniform(11.0, 21.0)

        if self._habit is not None:
            kind, start, attack, hold, release, sign, amp = self._habit
            e = _pulse(now - start, attack, hold, release)
            if kind == "lip_purse":
                draft.purse += amp * e
                draft.corner_up += 0.03 * e
            elif kind == "weight_shift":
                draft.spine_roll += sign * amp * e
                draft.spine_yaw += sign * 0.30 * amp * e
                draft.spine_pitch += 0.22 * amp * e
                draft.chest_roll += sign * 0.85 * amp * e
                draft.chest_yaw += sign * 0.22 * amp * e
                draft.chest_pitch += 0.18 * amp * e
            elif kind == "long_tilt":
                draft.roll += sign * amp * e
                draft.pitch -= 0.45 * e
                draft.nagomi += 0.08 * e
                draft.nikori += 0.06 * e

    def _apply_idle_attention(self, draft: _PoseDraft, glance: Reaction | None, now: float, typing: bool = False) -> None:
        draft.nagomi += 0.04
        draft.nikori += 0.03
        draft.corner_up += 0.08
        if typing:
            self.attention = "typing"
            draft.gx = draft.gp = 0.0
            draft.nagomi += 0.02
            draft.nikori += 0.02
            draft.corner_up += 0.02
            draft.pitch -= 0.25
            return
        if now < self.invite_until:
            self.attention = "invite"
            draft.gx = draft.gp = 0.0
            fade = _ease((self.invite_until - now) / 0.65)
            draft.nikori += 0.12 * fade
            draft.corner_up += 0.08 * fade
            draft.warai += 0.06 * fade
        elif now < self.curious_until:
            self.attention = "curious"
            draft.gx = draft.gp = 0.0
            fade = _ease((self.curious_until - now) / 0.55)
            draft.brow_up += 0.30 * fade
            draft.roll += self._curious_roll * fade
            draft.pitch -= 0.7 * fade
        elif now < self.amused_until:
            self.attention = "amused"
            hold_age = 0.95 - (self.amused_until - now)
            fade = _pulse(hold_age, 0.08, 0.30, 0.57)
            draft.warai += 0.36 * fade
            draft.nikori += 0.14 * fade
            draft.corner_up += 0.16 * fade
            draft.pitch += 2.2 * fade
        elif glance:
            age = now - glance.start
            duration = 0.64 if glance.kind in ("thinking", "wander") else 0.25
            e = _pulse(age, 0.12, duration, 0.38)
            if e > 0.01:
                self.attention = glance.kind
                draft.gx += 3.8 * glance.x * e
                draft.gp -= 3.0 * glance.y * e
                if glance.kind != "glance":
                    h = _pulse(age - 0.17, 0.22, duration - 0.14, 0.43)
                    draft.yaw += 0.95 * glance.x * h
                    draft.pitch -= 0.65 * glance.y * h

    def _apply_reaction(self, draft: _PoseDraft, state: str, now: float) -> None:
        self.reaction_strength = 0.0
        r = self.reaction
        if now < self.listen_until:
            self.attention = "listening"
            draft.gx = draft.gp = draft.yaw = draft.roll = 0.0
            draft.pitch = CHIN_PITCH
            return
        if not r:
            return
        if r.phase in ("start", "hold") and now - r.last_update > HOLD_TIMEOUT:
            r.phase = "end"
            r.hold_until = min(r.hold_until, r.last_update + HOLD_TIMEOUT)
        age = now - r.start
        if now >= r.hold_until + REACTION_RELEASE:
            self.reaction = None
            return
        weight = 0.55 if state == "speaking" else 1.0
        release = 1.0 - _ease((now - r.hold_until) / REACTION_RELEASE)
        e = _ease(age / 0.085) * r.gain * weight * release
        h_delay = 0.015 if r.zone == "cheek" else 0.025
        h_rise = 0.10 if r.zone == "cheek" else 0.13
        h = _ease((age - h_delay) / h_rise) * r.gain * weight * release
        hx, hy = r.head_direction(now)
        self.reaction_strength = e
        if e > 0.01:
            self.attention = r.kind
        if r.kind == "miffed":
            side = math.copysign(1.0, r.x) if abs(r.x) > 0.1 else self._tail_sign
            draft.angry += 0.30 * e
            draft.komaru += 0.14 * e
            draft.squeeze += 0.13 * e
            draft.corner_up *= 1.0 - 0.65 * e
            draft.corner_down += 0.08 * e
            draft.purse += 0.26 * e
            draft.gp -= 5.0 * e
            draft.gx += 2.6 * side * e
            draft.yaw -= 2.5 * side * h
            draft.pitch -= 0.80 * h
            return
        if r.zone == "head":
            settle = _ease((age - 0.42) / 0.72)
            roll_dir = (
                math.copysign(max(0.68, abs(hx)), hx if abs(hx) >= 0.08 else self._center_head_sign)
                if abs(hx) < 0.25
                else hx
            )
            draft.gx += 1.9 * r.x * e * (1.0 - 0.55 * settle)
            draft.gp -= 1.35 * r.y * e * (1.0 - 0.55 * settle)
            draft.squeeze += (0.16 - 0.04 * settle) * e
            draft.warai += (0.28 - 0.04 * settle) * e
            draft.nagomi += (0.14 + 0.14 * settle) * e
            draft.nikori += (0.23 - 0.02 * settle) * e
            draft.corner_up += 0.20 * e
            draft.roll += 8.2 * roll_dir * h
            draft.pitch -= (0.75 + 0.65 * abs(hy)) * h
        elif r.zone == "cheek":
            side = 0.0 if abs(hx) < 1e-4 else math.copysign(0.75 + 0.25 * min(1.0, abs(hx)), hx)
            gaze_stay = 1.0 - 0.65 * _ease((age - 0.28) / 0.34)
            hold_relax = (1.0 - 0.28 * _ease((age - 0.45) / 0.55)) if r.phase in ("start", "hold") else 1.0
            brow_flash = _pulse(age, 0.05, 0.10, 0.18) * r.gain * weight * release
            draft.gx += 4.6 * side * e * gaze_stay
            draft.gp -= 1.2 * hy * e * gaze_stay
            draft.brow_up += 0.20 * brow_flash
            draft.nikori += 0.16 * _ease((age - 0.09) / 0.15) * r.gain * weight * release
            draft.nagomi += 0.12 * e
            draft.corner_up += 0.08 * e
            draft.purse += 0.34 * e
            draft.yaw -= 9.5 * side * h * hold_relax
            draft.roll -= 4.2 * side * h * hold_relax
            draft.pitch += 1.1 * h * hold_relax
        elif r.zone == "shoulder":
            side = -1.0 if hx < 0 else 1.0
            sh_scale = 0.85 + 0.15 * min(1.0, abs(hx))
            gaze_stay = 1.0 - 0.55 * _ease((age - 0.26) / 0.36)
            brow_flash = _pulse(age, 0.05, 0.10, 0.18) * r.gain * weight * release
            sh_mag = 6.6 * sh_scale * h
            draft.gx += 5.4 * side * sh_scale * e * gaze_stay
            draft.gp -= 1.4 * hy * e * gaze_stay
            draft.brow_up += 0.16 * brow_flash
            draft.nikori += 0.14 * e
            draft.nagomi += 0.10 * e
            draft.corner_up += 0.08 * e
            draft.yaw += 3.2 * side * h
            draft.roll -= 2.2 * side * h
            draft.pitch += 0.9 * h
            draft.chest_yaw -= side * 3.8 * h
            draft.chest_roll -= side * 1.8 * h
            sh_angles = (side * 0.35 * sh_mag, side * 0.90 * sh_mag, -0.28 * sh_mag)
            if hx < 0:
                draft.left_shoulder_yaw, draft.left_shoulder_roll, draft.left_shoulder_pitch = sh_angles
            else:
                draft.right_shoulder_yaw, draft.right_shoulder_roll, draft.right_shoulder_pitch = sh_angles
        elif r.zone == "collar":
            gaze_dip = _pulse(age, 0.08, 0.14, 0.24) * r.gain * weight * release
            draft.gp += 3.6 * gaze_dip
            draft.gx += 0.8 * r.x * gaze_dip
            draft.brow_up += 0.10 * gaze_dip
            draft.nagomi += 0.10 * e
            draft.nikori += 0.08 * e
            draft.pitch += 1.4 * _pulse(age, 0.10, 0.14, 0.28) * r.gain * weight * release
            draft.spine_pitch -= 2.4 * h
            draft.chest_pitch -= 2.0 * h

    def pose(self, state, now, dt, base_face, base, reduced, typing=None):
        """Apply authored pitch/yaw in degrees and return 12 non-vowel morphs + 8 bone angles."""
        bf = _normalize_base_face(base_face)
        ba = _normalize_base_angles(base)
        if typing is not None:
            self.set_typing(bool(typing) and state == "idle", now)
        elif state != "idle":
            self._typing = False
        active_typing = self._typing and state == "idle"
        glance = self._glance_at(state, now, reduced, typing=active_typing)
        draft = _PoseDraft(
            yaw=ba[0][0],
            roll=ba[0][1],
            pitch=ba[0][2] + CHIN_PITCH,
            gx=ba[4][0],
            gp=ba[4][2],
            warai=bf[6],
            nagomi=bf[7],
            brow_up=bf[8],
            brow_down=bf[9],
            nikori=bf[10],
            komaru=bf[11],
            angry=bf[12],
            brow_pinch=bf[13],
            corner_up=bf[14],
            corner_down=bf[15],
            purse=bf[16],
        )
        self.attention = "front"
        self._apply_idle_breathing_and_habits(draft, state, now, active_typing)
        if state == "speaking":
            self._apply_speaking(draft, now)
        else:
            self._apply_idle_attention(draft, glance, now, typing=active_typing)
        self._apply_reaction(draft, state, now)

        # Native Warudo auto-blink yields to tracked VMC. Calibrated to 0.22s normal blink and ~0.5s long blink.
        if self._next_blink is None:
            self._next_blink = now + self._rng.uniform(2.4, 5.5)
        if self._last_long_blink is None:
            self._last_long_blink = now - 10.0
        if bf[5] > 0.30 or draft.pause_blink > 0.30:
            self._next_blink = max(self._next_blink, now + 2.2)
        if now >= self._next_blink:
            self._blink_at = now
            calm_blink = state == "idle" and not active_typing and not self.reaction and now >= self.listen_until
            self._blink_long = calm_blink and (
                self._rng.random() < 0.22 or now - self._last_long_blink >= 36.0
            )
            if self._blink_long:
                self._last_long_blink = now
            self._next_blink = now + self._rng.uniform(3.1, 7.0)
        if self._blink_long:
            blink_env = _pulse(now - self._blink_at, LONG_BLINK_ATTACK, LONG_BLINK_HOLD, LONG_BLINK_RELEASE)
            blink = 0.95 * blink_env
            draft.nagomi += 0.22 * blink_env
        else:
            blink = 0.93 * _pulse(now - self._blink_at, 0.075, 0.040, 0.105)

        # Speech vowels immediately clear any lip purse so あいうえお stay clean.
        speaking_vowels = state == "speaking" or sum(bf[:5]) > 0.02
        if speaking_vowels:
            draft.purse = 0.0

        scale = 0.44 if reduced else 1.0
        face_scale = 0.45 if reduced else 1.0
        head_target = (
            _clamp(draft.yaw, -HEAD_YAW_MAX_DEG, HEAD_YAW_MAX_DEG) * scale,
            _clamp(draft.roll, -HEAD_ROLL_MAX_DEG, HEAD_ROLL_MAX_DEG) * scale,
            CHIN_PITCH + _clamp(draft.pitch - CHIN_PITCH, HEAD_PITCH_MIN_DELTA, HEAD_PITCH_MAX_DELTA) * scale,
        )
        eye_target = (_clamp(draft.gx, -8.5, 8.5) * scale, 0.0, _clamp(draft.gp, -7.0, 7.0) * scale)
        clamped_dt = max(0.0, min(dt, 0.16))
        head_blend = -math.expm1(-clamped_dt / 0.14)
        eye_blend = -math.expm1(-clamped_dt / 0.060)
        self.head = tuple(a + (b - a) * head_blend for a, b in zip(self.head, head_target))
        self.eye = tuple(a + (b - a) * eye_blend for a, b in zip(self.eye, eye_target))

        for attr, target, hi, blend in (
            ("warai", draft.warai, 0.78, eye_blend),
            ("nagomi", draft.nagomi, 0.70, head_blend),
            ("brow_up", draft.brow_up, 0.75, eye_blend),
            ("brow_down", draft.brow_down, 0.60, head_blend),
            ("nikori", draft.nikori, 0.70, head_blend),
            ("komaru", draft.komaru, 0.65, head_blend),
            ("angry", draft.angry, 0.60, head_blend),
            ("brow_pinch", draft.brow_pinch, 0.45, head_blend),
            ("corner_up", draft.corner_up, 0.65, head_blend),
            ("corner_down", draft.corner_down, 0.45, head_blend),
            ("squeeze", draft.squeeze, 0.55, eye_blend),
        ):
            cur = getattr(self, attr)
            setattr(self, attr, cur + (_clamp(target * face_scale, 0.0, hi) - cur) * blend)
        if speaking_vowels:
            self.purse = 0.0
        else:
            self.purse += (_clamp(draft.purse * face_scale, 0.0, 0.65) - self.purse) * eye_blend
        self.joy = 0.5 * (self.warai + self.corner_up)
        self.eyelid = _clamp(max(bf[5], self.squeeze, draft.pause_blink, blink), 0.0, 1.0)

        head_delta = (
            self.head[0] - ba[0][0] * scale,
            self.head[1] - ba[0][1] * scale,
            self.head[2] - ba[0][2] * scale - CHIN_PITCH,
        )
        self.neck = tuple(b + 0.18 * d for b, d in zip(ba[1], head_delta))
        spine_target = (
            _clamp(ba[2][0] + 0.12 * head_delta[0] + draft.spine_yaw * scale, -6.0, 6.0),
            _clamp(ba[2][1] + 0.12 * head_delta[1] + draft.spine_roll * scale, -5.0, 5.0),
            _clamp(ba[2][2] + 0.12 * head_delta[2] + draft.spine_pitch * scale, -5.0, 5.0),
        )
        chest_target = (
            _clamp(ba[3][0] + 0.08 * head_delta[0] + draft.chest_yaw * scale, -6.0, 6.0),
            _clamp(ba[3][1] + 0.08 * head_delta[1] + draft.chest_roll * scale, -5.0, 5.0),
            _clamp(ba[3][2] + 0.08 * head_delta[2] + draft.chest_pitch * scale, -5.0, 5.0),
        )
        left_shoulder_target = tuple(
            _clamp(b + d * scale, -7.0, 7.0)
            for b, d in zip(ba[6], (draft.left_shoulder_yaw, draft.left_shoulder_roll, draft.left_shoulder_pitch))
        )
        right_shoulder_target = tuple(
            _clamp(b + d * scale, -7.0, 7.0)
            for b, d in zip(ba[7], (draft.right_shoulder_yaw, draft.right_shoulder_roll, draft.right_shoulder_pitch))
        )
        self.spine = tuple(a + (b - a) * head_blend for a, b in zip(self.spine, spine_target))
        self.chest = tuple(a + (b - a) * head_blend for a, b in zip(self.chest, chest_target))
        self.left_shoulder = tuple(a + (b - a) * head_blend for a, b in zip(self.left_shoulder, left_shoulder_target))
        self.right_shoulder = tuple(a + (b - a) * head_blend for a, b in zip(self.right_shoulder, right_shoulder_target))

        expressions = (
            self.eyelid,
            self.warai,
            self.nagomi,
            self.brow_up,
            self.brow_down,
            self.nikori,
            self.komaru,
            self.angry,
            self.brow_pinch,
            self.corner_up,
            self.corner_down,
            self.purse,
        )
        bones = (
            self.head,
            self.neck,
            self.spine,
            self.chest,
            self.eye,
            self.eye,
            self.left_shoulder,
            self.right_shoulder,
        )
        return expressions, bones

    def stats(self, now):
        r = self.reaction
        return dict(
            state=self.state,
            attention=self.attention,
            typing=self._typing,
            emotion=self.emotion,
            intent=self.intent,
            last_emotion=self.last_emotion,
            last_intent=self.last_intent,
            last_reaction=self.last_reaction,
            reaction=dict(
                kind=r.kind if r else "",
                zone=r.zone if r else "",
                phase=r.phase if r else "",
                x=round(r.x, 3) if r else 0.0,
                y=round(r.y, 3) if r else 0.0,
                strength=round(self.reaction_strength, 3),
                target_strength=round(r.gain, 3) if r else 0.0,
            ),
            head=dict(yaw=round(self.head[0], 3), roll=round(self.head[1], 3), up=round(-self.head[2], 3)),
            gaze=dict(yaw=round(self.eye[0], 3), up=round(-self.eye[2], 3)),
            brows=round(self.angry, 3),
            eyelid=round(self.eyelid, 3),
            joy=round(self.joy, 3),
            fatigue=round(self.fatigue(now), 4),
            cue_seconds=round(self.cue_time, 3) if self.cue_time is not None else None,
            cue_source=self.cue_source,
            invite_hold=now < self.invite_until,
            pets=self.pets,
            looks=self.looks,
            miffed=self.miffed,
            intents=dict(self.intents),
        )
