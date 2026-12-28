export const STAGE_ACTION_LABELS = {
  greet: "打招呼", happy: "开心", think: "思考", shy: "害羞", surprise: "惊讶",
} as const;
export type StageAction = keyof typeof STAGE_ACTION_LABELS;

/** Borrowed for one render frame. A zero vocalLevel is authoritative silence. */
export interface SongAudioFrame {
  rms: number;
  peak: number;
  bins?: Uint8Array;
  rate?: number;
  vocalLevel?: number;
  vocalShape?: {form:number; pucker:number; tongue:number};
}

/** Delivery attached to one audible clip, including the optional conversational intent. */
export interface SpeechPerformance {
  performance_mode?: "speech" | "sing_full" | "sing_soft";
  emotion: string;
  intent?: string;
  expression?: string;
  /** Duration of the decoded buffer, in seconds, when the browser is actually playing it. */
  duration?: number;
  /** Local render-time sampler for songs and spoken asides. Never sent to Unity. */
  songAudio?: () => SongAudioFrame | null;
}

export interface AvatarStateEventData {
  state: "idle" | "thinking" | "preparing_voice" | "speaking";
  emotion: string;
  turn_id: number;
  seg_idx: number;
  expr?: string;
  gaze_target: string;
  blink_suppress: boolean;
  motion_cue: string;
  mouth_form: number;
  extras?: Record<string, unknown>;
}

export interface AvatarMotionClip {
  id: string;
  name: string;
  url: string;
}

export interface AvatarAdapterDescriptor {
  id: string;
  name: string;
  kind: string;
  enabled: boolean;
  ready: boolean;
  notes?: string;
}

export interface OutfitOverrideTuning {
  camera_preset: "stream_bust" | "bust" | "full";
  offset_x_pct: number;
  offset_y_pct: number;
  zoom_scale: number;
  light_intensity: number;
  physics_mode: "full" | "lite" | "off";
  physics_stiffness: number;
}

export const OUTFIT_OVERRIDE_KEYS = [
  "camera_preset",
  "offset_x_pct",
  "offset_y_pct",
  "zoom_scale",
  "light_intensity",
  "physics_mode",
  "physics_stiffness",
] as const satisfies readonly (keyof OutfitOverrideTuning)[];

export const DEFAULT_OUTFIT_OVERRIDE_TUNING: OutfitOverrideTuning = {
  camera_preset: "stream_bust",
  offset_x_pct: 22,
  offset_y_pct: 0,
  zoom_scale: 1.0,
  light_intensity: 1.0,
  physics_mode: "full",
  physics_stiffness: 1.0,
};

export const UNITY_ENGINE_TUNING_KEYS = [
  "fps_limit",
  "pause_on_hidden",
  "look_at_cursor",
] as const;

export interface StageOutfitItem {
  id: string;
  name: string;
  series: string;
  format: string;
  body_type: string;
  default_stance: string;
  source: "builtin" | "user";
  recommended: boolean;
  is_reference?: boolean;
  thumb_url: string;
  has_override: boolean;
  default_tuning: Record<string, unknown>;
  tuning: Record<string, unknown>;
  version?: string;
  vram_budget_mb?: number;
  description?: string;
}

export interface Live2DEmotionBinding {
  expression?: string | null;
  clip?: string | null;
  params?: Record<string, number>;
}

export interface Live2DPoseGroup {
  name: string;
  entries: string[];
}

export interface Live2DView {
  name: string;
  /** Left, top, width and height as fractions of the source canvas. */
  box: [number, number, number, number];
}

export interface Live2DManifestMeta {
  runtime?: "p2lrt" | "moc3";
  emotion_map?: Record<string, Live2DEmotionBinding>;
  default_pose_groups?: Record<string, string>;
  pose_groups?: Live2DPoseGroup[];
  pose_presets?: Record<string, Record<string, string>>;
  clip_poses?: Record<string, Record<string, string>>;
  hit_clips?: Record<string, string>;
  labels?: Record<string, string>;
  views?: Live2DView[];
  default_view?: string;
  mipmaps?: boolean;
  speech_spectrum?: boolean;
  default_params?: Record<string, number>;
  advanced_physics?: boolean;
}

