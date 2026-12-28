import type { AvatarStateEventData, Live2DEmotionBinding, Live2DPoseGroup, Live2DView, StageAction } from "../types/avatar";

export interface LipSyncState {
  level: number;
  lastTickMs: number;
}

export interface ResolvedLive2DReaction {
  expression: string | null | undefined;
  clip: string | null | undefined;
  params: Record<string, number>;
}

const EXPRESSION_KEYWORDS: Record<string, string[]> = {
  bright_smile: ["happy", "smile", "joy", "laugh", "bright"],
  happy_bright: ["happy", "smile", "joy", "bright"],
  playful_laugh: ["laugh", "happy", "smile", "joy"],
  laugh_eyes: ["laugh", "happy", "smile"],
  soft_gentle: ["gentle", "smile", "warm", "soft"],
  gentle_smile: ["gentle", "smile", "warm"],
  excited_hype: ["excited", "sparkle", "happy", "star", "joy"],
  excited_sparkle: ["excited", "sparkle", "happy", "star"],
  playful_tease: ["smug", "tease", "wink", "grin"],
  smug_tease: ["smug", "tease", "wink"],
  curious_light: ["curious", "question", "wonder", "think"],
  curious_tilt: ["curious", "think", "wonder"],
  soft_empathy: ["sad", "empathy", "soft", "worry", "shy"],
  empathy_soft: ["sad", "empathy", "worry"],
  sad_vulnerable: ["sad", "cry", "tears", "down"],
  angry_pout: ["angry", "pout", "annoy", "mad"],
  surprise: ["surprise", "shock", "wow", "amaze"],
  shy: ["shy", "blush", "embarrass"],
  neutral_warm: ["neutral", "default", "normal", "idle"],
  default_warm: ["neutral", "default", "normal", "idle"],
};

const ACTION_CLIP_KEYWORDS: Record<StageAction, string[]> = {
  greet: ["wave", "greet", "nod", "hello"],
  happy: ["cheer", "happy", "nod", "jump"],
  think: ["think", "tilt", "idle"],
  shy: ["shy", "shake", "blush"],
  surprise: ["surprise", "shock", "shake", "nod"],
};

const CUE_CLIP_KEYWORDS: Record<string, string[]> = {
  nod: ["nod", "yes", "agree"],
  laugh: ["laugh", "happy", "cheer", "nod"],
  head_tilt: ["tilt", "curious", "shake"],
  lean_in: ["lean", "nod"],
  shy_fidget: ["shy", "tilt"],
  shock_recoil: ["surprise", "shake"],
  sigh: ["sigh", "sad", "shake"],
  idle_breath: ["idle", "breath"],
};

export function clampUnit(value: number, lo = 0, hi = 1): number {
  if (!Number.isFinite(value)) return lo;
  return Math.max(lo, Math.min(hi, value));
}

/** Keep every runtime slot, even if the manifest is stale or has duplicate labels. */
export function resolvePoseGroups(counts: number[], labels?: Live2DPoseGroup[]): Live2DPoseGroup[] {
  const names = new Set<string>();
  return counts.map((count, i) => {
    const label = labels?.[i];
    const entries = label?.entries;
    let name = label?.name || `部件 ${i + 1}`;
    while (names.has(name)) name += ` · ${i + 1}`;
    names.add(name);
    const valid = Array.isArray(entries) && entries.length === count
      && entries.every(Boolean) && new Set(entries).size === count;
    return { name, entries: valid ? [...entries] : Array.from({ length: count }, (_, j) => `选项 ${j + 1}`) };
  });
}

/** Frame the crop independently of the extra canvas space used by moving sleeves and props. */
export function live2DViewTransform(
  view: Live2DView | undefined, w: number, h: number, sourceW: number, sourceH: number,
  frameWidth = w,
): { zoom: number; x: number; y: number } {
  if (!view || Math.min(w, h, sourceW, sourceH, frameWidth) <= 0) return { zoom: 1, x: 0, y: 0 };
  const [x, y, width, height] = view.box;
  const scale = Math.min(frameWidth / (sourceW * width), h / (sourceH * height));
  return {
    zoom: scale / Math.min(w / sourceW, h / sourceH),
    x: (0.5 - x - width / 2) * sourceW * scale,
    y: (0.5 - y - height) * sourceH * scale + h / 2,
  };
}

