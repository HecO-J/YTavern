import { batch, computed, signal } from "@preact/signals";
import { api } from "../services/api";
import { flushConversationDraft, openConversationDraft, type Draft } from "./conversationDraft";
import { emptyModelCatalog } from "../utils/modelSetup";
import { configAccessRevision, invalidateConfigWrites, markModelSelectionWrite,
  type ActiveCharacterMeta, type CharacterSummary, type EmotionLibrary } from "../services/apiAssets";
import {
  mergeStageOutfitIntoManifests,
  type AvatarAdapterDescriptor,
  type AvatarManifestItem,
  type AvatarStateEventData,
  type BgmTrackItem,
  type BranchItem,
  type EmotionRecipeItem,
  type HealthInfo,
  type MessageItem,
  type ProviderItem,
  type ProviderSnapshot,
  type QuickReplyItem,
  type SessionDetailResponse,
  type SessionInfo,
  type SettingsPatch,
  type SpeechSegment,
  type SwipeItem,
  type StageOutfitItem,
  type ThemesManifest,
  type TurnStatus,
  type Usage,
  type VoiceChoice,
  type UserConfig,
} from "../types";

export const activeCharacterSignal = signal<ActiveCharacterMeta | null>(null);
export const charactersSignal = signal<CharacterSummary[]>([]);
export const switchingCharacterSignal = signal(false);
export const characterGeneration = signal(0);
export const FRAMEWORK_TITLE = "YTavern";
export const appTitle = computed(() => activeCharacterSignal.value?.app_title?.trim() || FRAMEWORK_TITLE);
export const characterDisplayName = computed(() => activeCharacterSignal.value?.display_name || "角色");
export const characterNickname = computed(() => activeCharacterSignal.value?.character_nickname || characterDisplayName.value);
export const characterEmotionsSignal = signal<EmotionRecipeItem[]>([]);
export const recipeErrorSignal = signal<EmotionLibrary["recipe_error"]>(undefined);
export const characterSoundsSignal = signal<Record<string, string[]>>({});
export const configSignal = signal<UserConfig | null>(null);
export const themesSignal = signal<ThemesManifest | null>(null);
export const avatarAdaptersSignal = signal<AvatarAdapterDescriptor[]>([]);
export const avatarManifestsSignal = signal<AvatarManifestItem[]>([]);
export const healthSignal = signal<HealthInfo | null>(null);
export const switchingVoiceEngine = signal<VoiceChoice | null>(null);
export const sessionsSignal = signal<SessionInfo[]>([]);
export const activeSessionSignal = signal<SessionInfo | null>(null);
export const openingSessionSignal = signal<string | null>(null);
export const reconnectingSignal = signal(false);
export const branchesSignal = signal<BranchItem[]>([]);
export const messagesSignal = signal<MessageItem[]>([]);
type UsageReceipt = Pick<Usage, "cache_write_tokens" | "reasoning_tokens">;
const receiptLimit = 64;
export const usageReceipts = signal<ReadonlyMap<string, UsageReceipt>>(new Map());

export function rememberUsage(swipeId: string, packet: UsageReceipt & {usage?: UsageReceipt}) {
  const written = packet.usage?.cache_write_tokens ?? packet.cache_write_tokens;
  const reasoning = packet.usage?.reasoning_tokens ?? packet.reasoning_tokens;
  if (!swipeId || (written == null && reasoning == null)) return;
  const receipts = new Map(usageReceipts.peek());
  const receipt = {...receipts.get(swipeId)};
  if (written != null) receipt.cache_write_tokens = written;
  if (reasoning != null) receipt.reasoning_tokens = reasoning;
  receipts.delete(swipeId);
  receipts.set(swipeId, receipt);
  if (receipts.size > receiptLimit) receipts.delete(receipts.keys().next().value!);
  usageReceipts.value = receipts;
}

export function forgetUsage(rows: MessageItem[]) {
  const receipts = new Map(usageReceipts.peek());
  for (const row of rows) for (const swipe of row.swipes) receipts.delete(swipe.id);
  if (receipts.size !== usageReceipts.peek().size) usageReceipts.value = receipts;
}

const historyCursors = new WeakMap<SessionInfo, string>();

export function loadedHistory(sessionId: string) {
  const session = activeSessionSignal.peek();
  if (!session || session.id !== sessionId) return;
  const cursor = historyCursors.get(session);
  if (cursor) return {cursor, branch: session.active_branch_id, messages: messagesSignal.peek()};
}

