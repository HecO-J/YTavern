import type { ListeningState } from "./AvatarAdapter";
import type { AvatarStateEventData } from "../types/avatar";
import type { P2LPlayer } from "./p2l/p2l.js";
import { clampUnit, resolveGazeTarget } from "./live2dController.ts";

type Point = { x: number; y: number };
type SongMode = "sing_full" | "sing_soft";
type Rig = Pick<P2LPlayer, "setParameter" | "overrideParameter">;
const center = (): Point => ({ x: 0, y: 0 });
const smooth = (t: number) => clampUnit(t) ** 2 * (3 - 2 * clampUnit(t));
const approach = (from: number, to: number, dt: number, tau: number) =>
  from + (to - from) * (1 - Math.exp(-dt / tau));
const pulse = (age: number, duration: number) =>
  age >= 0 && age < duration ? Math.sin(Math.PI * age / duration) ** 2 : 0;

// Only these channels may cross the rig boundary. No backend or manifest key
// is ever forwarded as a parameter name. Base channels retain native clips.
const BASE = ["ParamEyeBallX", "ParamEyeBallY", "ParamAngleX", "ParamAngleY",
  "ParamBodyAngleX", "ParamBodyAngleZ"] as const;
const WEIGHTED = ["ParamEyeLOpen", "ParamEyeROpen", "ParamGazeFocus", "ParamLean",
  "ParamWeight", "ParamNod", "ParamBrowLY", "ParamBrowRY", "ParamBrowForm",
  "ParamCheek", "ParamWide", "ParamTear", "ParamDeadpan"] as const;
type Base = Record<typeof BASE[number], number>;
type Overlay = Record<typeof WEIGHTED[number], [value: number, weight: number]>;

export interface Blink {
  close: number;
  hold: number;
  reopen: number;
  depth: number;
}

export function blinkWeight(age: number, blink: Blink): number {
  if (age < 0) return 0;
  if (age < blink.close) return blink.depth * (1 - (1 - age / blink.close) ** 3);
  return blink.depth * (1 - smooth((age - blink.close - blink.hold) / blink.reopen));
}

function facialTargets(extras?: Record<string, unknown>) {
  const cues = extras?.facial_cues as Record<string, unknown> | undefined;
  const read = (key: string) => typeof cues?.[key] === "number" ? clampUnit(cues[key]) : 0;
  const tear = Math.max(read("teary"), read("tear"));
  const deadpan = read("deadpan");
  const wide = Math.max(read("wide"), read("shock"), read("star_eyes") * .55);
  return {
    arousal: typeof extras?.arousal === "number" ? clampUnit(extras.arousal) : .35,
    blush: Math.max(read("blush"), read("heart_eyes") * .45),
    wide, tear, deadpan,
    brow: clampUnit(read("brow") + read("brow_raise") + wide * .32 - deadpan * .48 - tear * .25, -1, 1),
  };
}

export class Live2DExpressionEngine {
  private random: () => number;
  private eyes = center();
  private head = center();
  private body = center();
  private pointer = center();
  private pointerUntil = 0;
  private focused = false;
  private typingUntil = 0;
  private glance = center();
  private glanceAt = 0;
  private glanceEnd = 0;
  private nextGlance = 0;
  private blink?: Blink;
  private blinkAt = 0;
  private doubleBlink = false;
  private state?: AvatarStateEventData;
  private thought = center();
  private thoughtUntil = 0;
  private listening: ListeningState = "idle";
  private attention = 0;
  private pauseAt = -Infinity;
  private nextNod = 0;
  private touchTarget = center();
  private touchAt = -Infinity;
  private fatigue = 0;
  private touchStrength = 0;
  private targets = facialTargets();
  private face = facialTargets();
  private segmentAt = -Infinity;
  private beatAt = -Infinity;
  private energy = 0;
  private baseline = 0;
  private phraseAt = -Infinity;
  private voicedFor = 0;
  private quietFor = 0;
  private inPhrase = false;
  private poise = 0;
  private singing = 0;

  constructor(random = Math.random) {
    this.random = random;
  }

  setPointer(x: number, y: number, focused: boolean, now: number) {
    this.pointer = { x, y };
    // Focus alone grants one short glance. Pointer moves over a focused
    // composer do not renew it. Only actual edits renew the typing timeout.
    if (focused && !this.focused) this.typingUntil = now + 950;
    if (!focused) this.typingUntil = 0;
    this.focused = focused;
    this.pointerUntil = focused ? 0 : now + 2800;
  }

  setTyping(active: boolean, now: number) {
    this.typingUntil = active ? now + 1800 : 0;
  }

