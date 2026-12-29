import type {
  AvatarAdapterDescriptor,
  AvatarManifestItem,
  BgmTrackItem,
  ChatAttachment,
  HealthInfo,
  MessageEdit,
  OutfitOverrideTuning,
  PromptInspectResponse,
  ProtocolSpec,
  SessionDetailResponse,
  SessionInfo,
  StageOutfitItem,
  ThemesManifest,
  TtsEngine,
  UpdateSettings,
  VoiceChoice,
  UserConfig,
} from "../types";
import { getDesktopApi } from "../utils/desktopBridge";
import { apiAssets, characterAssetUrl, enqueueConfigWrite } from "./apiAssets";
import { requestJson } from "./apiHttp";
import { livingMemoryApi } from "./apiLivingMemory";
import type { VisionFrame } from "./apiVision";

export interface CompanionTurn {
  live_voice_call?: boolean;
  turn_source?: "chat" | "proactive" | "screen_watch";
  vision_frames?: VisionFrame[];
}

// Per document, so duplicating a chat tab never duplicates a requested voice.
export const playbackClient = globalThis.crypto?.randomUUID?.() ?? Math.random().toString(36).slice(2);

let playbackRevision = 0;
export function invalidatePlaybackDetail() { playbackRevision++; }

export { enqueueConfigWrite };

function patchConfig(payload: Record<string, unknown>, characterId?: string, onDispatch?: () => void,
    verify?: () => Promise<void>) {
  const body = JSON.stringify({...payload, expected_character_id: characterId});
  return enqueueConfigWrite(() => {
    onDispatch?.();
    return requestJson<UserConfig>("/api/config", {
      method: "PATCH", headers: {"Content-Type": "application/json"}, body,
    });
  }, verify);
}

export interface LogSource { id: string; name: string; recent_errors: number; exists?: boolean; last_updated?: string }
export interface LogEntry { source: string; timestamp: string; level: string; message: string }
export interface Capacity { used_bytes: number; total_bytes: number }
export interface PerformanceSample {
  sampled_at: number; cpu_percent: number | null; cpu_available: boolean;
  memory: Capacity | null; disk: Capacity | null;
  gpus: Array<{name: string; percent: number | null; memory: Capacity | null}>;
}
export interface Diagnostics {
  run_started_at?: string;
  sources: LogSource[];
  services: { backend: string; voice: string; stage: { status: string; fps: number | null } };
}

export interface UpdateStatus {
  state: "idle" | "unbound" | "checking" | "latest" | "available" | "manual" | "downloading" | "ready" | "applying" | "error";
  message: string;
  last_checked_at: string;
  version: string;
  notes: string;
  url: string;
}

export interface AboutInfo {
  name: string;
  version: string;
  api_version: string;
  frontend_version: string;
  python_version: string;
  repository: string;
  license: string;
  credits: string[];
  character: { id: string; name: string; source: string };
  pack_updates?: Array<{ id: string; version: string; update_repo: string; read_only: true }>;
  local: boolean;
  update_settings: UpdateSettings;
  status: UpdateStatus;
}