export const admissionPendingSignal = signal(false);
export const stoppingSignal = signal(false);
export const draftAcceptedSignal = signal(0);
export { failedSendSignal } from "./conversationDraft";
export const idleHandshakeGeneration = signal(0);
export const isBusySignal = signal(false);
export const isSpeakingSignal = signal(false);
export const pendingSpeechSignal = signal(false);
export const speechActiveSignal = computed(() => isSpeakingSignal.value || pendingSpeechSignal.value);
export const speechGapSignal = signal(false);
export const isSingingSignal = signal(false);
export const bgmTracksSignal = signal<BgmTrackItem[]>([]);
export const bgmPlayingSignal = signal(false);
export const bgmRequestedSignal = signal(false);
export const bgmCurrentTrackIdSignal = signal("");
export const streamingMsgIdSignal = signal<string | null>(null);
export const streamingTurnIdSignal = signal<number | null>(null);
export const turnWaitingSignal = signal<{
  turnId: number; phase: TurnStatus["phase"]; elapsedMs: number;
} | null>(null);

export function clearTurnWaiting() {
  turnWaitingSignal.value = null;
}

export const streamingVoiceExpected = signal(false);
export const readingHistorySignal = signal(false);
export const streamingThoughtSignal = signal("");
export const streamingContentSignal = signal("");
export const activeSegmentSignal = signal<{ swipeId: string; segIdx: number } | null>(null);
export const avatarStateSignal = signal<AvatarStateEventData | null>(null);
export const mascotStateHintSignal = signal("");
export const statusNoticeSignal = signal("");
export const failedReplySignal = signal<{
  notice: string; code: string; messageId: string; swipeId: string;
} | null>(null);
export const timelineGeneration = signal(0);

export function clearReplyFailure() {
  if (failedReplySignal.peek()?.notice === statusNoticeSignal.peek()) statusNoticeSignal.value = "";
  failedReplySignal.value = null;
}

export function endStreaming(): void {
  batch(() => {
    pendingSwipe = undefined;
    isBusySignal.value = false;
    streamingTurnIdSignal.value = null;
    clearTurnWaiting();
    streamingVoiceExpected.value = false;
    streamingMsgIdSignal.value = null;
    streamingThoughtSignal.value = "";
    streamingContentSignal.value = "";
    mascotStateHintSignal.value = "";
  });
}

/** Invalidate work immediately, even if a later switch returns to the same character. */
export function beginCharacterSwitch(): void {
  flushConversationDraft();
  batch(() => {
    resetPendingTurn();
    clearTurnWaiting();
    switchingCharacterSignal.value = true;
    openingSessionSignal.value = null;
    characterGeneration.value += 1;
    switchingVoiceEngine.value = null;
  });
}

/** Capture at dispatch or render time, before awaiting any pack-dependent response. */
export function captureCharacterContext(sessionId?: string | null): () => boolean {
  const generation = characterGeneration.value;
  const timeline = timelineGeneration.peek();
  const branch = activeSessionSignal.peek()?.active_branch_id;
  const ready = !switchingCharacterSignal.value;
  return () => ready && !switchingCharacterSignal.peek() && characterGeneration.peek() === generation
    && (sessionId === undefined || (timelineGeneration.peek() === timeline
      && (activeSessionSignal.peek()?.id ?? null) === sessionId && activeSessionSignal.peek()?.active_branch_id === branch));
}

function visualConfig(prev: UserConfig, patch: SettingsPatch): UserConfig {
  return {
    ...prev,
    ...(patch.active_theme_id !== undefined ? { active_theme_id: patch.active_theme_id } : {}),
    ...(patch.theme_settings ? { theme_settings: { ...prev.theme_settings, ...patch.theme_settings } } : {}),
  };
}

export function applyOptimisticConfigPatch(patch: SettingsPatch): UserConfig | null {
  const prev = configSignal.peek();
  if (prev) configSignal.value = visualConfig(prev, patch);
  return prev;
}

