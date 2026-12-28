import type { ProviderItem, SessionInfo, UserConfig } from "../types";

// Keep the conversation override and legacy alias in sync with prompt_service.
export function conversationTarget(config: UserConfig | null, session: SessionInfo | null) {
  const profile = session?.profile_id ?? "";
  const separator = profile.indexOf("::");
  const id = separator < 0 ? config?.active_provider_id || "deepseek" : profile.slice(0, separator);
  const modelId = separator < 0 ? config?.active_model_id : profile.slice(separator + 2);
  const provider = config?.providers?.find(p => p.id === (id === "deepseek-official" ? "deepseek" : id));
  const unavailable = (Array.isArray(config?.providers) || !!config?.show_model_setup)
    && (!provider || !modelId || (!!provider.models?.length && !provider.models.some(m => m.id === modelId)));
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