export const api = {
  about: (signal?: AbortSignal) => requestJson<AboutInfo>("/api/about", {signal, cache: "no-store"}),
  checkUpdate: () => requestJson<UpdateStatus>("/api/about/check-update", {method: "POST"}),
  applyUpdate: () => requestJson<UpdateStatus>("/api/about/apply-update", {method: "POST"}),
  livingMemory: livingMemoryApi,
  performance: (signal: AbortSignal) => requestJson<PerformanceSample>("/api/logs/performance", { signal }),
  logSources: (signal?: AbortSignal, history = false) =>
    requestJson<Diagnostics>("/api/logs/sources" + (history ? "?history=true" : ""), {signal}),
  logEntries: (source: string, level: string, q: string, signal?: AbortSignal, history = false) =>
    requestJson<{entries: LogEntry[]}>("/api/logs/entries?" +
      new URLSearchParams({source, level, q, limit: "100", history:String(history)}), {signal}),
  restartStage: async () => {
    const bridge = getDesktopApi();
    if (!bridge) return requestJson("/api/stage/restart", {method: "POST"});
    const result = await bridge.restart_stage() as {ok?: boolean} | null;
    if (!result || result.ok === false) throw new Error("舞台未能重启");
  },
  exportLogs: async (history = false) => {
    const response = await fetch("/api/logs/export" + (history ? "?history=true" : ""), {method: "POST"});
    if (!response.ok) throw new Error("排查包导出失败");
    const url = URL.createObjectURL(await response.blob());
    const link = document.createElement("a");
    link.href = url;
    link.download = response.headers.get("Content-Disposition")?.match(/filename="([\w.-]+\.zip)"/i)?.[1] || "ytavern-diagnostics.zip";
    document.body.append(link);
    link.click();
    link.remove();
    window.setTimeout(() => URL.revokeObjectURL(url), 1000);
  },
  health: (signal?: AbortSignal) => requestJson<HealthInfo>("/api/health", {signal}),
  switchVoiceEngine: (engine: VoiceChoice) =>
    requestJson<{ ok: boolean; engine: TtsEngine; error: string; health: HealthInfo }>("/api/voice/engine", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ engine }),
    }),
  getConfig: () => requestJson<UserConfig>("/api/config"),
  listBgm: async (characterId?: string) => {
    const q = characterId ? `?character_id=${encodeURIComponent(characterId)}` : "";
    return (await requestJson<{tracks: BgmTrackItem[]}>(`/api/bgm${q}`)).tracks;
  },
  uploadBgm: (file: File, title?: string, moodTag?: string, characterId?: string) => {
    const body = new FormData();
    body.append("file", file);
    if (title) body.append("title", title);
    if (moodTag) body.append("mood_tag", moodTag);
    const q = characterId ? `?character_id=${encodeURIComponent(characterId)}` : "";
    return requestJson<BgmTrackItem>(`/api/bgm/upload${q}`, {method: "POST", body});
  },
  addBgmFromSong: (songId: string, track: "instrumental" | "full", moodTag?: string, characterId?: string) => {
    const q = characterId ? `?character_id=${encodeURIComponent(characterId)}` : "";
    return requestJson<BgmTrackItem>(`/api/bgm/from_song${q}`, {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({song_id: songId, track, mood_tag: moodTag || ""}),
    });
  },
  updateBgm: (id: string, patch: Partial<Pick<BgmTrackItem, "title" | "mood_tag">> & {position?: number}, characterId?: string) => {
    const q = characterId ? `?character_id=${encodeURIComponent(characterId)}` : "";
    return requestJson<BgmTrackItem>(`/api/bgm/${encodeURIComponent(id)}${q}`, {
      method: "PATCH",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify(patch),
    });
  },
  deleteBgm: (id: string, characterId?: string) => {
    const q = characterId ? `?character_id=${encodeURIComponent(characterId)}` : "";
    return requestJson<{ok: boolean}>(`/api/bgm/${encodeURIComponent(id)}${q}`, {method: "DELETE"});
  },
  bgmAudioUrl: (id: string, characterId?: string) => {
    const q = characterId ? `?character_id=${encodeURIComponent(characterId)}` : "";
    return `/api/bgm/${encodeURIComponent(id)}/audio${q}`;
  },
  patchConfig,
  getAttachmentCapabilities: (signal?: AbortSignal) =>
    requestJson<{
      max_size_mb: number;
      accept: string;
      extensions: string[];
      parsers: Array<{ parser_id: string; kind: string; label: string; extensions: string[] }>;
    }>("/api/attachments/capabilities", {signal}),
  getLlmProtocols: (signal?: AbortSignal) => requestJson<{ protocols: ProtocolSpec[] }>("/api/llm/protocols", { signal }),
  getThemes: () => requestJson<ThemesManifest>("/api/themes"),
  uploadWallpaper: (file: File, characterId: string) =>
    requestJson<{ url: string; label: string }>(`/api/themes/upload?filename=${encodeURIComponent(file.name)}&pack=${encodeURIComponent(characterId)}`, {
      method: "POST",
      body: file,
    }),
  uploadPortrait: (file: File, characterId: string) =>
    requestJson<{ url: string; label: string }>(
      `/api/themes/upload?kind=portrait&filename=${encodeURIComponent(file.name)}&pack=${encodeURIComponent(characterId)}`,
      { method: "POST", body: file }
    ),
  getAvatars: (signal?: AbortSignal) => requestJson<{ pack_id?: string; adapters: AvatarAdapterDescriptor[]; manifests?: AvatarManifestItem[] }>("/api/avatars", { signal }),
  listStageOutfits: () => requestJson<{ outfits: StageOutfitItem[] }>("/api/stage/outfits"),
  uploadStageVrm: (file: File) =>
    requestJson<{ outfit: StageOutfitItem }>(`/api/stage/outfits/upload?filename=${encodeURIComponent(file.name)}`, {
      method: "POST",
      body: file,
    }),
  deleteStageOutfit: (id: string, pack?: string) =>
    requestJson<{ ok: boolean; deleted_id: string; active_outfit_id: string }>(
      characterAssetUrl(`/api/stage/outfits/${encodeURIComponent(id)}`, pack),
      { method: "DELETE" },
    ),
  patchOutfitOverrides: (id: string, patch: Partial<OutfitOverrideTuning>, characterId?: string) =>
    requestJson<{ outfit: StageOutfitItem }>(characterAssetUrl(`/api/stage/outfits/${encodeURIComponent(id)}/overrides`, characterId), {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(patch),
    }),
  resetOutfitOverrides: (id: string, characterId?: string) =>
    requestJson<{ outfit: StageOutfitItem }>(characterAssetUrl(`/api/stage/outfits/${encodeURIComponent(id)}/overrides`, characterId), {
      method: "DELETE",
    }),

  listSessions: () => requestJson<{ sessions: SessionInfo[] }>("/api/sessions?ensure_default=1"),
  createSession: (payload: Partial<SessionInfo>) =>
    requestJson<SessionDetailResponse>("/api/sessions", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    }),
  getSession: async (sessionId: string, branchId?: string,
      base?: {cursor: string; branch: string; messages: SessionDetailResponse["messages"]}, signal?: AbortSignal) => {
    const url = `/api/sessions/${encodeURIComponent(sessionId)}${branchId ? `?branch_id=${encodeURIComponent(branchId)}` : ""}`;
    for (;;) {
      const revision = playbackRevision;
      const detail = await requestJson<SessionDetailResponse & {history_from_seq?: number}>(url, {
        signal,
        headers: {"X-History-Cursor": base?.cursor ?? "start"},
      });
      if (detail.session?.id !== sessionId || !Array.isArray(detail.messages) || !Array.isArray(detail.branches)) {
        throw new Error("对话内容与当前选择不符，请重新打开。");
      }
      if (revision !== playbackRevision) {
        base = undefined;
        continue;
      }
      const start = detail.history_from_seq;
      if (start == null) return detail;
      if (!base) throw new Error("对话记录同步不完整，请刷新后重试。");
      if (detail.active_branch_id !== base.branch ||
          !Number.isSafeInteger(start) || start <= 0 || !base.cursor.startsWith(`${start}.`) ||
          detail.messages.some(m => m.seq < start || m.branch_id !== base!.branch || m.session_id !== sessionId)) {
        base = undefined;
        continue;
      }
      // The server has checked the exact prefix in the same snapshot as this tail.
      let end = base.messages.length;
      while (end && base.messages[end - 1].seq >= start) end--;
      detail.messages = base.messages.slice(0, end).concat(detail.messages);
      return detail;
    }
  },
  previewBranch: (sessionId: string, branchId: string, signal?: AbortSignal) =>
    requestJson<{
      branch_id: string;
      message_count: number;
      recent: Array<{ id: string; seq: number; role: string; display_text: string }>;
    }>(`/api/sessions/${encodeURIComponent(sessionId)}/branches/${encodeURIComponent(branchId)}/preview`, {signal}),
  patchSession: (sessionId: string, payload: Record<string, unknown>) =>
    requestJson<SessionDetailResponse>(`/api/sessions/${encodeURIComponent(sessionId)}`, {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    }),
  deleteSession: (sessionId: string) =>
    requestJson<{ ok: boolean }>(`/api/sessions/${encodeURIComponent(sessionId)}`, { method: "DELETE" }),
  recycleSessions: (character_id: string, session_ids: string[]) =>
    requestJson<{ moved: number }>("/api/sessions/test/batch", {
      method: "DELETE", headers: {"Content-Type":"application/json"}, body: JSON.stringify({character_id, session_ids}),
    }),
  listRecycled: (signal?: AbortSignal) =>
    requestJson<{sessions: SessionInfo[]}>("/api/sessions/test/trash", {signal}),
  changeLibraryItem: (action: "restore" | "unarchive" | "purge", character_id: string, session_id: string) =>
    requestJson<{ok: boolean}>("/api/sessions/test/" + (action === "purge" ? "trash" : action), {
      method: action === "purge" ? "DELETE" : "POST", headers: {"Content-Type":"application/json"},
      body: JSON.stringify({character_id, session_id}),
    }),
  listBranches: (sessionId: string, signal?: AbortSignal) =>
    requestJson<{ session_id: string; active_branch_id: string; branches: import("../types").BranchItem[] }>(
      `/api/sessions/${encodeURIComponent(sessionId)}/branches`, {signal}
    ),
  renameBranch: (sessionId: string, branchId: string, name: string) =>
    requestJson<{ ok: boolean; branches: import("../types").BranchItem[] }>(
      `/api/sessions/${encodeURIComponent(sessionId)}/branches/${encodeURIComponent(branchId)}`,
      { method: "PATCH", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ name }) }
    ),
  deleteBranch: (sessionId: string, branchId: string) =>
    requestJson<{ ok: boolean; active_branch_id: string; branches: import("../types").BranchItem[] }>(
      `/api/sessions/${encodeURIComponent(sessionId)}/branches/${encodeURIComponent(branchId)}`,
      { method: "DELETE" }
    ),

  createBranch: (
    sessionId: string,
    payload: { name: string; source_branch_id?: string; fork_from_message_id?: string; is_checkpoint?: boolean; switch_to?: boolean }
  ) =>
    requestJson<{ branch_id: string } & SessionDetailResponse>(
      `/api/sessions/${encodeURIComponent(sessionId)}/branches`,
      {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      }
    ),

  swipeMessage: (messageId: string, payload: { swipe_index?: number; delta?: number }) =>
    requestJson<{ ok: boolean; active_swipe_index: number; total_swipes: number }>(
      `/api/messages/${encodeURIComponent(messageId)}/swipe`,
      {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      }
    ),
  editMessage: (messageId: string, payload: Partial<MessageEdit> & { is_hidden?: boolean }) =>
    requestJson<{ ok: boolean }>(`/api/messages/${encodeURIComponent(messageId)}`, {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    }),
  deleteMessage: (messageId: string, truncateAfter = false) =>
    requestJson<{ ok: boolean }>(
      `/api/messages/${encodeURIComponent(messageId)}?truncate_after=${truncateAfter ? 1 : 0}`,
      { method: "DELETE" }
    ),

  uploadAttachment: (file: File, signal?: AbortSignal, characterId = "") =>
    requestJson<ChatAttachment>(`/api/chat/upload?filename=${encodeURIComponent(file.name)}&pack=${encodeURIComponent(characterId)}&draft=true`, {
      method: "POST", signal,
      body: file,
    }),
  discardDraftUpload: (attachment: ChatAttachment, character_id: string) =>
    requestJson<{removed:boolean}>("/api/chat/discard-draft-upload", {
      method:"POST", headers:{"Content-Type":"application/json"},
      body:JSON.stringify({character_id, stored_name:attachment.stored_name, draft_token:attachment.draft_token}),
    }),

  sendMessage: (sessionId: string, branchId: string, text: string, attachments: ChatAttachment[] = [], enableTts?: boolean, companion?: CompanionTurn, signal?: AbortSignal) =>
    requestJson<{
      skipped?: boolean;
      turn_id: number;
      epoch: number;
      branch_id: string;
      user_message_id: string | null;
      assistant_message_id: string;
      swipe_id: string;
      swipe_index: number;
    }>("/api/chat/send", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ ...companion, session_id: sessionId, branch_id: branchId, text, attachments, enable_tts: enableTts, playback_client: playbackClient }),
      signal,
    }),
  regenerateMessage: (sessionId: string, branchId: string, messageId: string, enableTts?: boolean, liveCall = false) =>
    requestJson<{
      turn_id: number;
      epoch: number;
      assistant_message_id: string;
      swipe_id: string;
      swipe_index: number;
    }>("/api/chat/regenerate", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ session_id: sessionId, branch_id: branchId, message_id: messageId, enable_tts: enableTts, live_voice_call: liveCall, playback_client: playbackClient }),
    }),
  reportPlayback: (session: string, turn: number, message: string, swipe: string, completed: number) =>
    requestJson("/api/chat/playback-progress", {
      method: "POST", headers: {"Content-Type": "application/json"},
      body: JSON.stringify({session_id: session, turn_id: turn, message_id: message, swipe_id: swipe,
        playback_client: playbackClient, last_completed_seg_idx: completed}), keepalive: true,
    }),
  abortGeneration: (sessionId: string, cut?: import("./audioQueue").PlaybackCut | null, turnId?: number | null) =>
    requestJson<{ ok: boolean; epoch: number }>("/api/chat/abort", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ session_id: sessionId, turn_id: turnId ?? undefined, ...(cut && {
        turn_id: cut.turn_id, truncated_message_id: cut.message_id, truncated_swipe_id: cut.swipe_id,
        last_completed_seg_idx: cut.last_completed_seg_idx, active_seg_idx: cut.active_seg_idx,
        played_ratio: cut.played_ratio, playback_client: playbackClient,
      }) }),
    }),
  inspectPrompt: (sessionId: string, draftText: string, attachments: ChatAttachment[] = [], signal?: AbortSignal) =>
    requestJson<PromptInspectResponse>("/api/chat/inspect", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ session_id: sessionId, draft_text: draftText, attachments }),
      signal,
    }),
  synthesizeVoice: (payload: {
    session_id: string;
    message_id: string;
    swipe_id?: string;
    seg_idx?: number;
    emotion_id?: string;
    speed?: number;
  }, client: string = playbackClient) =>
    requestJson<{ turn_id: number; epoch: number; queued_segments: number }>("/api/voice/synthesize", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ ...payload, playback_client: client }),
    }),
  async transcribeAsrAudio(audioBlob: Blob, filename = "voice.wav", signal?: AbortSignal) {
    const request = new AbortController();
    const cancel = () => request.abort();
    if (signal?.aborted) cancel();
    signal?.addEventListener("abort", cancel, {once:true});
    const timer = window.setTimeout(cancel, 250000);
    try {
      return await requestJson<{ text: string; duration_ms: number; device: string }>(
        `/api/voice/asr?filename=${encodeURIComponent(filename)}`,
        {method:"POST", body:audioBlob, signal:request.signal},
      );
    } finally {
      window.clearTimeout(timer);
      signal?.removeEventListener("abort", cancel);
    }
  },
  exportAudioSrt: (sessionId: string, branchId: string, messageId?: string, signal?: AbortSignal) =>
    requestJson<{
      wav_url: string;
      srt_url: string;
      segment_count: number;
      missing_segments?: number;
      duration_ms: number;
    }>(
      `/api/sessions/${encodeURIComponent(sessionId)}/export?format=wav_srt&branch_id=${encodeURIComponent(branchId)}${
        messageId ? `&message_id=${encodeURIComponent(messageId)}` : ""
      }`, { signal }
    ),

  ...apiAssets,
  switchActiveCharacter: (characterId: string) => enqueueConfigWrite(() => apiAssets.switchActiveCharacter(characterId)),
};