// api.patchConfig serializes server writes. Rebase every still-pending preview
// on the latest confirmed response, never on another unconfirmed preview.
interface PendingConfig {
  preview?: SettingsPatch;
  // Provider responses may arrive independently of a PATCH (e.g. a model fetch).
  providerChanges?: Partial<UserConfig>;
}
interface ConfigQueue {
  generation: number;
  confirmed: UserConfig | null;
  pending: PendingConfig[];
}
let configQueue: ConfigQueue | undefined;
export { configAccessRevision };
export { configAccessSignal } from "../services/apiAssets";
export const configAccessRefreshing = signal(false);
export const configAccessUnverified = signal(false);
let chatOnlyAccess = false;
const modelSelectionKeys = ["active_provider_id", "active_model_id", "summarizer_provider_id", "summarizer_model_id", "vision_settings"] as const;

function currentConfigQueue() {
  const generation = characterGeneration.peek();
  if (!configQueue || configQueue.generation !== generation || !configQueue.pending.length) {
    configQueue = { generation, confirmed: configSignal.peek(), pending: [] };
  }
  return configQueue;
}

function publishConfig(queue: ConfigQueue) {
  let next = queue.confirmed;
  for (const pending of queue.pending) {
    if (pending.preview && next) next = visualConfig(next, pending.preview);
  }
  configSignal.value = next;
}

function providerOrigin(raw: string) {
  try {
    const url = new URL(raw);
    if ((url.protocol === "https:" || url.protocol === "http:") && !url.username && !url.password) return url.origin;
  } catch { /* Redacted or incomplete destinations cannot inherit credential state. */ }
}

function confirmedProviders(incoming: ProviderItem[], previous: ProviderItem[] = []) {
  const byId = new Map(previous.map(item => [item.id, item]));
  return incoming.map(item => {
    const old = byId.get(item.id);
    // Legacy list and PATCH replies omit the marker even after a confirmed last-model deletion.
    if (old?.catalog_emptied === true && old.base_url === item.base_url
        && item.catalog_emptied === undefined && !item.models?.length) {
      item = {...item, catalog_emptied: true};
    }
    if (item.has_api_key !== undefined || old?.has_api_key === undefined) return item;
    const origin = providerOrigin(item.base_url);
    return origin && origin === providerOrigin(old.base_url) ? {...item, has_api_key: old.has_api_key} : item;
  });
}

export function commitProviderSnapshot(snapshot: ProviderSnapshot, opts: { accessRevision?: number } = {}): void {
  if (chatOnlyAccess || (opts.accessRevision !== undefined && opts.accessRevision !== configAccessRevision)
      || !Array.isArray(snapshot.providers) || !configSignal.peek()) return;
  const queue = currentConfigQueue();
  if (!queue.confirmed) return;
  const changes: Partial<UserConfig> = {
    providers: confirmedProviders(snapshot.providers, queue.confirmed.providers),
  };
  for (const key of ["active_provider_id", "active_model_id", "summarizer_provider_id", "summarizer_model_id"] as const) {
    if (snapshot[key] !== undefined) changes[key] = snapshot[key];
  }
  if (snapshot.vision_settings !== undefined) changes.vision_settings = snapshot.vision_settings;
  if (snapshot.revision !== undefined) changes.providers_revision = snapshot.revision;
  queue.confirmed = {...queue.confirmed, ...changes};
  for (const pending of queue.pending) {
    pending.providerChanges = {...pending.providerChanges, ...changes};
  }
  publishConfig(queue);
}

// While a probe or its config refresh is pending, retain only the IDs and availability needed
// for sending. No addresses, names, credential hints or capability payloads.
function chatProvider(provider: ProviderItem): ProviderItem {
  const safe = {
    id: provider.id, enabled: provider.enabled !== false, catalog_emptied: emptyModelCatalog(provider),
    name: "", base_url: "", protocol: "", template: "", requires_key: false,
    models: (provider.models ?? []).map(m => ({id: m.id, name: "", enabled: m.enabled !== false})),
  };
  return safe;
}

