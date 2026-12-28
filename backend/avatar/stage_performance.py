"""Conversational phrasing for the Unity stage."""

from bisect import bisect_left
from math import exp, pi, sin

from backend.avatar.expression_profile import FACE_INDEX, bounded
from backend.avatar.stage_protocol import STAGE_ACTIONS

from backend.avatar.warudo_performance import TAIL_TILT_BASE_DEG, WarudoPerformance, _ease, _pulse


ACTION_SECONDS = {"greet": 1.8, "happy": 1.65, "think": 2.2, "shy": 2.0, "surprise": 1.4}


_BASE_EMOTION_FALLBACK = {
    "whisper_soft": "soft_gentle",
    "sad_vulnerable": "soft_empathy",
    "angry_pout": "playful_tease",
}


# Include partial returns on the same side. Every change of support has
# a short hold, with time measured on the audio clock, never frame counts.
_SHIFTS = ((2, .72), (6, -.94), (4, -.25), (8, .81), (4, -.62), (2, -.84), (6, .74), (8, .12))
_SHIFT_BEATS = sum(length for length, _ in _SHIFTS)


def _weight_shift(beat):
    cursor = beat % _SHIFT_BEATS
    previous = _SHIFTS[-1][1]
    for index, (length, destination) in enumerate(_SHIFTS):
        if cursor < length:
            phase = cursor / length
            blend = _ease((phase - .04) / (.79 if length < 6 else .85))
            return previous + (destination - previous) * blend, phase, index
        previous = destination
        cursor -= length


