import { signal } from "@preact/signals";
import type {
  CapsuleItem,
  CharacterCard,
  EmotionRecipeItem,
  GlobalImpressionItem,
  HealthInfo,
  MemoryStatusInfo,
  PersonaItem,
  PresetDetail,
  PresetSummary,
  ProviderItem,
  ProviderModelItem,
  ProviderSnapshot,
  ProviderTemplate,
  ProviderTestPayload,
  ProviderTestResult,
  ProviderUpsertPayload,
  QuickReplyItem,
  WorldInfoBook,
} from "../types";
import { requestJson } from "./apiHttp";

// Shared by the API facade and direct asset callers. Keep the queue here so
// asset-only imports never need to initialize the facade that spreads apiAssets.
let configWrites = Promise.resolve();
export let configAccessRevision = 0;
export const configAccessSignal = signal(configAccessRevision);
export function invalidateConfigWrites() {
  configAccessSignal.value = ++configAccessRevision;
  return configAccessRevision;
}

export function enqueueConfigWrite<T>(fn: () => Promise<T>, verify?: () => Promise<void>): Promise<T> {
  const access = configAccessRevision;
  const result = configWrites.then(async () => {
    if (verify && access === configAccessRevision) await verify();
    // The probe itself may have revoked access. Keep its write in this same queue slot.
    if (access !== configAccessRevision) throw new DOMException("配置权限已变更", "AbortError");
    return fn();
  });
  configWrites = result.then(() => {}, () => {});
  return result;
}

// The legacy model editor forwards only snapshot.providers to its setter.
const providerSnapshots = new WeakMap<ProviderItem[], ProviderSnapshot>();
let providerWriteRevision = 0;
let modelSelectionRevision = 0;
export function markModelSelectionWrite() {
  ++modelSelectionRevision;
}
export function snapshotForProviders(providers: ProviderItem[]): ProviderSnapshot {
  return providerSnapshots.get(providers) ?? {providers};
}

function captureProviderRequest() {
  const access = configAccessRevision;
  const revision = providerWriteRevision;
  return () => {
    if (access !== configAccessRevision || revision !== providerWriteRevision) {
      throw new DOMException("模型服务已变更", "AbortError");
    }
  };
}

async function requestProviders(url: string, init: RequestInit): Promise<ProviderSnapshot> {
  const checkCurrent = captureProviderRequest();
  const selection = modelSelectionRevision;
  let snapshot = await requestJson<ProviderSnapshot>(url, init);
  checkCurrent();
  if (!Array.isArray(snapshot.providers)) throw new Error("模型服务列表不完整，请重新读取。");
  if (init.method === "POST" || init.method === "DELETE") ++providerWriteRevision;
  else if (selection !== modelSelectionRevision) snapshot = catalogueOnly(snapshot);
  providerSnapshots.set(snapshot.providers, snapshot);
  return snapshot;
}

function catalogueOnly({providers, revision}: ProviderSnapshot): ProviderSnapshot {
  return {providers, revision};
}

function saveProvider(payload: ProviderUpsertPayload, verify?: () => Promise<void>) {
  // Old callers spread a response item. Never post credential hints or response revisions.
  const {id, template, name, protocol, vendor, vendor_dialect, base_url, enabled, requires_key,
    api_key, expected_revision, models, model_changes, remove_model_ids} = payload;
  const body = JSON.stringify({id, template, name, protocol, vendor, vendor_dialect, base_url, enabled, requires_key,
    api_key, expected_revision, models, model_changes, remove_model_ids});
  return enqueueConfigWrite(() => requestProviders("/api/providers", {
    method: "POST", headers: {"Content-Type": "application/json"}, body,
  }), verify);
}

function readCard(value: unknown): CharacterCard {
  const data = (value as CharacterCard | null)?.data;
  if (!data || typeof data !== "object" || Array.isArray(data)
      || (data.alternate_greetings != null && !Array.isArray(data.alternate_greetings))) {
    throw new Error("角色档案格式不完整，请检查文件后重新读取。");
  }
  return value as CharacterCard;
}

function readBook(value: unknown): WorldInfoBook {
  const entries = (value as WorldInfoBook | null)?.entries;
  if (!Array.isArray(entries) || entries.some(entry => !entry || typeof entry !== "object" || Array.isArray(entry))) {
    throw new Error("世界设定格式不完整，请检查文件后重新读取。");
  }
  return value as WorldInfoBook;
}

export interface CharacterSummary {
  id: string;
  display_name: string;
  source: "builtin" | "user" | "plugin";
  is_active: boolean;
  has_emotions: boolean;
  has_lora: boolean;
  has_gsv: boolean;
  outfit_count: number;
}