// Discard the previous permission's confirmation baseline, including responses
// still in flight. Keep chat usable while waiting for the server's new view.
export function refreshConfigAccess(chatOnly: boolean, reload: boolean | "unverified" = true) {
  const access = invalidateConfigWrites();
  chatOnlyAccess = chatOnly;
  configAccessUnverified.value = reload === "unverified";
  configQueue = undefined;
  if (chatOnly) clearTurnWaiting();
  const previous = configSignal.peek();
  configAccessRefreshing.value = reload === true && !!previous;
  if (!previous) return;
  if (chatOnly) {
    const memory = {...previous.memory_settings};
    delete memory.summarizer_prompt;
    const voice = {...previous.voice_settings};
    delete voice.tts_engine;
    delete voice.gsv_root;
    delete voice.cosyvoice_runtime_dir;
    configSignal.value = {...previous, memory_settings: memory, voice_settings: voice,
      providers: reload === false ? [] : previous.providers?.map(chatProvider),
      providers_revision: undefined, vision_settings: undefined, remote_settings: undefined, update_settings: undefined};
  } else if (previous.providers_revision !== undefined ||
      previous.providers?.some(p => p.has_api_key !== undefined || p.key_hint !== undefined)) {
    // A restricted view's revision cannot authorize removal after reauthorization.
    configSignal.value = {...previous, providers_revision: undefined,
      providers: previous.providers?.map(({has_api_key, key_hint, ...provider}) => provider)};
  }
  if (reload !== true) return;
  const asrAtRead = previous.voice_settings?.asr_enabled;
  const current = captureCharacterContext();
  void api.getConfig().then(cfg => {
    if (!current() || access !== configAccessRevision || configQueue ||
        (cfg.active_character_id && cfg.active_character_id !== activeCharacterSignal.peek()?.id)) return;
    // An ASR event replaces the config object independently of server writes.
    const asr = configSignal.peek()?.voice_settings?.asr_enabled;
    configSignal.value = asr === asrAtRead ? cfg : {...cfg, voice_settings: {...cfg.voice_settings, asr_enabled: asr}};
  }).catch(() => {
    if (current() && access === configAccessRevision && !configQueue) {
      statusNoticeSignal.value = "权限已变更，配置刷新失败，请重新加载。";
    }
  }).finally(() => {
    if (access === configAccessRevision) configAccessRefreshing.value = false;
  });
}

async function writeConfig(patch: SettingsPatch, current: () => boolean, optimistic: boolean, verify?: () => Promise<void>) {
  if (!current()) return;
  const selectsModel = modelSelectionKeys.some(key => patch[key] !== undefined);
  if (configAccessUnverified.peek() || (chatOnlyAccess && selectsModel)) throw new DOMException("配置权限已变更", "AbortError");
  if (selectsModel) markModelSelectionWrite();
  const queue = currentConfigQueue();
  const item: PendingConfig = { preview: optimistic ? patch : undefined };
  queue.pending.push(item);
  if (optimistic) applyOptimisticConfigPatch(patch);
  try {
    const updated = await api.patchConfig(patch, activeCharacterSignal.peek()?.id, () => {
      if (verify && !current()) throw new DOMException("对话已变更", "AbortError");
      // A save that completed while this PATCH waited in the queue is older
      // than its response. Only protect snapshots received after dispatch.
      item.providerChanges = undefined;
    }, verify);
    const index = queue.pending.indexOf(item);
    if (index >= 0) {
      if (selectsModel) markModelSelectionWrite();
      if (item.providerChanges) {
        // Keep newer provider data while accepting selections explicitly written by this PATCH.
        const changes = item.providerChanges;
        for (const key of modelSelectionKeys) {
          if (patch[key] !== undefined) delete changes[key];
        }
        queue.confirmed = {...updated, ...changes};
      } else if (!chatOnlyAccess && Array.isArray(updated.providers)) {
        queue.confirmed = {...updated, providers: confirmedProviders(updated.providers, queue.confirmed?.providers)};
      } else {
        queue.confirmed = updated;
      }
      queue.pending.splice(0, index + 1);
    }
  } finally {
    const index = queue.pending.indexOf(item);
    if (index >= 0) queue.pending.splice(index, 1);
    if (configQueue === queue && queue.generation === characterGeneration.peek() && current()) publishConfig(queue);
  }
}

export function patchVisualConfigOptimistic(patch: SettingsPatch, current = captureCharacterContext()) {
  return writeConfig(patch, current, true);
}

export function patchCurrentConfig(patch: SettingsPatch, current = captureCharacterContext(), verify?: () => Promise<void>) {
  return writeConfig(patch, current, false, verify);
}

export function normalizeQuickReplies(items: UserConfig["quick_replies"] | undefined): QuickReplyItem[] {
  if (!Array.isArray(items)) return [];
  return items.map((it, idx) => {
    if (typeof it === "string") {
      const label = it.length > 12 ? `${it.slice(0, 12)}…` : it;
      return { id: `qr_${idx}`, label, text: it, category: "常用", enabled: true, send_mode: "send" as const };
    }
    return {
      id: it.id || `qr_${idx}`,
      label: it.label || it.text || `快捷 ${idx + 1}`,
      text: it.text || it.label || "",
      category: it.category || "常用",
      enabled: it.enabled !== false,
      send_mode: it.send_mode === "fill" ? "fill" : "send",
    };
  });
}

