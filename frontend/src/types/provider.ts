import type { Usage } from "./chat";
import type { VisionSettings } from "./config";

export type KnownProtocol = "openai_compat" | "openai_responses" | "anthropic" | "gemini";
export type CapabilitySource = "user" | "remote" | "catalog" | "fallback";
export type VendorGroup = "domestic" | "global" | "aggregate_local" | "custom";
export type ThinkingMode = "auto" | "native_on" | "native_off" | "tag_fallback";

export interface ModelCapabilities {
  context_window?: number;
  input_token_limit?: number;
  output_token_limit?: number;
  vision?: "supported" | "unsupported" | "unknown";
  thinking?: "optional" | "required" | "unsupported" | "unknown";
  thinking_control?: string;
  supported_modes?: ThinkingMode[];
  supported_efforts?: string[];
  cache?: "automatic" | "explicit" | "none" | "unknown";
  long_context_mode?: "standard" | "native_1m" | "gateway_beta";
  sources?: Partial<Record<string, CapabilitySource>>;
  ignored_parameters?: string[];
  forced_parameters?: Record<string, string | number | boolean>;
}

export interface ProviderModelItem {
  id: string;
  name: string;
  context_window?: number;
  context_window_override?: number;
  input_token_limit?: number;
  output_token_limit?: number;
  thinking_mode?: ThinkingMode;
  reasoning_effort?: string;
  supported_efforts?: string[];
  supports_vision?: boolean;
  vision_override?: boolean | null;
  remote_capabilities?: Record<string, unknown>;
  capabilities?: ModelCapabilities;
  enabled: boolean;
}

export interface ProviderItem {
  id: string;
  template: string;
  name: string;
  protocol: KnownProtocol | string;
  vendor?: string;
  vendor_dialect?: string;
  dialect?: string;
  revision?: string;
  base_url: string;
  enabled: boolean;
  requires_key: boolean;
  models: ProviderModelItem[];
  catalog_emptied?: boolean;
  has_api_key?: boolean;
  key_hint?: string;
}

export interface ProviderTemplate {
  template: string;
  name: string;
  protocol: KnownProtocol | string;
  vendor?: string;
  group?: VendorGroup;
  dialect?: string;
  dialects?: Array<{ id: string; label: string }>;
  key_console_url?: string;
  description?: string;
  base_url: string;
  requires_key: boolean;
  default_models: ProviderModelItem[];
}

export interface ProtocolSpec {
  protocol: string;
  label: string;
  supports_vision: boolean;
  supports_native_thinking: boolean;
  supports_system_role: boolean;
  auth_header: string;
  available?: boolean;
  supported_modes?: ThinkingMode[];
  supports_effort?: boolean;
}

export interface ProviderSnapshot {
  providers: ProviderItem[];
  active_provider_id?: string;
  active_model_id?: string;
  summarizer_provider_id?: string;
  summarizer_model_id?: string;
  revision?: string;
  vision_settings?: VisionSettings;
}

export type ProviderModelChange = Pick<ProviderModelItem, "id"> & Partial<Pick<ProviderModelItem,
  "name" | "enabled" | "thinking_mode" | "reasoning_effort" | "vision_override" | "supports_vision"
>> & { context_window_override?: number | null };

export interface ProviderUpsertPayload {
  id: string;
  template?: string;
  name: string;
  protocol?: KnownProtocol | string;
  vendor?: string;
  vendor_dialect?: string;
  base_url: string;
  enabled?: boolean;
  requires_key?: boolean;
  api_key?: string;
  expected_revision?: string;
  models?: ProviderModelItem[];
  model_changes?: ProviderModelChange[];
  remove_model_ids?: string[];
}

export interface ProviderTestPayload {
  model_id?: string;
  mode?: "quick" | "configured";
}

export interface ProviderTestResult {
  ok: boolean;
  model_id?: string;
  latency_ms?: number;
  reply?: string;
  error?: string;
  notice?: string;
  code?: string;
  mode?: ProviderTestPayload["mode"];
  usage?: Partial<Usage>;
}