export interface ActiveCharacterMeta {
  id: string;
  display_name: string;
  app_title: string;
  subtitle: string;
  character_nickname: string;
  default_user_name: string;
  default_session_title: string;
  default_preset_id: string;
  default_emotion: string;
  audition_sample_text: string;
  soundboard_labels?: Record<string, string>;
  cover_image_url: string;
  card_png_export_available: boolean;
  cutout_image_url: string;
  corner_mascot_enabled: boolean;
  default_stage_outfit_id: string;
  source: CharacterSummary["source"];
  quick_replies: QuickReplyItem[];
}

/** Scope stored legacy paths as well as new pack-relative asset links. */
export function packAssetUrl(url: string | undefined, packId: string | undefined): string {
  if (!url || !packId) return url || "";
  const localMedia = /^\/assets\/(?:pack\/|themes\/|soundboard\/|custom_themes\/)/.test(url);
  const outfitThumb = /^\/api\/stage\/outfits\/[^/?#]+\/thumb(?:[?#]|$)/.test(url);
  if (!localMedia && !outfitThumb) return url;
  const parsed = new URL(url, "http://localhost");
  if (!parsed.searchParams.has("pack")) parsed.searchParams.set("pack", packId);
  return parsed.pathname + parsed.search + parsed.hash;
}

export function previewImageUrl(url: string, size: 128 | 1152): string {
  if (!/^\/(?:api\/character\/cover\/|assets\/(?:pack\/themes|themes|custom_themes)\/)/.test(url)) return url;
  const parsed = new URL(url, "http://localhost");
  if (parsed.pathname.endsWith(".svg")) return url;
  parsed.searchParams.set("preview", String(size));
  return parsed.pathname + parsed.search + parsed.hash;
}

export function soundboardUrl(clip: string, packId: string | undefined): string {
  return packAssetUrl(clip.startsWith("/") ? clip : `/assets/pack/soundboard/${encodeURIComponent(clip)}`, packId);
}

function replacementUrl(path: string, characterId?: string, revision?: string): string {
  return characterAssetUrl(path + (revision ? "?revision=" + encodeURIComponent(revision) : ""), characterId);
}

export function characterAssetUrl(path: string, characterId?: string): string {
  if (!characterId) return path;
  return path + (path.includes("?") ? "&" : "?") + "pack=" + encodeURIComponent(characterId);
}

export interface EmotionLibrary {
  version: number;
  anchor_id: string;
  has_override?: boolean;
  pack_id?: string;
  recipe_error?: "override" | "defaults";
  presets: EmotionRecipeItem[];
}

export const apiAssets = {
  listCharacters: () => requestJson<{ characters: CharacterSummary[] }>("/api/characters"),
  getActiveCharacter: () => requestJson<ActiveCharacterMeta>("/api/characters/active"),
  switchActiveCharacter: (characterId: string) =>
    requestJson<{ ok: boolean; character: ActiveCharacterMeta; health: HealthInfo }>("/api/characters/active", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ character_id: characterId }),
    }),
  listPersonas: (signal?: AbortSignal) => requestJson<{ personas: PersonaItem[] }>("/api/personas", { signal }),
  createPersona: (payload: Partial<PersonaItem>) =>
    requestJson<{ persona: PersonaItem }>("/api/personas", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    }),
  updatePersona: (id: string, payload: Partial<PersonaItem>) =>
    requestJson<{ persona: PersonaItem }>(`/api/personas/${encodeURIComponent(id)}`, {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    }),
  deletePersona: (id: string) =>
    requestJson<{ ok: boolean }>(`/api/personas/${encodeURIComponent(id)}`, { method: "DELETE" }),

  getCharacter: (signal?: AbortSignal, characterId?: string) =>
    requestJson<unknown>(characterAssetUrl("/api/character", characterId), { signal }).then(readCard),
  saveCharacter: (card: CharacterCard, characterId?: string) =>
    requestJson<unknown>(characterAssetUrl("/api/character", characterId), {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(card),
    }).then(readCard),
  importCharacterFile: (file: File, characterId?: string, revision?: string) =>
    requestJson<unknown>(replacementUrl("/api/character/import", characterId, revision), { method: "POST", body: file }).then(readCard),
  importSeparateCharacter: (file: File, characterId?: string) =>
    requestJson<{id: string; display_name: string}>(characterAssetUrl("/api/characters/import", characterId), { method: "POST", body: file }),
  undoCharacterReplacement: (characterId?: string, revision?: string) =>
    requestJson<unknown>(replacementUrl("/api/character/undo", characterId, revision), { method: "POST" }).then(readCard),
  resetCharacterOverride: (characterId?: string, revision?: string) =>
    requestJson<unknown>(replacementUrl("/api/character/reset_override", characterId, revision), { method: "POST" }).then(readCard),

  getWorldInfo: (signal?: AbortSignal, characterId?: string) =>
    requestJson<unknown>(characterAssetUrl("/api/world_info", characterId), { signal }).then(readBook),
  saveWorldInfo: (doc: WorldInfoBook, characterId?: string) =>
    requestJson<unknown>(characterAssetUrl("/api/world_info", characterId), {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(doc),
    }).then(readBook),
  importWorldInfoFile: (file: File, characterId?: string) =>
    requestJson<unknown>(characterAssetUrl("/api/world_info/import", characterId), { method: "POST", body: file }).then(readBook),
  resetWorldInfoOverride: (characterId?: string) =>
    requestJson<unknown>(characterAssetUrl("/api/world_info/reset_override", characterId), {
      method: "POST",
    }).then(readBook),

  listPresets: (signal?: AbortSignal, characterId?: string) =>
    requestJson<{ presets: PresetSummary[] }>(characterAssetUrl("/api/presets", characterId), { signal }),
  getPreset: (id: string, signal?: AbortSignal, characterId?: string) =>
    requestJson<PresetDetail>(characterAssetUrl(`/api/presets/${encodeURIComponent(id)}`, characterId), { signal }),
  savePreset: (id: string, preset: PresetDetail, characterId?: string) =>
    requestJson<PresetDetail>(characterAssetUrl(`/api/presets/${encodeURIComponent(id)}`, characterId), {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(preset),
    }),
  deletePreset: (id: string, characterId?: string) =>
    requestJson<{ ok: boolean }>(characterAssetUrl(`/api/presets/${encodeURIComponent(id)}`, characterId), { method: "DELETE" }),
  importStPresetFile: (file: File, characterId?: string) =>
    requestJson<PresetDetail>(characterAssetUrl(`/api/presets/import_st?name=${encodeURIComponent(file.name.replace(/\.json$/i, ""))}`, characterId), {
      method: "POST",
      body: file,
    }),
  autoOptimizePresetCache: (id: string, characterId?: string) =>
    requestJson<PresetDetail>(characterAssetUrl(`/api/presets/${encodeURIComponent(id)}/auto_optimize_cache`, characterId), { method: "POST" }),
  resetPresetOverride: (id: string, characterId?: string) =>
    requestJson<PresetDetail>(characterAssetUrl(`/api/presets/${encodeURIComponent(id)}/reset_override`, characterId), { method: "POST" }),

  getProviderTemplates: (signal?: AbortSignal) => requestJson<{ templates: ProviderTemplate[] }>("/api/providers/templates", { signal }),
  listProviders: (signal?: AbortSignal) => requestProviders("/api/providers", {signal, cache: "no-store"}),
  saveProvider,
  upsertProvider: saveProvider,
  deleteProvider: async (id: string, expectedRevision: string) => {
    if (typeof expectedRevision !== "string" || !expectedRevision.trim()) {
      throw new Error("请等待服务列表刷新后重新确认移除。");
    }
    const query = "?expected_revision=" + encodeURIComponent(expectedRevision);
    return enqueueConfigWrite(() => requestProviders(`/api/providers/${encodeURIComponent(id)}${query}`, { method: "DELETE" }));
  },
  fetchProviderModels: async (id: string, signal?: AbortSignal) => {
    const checkCurrent = captureProviderRequest();
    const result = await requestJson<Partial<ProviderSnapshot> & { models?: ProviderModelItem[]; fetched_count: number }>(
      `/api/providers/${encodeURIComponent(id)}/fetch_models`,
      { method: "POST", signal }
    );
    checkCurrent();
    // Older servers only return the fetched models and count.
    const snapshot = Array.isArray(result.providers) ? { ...result, providers: result.providers }
      : await requestProviders("/api/providers", {signal, cache: "no-store"});
    const models = result.models ?? snapshot.providers.find(p => p.id === id)?.models ?? [];
    // A catalogue refresh has no authority over model choices, including
    // when an older server required a second GET to supply the catalogue.
    const catalogue = catalogueOnly(snapshot);
    providerSnapshots.set(catalogue.providers, catalogue);
    return {...catalogue, models, fetched_count: result.fetched_count};
  },
  testProvider: (id: string, payload: ProviderTestPayload | string = {}, signal?: AbortSignal) =>
    requestJson<ProviderTestResult>(
      `/api/providers/${encodeURIComponent(id)}/test`,
      {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(typeof payload === "string" ? {model_id: payload} : payload),
        signal,
      }
    ),

  getEmotions: (characterId?: string) =>
    requestJson<EmotionLibrary>(characterAssetUrl("/api/emotions", characterId)),
  updateEmotion: (id: string, payload: Partial<EmotionRecipeItem>, characterId?: string) =>
    requestJson<{ preset: EmotionRecipeItem }>(characterAssetUrl(`/api/emotions/${encodeURIComponent(id)}`, characterId), {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    }),
  resetEmotionOverride: (characterId?: string) =>
    requestJson<EmotionLibrary>(
      characterAssetUrl("/api/emotions/reset_override", characterId),
      { method: "POST" }
    ),
  auditionEmotion: (payload: { emotion_id: string; text: string; anchor_alpha?: number; speed?: number },
    characterId?: string, signal?: AbortSignal) =>
    requestJson<{ audio_url: string; duration_ms: number; emotion: string; tries: number }>(
      characterAssetUrl("/api/emotions/audition", characterId), {
      signal,
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    }),
  auditionTransition: (payload: {
    first_emotion_id: string;
    second_emotion_id: string;
    first_text: string;
    second_text: string;
    smoothing?: number;
  }, characterId?: string, signal?: AbortSignal) =>
    requestJson<{
      smoothing: number;
      first: { audio_url: string; duration_ms: number; emotion_id: string };
      second_raw: { audio_url: string; duration_ms: number; emotion_id: string };
      second_smoothed: { audio_url: string; duration_ms: number; emotion_id: string };
    }>(characterAssetUrl("/api/emotions/audition_transition", characterId), {
      signal,
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    }),
  getSoundboard: (characterId?: string) => requestJson<{ clips: Record<string, string[]>; pack_id?: string }>(
    characterAssetUrl("/api/soundboard", characterId)),

  listCapsules: (sessionId: string, branchId: string, signal?: AbortSignal) =>
    requestJson<{ capsules: CapsuleItem[] }>(
      `/api/capsules/${encodeURIComponent(sessionId)}?branch_id=${encodeURIComponent(branchId)}`,
      { signal }
    ),
  createCapsule: (sessionId: string, branchId: string, summaryText: string, keywords: string[], isPinned = true) =>
    requestJson<{ capsule: CapsuleItem }>(`/api/capsules/${encodeURIComponent(sessionId)}`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ branch_id: branchId, summary_text: summaryText, keywords, is_pinned: isPinned }),
    }),
  patchCapsule: (capsuleId: string, payload: { summary_text?: string; keywords?: string[]; is_pinned?: boolean }) =>
    requestJson<{ capsule: CapsuleItem }>(`/api/capsules/${encodeURIComponent(capsuleId)}`, {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    }),
  deleteCapsule: (capsuleId: string) =>
    requestJson<{ ok: boolean }>(`/api/capsules/${encodeURIComponent(capsuleId)}`, { method: "DELETE" }),
  promoteCapsuleToGlobal: (capsuleId: string) =>
    requestJson<{ impression: GlobalImpressionItem }>(
      `/api/capsules/${encodeURIComponent(capsuleId)}/promote_global`,
      { method: "POST" }
    ),
  listGlobalImpressions: (characterId?: string, signal?: AbortSignal) =>
    requestJson<{ impressions: GlobalImpressionItem[] }>(
      `/api/global_impressions${characterId ? `?character_id=${encodeURIComponent(characterId)}` : ""}`, {signal}
    ),
  createGlobalImpression: (summaryText: string, keywords: string[] = [], characterId?: string) =>
    requestJson<{ impression: GlobalImpressionItem }>("/api/global_impressions", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ summary_text: summaryText, keywords, character_id: characterId }),
    }),
  patchGlobalImpression: (impId: string, payload: { summary_text?: string; keywords?: string[] }) =>
    requestJson<{ impression: GlobalImpressionItem }>(`/api/global_impressions/${encodeURIComponent(impId)}`, {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    }),
  deleteGlobalImpression: (impId: string) =>
    requestJson<{ ok: boolean }>(`/api/global_impressions/${encodeURIComponent(impId)}`, { method: "DELETE" }),

  getMemoryStatus: (sessionId: string, branchId?: string, signal?: AbortSignal) =>
    requestJson<MemoryStatusInfo>(
      `/api/memory/status/${encodeURIComponent(sessionId)}${branchId ? `?branch_id=${encodeURIComponent(branchId)}` : ""}`,
      { signal }
    ),
  summarizeMemoryNow: (sessionId: string, branchId?: string) =>
    requestJson<{ ok: boolean; created: boolean; capsule_id?: string; detail?: string }>(
      `/api/memory/summarize_now/${encodeURIComponent(sessionId)}${branchId ? `?branch_id=${encodeURIComponent(branchId)}` : ""}`,
      { method: "POST" }
    ),
};
