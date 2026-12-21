"""Conversational phrasing for the Unity stage."""

from bisect import bisect_left
from math import cos, pi, sin

from backend.avatar.expression_profile import FACE_INDEX, bounded
from backend.avatar.stage_protocol import STAGE_ACTIONS

from backend.avatar.warudo_performance import TAIL_TILT_BASE_DEG, WarudoPerformance, _pulse


ACTION_SECONDS = {"greet": 1.8, "happy": 1.65, "think": 2.2, "shy": 2.0, "surprise": 1.4}


_BASE_EMOTION_FALLBACK = {
    "whisper_soft": "soft_gentle",
    "sad_vulnerable": "soft_empathy",
    "angry_pout": "playful_tease",
}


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
        self._instrumental_since = None

        self._preview = None
        self._clip_expression = ""
        self._clip_emotion = ""
        self._overlay = {}
        self._idle_since = None

    def set_expression_profile(self, profile, *, idle_strength=1.0):
        self.expression_profile = profile
        self._idle_strength = bounded(idle_strength, 0, 1)
        self._idle_since = self._preview = None
        self._overlay = {}

    def trigger_expression(self, expr_id, now, *, duration_s=3.5, strength=1.0):
        profile = getattr(self, "expression_profile", None)
        if not profile or expr_id not in profile.expressions or self.is_touch_active() or self._singing_mode:
            return False
        self._preview = (expr_id, now, bounded(duration_s, 0.1, 15), bounded(strength, 0, 1))
        return True

    def _expression_weights(self, state, now):
        profile = getattr(self, "expression_profile", None)
        if not profile or self.is_touch_active() or self._singing_mode:
            self._preview = None
            return {}
        if self._preview:
            name, start, duration, strength = self._preview
            age = now - start
            if age < duration:
                phase = max(0, min(1, age / 0.25, (duration - age) / 0.45))
                return {k: v * strength * phase**2 * (3 - 2*phase) for k, v in profile.expressions[name].items()}
            self._preview = None
        if state == "idle":
            if self._idle_since is None:
                self._idle_since = now
            gain = self._idle_strength * min(1, max(0, now - self._idle_since) / 0.35)
            return {k: v * gain for k, v in profile.idle_baseline.items()}
        self._idle_since = None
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
        face, bones = super().pose(state, now, dt, base_face, base, reduced, typing)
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
            self._sing_music = None
            self._sing_entered = self._instrumental_since = None

    def set_sing_music(self, music):
        self._sing_music = dict(music) if isinstance(music, dict) else None

    def is_touch_active(self) -> bool:
        return self.reaction is not None or self.reaction_strength > 0.05

    def cancel_action(self):
        self._action = None

    def trigger_action(self, action: str, now: float) -> bool:
        if action not in STAGE_ACTIONS or self.is_touch_active():
            return False
        self._action, self._action_start = action, now
        return True

    def gesture_cue(self, now: float):
        if self._singing_mode and not self.is_touch_active():
            return None
        name = self._action
        if not name:
            return None
        phase = max(0.0, (now - self._action_start) / ACTION_SECONDS[name])
        if phase >= 1.0 or self.is_touch_active():
            self.cancel_action()
            return None
        # A shorter attack and longer release also give the wrists time to settle.
        ramp = min(1.0, phase / 0.24, (1.0 - phase) / 0.46)
        return {"name": name, "weight": ramp * ramp * (3 - 2 * ramp), "phase": phase}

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
        if self._singing_mode and state == "speaking":
            music = self._sing_music or {}
            beat_s = max(0.35, min(0.95, float(music.get("beat_s", 0.58))))
            phase_s = float(music.get("phase_s", 0.0))
            e_val = max(0.0, min(1.0, float(music.get("energy", 0.65))))
            v_val = max(0.0, min(1.0, float(music.get("vocal_act", 0.65))))
            # A short excerpt can start minutes into a song. Ease in relative to
            # this performance, while keeping beats on the original audio clock.
            if self._sing_entered is None:
                self._sing_entered = now
            entrance = bounded((now - self._sing_entered) / .55, 0, 1)
            release = bounded((self.duration - self.position) / .65, 0, 1) if self.duration else 1
            amp = (1.0 if self._singing_mode == "sing_full" else 0.55) * min(entrance, release)
            dyn = amp * (0.40 + 0.45 * e_val + 0.15 * v_val)

            beat_pos = (self.position - phase_s) / beat_s
            sway = sin(2.0 * pi * beat_pos / 4.0)
            chest_lag = sin(2.0 * pi * beat_pos / 4.0 - 0.22)
            beat_pulse = (0.5 - 0.5 * cos(2.0 * pi * beat_pos)) ** 1.35

            draft.spine_roll += 0.85 * dyn * sway
            draft.chest_roll += 1.50 * dyn * chest_lag
            draft.chest_yaw += 0.75 * dyn * sway
            draft.chest_pitch += 0.55 * dyn * (beat_pulse - 0.35)
            draft.left_shoulder_roll += 0.65 * dyn * sway
            draft.right_shoulder_roll += 0.65 * dyn * sway
            draft.pitch += 1.35 * dyn * (beat_pulse - 0.38) * (0.50 + 0.50 * v_val)
            draft.roll += -0.75 * dyn * sway + 0.55 * dyn * sin(2.0 * pi * beat_pos / 4.0 + 0.45)
            draft.yaw += 0.95 * dyn * sin(2.0 * pi * beat_pos / 8.0)
            if v_val < .12:
                if self._instrumental_since is None:
                    self._instrumental_since = now
                # One quiet look away per long instrumental break, never on every rest.
                age = now - self._instrumental_since
                glance = amp * sin(pi * (age - 1.6) / 2.8) ** 2 if 1.6 < age < 4.4 else 0
                draft.gx += self._side * 2.8 * glance
                draft.yaw += self._side * 2.1 * glance
                draft.chest_pitch += .55 * glance
            else:
                self._instrumental_since = None
            lift = amp * v_val * e_val
            draft.pitch -= .9 * lift
            draft.brow_up += 0.10 * lift
            warm = .35 if self.emotion in ("soft_empathy", "sad_vulnerable", "whisper_soft") else 1.0
            draft.corner_up += .13 * warm * amp * (0.45 + 0.55 * e_val)
            return
        cue = self.gesture_cue(now)
        if entered and cue is None:
            automatic = None
            if state == "thinking":
                automatic = "think"
            elif state == "speaking":
                if self.intent == "amused" or self.emotion in ("bright_smile", "playful_laugh", "excited_hype"):
                    automatic = "happy"
                elif self.intent in ("curious", "recall"):
                    automatic = "think"
                elif self.emotion == "playful_tease":
                    automatic = "shy"
            if automatic:
                self.trigger_action(automatic, now)
                cue = self.gesture_cue(now)
        if self._typing or self.attention == "listening":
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
        super()._apply_idle_attention(draft, glance, now, typing)
        # While reading, the eyes find a point off camera, then the head and
        # collar follow. Keep ordinary brief glances eye-only.
        if typing or self.reaction or self._action or self.attention not in ("front", "wander", "thinking"):
            self._reading_glance = None
            return
        if glance and glance.kind in ("wander", "thinking"):
            self._reading_glance = glance
        look = self._reading_glance
        if not look or (look.kind == "thinking") != (self.state == "thinking"):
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
        self._clip_emotion = emotion if isinstance(emotion, str) else ""
        self._clip_expression = expression if isinstance(expression, str) else ""
        new_clip = self.clip != clip
        base_emotion = _BASE_EMOTION_FALLBACK.get(self._clip_emotion, emotion)
        super().speech(clip, base_emotion, intent, now, duration)
        if not new_clip:
            return
        self._sing_entered = self._instrumental_since = None
        # Authored intent already contributes a nod, glance or smile of its own.
        choices = ["hold", "hold", "nod", "glance", "settle", "incline"]
        if self.intent in ("invite", "amused", "empathy"):
            choices = ["hold", "settle", "glance"]
        elif self.intent in ("recall", "curious"):
            choices = ["hold", "nod", "incline", "settle"]
        available = [name for name in choices if name not in self._recent_endings]
        self._ending = self._rng.choice(available)
        self._recent_endings = (*self._recent_endings[-1:], self._ending)
        self._side = self._rng.choice((-1.0, 1.0))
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
        super().end_speech(now, position)
        if now is not None and self.curious_until > now:
            # Continue from the actual delivery into the listening hold.
            self._curious_roll = self.head[1]
