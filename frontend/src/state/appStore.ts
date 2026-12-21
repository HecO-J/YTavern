import { batch, computed, signal } from "@preact/signals";
import { api } from "../services/api";
import { openConversationDraft } from "./conversationDraft";
import type { ActiveCharacterMeta, CharacterSummary, EmotionLibrary } from "../services/apiAssets";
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
  type QuickReplyItem,
  type SessionDetailResponse,
  type SessionInfo,
  type SettingsPatch,
  type SpeechSegment,
  type StageOutfitItem,
  type ThemesManifest,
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
export const emotionLabels = computed(() => new Map(characterEmotionsSignal.value.map(item => [item.id, item.label])));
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
const historyCursors = new WeakMap<SessionInfo, string>();

export function loadedHistory(sessionId: string) {
  const session = activeSessionSignal.peek();
  if (!session || session.id !== sessionId) return;
  const cursor = historyCursors.get(session);
  if (cursor) return {cursor, branch: session.active_branch_id, messages: messagesSignal.peek()};
}

export const isBusySignal = signal(false);
export const isSpeakingSignal = signal(false);
export const pendingSpeechSignal = signal(false);
export const speechGapSignal = signal(false);
export const isSingingSignal = signal(false);
export const bgmTracksSignal = signal<BgmTrackItem[]>([]);
export const bgmPlayingSignal = signal(false);
export const bgmRequestedSignal = signal(false);
export const bgmCurrentTrackIdSignal = signal("");
export const streamingMsgIdSignal = signal<string | null>(null);
export const streamingTurnIdSignal = signal<number | null>(null);
export const streamingVoiceExpected = signal(false);
export const readingHistorySignal = signal(false);
export const streamingThoughtSignal = signal("");
export const streamingContentSignal = signal("");
export const writingReply = computed(() => streamingContentSignal.value.length > 0);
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
    isBusySignal.value = false;
    streamingTurnIdSignal.value = null;
    streamingVoiceExpected.value = false;
    streamingMsgIdSignal.value = null;
    streamingThoughtSignal.value = "";
    streamingContentSignal.value = "";
    mascotStateHintSignal.value = "";
  });
}

/** Invalidate work immediately, even if a later switch returns to the same character. */
export function beginCharacterSwitch(): void {
  batch(() => {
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

let visualPatchRevision = 0;

export function applyOptimisticConfigPatch(patch: SettingsPatch): UserConfig | null {
  const prev = configSignal.peek();
  if (!prev) return null;
  const next: UserConfig = {
    ...prev,
    ...(patch.active_theme_id !== undefined ? { active_theme_id: patch.active_theme_id } : {}),
    ...(patch.theme_settings ? { theme_settings: { ...prev.theme_settings, ...patch.theme_settings } } : {}),
  };
  configSignal.value = next;
  return prev;
}

export async function patchVisualConfigOptimistic(
  patch: SettingsPatch,
  current = captureCharacterContext(),
): Promise<void> {
  if (!current()) return;
  const rev = ++visualPatchRevision;
  const prev = applyOptimisticConfigPatch(patch);
  try {
    const updated = await api.patchConfig(patch, activeCharacterSignal.peek()?.id);
    if (current() && rev === visualPatchRevision) configSignal.value = updated;
  } catch (err) {
    if (current() && rev === visualPatchRevision && prev) configSignal.value = prev;
    throw err;
  }
}

export async function patchCurrentConfig(patch: SettingsPatch, current = captureCharacterContext()): Promise<void> {
  if (!current()) return;
  const rev = ++visualPatchRevision;
  const updated = await api.patchConfig(patch, activeCharacterSignal.peek()?.id);
  if (current() && rev === visualPatchRevision) configSignal.value = updated;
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

export function applySessionDetailToStore(detail: SessionDetailResponse): void {
  const character = activeCharacterSignal.peek()?.id;
  if (character && detail.session.character_id && detail.session.character_id !== character) return;
  batch(() => applyTimeline(detail));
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
  if (!sameTimeline) {
    messagesSignal.value = detail.messages;
    return;
  }
  let shifted: Map<string, MessageItem> | undefined;
  const next = detail.messages.map((m, i) => {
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
}

/** Segments can precede the first history refresh. Only reject an actual stale revision. */
export function upsertSegmentInMessages(messageId: string, incomingSeg: SpeechSegment): boolean {
  const messages = messagesSignal.peek();
  const index = messages.findIndex(m => m.id === messageId);
  if (index < 0) return true;
  const msg = messages[index];
  const swipes = msg.swipes.slice();
  const pos = swipes.findIndex(sw => sw.id === incomingSeg.swipe_id);
  if (pos < 0) return true;
  const sw = swipes[pos];
  const segments = (sw.segments || []).slice();
  const old = segments.findIndex(s => s.seg_idx === incomingSeg.seg_idx);
  if (old >= 0 && segments[old].revision > incomingSeg.revision) return false;
  if (old >= 0) segments[old] = incomingSeg;
  else {
    segments.push(incomingSeg);
    segments.sort((a, b) => a.seg_idx - b.seg_idx);
  }
  swipes[pos] = { ...sw, segments };
  const next = messages.slice();
  next[index] = { ...msg, swipes };
  messagesSignal.value = next;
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