export function applySessionDetailToStore(detail: SessionDetailResponse): boolean {
  const character = activeCharacterSignal.peek()?.id;
  if (!character || !detail.session?.id || detail.session.character_id !== character) return false;
  batch(() => applyTimeline(detail));
  return true;
}

let localSequence = 0;
let pendingUser: MessageItem | undefined;
let submission: { row: MessageItem; accepted: boolean } | undefined;
let pendingSwipe: SwipeItem | undefined;

// Only a dispatched POST can be confirmed by a local chat start. Its token
// survives a fast terminal event and stays distinct from later admissions.
export function trackSubmission(row: MessageItem) {
  submission = { row, accepted: false };
  return submission;
}

export function confirmSubmission() {
  if (submission && submission.row === pendingUser) submission.accepted = true;
}

export function resetPendingTurn() {
  if (usageReceipts.peek().size) usageReceipts.value = new Map();
  pendingUser = undefined;
  submission = undefined;
  pendingSwipe = undefined;
  admissionPendingSignal.value = false;
  stoppingSignal.value = false;
}

function emptySwipe(messageId: string, id: string, index: number): SwipeItem {
  return { id, message_id: messageId, swipe_index: index, segments: [], display_text: "", raw_content: "",
    thought_text: "", model_id: "", prompt_tokens: 0, cached_tokens: 0, completion_tokens: 0 };
}

export function appendPendingUser(session: SessionInfo, draft: Draft) {
  const messages = messagesSignal.peek();
  const id = "pending-user-" + ++localSequence;
  const now = new Date().toISOString();
  const text = draft.text.trim();
  const row = {
    id, session_id: session.id, branch_id: session.active_branch_id, role: "user" as const,
    seq: (messages.at(-1)?.seq ?? -1) + 1, is_hidden: 0, active_swipe_index: 0, created_at: now, updated_at: now,
    swipes: [{...emptySwipe(id, id, 0), display_text: text, raw_content: text, attachments: draft.attachments}],
    capabilities: {can_edit: false, can_delete: false, can_regen: false, can_switch_swipe: false, reason: "发送中…"},
  };
  pendingUser = row;
  messagesSignal.value = [...messages, row];
  return row;
}

export function settlePendingUser(row: MessageItem | undefined, serverId?: string | null) {
  if (!row || pendingUser !== row) return;
  pendingUser = undefined;
  submission = undefined;
  const messages = messagesSignal.peek();
  const index = messages.indexOf(row);
  if (index < 0) return;
  const next = messages.slice();
  if (!serverId || messageIndex(serverId) >= 0) next.splice(index, 1);
  else next[index] = { ...row, id: serverId, swipes: [{ ...row.swipes[0], message_id: serverId }] };
  messagesSignal.value = next;
}

const messageIndices = new WeakMap<MessageItem[], Map<string, number>>();
export function messageIndex(id: string): number {
  const messages = messagesSignal.peek();
  let indices = messageIndices.get(messages);
  if (!indices) {
    const lookup = new Map<string, number>();
    messages.forEach((m, i) => lookup.set(m.id, i));
    messageIndices.set(messages, lookup);
    indices = lookup;
  }
  return indices.get(id) ?? -1;
}

export function replaceMessage(index: number, row: MessageItem) {
  const messages = messagesSignal.peek();
  const next = messages.slice();
  next[index] = row;
  const indices = messageIndices.get(messages);
  if (indices && messages[index].id === row.id) messageIndices.set(next, indices);
  messagesSignal.value = next;
}

export function reserveReplySwipe(messageId: string, id: string, index?: number) {
  const row = messagesSignal.peek()[messageIndex(messageId)];
  if (!row || !id || row.swipes.some(sw => sw.id === id)) return;
  if (pendingSwipe?.id === id) {
    if (index !== undefined) pendingSwipe.swipe_index = index;
    return;
  }
  const next = row.swipes.reduce((maximum, sw) => Math.max(maximum, sw.swipe_index + 1), 0);
  pendingSwipe = emptySwipe(messageId, id, index ?? next);
}

