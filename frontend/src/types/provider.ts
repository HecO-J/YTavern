export interface ProviderModelItem {
  id: string;
  name: string;
  context_window?: number;
  context_window_override?: number;
  thinking_mode?: "auto" | "native_on" | "native_off" | "tag_fallback";
  reasoning_effort?: string;
  supported_efforts?: string[];
  supports_vision?: boolean;
  enabled: boolean;
}

export interface ProviderItem {
  id: string;
  template: string;
  name: string;
  protocol: "openai_compat" | "anthropic" | "gemini";
  base_url: string;
  enabled: boolean;
  requires_key: boolean;
  models: ProviderModelItem[];
  has_api_key?: boolean;
  key_hint?: string;
}

export interface ProviderTemplate {
  template: string;
  name: string;
  protocol: "openai_compat" | "anthropic" | "gemini";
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
}
