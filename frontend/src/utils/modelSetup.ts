import type { CapabilitySource, ProviderItem, ProviderModelItem, SessionInfo, UserConfig } from "../types";

export function resolveModelVisionSupport(
  _provider: ProviderItem | null | undefined, model: ProviderModelItem | null | undefined,
): "supported" | "unsupported" | "unknown" {
  const resolved = model?.capabilities?.vision;
  if (resolved !== undefined) return resolved;
  const flag = model?.vision_override ?? model?.supports_vision;
  return flag === true ? "supported" : flag === false ? "unsupported" : "unknown";
}

function tokenLimit(value?: number) {
  return value && Number.isSafeInteger(value) && value > 0 ? value : null;
}

export function resolveModelContextWindow(
  provider: ProviderItem | null | undefined, model: ProviderModelItem | null | undefined,
): { window: number | null; inputLimit: number | null; outputLimit: number | null; source: CapabilitySource } {
  const caps = model?.capabilities;
  const override = tokenLimit(model?.context_window_override);
  const legacyWindow = tokenLimit(model?.context_window);
  // Gemini used to store its input limit in context_window. Reserving output
  // against that value again would understate the available input budget.
  const gemini = provider?.protocol === "gemini";
  const window = tokenLimit(caps?.context_window) ?? (gemini ? null : override ?? legacyWindow);
  const inputLimit = tokenLimit(caps?.input_token_limit) ?? (gemini ? override : null)
    ?? tokenLimit(model?.input_token_limit) ?? (gemini ? legacyWindow : null);
  const outputLimit = tokenLimit(caps?.output_token_limit) ?? tokenLimit(model?.output_token_limit);
  const capacity = window ?? inputLimit;
  const source = (window ? caps?.sources?.context_window : caps?.sources?.input_token_limit)
    ?? (override && capacity === override ? "user" : capacity ? "remote" : "fallback");
  return { window, inputLimit, outputLimit, source };
}

export function isModelSelectable(provider: ProviderItem | null | undefined, model: ProviderModelItem | null | undefined) {
  return !!provider && !!model && provider.enabled !== false && !emptyModelCatalog(provider) && model.enabled !== false;
}

// A service with no published catalogue can accept an explicit model ID.
// Only the server's deletion marker distinguishes a cleared catalogue.
export function emptyModelCatalog(provider: ProviderItem) {
  return provider.catalog_emptied === true;
}

// Keep the conversation override and legacy alias in sync with prompt_service.
export function conversationTarget(config: UserConfig | null, session: SessionInfo | null) {
  const profile = session?.profile_id ?? "";
  const separator = profile.indexOf("::");
  const id = separator < 0 ? config?.active_provider_id || "deepseek" : profile.slice(0, separator);
  const modelId = separator < 0 ? config?.active_model_id : profile.slice(separator + 2);
  const provider = config?.providers?.find(p => p.id === (id === "deepseek-official" ? "deepseek" : id));
  const model = provider?.models?.find(m => m.id === modelId);
  const unavailable = (Array.isArray(config?.providers) || !!config?.show_model_setup)
    && (!provider || provider.enabled === false || !modelId || emptyModelCatalog(provider)
      || (!!provider.models?.length && !isModelSelectable(provider, model)));
  return {provider, modelId, unavailable};
}

export function conversationProvider(config: UserConfig | null, session: SessionInfo | null) {
  return conversationTarget(config, session).provider;
}

export function needsConversationSetup(config: UserConfig | null, session: SessionInfo | null) {
  const {provider, unavailable} = conversationTarget(config, session);
  return unavailable || needsModelKey(provider);
}

export function needsModelKey(provider?: ProviderItem) {
  // Older servers and restricted clients may not provide credential state.
  if (provider?.requires_key !== true || provider.has_api_key !== false) return false;
  try {
    const host = new URL(provider.base_url).hostname;
    return host !== "localhost" && host !== "[::1]" && !/^127(?:\.\d+){3}$/.test(host);
  } catch { return true; }
}