export function takeReplySwipe(messageId: string, id: string) {
  if (pendingSwipe?.message_id !== messageId || pendingSwipe.id !== id) return;
  const swipe = pendingSwipe;
  pendingSwipe = undefined;
  return swipe;
}

export function syncCurrentSummary() {
  const session = activeSessionSignal.peek();
  if (!session) return;
  const messages = messagesSignal.peek();
  let count = 0;
  let preview = "";
  for (let i = messages.length - 1; i >= 0; i--) {
    const m = messages[i];
    if (m.is_hidden || m === pendingUser) continue;
    count++;
    if (!preview && m.role !== "system") {
      preview = (m.swipes.find(sw => sw.swipe_index === m.active_swipe_index) ?? m.swipes[0])?.display_text || "";
    }
  }
  const sessions = sessionsSignal.peek();
  const index = sessions.findIndex(item => item.id === session.id);
  const summary = {...sessions[index], ...session, message_count: count, last_message_preview: preview.slice(0, 160),
    branch_count: branchesSignal.peek().length};
  if (index < 0) sessionsSignal.value = [summary, ...sessions];
  else if (!sameValue(sessions[index], summary)) {
    const next = sessions.slice();
    next[index] = summary;
    sessionsSignal.value = next;
  }
  const branches = branchesSignal.peek();
  const branch = branches.find(b => b.id === session.active_branch_id);
  if (branch && branch.message_count !== count) {
    branchesSignal.value = branches.map(b => b === branch ? {...b, message_count: count} : b);
  }
}

// JSON history is a fresh object graph on every read. Keep the identity of
// unchanged rows, including attachments and individual audio revisions.
function sameValue(a: unknown, b: unknown): boolean {
  if (a === b) return true;
  if (!a || !b || typeof a !== "object" || typeof b !== "object") return false;
  if (Array.isArray(a)) return Array.isArray(b) && a.length === b.length && a.every((v, i) => sameValue(v, b[i]));
  if (Array.isArray(b)) return false;
  const keys = Object.keys(a);
  return keys.length === Object.keys(b).length &&
    keys.every(k => Object.hasOwn(b, k) && sameValue((a as Record<string, unknown>)[k], (b as Record<string, unknown>)[k]));
}

function applyTimeline(detail: SessionDetailResponse): void {
  const previous = activeSessionSignal.peek();
  const branch = detail.active_branch_id ?? detail.session.active_branch_id;
  if (previous?.id !== detail.session.id || previous?.active_branch_id !== branch) {
    timelineGeneration.value++;
    resetPendingTurn();
    clearReplyFailure();
    endStreaming();
    readingHistorySignal.value = false;
    avatarStateSignal.value = null;
    activeSegmentSignal.value = null;
  }
  openConversationDraft(detail.session.character_id || activeCharacterSignal.peek()?.id || "", detail.session.id);
  if (detail.history_cursor && detail.active_branch_id === detail.session.active_branch_id) {
    historyCursors.set(detail.session, detail.history_cursor);
  } else {
    historyCursors.delete(detail.session);
  }
  activeSessionSignal.value = detail.session;
  branchesSignal.value = detail.branches;
  const prev = messagesSignal.peek();
  const sameTimeline = prev[0]?.session_id === detail.session.id && prev[0]?.branch_id === branch;
  // A refresh can see the reserved user row before POST returns its ID.
  // Match only a new row at the expected sequence, never a repeated old text.
  let incomingMessages = detail.messages;
  const optimistic = pendingUser;
  if (optimistic && !incomingMessages.some(m => m.seq === optimistic.seq && m.role === "user" &&
      m.swipes[0]?.display_text === optimistic.swipes[0].display_text)) {
    incomingMessages = [...incomingMessages, optimistic];
  }
  if (!sameTimeline) {
    messagesSignal.value = incomingMessages;
    syncCurrentSummary();
    return;
  }
  let shifted: Map<string, MessageItem> | undefined;
  const next = incomingMessages.map((m, i) => {
    if (prev[i] === m) return m;
    const old = (!prev[i] && !shifted) || prev[i]?.id === m.id ? prev[i]
      : (shifted ??= new Map(prev.map(pm => [pm.id, pm]))).get(m.id);
    if (!old) return m;
    if (sameValue(old, m)) return old;
    const prevSwipeById = new Map(old.swipes.map(sw => [sw.id, sw]));
    const swipes = m.swipes.map((sw) => {
      const prevSw = prevSwipeById.get(sw.id);
      if (prevSw && (prevSw.raw_content || "") !== (sw.raw_content || "")) {
        return sw;
      }
      const cached = prevSw?.segments || [];
      const incoming = sw.segments || [];
      if (!cached.length) return sw;
      const byIdx = new Map<number, SpeechSegment>();
      for (const s of cached) byIdx.set(s.seg_idx, s);
      for (const s of incoming) {
        const old = byIdx.get(s.seg_idx);
        if (!old || s.revision >= old.revision) {
          const preservedSynth =
            old && old.revision === s.revision && old.synthesis_ms && !s.synthesis_ms
              ? { synthesis_ms: old.synthesis_ms }
              : {};
          byIdx.set(s.seg_idx, { ...s, ...preservedSynth });
        }
      }
      return { ...sw, segments: Array.from(byIdx.values()).sort((a, b) => a.seg_idx - b.seg_idx) };
    });
    return { ...m, swipes };
  });
  if (next.length !== prev.length || next.some((m, i) => m !== prev[i])) messagesSignal.value = next;
  syncCurrentSummary();
}

