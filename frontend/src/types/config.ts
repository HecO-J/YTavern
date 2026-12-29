import type { ProviderItem } from "./provider";
import type { AvatarTuningSettings } from "./avatar";
import type { RemoteSettings } from "./remote";

export interface WallpaperOption {
  id: string;
  label: string;
  url: string;
  thumbnail_url?: string;
  focalPoint?: string;
}

export interface ThemePack {
  id: string;
  name: string;
  themeMode: "light" | "dark";
  wallpaper_url: string;
  wallpaper_label?: string;
  thumbnail_url?: string;
  alt_wallpapers: WallpaperOption[];
  portrait_url: string;
  focalPoint: string;
  credit: string;
}

export interface PortraitTheme {
  id: string;
  name: string;
  outfit_name?: string;
  portrait_url: string;
  wallpaper_url: string;
  wallpaper_thumbnail_url?: string;
  thumbnail_url: string;
  themeMode: ThemePack["themeMode"];
  accent_color_id: ThemeSettings["accent_color_id"];
  focalPoint: string;
}

export interface ThemesManifest {
  pack_id?: string;
  version: number;
  shared: {
    avatar_url: string;
    chibi_url: string;
    pet_waist_url?: string;
    cutout_url: string;
    portrait_default: string;
  };
  packs: ThemePack[];
  portrait_themes?: PortraitTheme[];
  custom_wallpapers?: WallpaperOption[];
  custom_portraits?: WallpaperOption[];
}

export type StageQualityPreset = "eco30" | "hd60" | "uhd2k";
export type UiStyleId = "classic" | "porcelain" | "starlight" | "ephemera";
export type ChatLayoutMode = "bubble" | "galgame";
export type TopBarStyle = "pinned" | "floating";
export type SingingBarAnchor =
  | "composer"
  | "top_center"
  | "top_left"
  | "top_right"
  | "bottom_left"
  | "bottom_right";

export interface PortraitPlacement {
  cutout_opacity?: number;
  cutout_scale?: number;
  portrait_2d_x_pct?: number;
  portrait_2d_y_pct?: number;
  portrait_2d_flip?: boolean;
}

export interface Live2DModelSettings extends PortraitPlacement {
  view?: string;
  poses?: Record<string, string>;
}

export interface ThemeSettings extends PortraitPlacement {
  stage_quality_preset?: StageQualityPreset;
  stage_quality_auto?: boolean;
  appearance: "light" | "dark" | "system" | "day_night";
  accent_color_id: "apple_blue" | "yousa_gold" | "crimson" | "sage" | "indigo";
  ui_style?: UiStyleId;
  chat_layout_mode?: ChatLayoutMode;
  top_bar_style?: TopBarStyle;
  singing_bar_anchor?: SingingBarAnchor;
  show_thought_inline?: boolean;
  bg_mode: "studio" | "clean" | "cutout" | "wallpaper" | "custom";
  bg_image_url: string;
  bg_fit: "cover" | "contain";
  bg_opacity: number;
  bg_blur_px: number;
  bg_focal: string;
  show_studio_cutout?: boolean;
  portrait_2d_url?: string;
  unity_manifest_id?: string;
  unity_cutout_scale?: number;
  unity_cutout_opacity?: number;
  live2d_manifest_id?: string;
  live2d_models?: Record<string, Live2DModelSettings>;
  chat_max_width_px: number;
  bubble_radius_px: number;
  font_size_px: number;
  show_corner_mascot: boolean;
  corner_mascot_type: "chibi" | "waist" | "cutout";
  corner_mascot_size: number;
  corner_mascot_side: "right" | "left";
  corner_mascot_stroll?: boolean;
  auto_collapse_thought: boolean;
  scrim_opacity: number;
  avatar_adapter_id?: string;
  avatar_manifest_id?: string;
  avatar_settings?: Partial<AvatarTuningSettings>;
}

export interface BgmSettings {
  enabled: boolean;
  volume: number;
  loop_mode: "list" | "single";
  duck_ratio: number;
  remember_last: boolean;
  last_track_id: string;
}

export interface SingingSettings {
  relay_enabled?: boolean;
  duet_enabled?: boolean;
  spontaneous_enabled: boolean;
  spontaneous_cooldown_min: number;
  subtitle_enabled: boolean;
  default_clip_seconds: number;
  pause_tts_for_gpu?: boolean;
  volume?: number;
  acapella_volume?: number;
}

export interface BgmTrackItem {
  id: string;
  title: string;
  mood_tag: string;
  filename?: string;
  duration_s?: number | null;
  source?: "upload" | "song";
  song_id?: string;
  song_track?: "instrumental" | "full";
}

export interface LiveVoiceSettings {
  vad_silence_ms: number;
  barge_in_enabled: boolean;
  barge_in_mode: "speaker_safe" | "headset" | "off";
  barge_in_min_ms: number;
  proactive_enabled: boolean;
  proactive_interval_min: number;
  proactive_max_unanswered: number;
  proactive_daily_limit?: number;
  proactive_quiet_enabled?: boolean;
  proactive_quiet_start?: string;
  proactive_quiet_end?: string;
}

export interface VisionSettings {
  screen_enabled: boolean;
  screen_target: string;
  camera_enabled: boolean;
  on_demand_capture: boolean;
  timed_screen_watch: boolean;
  timed_camera_watch: boolean;
  watch_interval_s: number;
  watch_cooldown_s: number;
  watch_diff_threshold: number;
  camera_diff_threshold: number;
  vision_provider_id: string;
  vision_model_id: string;
}