export interface SpeechShape {
  form: number;
  pucker: number;
  tongue: number;
  aperture: number;
}

export const REST_SHAPE: SpeechShape = { form: 0, pucker: 0, tongue: 0, aperture: 1 };

function voiceTarget(rms: number, peak: number, gain: number) {
  // Fade the noise gate in across breathy vowels. A single peak cannot
  // jump the jaw from zero to an open vowel at the old 0.009 threshold.
  const x = clampUnit((rms - .005) / .009);
  const energy = clampUnit((rms * .8 + peak * .2 - .008) * 5.1 * clampUnit(gain, .4, 2.2));
  return Math.sqrt(energy) * x * x * (3 - 2 * x);
}

function approachLevel(prev: number, target: number, dt: number, speed: number) {
  const level = prev + (target - prev) * (1 - Math.exp(-clampUnit(dt, .001, .05) * speed));
  return !target && level < .005 ? 0 : clampUnit(level);
}

export function stepSpeechLevel(prev: number, rms: number, peak: number, gain: number, dt: number): number {
  const target = voiceTarget(rms, peak, gain);
  return approachLevel(prev, target, dt, target > prev ? 93 : 47);
}

export function stepSingingLevel(prev: number, rms: number, peak: number, gain: number, dt: number, vocalLevel?: number) {
  // The stem curve already has attack, hysteresis and release. Only smooth
  // frame interpolation / handoff here. Live analysis needs more damping.
  prev = clampUnit(prev);
  if (vocalLevel !== undefined) {
    const target = clampUnit(vocalLevel * .8 * clampUnit(gain, .4, 2.2) / 1.15);
    // Limit the first closing step as well as smoothing the tail. A loud
    // live frame can otherwise lose most of its opening in one 30 Hz step.
    if (target < prev) return Math.max(prev - 10 * clampUnit(dt, .001, 1/30), approachLevel(prev, target, dt, 80));
    return approachLevel(prev, target, dt, 55);
  }
  const target = voiceTarget(rms, Math.min(peak, rms * 2), gain);
  return approachLevel(prev, target, dt, target > prev ? 25 : 17);
}

/** Continuous mouth-shape cues from the playback spectrum. No speech transcription or microphone. */
export function speechShape(bins: Uint8Array | undefined, sampleRate: number, rms: number): SpeechShape {
  if (!bins || bins.length < 64 || !Number.isFinite(sampleRate) || sampleRate < 8000 || !Number.isFinite(rms) || rms <= 0.005) return REST_SHAPE;
  const binHz = sampleRate / (2 * bins.length);
  // Smooth each spectral band across neighboring bins. This tolerates a moving
  // harmonic fundamental better than classifying the loudest FFT bin alone.
  const band = (lo: number, hi: number) => {
    let best = 0;
    const end = Math.min(bins.length - 2, Math.floor(hi / binHz));
    for (let i = Math.max(1, Math.ceil(lo / binHz)); i <= end; i++) {
      best = Math.max(best, (bins[i - 1] + bins[i] * 2 + bins[i + 1]) / 4);
    }
    return best;
  };
  const low = band(210, 480), jaw = band(510, 940);
  const back = band(1080, 1550), front = band(1550, 3300), noise = band(4300, 7800);
  if (Math.max(low, jaw, back, front) < 24) return REST_SHAPE;
  const spread = clampUnit((front - back + 13) / 58);
  const open = clampUnit((jaw - low + 34) / 55);
  const consonant = clampUnit((noise - Math.max(low, jaw) + 5) / 42);
  // Rounded vowels can still have a strong high band. Blend only when
  // the jaw is relatively closed and there is enough spectral resolution.
  const narrow = clampUnit((low - jaw - 20) / 20);
  const middle = band(1900, 2750), high = band(2840, 3460);
  const frontRound = binHz <= 94 && high > 15
    ? spread * narrow * clampUnit((middle - high + 12) / 26) : 0;
  const dark = clampUnit((low - front - 18) / 70);
  const round = clampUnit((1 - spread) * (0.05 + 0.84 * dark + (1 - open) * 0.12) + 0.78 * frontRound);
  return {
    form: clampUnit(spread * (1 - open * 0.35) * (1 - 0.88 * frontRound) - round * 0.35, -1, 1),
    pucker: round,
    tongue: clampUnit(0.67 * spread - 0.61 * round + 0.22 * open, -1, 1),
    aperture: (0.54 + open * 0.5 - spread * 0.1 - 0.10 * dark * (1 - spread) + 0.06 * frontRound) * (1 - 0.67 * consonant),
  };
}