export interface Live2DRuntimeInfo {
  expressions: string[];
  clips: string[];
  poseGroups: Live2DPoseGroup[];
  activeView?: string;
  activePoses: Record<string, string>;
  activeExpression: string | null;
  activeClip: string | null;
  advancedFeatures: number;
  advancedEnabled: boolean;
  hitAreas: string[];
  fallbackActive: boolean;
}

export interface AvatarManifestItem {
  id: string;
  adapter_id: string;
  name: string;
  version: string;
  model_url: string;
  builtin: boolean;
  available: boolean;
  vram_budget_mb: number;
  poly_hint?: string;
  credit?: string;
  recommended?: boolean;
  is_reference?: boolean;
  motions?: AvatarMotionClip[];
  description?: string;
  series?: string;
  format?: string;
  body_type?: string;
  default_stance?: string;
  source?: "builtin" | "user";
  thumb_url?: string;
  has_override?: boolean;
  default_tuning?: Record<string, unknown>;
  tuning?: Record<string, unknown>;
  live2d_meta?: Live2DManifestMeta;
}

const VALID_CAM_PRESETS = new Set<OutfitOverrideTuning["camera_preset"]>(["stream_bust", "bust", "full"]);
const VALID_PHYSICS_MODES = new Set<OutfitOverrideTuning["physics_mode"]>(["full", "lite", "off"]);

function clampNum(raw: unknown, min: number, max: number, fallback: number): number {
  if (typeof raw !== "number" || !Number.isFinite(raw)) return fallback;
  return Math.max(min, Math.min(max, raw));
}

function applyTuningLayer(base: OutfitOverrideTuning, layer?: Record<string, unknown>): OutfitOverrideTuning {
  if (!layer) return base;
  const cam = layer.camera_preset;
  const phys = layer.physics_mode;
  return {
    camera_preset: typeof cam === "string" && VALID_CAM_PRESETS.has(cam as OutfitOverrideTuning["camera_preset"])
      ? (cam as OutfitOverrideTuning["camera_preset"])
      : base.camera_preset,
    offset_x_pct: clampNum(layer.offset_x_pct, -35, 35, base.offset_x_pct),
    offset_y_pct: clampNum(layer.offset_y_pct, -25, 25, base.offset_y_pct),
    zoom_scale: clampNum(layer.zoom_scale, 0.65, 1.6, base.zoom_scale),
    light_intensity: clampNum(layer.light_intensity, 0.5, 1.5, base.light_intensity),
    physics_mode: typeof phys === "string" && VALID_PHYSICS_MODES.has(phys as OutfitOverrideTuning["physics_mode"])
      ? (phys as OutfitOverrideTuning["physics_mode"])
      : base.physics_mode,
    physics_stiffness: clampNum(layer.physics_stiffness, 0.2, 2.0, base.physics_stiffness),
  };
}

/** Resolve active 7-key per-outfit tuning with fallback to default_tuning and factory constants. */
export function resolveOutfitTuning(
  manifest?: { tuning?: Record<string, unknown>; default_tuning?: Record<string, unknown> } | null,
): OutfitOverrideTuning {
  const withDefaults = applyTuningLayer({ ...DEFAULT_OUTFIT_OVERRIDE_TUNING }, manifest?.default_tuning);
  return applyTuningLayer(withDefaults, manifest?.tuning);
}

/** Extract only the 3 global Unity engine settings (excluding all 7 per-outfit keys). */
export function pickUnityEngineTuning(raw?: Partial<AvatarTuningSettings> | null): Partial<AvatarTuningSettings> {
  if (!raw) return {};
  const engine: Partial<AvatarTuningSettings> = {};
  if (raw.fps_limit === 30 || raw.fps_limit === 60) engine.fps_limit = raw.fps_limit;
  if (typeof raw.pause_on_hidden === "boolean") engine.pause_on_hidden = raw.pause_on_hidden;
  if (typeof raw.look_at_cursor === "boolean") engine.look_at_cursor = raw.look_at_cursor;
  return engine;
}

/** The default may itself be the reference outfit. Keep it first in both wardrobes. */
export function sortUnityManifests<T extends { recommended?: boolean; is_reference?: boolean }>(items: readonly T[]): T[] {
  const rank = (item: T) => item.recommended ? 0 : item.is_reference ? 2 : 1;
  return [...items].sort((a, b) => rank(a) - rank(b));
}