export interface UpdateSettings {
  channel: "stable" | "beta";
  auto_check_enabled: boolean;
  auto_update_enabled: boolean;
}

export type SettingsPatch = Omit<Partial<UserConfig>, "theme_settings" | "bgm_settings" | "live_voice_settings" | "vision_settings" | "singing_settings" | "voice_settings" | "memory_settings" | "remote_settings" | "update_settings"> & {
  voice_settings?: Partial<UserConfig["voice_settings"]>;
  memory_settings?: Partial<UserConfig["memory_settings"]>;
  singing_settings?: Partial<SingingSettings>;
  live_voice_settings?: Partial<LiveVoiceSettings>;
  vision_settings?: Partial<VisionSettings>;
  theme_settings?: Partial<ThemeSettings>;
  bgm_settings?: Partial<BgmSettings>;
  remote_settings?: Partial<RemoteSettings>;
  update_settings?: Partial<UpdateSettings>;
};

export interface QuickReplyItem {
  id: string;
  label: string;
  text: string;
  category: string;
  enabled: boolean;
  send_mode: "send" | "fill";
  extensions?: Record<string, unknown>;
}

export type TtsEngine = "none" | "cosyvoice3" | "gsv";
export type VoiceChoice = TtsEngine | "auto";

export interface MemorySettings {
  engine_version?: "v2" | "legacy";
  seed_memory_enabled?: boolean;
  recall_flow?: import("./context").RecallFlow;
  max_context_tokens?: number;
  summarizer_max_context_tokens?: number;
  window_strategy?: "legacy_half" | "watermark";
  max_window_tokens?: number;
  max_window_turns?: number;
  revisit_thought_enabled?: boolean;
  min_keep_turns: number;
  max_keep_turns: number;
  recent_capsule_limit?: number;
  rag_top_k: number;
  rag_min_score: number;
  rag_token_budget?: number;
  sticky_turns?: number;
  recall_mode?: "hybrid" | "keyword_fts" | "semantic" | "pinned_only" | "off";
  auto_summarize: boolean;
  enable_global_impressions?: boolean;
  summarizer_prompt?: string;
}

export interface UserConfig {
  show_model_setup?: boolean;
  storage_warning?: string;
  live_voice_settings?: LiveVoiceSettings;
  vision_settings?: VisionSettings;
  version: number;
  active_provider_id: string;
  active_model_id: string;
  summarizer_provider_id: string;
  summarizer_model_id: string;
  active_preset_id: string;
  active_character_id: string;
  active_theme_id: string;
  theme_settings: ThemeSettings;
  bgm_settings: BgmSettings;
  singing_settings?: SingingSettings;
  voice_settings: {
    tts_engine?: VoiceChoice;
    gsv_root?: string;
    cosyvoice_runtime_dir?: string;
    auto_play: boolean;
    auto_play_adaptive?: boolean;
    anchor_alpha_override: number | null;
    speed_multiplier: number;
    strip_stage_actions: boolean;
    allow_soundboard: boolean;
    smoothing_mode?: "auto" | "manual";
    emotion_transition_smoothing?: number;
    natural_breath_enabled?: boolean;
    cosyvoice_lora_enabled?: boolean;
    cosyvoice_breath_enabled?: boolean;
    cosyvoice_stream_first_sentence?: boolean;
    cosyvoice_fast_first_clause?: boolean;
    cosyvoice_compact_pauses?: boolean;
    cosyvoice_paralinguistic_enabled?: boolean;
    cosyvoice_instruct_enabled?: boolean;
    cosyvoice_hw_accel?: boolean;
    tts_yield_stage_gpu?: boolean;
    asr_enabled?: boolean;
    asr_preload?: boolean;
    asr_auto_send?: boolean;
  };
  memory_settings: MemorySettings;
  quick_replies: Array<QuickReplyItem | string>;
  providers: ProviderItem[];
  providers_revision?: string;
  remote_settings?: RemoteSettings;
  update_settings?: UpdateSettings;
}

export type AppConfig = UserConfig;

export interface HealthInfo {
  safe_mode?: boolean;
  enabled_plugin_count?: number;
  status: string;
  instance_id?: string;
  tts_ready: boolean;
  tts_loading?: boolean;
  active_character_id?: string;
  stage_player_ready?: boolean;
  asr_installed?: boolean;
  tts_engines?: {
    cosyvoice3: { installed: boolean; lora_available: boolean; runtime_dir: string; reason: string };
    gsv: { installed: boolean; weights_available: boolean; root_dir: string; reason: string };
  };
  tts_engine?: string | null;
  tts_requested_engine?: string;
  tts_lora_available?: boolean;
  tts_error: string;
  asr_ready?: boolean;
  embedding_ready?: boolean;
  embedding_model_present?: boolean;
  cuda_available: boolean;
  vram_free_mb: number;
  vram_total_mb: number;
  is_ascii_path: boolean;
  gsv_detected: boolean;
  emotion_count: number;
  data_readonly_overlay?: boolean;
  remote_enabled?: boolean;
  remote_listener_running?: boolean;
  remote_port?: number | null;
  remote_device_count?: number;
  proactive_backend_managed?: boolean;
}