export function finiteSpeechShape(shape: SpeechShape): SpeechShape {
  return Number.isFinite(shape.form) && Number.isFinite(shape.pucker)
    && Number.isFinite(shape.tongue) && Number.isFinite(shape.aperture) ? shape : REST_SHAPE;
}

export function finiteParameters(params?: Record<string, number>): Record<string, number> {
  return Object.fromEntries(Object.entries(params ?? {}).filter(([, value]) => Number.isFinite(value)));
}

export function interpolateSpeechShape(prev: SpeechShape, target: SpeechShape, dt: number): SpeechShape {
  const a = 1 - Math.exp(-clampUnit(dt, 0, 0.15) * 27);
  prev = finiteSpeechShape(prev);
  target = finiteSpeechShape(target);
  return finiteSpeechShape({
    form: prev.form + (target.form - prev.form) * a,
    pucker: prev.pucker + (target.pucker - prev.pucker) * a,
    tongue: prev.tongue + (target.tongue - prev.tongue) * a,
    aperture: prev.aperture + (target.aperture - prev.aperture) * a,
  });
}

/** Keep expression-driven brows and cheeks while audio owns the articulation.
 * During a pause the mouth closes even if a smiling expression has an open key. */
export function speechOverrides(shape: SpeechShape, level: number, mouthForm: number, active: boolean) {
  const strength = active ? clampUnit(level * 4) : 0;
  return {
    opening: clampUnit(level * shape.aperture),
    weight: strength,
    form: clampUnit(mouthForm * 0.28 + shape.form, -1, 1),
  };
}

/** Smoothly converts Web Audio RMS/peak into a natural 0..1 Live2D mouth opening level. */
export function stepLipSyncLevel(
  prevLevel: number,
  rms: number,
  peak: number,
  gain = 1.15,
): number {
  prevLevel = clampUnit(prevLevel);
  const safeRms = Number.isFinite(rms) ? Math.max(0, rms) : 0;
  const safePeak = Number.isFinite(peak) ? Math.max(0, peak) : 0;
  const energy = safeRms * 0.78 + safePeak * 0.22;
  const noiseFloor = 0.008;
  const target = energy <= noiseFloor
    ? 0
    : clampUnit(((energy - noiseFloor) * 4.4) * clampUnit(gain, 0.4, 2.2), 0, 1);
  const alpha = target >= prevLevel ? 0.52 : 0.34;
  const next = prevLevel + (target - prevLevel) * alpha;
  return next < 0.005 ? 0 : next;
}

/** Smoothly decays mouth opening back to zero when audio ticks stop. */
export function decayLipSyncLevel(prevLevel: number, dtSec: number): number {
  if (!Number.isFinite(prevLevel) || prevLevel <= 0.004) return 0;
  const decay = Math.exp(-Math.max(0, Number.isFinite(dtSec) ? dtSec : 0) * 32);
  const next = prevLevel * decay;
  return next < 0.004 ? 0 : next;
}