  setListeningState(state: ListeningState, now: number) {
    if (state === this.listening) return;
    if (this.listening === "listening" && now >= this.nextNod) {
      this.pauseAt = now;
      this.nextNod = now + 2600 + this.random() * 2200;
    }
    this.listening = state;
  }

  onStateEvent(evt: AvatarStateEventData, now: number) {
    const previous = this.state;
    const newTurn = previous?.turn_id !== evt.turn_id;
    if (evt.state === "thinking" && (newTurn || previous?.state !== "thinking")) {
      const side = this.random() < .5 ? -1 : 1;
      this.thought = { x: side * (.11 + this.random() * .12), y: .045 + this.random() * .1 };
      this.thoughtUntil = now + 950 + this.random() * 1700;
    }
    if (evt.state === "speaking" && (newTurn || previous?.state !== "speaking" || previous.seg_idx !== evt.seg_idx)) {
      this.segmentAt = now;
    }
    this.state = evt;
    this.targets = facialTargets(evt.extras);
  }

  endSpeech() {
    this.state = undefined;
    this.targets = facialTargets();
    this.segmentAt = this.beatAt = -Infinity;
  }

  touch(x: number, y: number, now: number) {
    this.fatigue *= Math.exp(-(now - this.touchAt) / 1800);
    this.touchStrength = 1 / (1 + this.fatigue);
    this.fatigue = Math.min(4, this.fatigue + .8);
    this.touchAt = now;
    this.touchTarget = { x: clampUnit(x, -1, 1) * .36, y: clampUnit(y, -1, 1) * .32 };
    return this.touchStrength;
  }

  private gaze(now: number, strength: number, cursor: boolean): Point {
    const scale = clampUnit(strength, 0, 1.4);
    const scaled = (p: Point, k = 1) => ({ x: p.x * scale * k, y: p.y * scale * k });
    const event = this.state;
    if (now - this.touchAt < 760) return scaled(this.touchTarget, this.touchStrength);
    if (cursor && now < this.typingUntil) return resolveGazeTarget(this.pointer.x, 0, true, "user", scale);
    if (event?.state === "thinking") return now < this.thoughtUntil ? scaled(this.thought) : center();
    if (event?.state === "preparing_voice") return center();
    if (event?.gaze_target && event.gaze_target !== "user") {
      return resolveGazeTarget(0, 0, false, event.gaze_target, scale);
    }
    if (cursor && now < this.pointerUntil) return resolveGazeTarget(this.pointer.x, this.pointer.y, false, "user", scale);
    if (!this.nextGlance || now >= this.nextGlance) {
      if (this.nextGlance) {
        const angle = this.random() * Math.PI * 2;
        const radius = .025 + this.random() * .055;
        this.glance = { x: Math.cos(angle) * radius, y: Math.sin(angle) * radius };
        this.glanceAt = now;
        this.glanceEnd = now + 180 + this.random() * 470;
      }
      this.nextGlance = now + 3000 + this.random() * 5000;
    }
    const hold = now >= this.glanceAt ? 1 - smooth((now - this.glanceEnd) / 320) : 0;
    return scaled(this.glance, hold * (1 - this.attention * .72));
  }

  private eyelids(now: number) {
    if (this.state?.blink_suppress) {
      this.blink = undefined;
      this.blinkAt = 0;
      this.doubleBlink = false;
      return { close: 0, rebound: 0 };
    }
    if (!this.blinkAt) this.blinkAt = now + 2200 + this.random() * 3400;
    if (now < this.blinkAt) return { close: 0, rebound: 0 };
    if (!this.blink) {
      this.blink = {
        close: 65 + this.random() * 35, hold: 20 + this.random() * 35,
        reopen: 110 + this.random() * 70,
        depth: this.random() < .14 ? .58 + this.random() * .24 : 1,
      };
      this.blinkAt = now;
    }
    const age = now - this.blinkAt;
    const { close, hold, reopen } = this.blink;
    const weight = blinkWeight(age, this.blink);
    const end = close + hold + reopen;
    if (age >= end + 100) {
      this.doubleBlink = !this.doubleBlink && this.random() < .11;
      this.blinkAt = now + (this.doubleBlink ? 35 + this.random() * 85 : 2350 + this.random() * 3500);
      this.blink = undefined;
    }
    return { close: weight, rebound: pulse(age - end + 60, 160) };
  }