class StagePerformance(WarudoPerformance):
    """Keep the tracked mouth, blink and attention cues, with one delivery per clip."""

    def reset(self):
        super().reset()
        self._recent_endings = ()
        self._ending = "hold"
        self._side = 1.0
        self._strength = 1.0
        self._gesture = ""
        self._beat_fraction = 0.35
        self._action = None
        self._action_start = 0.0
        self._last_context = None
        self._reading_glance = None
        self._singing_mode = None
        self._sing_music = None
        self._sing_entered = None
        self._sing_phrase = None
        self._sing_anchor = 0
        self._instrumental_since = None
        self.singing_cue = None
        self._neck_offset = self._neck_target = 0.
        self._focus_start = None
        self._touch_eye = None
        self._return_start = None
        self._think_variant = -1
        self._automatic_thought = False
        self._last_speech_at = self._auto_at = -float("inf")
        self._continuation = False
        self._transitions = {}
        self._speech_at = self._overlay_at = -float("inf")

        self._preview = None
        self._clip_expression = ""
        self._clip_emotion = ""
        self._overlay = {}

    def set_expression_profile(self, profile, *, idle_strength=1.0):
        self.expression_profile = profile
        self._idle_strength = bounded(idle_strength, 0, 1)
        self._preview = None
        self._overlay = {}
        self._transitions.clear()

    def trigger_expression(self, expr_id, now, *, duration_s=3.5, strength=1.0):
        profile = getattr(self, "expression_profile", None)
        if not profile or expr_id not in profile.expressions or self.is_touch_active() or self._singing_mode:
            return False
        self._preview = (expr_id, now, bounded(duration_s, 0.1, 15), bounded(strength, 0, 1))
        return True

    def _expression_weights(self, state, now):
        previous_frame, self._overlay_at = self._overlay_at, now
        if self.is_touch_active() or self._singing_mode:
            self._transitions.clear()
            self._preview = None
            return {}
        target = self._expression_target(state, now)
        result = {}
        for key in self._transitions.keys() | target.keys():
            value = target.get(key, 0)
            origin, end, start, duration = self._transitions.get(key, (0, 0, now, .28))
            if end != value:
                origin = self._overlay.get(key, 0)
                rising = abs(value) > abs(origin)
                duration = .28 if rising else .48
                start = now
                if self._preview:
                    start = self._preview[1] if rising else now
                elif state == "speaking" and self._speech_at >= previous_frame:
                    start = self._speech_at
                elif not rising:
                    start += .10  # Short afterglow between turns.
                self._transitions[key] = origin, value, start, duration
            weight = origin + (value - origin) * _ease((now - start) / duration)
            if weight or value:
                result[key] = weight
            else:
                self._transitions.pop(key, None)
        return result

    def _expression_target(self, state, now):
        profile = getattr(self, "expression_profile", None)
        if not profile:
            return {}
        if self._preview:
            name, start, duration, strength = self._preview
            age = now - start
            if age < duration - min(.48, duration * .45):
                return {k: v * strength for k, v in profile.expressions[name].items()}
            self._preview = None
            # Also handle a preview that expired while the stage was hidden.
            for key in self._transitions:
                self._transitions[key] = self._overlay.get(key, 0), 0, max(start, start + duration - .48), .48
        if state == "idle":
            return {k: v * self._idle_strength for k, v in profile.idle_baseline.items()}
        if state == "speaking":
            name, gain = profile.emotion_to_expression.get(self._clip_emotion, ("", 1))
            if self._clip_expression in profile.expressions:
                name, gain = self._clip_expression, 1
            return {k: v * gain for k, v in profile.expressions.get(name, {}).items()}
        return {}

    def current_material_cues(self, now):
        weight = self._overlay.get("blush", 0)
        return {"blush": weight} if weight and not self.is_touch_active() and not self._singing_mode else {}

    def pose(self, state, now, dt, base_face, base, reduced, typing=None):
        self.singing_cue = None
        self._neck_target = 0.
        face, bones = super().pose(state, now, dt, base_face, base, reduced, typing)
        if self.is_touch_active():
            self._touch_eye, self._return_start = self.eye, None
            self._neck_offset = 0.
        else:
            if self._touch_eye is not None:
                if self._return_start is None:
                    self._return_start = now
                blend = _ease((now - self._return_start) / .38)
                eye = tuple(a + (b - a) * blend for a, b in zip(self._touch_eye, self.eye))
                bones = (*bones[:4], eye, eye, *bones[6:])
                if blend >= 1:
                    self._touch_eye = None
            self._neck_offset += (self._neck_target - self._neck_offset) * (1 - exp(-max(0, dt) / .14))
            if abs(self._neck_offset) > .0001:
                yaw, roll, pitch = bones[1]
                bones = (bones[0], (yaw, roll + self._neck_offset * (.44 if reduced else 1), pitch), *bones[2:])
        # Compose on the output so the core pose filters keep their exact touch and singing history.
        if self._overlay:
            face, bones = list(face), list(bones)
            scale = 0.44 if reduced else 1
            for channel, index in FACE_INDEX.items():
                face[index] = min(1, face[index] + self._overlay.get(channel, 0) * scale)
            yaw, roll, pitch = bones[0]
            bones[0] = (yaw, max(-12, min(12, roll + self._overlay.get("roll", 0) * scale)),
                        max(-12, min(12, pitch + self._overlay.get("pitch", 0) * scale)))
        return tuple(face), tuple(bones)

    @property
    def singing_mode(self):
        return self._singing_mode

    def set_singing_mode(self, mode):
        self._singing_mode = mode if mode in ("sing_full", "sing_soft") else None
        if self._singing_mode is None:
            self._sing_music = self.singing_cue = None
            self._sing_phrase = None
            self._sing_entered = self._instrumental_since = None

    def set_sing_music(self, music):
        self._sing_music = dict(music) if isinstance(music, dict) else None

    def is_touch_active(self) -> bool:
        return self.reaction is not None or self.reaction_strength > 0.05

    def cancel_action(self):
        self._action = None
        self._automatic_thought = False

    def trigger_action(self, action: str, now: float) -> bool:
        if action not in STAGE_ACTIONS or self.is_touch_active():
            return False
        self._automatic_thought = False
        self._action, self._action_start = action, now
        return True

    def gesture_cue(self, now: float):
        if self._singing_mode and not self.is_touch_active():
            return None
        name = self._action
        if not name:
            return None
        duration = ACTION_SECONDS[name]
        if self._automatic_thought:
            duration = (1.85, 2.45, 2.08)[self._think_variant]
        phase = max(0.0, (now - self._action_start) / duration)
        if phase >= 1.0 or self.is_touch_active():
            self.cancel_action()
            return None
        # A shorter attack and longer release also give the wrists time to settle.
        ramp = min(1.0, phase / 0.24, (1.0 - phase) / 0.46)
        gain = (.86, .64, .75)[self._think_variant] if self._automatic_thought else 1.
        return {"name": name, "weight": gain * _ease(ramp), "phase": phase}

    def listen(self, now):
        super().listen(now)
        self.cancel_action()
        self._think_variant = (self._think_variant + 1) % 3

    def _focus(self, draft, now):
        if self._focus_start is None:
            self._focus_start = now
        t = now - self._focus_start
        # Short refixations separated by real holds. Both eyes use the same draft.
        cycle, age = divmod(t, 3.71)
        age -= .48 * sin(cycle * 2.17)
        side = 1 if cycle % 2 else -1
        dart = _pulse(age - .53, .083, .46 + .2 * sin(cycle * 2.4), .27)
        draft.gx += side * (.34 + .10 * sin(cycle)) * dart
        draft.gp += .21 * sin(1.7 * cycle + .9) * dart
        reopen = now - self._blink_at - (.44 if self._blink_long else .17)
        draft.gx -= side * .32 * _pulse(reopen, .075, .14, .21)
        if self._typing:
            age = t % 6.7 - 1.8
            vertical, horizontal = 1.65, .52 * side
        elif self._singing_mode:
            age = self.position % 9.3 - 3.4
            vertical, horizontal = -.44, 1.12 * side
        elif self.state == "speaking" and not self.prosody:
            age = t % 7.9 - 3.6
            vertical, horizontal = .21, .74 * side
        else:
            return
        eyes = _pulse(age, .095, .38, .32)
        head = _pulse(age - .115, .23, .28, .48)
        chest = _pulse(age - .245, .29, .22, .55)
        draft.gx += horizontal * (eyes - .28 * head)
        draft.gp += vertical * eyes
        draft.yaw += horizontal * .46 * head
        draft.pitch += vertical * .35 * head
        draft.chest_yaw += horizontal * .19 * chest
        draft.chest_pitch += vertical * .12 * chest

    def _sing(self, draft, now):
        music = self._sing_music or {}
        beat_s = bounded(music.get("beat_s", .58), .35, .95)
        beat = (self.position - music.get("phase_s", 0.)) / beat_s
        phrase = int(music.get("phrase_id", 0))
        if phrase != self._sing_phrase:
            # Phrase age is frame-quantized. Round the entrance only once per phrase.
            self._sing_phrase = phrase
            self._sing_anchor = round(beat - music.get("phrase_age", 0.) / beat_s) if phrase else 0
        if phrase:
            beat += (0, 8, 20, 26)[(phrase - 1) % 4] - self._sing_anchor
        energy = bounded(music.get("energy", .65), 0, 1)
        base = bounded(music.get("energy_base", energy), 0, 1)
        vocal = bounded(music.get("vocal_act", .65), 0, 1)
        quiet = max(music.get("quiet", 0), 1 - _ease((min(base, vocal) - .12) / .46))
        accent = music.get("phrase_accent", 0.)
        swell = music.get("swell", 0.)
        if self._sing_entered is None:
            self._sing_entered = now
        enter = _ease((now - self._sing_entered) / .55)
        leave = _ease((self.duration - self.position) / .65) if self.duration else 1.
        soft = self._singing_mode == "sing_soft"
        amp = (.54 if soft else 1.) * min(enter, leave)
        dyn = amp * (1 - .89 * quiet) * (.45 + .30 * base + .18 * energy + .12 * swell
                                         + .08 * music.get("beat_confidence", .5))
        chest, phase, index = _weight_shift(beat)
        neck = _weight_shift(beat - .075 / beat_s)[0]
        head = _weight_shift(beat - .145 / beat_s)[0]
        shoulder = _weight_shift(beat - .235 / beat_s)[0]
        breath = amp * (music.get("breath", 0.) - .58 * music.get("release", 0.))
        direction = 1 if (phrase or index) % 2 else -1
        draft.spine_roll += .76 * dyn * chest
        draft.chest_roll += 1.61 * dyn * chest
        draft.chest_yaw += .69 * dyn * chest
        draft.chest_pitch -= .69 * breath + .24 * dyn * accent
        self._neck_target = .42 * dyn * neck
        draft.roll -= 1.12 * dyn * head
        draft.yaw += .86 * dyn * head
        draft.pitch += (.42 * amp if soft else 0.) - .81 * dyn * vocal - .26 * breath
        draft.left_shoulder_roll += dyn * (.56 * shoulder + .18 * abs(shoulder)) + .27 * breath
        draft.right_shoulder_roll += dyn * (.44 * shoulder - .21 * abs(shoulder)) - .22 * breath
        draft.gx += direction * .94 * amp * accent
        draft.gp -= .37 * dyn * swell
        if vocal < .12:
            if self._instrumental_since is None or self.position < self._instrumental_since:
                self._instrumental_since = self.position
            age = self.position - self._instrumental_since - 1.6
            draft.gx += self._side * 2.1 * amp * _pulse(age, .27, .94, .88)
            draft.yaw += self._side * 1.34 * amp * _pulse(age - .13, .53, .73, .94)
            draft.chest_pitch += .44 * amp * _pulse(age - .25, .61, .68, 1.)
        else:
            self._instrumental_since = None
        draft.brow_up += .10 * amp * vocal * energy
        warm = .35 if self.emotion in ("soft_empathy", "sad_vulnerable", "whisper_soft") else 1.
        draft.corner_up += .13 * warm * amp * (.45 + .55 * energy)
        self.singing_cue = dict(phase=phase, sway=shoulder, intensity=min(1., dyn),
                                accent=accent, side=direction, mode=self._singing_mode)

    def _apply_reaction(self, draft, state, now):
        super()._apply_reaction(draft, state, now)
        self._overlay = self._expression_weights(state, now)
        context = (state, self.clip if state == "speaking" else "")
        entered = context != self._last_context
        self._last_context = context
        if state == "speaking":
            self._reading_glance = None
        if self.is_touch_active():
            self._reading_glance = None
            self.cancel_action()
            return
        if self._automatic_thought and state != "thinking":
            self.cancel_action()
        if self.attention == "listening":
            draft.brow_up += .04
            return
        self._focus(draft, now)
        if self._singing_mode and state == "speaking":
            self._sing(draft, now)
            return
        if state == "thinking":
            age = now - self.listen_until
            side = (-1., 1., -.65)[self._think_variant]
            if 0 <= age < 1.85 and not self._action and self._auto_at < self.listen_until:
                self._automatic_thought = self.trigger_action("think", self.listen_until)
                self._auto_at = now
            drift = _ease((age - 3) / 3)
            draft.roll += drift * side * (.8 + .54 * sin(.73 * age))
            draft.spine_yaw -= drift * side * (.45 + .27 * sin(.5 * age))
            draft.chest_pitch += .55 * drift
        if state == "speaking" and self._continuation:
            carry = _pulse(now - self._segment_at, .24, .34, .45)
            draft.roll += .72 * self._side * carry
            draft.chest_yaw += .34 * self._side * carry
        cue = self.gesture_cue(now)
        if entered and cue is None:
            automatic = None
            if state == "speaking" and now - self._auto_at > 3.2:
                if self.intent == "amused" or self.emotion in ("bright_smile", "playful_laugh", "excited_hype"):
                    automatic = "happy"
                elif self.intent in ("curious", "recall"):
                    automatic = "think"
                elif self.emotion == "playful_tease":
                    automatic = "shy"
            if automatic:
                self._auto_at = now
                self.trigger_action(automatic, now)
                cue = self.gesture_cue(now)
        if self._typing:
            draft.pitch += 0.75
            draft.chest_pitch += 0.40
            draft.brow_up += 0.04
        if not cue:
            return
        name, weight, phase = cue["name"], cue["weight"], cue["phase"]
        if name == "greet":
            nod = _pulse(phase - 0.05, 0.18, 0.04, 0.27)
            draft.yaw += 4.5 * weight
            draft.pitch += 3.8 * nod - 0.8 * weight
            draft.roll -= 2.0 * weight
            # The waving hand is the avatar's right hand.
            draft.right_shoulder_roll -= 2.1 * weight
            draft.chest_yaw += 1.9 * weight
            draft.corner_up += 0.18 * weight
        elif name == "happy":
            draft.roll += 5.6 * weight
            draft.pitch += 2.1 * weight * sin(3 * pi * phase)
            draft.chest_roll += 1.1 * weight
            draft.nikori += 0.25 * weight
            draft.warai += 0.20 * weight
        elif name == "think" and state == "thinking":
            draft.gx += 1.72 * side * weight
            draft.gp += (-.72, .45, -1.1)[self._think_variant] * weight
            draft.yaw += 2.15 * side * weight
            draft.roll += (1.8, 1.1, -1.65)[self._think_variant] * side * weight
            draft.chest_yaw += .62 * side * weight
            draft.brow_pinch += .07 * weight
        elif name == "think":
            draft.gx -= 2.7 * weight
            draft.gp -= 1.2 * weight
            draft.yaw -= 4.1 * weight
            draft.roll -= 4.6 * weight
            draft.chest_yaw -= 1.1 * weight
            draft.brow_pinch += 0.13 * weight
        elif name == "shy":
            draft.gp += 2.1 * weight
            draft.pitch += 3.8 * weight
            draft.yaw += 2.6 * weight
            draft.roll += 2.4 * weight
            draft.spine_roll -= 1.0 * weight
            draft.nagomi += 0.18 * weight
            draft.corner_up += 0.12 * weight
        elif name == "surprise":
            recoil = _pulse(phase, 0.16, 0.11, 0.45)
            settle = _pulse(phase - 0.46, 0.20, 0.04, 0.30)
            draft.pitch += 1.6 * settle - 4.8 * recoil
            draft.chest_pitch -= 1.9 * weight
            draft.left_shoulder_roll += 1.8 * weight
            draft.right_shoulder_roll -= 1.8 * weight
            draft.brow_up += 0.34 * weight

    def _apply_idle_attention(self, draft, glance, now, typing=False):
        if self.state == "thinking":
            # Avoid stacking the inherited wander on the initial thinking tilt.
            super()._apply_idle_attention(draft, None, now, typing)
            if glance and now - self.listen_until > 2.5:
                draft.gx += 1.35 * glance.x * _pulse(now - glance.start, .14, .42, .58)
            return
        super()._apply_idle_attention(draft, glance, now, typing)
        # While reading, the eyes find a point off camera, then the head and
        # collar follow. Keep ordinary brief glances eye-only.
        if typing or self.reaction or self._action or self.attention not in ("front", "wander"):
            self._reading_glance = None
            return
        if glance and glance.kind == "wander":
            self._reading_glance = glance
        look = self._reading_glance
        if not look:
            self._reading_glance = None
            return
        age = now - look.start
        if age >= 2.55:
            self._reading_glance = None
            return
        eyes = _pulse(age, 0.12, 1.15, 0.44)
        head = _pulse(age - 0.13, 0.44, 1.00, 0.72)
        chest = _pulse(age - 0.27, 0.54, 0.91, 0.82)
        draft.gx += look.x * (5.0 * eyes - 2.5 * head)
        draft.yaw += look.x * 8.5 * head
        draft.roll -= look.x * 1.45 * head
        draft.pitch -= look.y * 1.7 * head
        draft.chest_yaw += look.x * 2.7 * chest
        draft.spine_yaw += look.x * 1.1 * chest

    def speech(self, clip, emotion, intent, now, duration=None, expression=""):
        if (clip, emotion, expression) != (self.clip, self._clip_emotion, self._clip_expression):
            self._speech_at = now
        segment_gap = now - self._last_speech_at
        self._last_speech_at = now
        self._clip_emotion = emotion if isinstance(emotion, str) else ""
        self._clip_expression = expression if isinstance(expression, str) else ""
        new_clip = self.clip != clip
        base_emotion = _BASE_EMOTION_FALLBACK.get(self._clip_emotion, emotion)
        super().speech(clip, base_emotion, intent, now, duration)
        if not new_clip:
            return
        self._sing_entered = self._instrumental_since = None
        self._sing_phrase = None
        self._continuation = segment_gap < .8
        self._segment_at = now
        if self._automatic_thought:
            self.cancel_action()
        # Authored intent already contributes a nod, glance or smile of its own.
        choices = ["hold", "hold", "nod", "glance", "settle", "incline"]
        if self.intent in ("invite", "amused", "empathy"):
            choices = ["hold", "settle", "glance"]
        elif self.intent in ("recall", "curious"):
            choices = ["hold", "nod", "incline", "settle"]
        available = [name for name in choices if name not in self._recent_endings]
        self._ending = self._rng.choice(available)
        self._recent_endings = (*self._recent_endings[-1:], self._ending)
        side = self._rng.choice((-1.0, 1.0))
        self._side = -self._side if self._continuation else side
        self._strength = self._rng.uniform(0.76, 1.08)
        self._gesture = self._rng.choice([g for g in ("turn", "lean", "shift") if g != self._gesture])
        self._beat_fraction = self._rng.uniform(0.27, 0.52)

    def _phrase_gesture(self, draft, end):
        if not self.prosody or not self.prosody.accents or end < 1.8:
            return
        accents = self.prosody.accents
        target = end * self._beat_fraction
        i = bisect_left(accents, target)
        beat = min(accents[max(0, i - 1):i + 1], key=lambda t: abs(t - target))
        if not 0.28 < beat < end - 0.75:
            return
        # The eyes arrive before the head. A short utterance has less time
        # for the shoulder and torso to follow, and needs a smaller movement.
        strength = self._strength * min(1.0, (end - 1.3) / 2.0)
        age = self.position - beat
        body = strength * _pulse(age + 0.40, 0.46, 0.29, 0.74)
        eyes = strength * _pulse(age + 0.54, 0.20, 0.46, 0.58)
        side = self._side
        if self._gesture == "turn":
            # A longer spoken turn can hold a second point of attention. Look
            # back around the chosen accent, letting the collar settle last.
            if end >= 5 and not self.intent:
                lead = min(2.35, beat - 0.12)
                age = self.position - (beat - lead)
                eyes = strength * _pulse(age, 0.15, lead - 0.15, 0.38)
                body = strength * _pulse(age - 0.14, 0.46, max(0, lead - 0.36), 0.84)
                collar = strength * _pulse(age - 0.28, 0.60, max(0, lead - 0.57), 0.94)
                draft.gx += side * (5.1 * eyes - 2.9 * body)
                draft.yaw += side * 8.6 * body
                draft.roll -= side * 1.8 * body
                draft.pitch -= 1.25 * body
                draft.chest_yaw += side * 3.0 * collar
                draft.spine_yaw += side * 1.4 * collar
                # The recent chat recordings show a short eye-smile with the
                # returning tilt. It belongs to warm deliveries, not every turn.
                if (self._strength >= 0.9 and not self.is_touch_active()
                        and self.emotion in ("default_warm", "soft_gentle", "bright_smile", "playful_laugh")):
                    return_age = self.position - beat
                    settle = _pulse(return_age - 0.14, 0.34, 0.21, 0.58)
                    draft.roll += side * 4.2 * settle
                    draft.warai += 0.17 * settle
                    draft.corner_up += 0.07 * settle
                return
            draft.gx += side * 4.6 * eyes
            draft.yaw += side * 6.4 * body
            draft.chest_yaw += side * 2.3 * body
            draft.spine_yaw += side * 1.0 * body
        elif self._gesture == "lean":
            draft.gp -= 1.5 * eyes
            draft.pitch -= 2.3 * body
            draft.yaw += side * 2.4 * body
            draft.chest_pitch += 2.5 * body
            draft.spine_pitch += 1.2 * body
        else:
            draft.gx -= side * 1.8 * eyes
            draft.roll += side * 3.0 * body
            draft.chest_roll += side * 2.2 * body
            draft.spine_roll += side * 1.5 * body
        if side > 0:
            draft.left_shoulder_roll += 2.5 * body
        else:
            draft.right_shoulder_roll -= 2.5 * body

    def _apply_prosody(self, draft, tone, now):
        if self._singing_mode:
            return None
        base_roll = draft.roll
        pause = super()._apply_prosody(draft, tone, now)
        # The reference performance puts its entire final accent into roll.
        # Reuse its voiced timing while directing the accent into different joints.
        accent = abs(draft.roll - base_roll) / TAIL_TILT_BASE_DEG
        draft.roll = base_roll
        end = self.voiced_end if self.voiced_end is not None else self.duration
        if end is None:
            return pause
        gain = accent * self._strength * min(1.0, max(0.0, (end - 0.35) / 0.85))
        if self._ending == "nod":
            draft.pitch += 3.2 * gain
            draft.chest_pitch += 0.75 * gain
        elif self._ending == "glance":
            draft.gx += self._side * 3.8 * gain
            draft.yaw += self._side * 1.55 * gain
        elif self._ending == "settle":
            draft.spine_yaw += self._side * 1.0 * gain
            draft.chest_roll += self._side * 1.55 * gain
            draft.left_shoulder_roll -= 1.65 * gain
            draft.right_shoulder_roll += 1.65 * gain
        elif self._ending == "incline":
            draft.roll += self._side * 4.8 * gain
            draft.gp -= 0.7 * gain

        self._phrase_gesture(draft, end)
        return pause

    def end_speech(self, now=None, position=0.0):
        if now is not None:
            self._last_speech_at = now
        super().end_speech(now, position)
        if now is not None and self.curious_until > now:
            # Continue from the actual delivery into the listening hold.
            self._curious_roll = self.head[1]
