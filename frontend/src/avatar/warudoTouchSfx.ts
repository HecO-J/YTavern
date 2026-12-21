import { signal } from "@preact/signals";
import type { TouchZone } from "./warudoPointer";

export const WARUDO_TOUCH_SFX_KEY = "yousatavern.warudo_touch_sfx";

const MAX_PEAK_GAIN = 0.085;
const MIN_EXP_GAIN = 0.0001;

interface ToneStepSpec {
  type: OscillatorType;
  startHz: number;
  midHz?: number;
  midAtRatio?: number;
  endHz: number;
  durationSec: number;
  attackSec: number;
  peakGain: number;
  delaySec?: number;
  lowpassHz?: number;
}

const ZONE_TONES: Record<TouchZone, ToneStepSpec> = {
  head: {
    type: "sine",
    startHz: 340,
    endHz: 240,
    durationSec: 0.075,
    attackSec: 0.01,
    peakGain: 0.078,
    lowpassHz: 1800,
  },
  cheek: {
    type: "sine",
    startHz: 420,
    midHz: 560,
    midAtRatio: 0.36,
    endHz: 480,
    durationSec: 0.065,
    attackSec: 0.008,
    peakGain: 0.072,
    lowpassHz: 2200,
  },
  shoulder: {
    type: "triangle",
    startHz: 640,
    endHz: 520,
    durationSec: 0.05,
    attackSec: 0.006,
    peakGain: 0.068,
    lowpassHz: 2000,
  },
  collar: {
    type: "sine",
    startHz: 480,
    endHz: 410,
    durationSec: 0.045,
    attackSec: 0.006,
    peakGain: 0.062,
    lowpassHz: 1900,
  },
};

const MIFFED_TONES: readonly ToneStepSpec[] = [
  {
    type: "sine",
    startHz: 290,
    endHz: 220,
    durationSec: 0.052,
    attackSec: 0.008,
    peakGain: 0.07,
    delaySec: 0,
    lowpassHz: 1400,
  },
  {
    type: "sine",
    startHz: 290,
    endHz: 220,
    durationSec: 0.052,
    attackSec: 0.008,
    peakGain: 0.058,
    delaySec: 0.07,
    lowpassHz: 1400,
  },
];

type AudioContextCtor = typeof AudioContext;

let audioCtx: AudioContext | null = null;
let audioCtxCtor: AudioContextCtor | null = null;

function readInitialSfxEnabled(): boolean {
  try {
    if (typeof localStorage === "undefined") return true;
    const raw = localStorage.getItem(WARUDO_TOUCH_SFX_KEY);
    if (raw === null) return true;
    const normalized = raw.trim().toLowerCase();
    return normalized !== "false" && normalized !== "0";
  } catch {
    return true;
  }
}

/** Shared reactive toggle for soft tactile Warudo touch sound effects. */
export const warudoTouchSfxEnabled = signal<boolean>(readInitialSfxEnabled());

/** Update the shared SFX signal and persist to localStorage when storage is writable. */
export function setWarudoTouchSfxEnabled(next: boolean): void {
  const enabled = Boolean(next);
  warudoTouchSfxEnabled.value = enabled;
  try {
    if (typeof localStorage !== "undefined") {
      localStorage.setItem(WARUDO_TOUCH_SFX_KEY, enabled ? "true" : "false");
    }
  } catch {
    // Keep memory state updated even in locked-down or private-browsing storage.
  }
}

function resolveAudioContextCtor(): AudioContextCtor | null {
  if (typeof window === "undefined") return null;
  const win = window as unknown as {
    AudioContext?: AudioContextCtor;
    webkitAudioContext?: AudioContextCtor;
  };
  return win.AudioContext || win.webkitAudioContext || null;
}

function ensureAudioContext(): AudioContext | null {
  const Ctor = resolveAudioContextCtor();
  if (!Ctor) return null;
  if (!audioCtx || audioCtx.state === "closed" || audioCtxCtor !== Ctor) {
    try {
      audioCtx = new Ctor();
      audioCtxCtor = Ctor;
    } catch {
      audioCtx = null;
      audioCtxCtor = null;
      return null;
    }
  }
  if (audioCtx.state === "suspended" && typeof audioCtx.resume === "function") {
    try {
      void Promise.resolve(audioCtx.resume()).catch(() => {});
    } catch {
      // Ignore restricted autoplay resume errors.
    }
  }
  return audioCtx;
}

function scheduleTone(ctx: AudioContext, baseTime: number, jitter: number, spec: ToneStepSpec): void {
  const startTime = baseTime + (spec.delaySec ?? 0);
  const attackEnd = startTime + spec.attackSec;
  const stopTime = startTime + spec.durationSec;
  const peakGain = Math.min(spec.peakGain, MAX_PEAK_GAIN);

  const osc = ctx.createOscillator();
  const gainNode = ctx.createGain();
  osc.type = spec.type;

  const startHz = Math.max(20, spec.startHz * jitter);
  const endHz = Math.max(20, spec.endHz * jitter);
  osc.frequency.setValueAtTime(startHz, startTime);
  if (spec.midHz !== undefined && spec.midAtRatio !== undefined) {
    const midTime = startTime + spec.durationSec * spec.midAtRatio;
    osc.frequency.exponentialRampToValueAtTime(Math.max(20, spec.midHz * jitter), midTime);
  }
  osc.frequency.exponentialRampToValueAtTime(endHz, stopTime);

  // exponentialRampToValueAtTime requires strictly positive endpoints.
  gainNode.gain.setValueAtTime(MIN_EXP_GAIN, startTime);
  gainNode.gain.linearRampToValueAtTime(peakGain, attackEnd);
  gainNode.gain.exponentialRampToValueAtTime(MIN_EXP_GAIN, stopTime);

  let filter: BiquadFilterNode | null = null;
  if (spec.lowpassHz && typeof ctx.createBiquadFilter === "function") {
    filter = ctx.createBiquadFilter();
    filter.type = "lowpass";
    if (typeof filter.frequency?.setValueAtTime === "function") {
      filter.frequency.setValueAtTime(spec.lowpassHz, startTime);
    } else if (filter.frequency) {
      filter.frequency.value = spec.lowpassHz;
    }
    osc.connect(filter);
    filter.connect(gainNode);
  } else {
    osc.connect(gainNode);
  }
  gainNode.connect(ctx.destination);

  osc.onended = () => {
    try {
      osc.disconnect();
      filter?.disconnect();
      gainNode.disconnect();
    } catch {
      // Ignore cleanup errors after context teardown.
    }
  };
  osc.start(startTime);
  osc.stop(stopTime + 0.005);
}

/** Synthesize a soft zone-differentiated tactile cue via Web Audio API without ever throwing. */
export function playWarudoTouchSfx(zone: TouchZone, kind: "pet" | "miffed" = "pet"): boolean {
  if (!warudoTouchSfxEnabled.value) return false;
  const ctx = ensureAudioContext();
  if (!ctx) return false;
  try {
    const specs = kind === "miffed" ? MIFFED_TONES : [ZONE_TONES[zone] ?? ZONE_TONES.head];
    const jitter = 0.95 + Math.random() * 0.1;
    const baseTime = Number.isFinite(ctx.currentTime) ? Math.max(0, ctx.currentTime) : 0;
    for (const spec of specs) {
      scheduleTone(ctx, baseTime, jitter, spec);
    }
    return true;
  } catch {
    return false;
  }
}