  private performance(now: number, dt: number, level: number, song?: SongMode) {
    const speaking = !song && this.state?.state === "speaking";
    this.energy = approach(this.energy, speaking ? level : 0, dt, .12);
    this.baseline = approach(this.baseline, this.energy, dt, .62);
    if (speaking && this.energy > .14 && now - this.beatAt > 1250 &&
        (now - this.segmentAt < 480 || this.energy - this.baseline > .19)) {
      this.beatAt = now;
    }
    const beat = speaking ? pulse(now - this.beatAt, 560) * (.62 + this.face.arousal * .38) : 0;

    // Require a sustained attack and a genuine gap. Ignore individual peaks,
    // syllables and all mix transients when the vocal track indicates rest.
    this.voicedFor = song && level > .12 ? this.voicedFor + dt : 0;
    this.quietFor = level < .06 ? this.quietFor + dt : 0;
    if (!song || this.quietFor >= .36) this.inPhrase = false;
    if (!this.inPhrase && this.voicedFor >= .14) {
      this.inPhrase = true;
      this.phraseAt = now;
    }
    const amplitude = song === "sing_soft" ? .52 : song ? 1 : 0;
    this.singing = approach(this.singing, amplitude, dt, .28);
    this.poise = approach(this.poise, this.inPhrase ? amplitude : 0, dt, this.inPhrase ? .22 : .46);
    const lift = this.inPhrase ? pulse(now - this.phraseAt, 750) * amplitude : 0;
    return { beat, lift };
  }

  /** now is monotonic milliseconds, dt is seconds. Level is borrowed once from the adapter. */
  apply(rig: Rig, now: number, dt: number, level: number, song?: SongMode,
    strength = 1, cursor = true, reduced = false) {
    const moving = reduced ? 0 : 1;
    const listening = this.listening !== "idle" && !song && this.state?.state !== "speaking";
    this.attention = approach(this.attention, listening ? 1 : 0, dt, .24);
    for (const key of Object.keys(this.face) as (keyof typeof this.face)[]) {
      this.face[key] = approach(this.face[key], this.targets[key], dt, .18);
    }
    const { beat, lift } = this.performance(now, dt, level, song);
    const blink = this.eyelids(now);
    const target = this.gaze(now, strength, cursor);
    const pause = pulse(now - this.pauseAt, 550);
    target.y += moving * clampUnit(strength, 0, 1.4) * (.024 * this.attention + .04 * pulse(now - this.pauseAt, 330));
    // Cascaded first-order responses. Even on slow frames the torso cannot
    // advance towards a new target before the eyes and head have turned.
    for (const axis of ["x", "y"] as const) {
      this.eyes[axis] = approach(this.eyes[axis], target[axis] * moving, dt, .036);
      this.head[axis] = approach(this.head[axis], this.eyes[axis], dt, .105);
      this.body[axis] = approach(this.body[axis], this.head[axis], dt, .165);
    }
    const { blush, wide, brow, deadpan, tear, arousal } = this.face;
    const touch = this.touchStrength * pulse(now - this.touchAt - 95, 600);
    const focus = clampUnit(.045 * Math.sin(now / 920) + .085 * this.attention + .06 * blush
      + .08 * (arousal - .35) + .045 * blink.rebound + .07 * touch, -.12, .22);
    const calm = Math.max(this.attention, this.poise);
    const lean = .17 * this.attention + .075 * beat + .09 * this.poise + .065 * lift + .08 * touch;
    const nod = .11 * beat + .1 * pause + .08 * touch;
    const raise = clampUnit(brow + moving * (.15 * beat + .06 * lift + .07 * touch), -.5, .6);
    const lid = 1 - (1 - blink.close) * (1 - .27 * deadpan);
    const base: Base = {
      ParamEyeBallX: this.eyes.x, ParamEyeBallY: this.eyes.y - .027 * blink.close * moving,
      ParamAngleX: this.head.x * 22, ParamAngleY: this.head.y * 17 + moving * (.8 * lift + .48 * this.poise),
      ParamBodyAngleX: this.body.x * 6 * (1 - .5 * calm), ParamBodyAngleZ: -this.body.x * 2.4,
    };
    const overlay: Overlay = {
      ParamEyeLOpen: [0, lid], ParamEyeROpen: [0, lid],
      ParamGazeFocus: [focus, moving * .75],
      ParamLean: [lean, moving * clampUnit(lean * 10, 0, .82)],
      ParamNod: [nod, moving * clampUnit(nod * 10, 0, .82)],
      ParamWeight: [.13 * Math.sin(now / 1450) * Math.max(0, this.singing - this.poise),
        moving * .8 * Math.max(this.singing, this.attention)],
      ParamBrowLY: [Math.sign(raise), Math.abs(raise)], ParamBrowRY: [Math.sign(raise), Math.abs(raise)],
      ParamBrowForm: [-1, .28 * tear + .18 * deadpan],
      ParamCheek: [1, blush * .8], ParamWide: [1, wide * .78],
      ParamTear: [1, tear], ParamDeadpan: [1, deadpan],
    };
    for (const key of BASE) rig.setParameter(key, base[key]);
    for (const key of WEIGHTED) rig.overrideParameter(key, ...overlay[key]);
  }
}
