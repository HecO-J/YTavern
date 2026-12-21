export type SettingValue = boolean | number | string;

export interface PluginField {
  key: string;
  type: "toggle" | "text" | "textarea" | "select" | "slider" | "number" | "notice";
  label: string;
  min?: number;
  max?: number;
  step?: number;
  default?: SettingValue;
  options?: string[];
}

export interface PluginSlot {
  id: string;
  kind: "wallpaper" | "portrait" | "emotion_ref_wav";
  label: string;
  accept: string[];
}

export interface PluginSection {
  id: string;
  title: string;
  fields: PluginField[];
  actions: { id: string; label: string; kind: string }[];
  asset_slots: PluginSlot[];
}

export interface PluginInfo {
  id: string;
  name: string;
  version: string;
  author?: string;
  runtime?: {entry?: string};
  entry_sha256?: string;
  approved_fingerprint?: string;
  description?: string;
  permissions: string[];
  permission_labels: string[];
  enabled: boolean;
  running: boolean;
  tripped?: boolean;
  invalid?: boolean;
  needs_consent: boolean;
  permissions_fingerprint?: string;
  last_error?: string;
  stderr_tail?: string[];
  ui: { sections: PluginSection[] };
  settings: Record<string, SettingValue>;
}

export interface PluginList {
  safe_mode: boolean;
  plugins: PluginInfo[];
}