/** Merge a StageOutfitItem response into a manifest array without losing existing adapter fields. */
export function mergeStageOutfitIntoManifests(
  manifests: readonly AvatarManifestItem[],
  outfit: StageOutfitItem,
): AvatarManifestItem[] {
  let found = false;
  const next = manifests.map((item) => {
    if (item.id !== outfit.id || item.adapter_id !== "unity_stage") return item;
    found = true;
    return {
      ...item,
      name: outfit.name || item.name,
      series: outfit.series ?? item.series,
      format: outfit.format ?? item.format,
      body_type: outfit.body_type ?? item.body_type,
      default_stance: outfit.default_stance ?? item.default_stance,
      source: outfit.source ?? item.source,
      builtin: (outfit.source ?? item.source) !== "user",
      recommended: typeof outfit.recommended === "boolean" ? outfit.recommended : item.recommended,
      is_reference: outfit.is_reference ?? item.is_reference,
      thumb_url: outfit.thumb_url || item.thumb_url || "",
      has_override: Boolean(outfit.has_override),
      default_tuning: outfit.default_tuning ?? item.default_tuning,
      tuning: outfit.tuning ?? item.tuning,
      description: outfit.description ?? item.description,
    };
  });
  if (found) return next;
  return [
    ...next,
    {
      id: outfit.id,
      adapter_id: "unity_stage",
      name: outfit.name,
      version: outfit.version || "1.0",
      model_url: "",
      builtin: outfit.source !== "user",
      source: outfit.source,
      available: true,
      vram_budget_mb: outfit.vram_budget_mb ?? 550,
      recommended: Boolean(outfit.recommended),
      motions: [],
      description: outfit.description || "",
      series: outfit.series || "",
      format: outfit.format || "vrm",
      body_type: outfit.body_type || "standard",
      default_stance: outfit.default_stance || "seated",
      thumb_url: outfit.thumb_url || "",
      has_override: Boolean(outfit.has_override),
      default_tuning: outfit.default_tuning,
      tuning: outfit.tuning,
    },
  ];
}

/** Apply --unity-offset-x and --unity-offset-y CSS custom properties onto the Unity stage canvas. */
export function syncUnityCanvasOffsetVars(xPct: number, yPct: number, canvas?: HTMLCanvasElement | null): void {
  const x = clampNum(xPct, -35, 35, DEFAULT_OUTFIT_OVERRIDE_TUNING.offset_x_pct);
  const y = clampNum(yPct, -25, 25, DEFAULT_OUTFIT_OVERRIDE_TUNING.offset_y_pct);
  const apply = (el: HTMLElement) => {
    el.style.setProperty("--unity-offset-x", `${x}%`);
    el.style.setProperty("--unity-offset-y", `${y}%`);
  };
  if (canvas) {
    apply(canvas);
    return;
  }
  if (typeof document === "undefined") return;
  document.querySelectorAll<HTMLElement>(".studio-cutout-layer .unity-stage-canvas").forEach(apply);
}

export interface AvatarTuningSettings {
  camera_preset: "stream_bust" | "bust" | "full";
  offset_x_pct: number;
  offset_y_pct: number;
  zoom_scale: number;
  fps_limit: 30 | 60;
  physics_mode: "full" | "lite" | "off";
  pause_on_hidden: boolean;
  outline_enabled: boolean;
  outline_thickness: number;
  light_intensity: number;
  breath_amp: number;
  sway_amp: number;
  arm_relax_deg: number;
  blink_rate: number;
  look_at_cursor: boolean;
  gaze_strength: number;
  lipsync_gain: number;
  prosody_nod_amp: number;
  gag_expr_enabled: boolean;
  gag_expr_intensity: number;
}

export const DEFAULT_AVATAR_TUNING: AvatarTuningSettings = {
  camera_preset: "stream_bust",
  offset_x_pct: 22,
  offset_y_pct: 0,
  zoom_scale: 1.0,
  fps_limit: 60,
  physics_mode: "lite",
  pause_on_hidden: true,
  outline_enabled: true,
  outline_thickness: 0.0012,
  light_intensity: 1.0,
  breath_amp: 1.0,
  sway_amp: 1.0,
  arm_relax_deg: 16,
  blink_rate: 1.0,
  look_at_cursor: true,
  gaze_strength: 1.0,
  lipsync_gain: 1.15,
  prosody_nod_amp: 1.0,
  gag_expr_enabled: true,
  gag_expr_intensity: 0.85,
};