/** Segments can precede the first history refresh. Only reject an actual stale revision. */
export function upsertSegmentInMessages(messageId: string, incomingSeg: SpeechSegment): boolean {
  const index = messageIndex(messageId);
  if (index < 0) return true;
  const msg = messagesSignal.peek()[index];
  const pos = msg.swipes.findIndex(sw => sw.id === incomingSeg.swipe_id);
  const sw = pos >= 0 ? msg.swipes[pos] : pendingSwipe;
  if (!sw || sw.id !== incomingSeg.swipe_id || (pos < 0 && sw.message_id !== messageId)) return true;
  const old = sw.segments?.find(s => s.seg_idx === incomingSeg.seg_idx);
  if (old && old.revision > incomingSeg.revision) return false;
  // Stream end and whole-clip playback still need separate audio callbacks.
  if (old && old.revision === incomingSeg.revision && old.audio_url === incomingSeg.audio_url &&
      (!incomingSeg.synthesis_ms || old.synthesis_ms === incomingSeg.synthesis_ms)) return true;
  const segments = old ? sw.segments.map(s => s === old ? incomingSeg : s)
    : [...(sw.segments || []), incomingSeg].sort((a, b) => a.seg_idx - b.seg_idx);
  if (pos < 0) pendingSwipe = { ...sw, segments };
  else {
    const swipes = msg.swipes.slice();
    swipes[pos] = { ...sw, segments };
    replaceMessage(index, { ...msg, swipes });
  }
  return true;
}

/** Refresh avatar adapters and outfit manifests from backend and update global store signals. */
export async function refreshAvatars(options?: {
  signal?: AbortSignal;
  throwOnError?: boolean;
}): Promise<{
  adapters: AvatarAdapterDescriptor[];
  manifests: AvatarManifestItem[];
} | null> {
  try {
    const current = captureCharacterContext();
    if (!current()) return null;
    const res = await api.getAvatars(options?.signal);
    if (options?.signal?.aborted || !current()) return null;
    if (Array.isArray(res.adapters)) avatarAdaptersSignal.value = res.adapters;
    if (Array.isArray(res.manifests)) avatarManifestsSignal.value = res.manifests;
    return {
      adapters: Array.isArray(res.adapters) ? res.adapters : avatarAdaptersSignal.value,
      manifests: Array.isArray(res.manifests) ? res.manifests : avatarManifestsSignal.value,
    };
  } catch (err) {
    if (options?.throwOnError) throw err;
    return null;
  }
}

/** Immediately reflect one updated or uploaded StageOutfitItem inside avatarManifestsSignal. */
export function syncStageOutfitInStore(outfit: StageOutfitItem): void {
  if (avatarManifestsSignal.value.length === 0) return;
  avatarManifestsSignal.value = mergeStageOutfitIntoManifests(avatarManifestsSignal.value, outfit);
}

/** Immediately remove a deleted user outfit from avatarManifestsSignal. */
export function removeStageOutfitInStore(outfitId: string): void {
  if (avatarManifestsSignal.value.length === 0) return;
  avatarManifestsSignal.value = avatarManifestsSignal.value.filter(
    (m) => !(m.adapter_id === "unity_stage" && m.id === outfitId),
  );
}