function findMatchingId(candidates: string[], keywords: string[]): string | undefined {
  if (!candidates.length || !keywords.length) return undefined;
  const lowerMap = candidates.map((id) => ({ raw: id, low: id.toLowerCase() }));
  for (const kw of keywords) {
    const k = kw.toLowerCase();
    const exact = lowerMap.find((item) => item.low === k);
    if (exact) return exact.raw;
  }
  for (const kw of keywords) {
    const k = kw.toLowerCase();
    const partial = lowerMap.find((item) => item.low.includes(k));
    if (partial) return partial.raw;
  }
  return undefined;
}

/** Maps a tavern AvatarStateEventData to an available expression, clip, and parameter overrides. */
export function resolveEmotionReaction(
  evt: AvatarStateEventData,
  availableExpressions: string[],
  availableClips: string[],
  customMap?: Record<string, Live2DEmotionBinding>,
): ResolvedLive2DReaction {
  const keys = [evt.expr, evt.emotion].filter((v): v is string => Boolean(v && v.trim()));
  const cue = evt.motion_cue
    ? findMatchingId(availableClips, [evt.motion_cue, ...(CUE_CLIP_KEYWORDS[evt.motion_cue] || [])])
    : evt.state === "idle" ? findMatchingId(availableClips, ["idle", "breath"]) : undefined;
  const params: Record<string, number> = {};
  if (typeof evt.mouth_form === "number" && Number.isFinite(evt.mouth_form)) {
    params.ParamMouthForm = clampUnit(evt.mouth_form, -1, 1);
  }
  for (const key of keys) {
    const binding = customMap?.[key];
    if (binding) {
      return {
        expression: binding.expression !== undefined
          ? (binding.expression === null || availableExpressions.includes(binding.expression) ? binding.expression : undefined)
          : undefined,
        // A manifest can explicitly opt out. Idle breathing is a default, not a gesture.
        clip: binding.clip === null ? null
          : evt.motion_cue && evt.motion_cue !== "idle_breath" && cue ? cue
          : binding.clip && availableClips.includes(binding.clip) ? binding.clip : cue,
        params: { ...params, ...finiteParameters(binding.params) },
      };
    }
  }

  let expression: string | null | undefined = undefined;
  for (const key of keys) {
    const kw = EXPRESSION_KEYWORDS[key] || [key];
    const hit = findMatchingId(availableExpressions, kw);
    if (hit) {
      expression = hit;
      break;
    }
  }
  if (expression === undefined && (evt.emotion === "default_warm" || evt.emotion === "neutral")) {
    expression = null;
  }

  return { expression, clip: cue, params };
}

/** Maps a manual StageAction chip to the best available clip & expression on the rig. */
export function resolveActionReaction(
  action: StageAction,
  availableExpressions: string[],
  availableClips: string[],
): { clip?: string; expression?: string } {
  const clip = findMatchingId(availableClips, ACTION_CLIP_KEYWORDS[action] || [action]);
  const exprKeys = EXPRESSION_KEYWORDS[action] || [action];
  const expression = findMatchingId(availableExpressions, exprKeys);
  return { clip, expression };
}

/** Computes comfortable, bounded gaze coordinates (~±15° sweet spot) so head turns stay natural. */
export function resolveGazeTarget(
  pointerX: number,
  pointerY: number,
  typing: boolean,
  gazeTarget?: string,
  strength = 1.0,
): { x: number; y: number } {
  const scale = clampUnit(strength, 0, 1.4);
  const softCurve = (val: number, maxAmp: number) =>
    clampUnit(Math.tanh(clampUnit(val, -2, 2) * 0.85) * maxAmp * scale, -maxAmp, maxAmp);
  if (typing) {
    // Keep the eyes below the breathing arc during active input.
    // A passing pointer should not pull the gaze back above the text field.
    return { x: softCurve(pointerX, 0.32), y: -Math.min(0.48, 0.365 * scale) };
  }
  if (gazeTarget === "thinking_away") {
    return { x: softCurve(0.42, 0.48), y: softCurve(0.32, 0.40) };
  }
  if (gazeTarget === "shy_down") {
    return { x: softCurve(-0.22, 0.48), y: softCurve(-0.38, 0.40) };
  }
  return {
    x: softCurve(pointerX, 0.50),
    y: softCurve(pointerY, 0.42),
  };
}
