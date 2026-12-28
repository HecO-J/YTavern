import {requestJson} from "./apiHttp";

export type SongMode = "full" | "acapella" | "hum";
export type SongOutcome = "completed" | "stopped" | "barge_in";
export type SongTrackKind = "full" | "vocal" | "vocal_raw" | "instrumental";

export interface SongEntry {
  id: string;
  character_id: string;
  title: string;
  source_stem?: string;
  audio_sha256?: string;
  aliases: string[];
  kind: "song" | "hum_clip";
  full_audio: string;
  vocal_audio: string;
  vocal_revision?: string;
  vocal_source?: "none" | "separated" | "manual";
  vocal_offset_ms?: number;
  vocal_dereverbed?: boolean;
  vocal_raw_backup?: string;
  instrumental_audio?: string;
  instrumental_duration_s?: number;
  separator_model?: string;
  lrc_file: string;
  plain_draft?: boolean;
  lyrics_mode?: "none" | "line" | "word";
  lyrics_source?: "none" | "imported" | "asr" | "aligned" | "edited";
  mouth_cache?: string;
  mouth_cache_sig?: string;
  duration_s: number;
  vocal_duration_s?: number;
  highlight_start_s: number;
  highlight_end_s: number;
  highlight_manual?: boolean;
  highlight_candidates?: {start_s: number; end_s: number; label: string}[];
  vocal_gain_db?: number;
  allow_spontaneous: boolean;
  vocal_status: "none" | "running" | "ready" | "error";
}

export interface SongCuePayload {
  aside?: {text:string; start_s:number; end_s:number};
  /** Non-overlapping voiced intervals on the full song clock, already aligned by the server. */
  vocal_phrases?: [number, number][];
  vocal_offset_ms?: number;
  vocal_audio?: string;
  vocal_revision?: string;
  spontaneous?: boolean;
  emotion?: string;
  gain_db?: number;
  cue_id: string; character_id: string; session_id: string; branch_id: string; playback_client: string;
  song_id: string; title: string; mode: SongMode; audio_url: string; vocal_clip_key: string;
  start_s: number; end_s: number; has_lrc: boolean; turn_id: number; intro_seg_indices: number[];
}

export interface VocalMouth {
  /** Unsigned 8-bit jaw levels on the original vocal timeline. */
  levels: number[];
  /** Signed, interleaved form / pucker / tongue samples, three per jaw level. */
  shapes?: Int8Array;
  fps: number;
  offset_ms: number;
  /** Already aligned to the mix, including for local previews. */
  vocal_phrases?: [number,number][] | null;
}

export interface VocalTiming {
  offset_ms: number;
  stem_phrases?: [number,number][] | null;
}

export interface LrcWord {
  start_s: number;
  end_s: number;
  text: string;
}

export interface LrcLine {
  time_s: number;
  end_s?: number;
  text: string;
  is_meta?: boolean;
  words?: LrcWord[];
}

export interface LyricsPayload {
  lyrics: LrcLine[];
  clip_lines?: (LrcLine & {clip_start_s: number; clip_end_s: number})[];
  raw_text?: string;
  lyrics_mode?: "none" | "line" | "word";
  has_backup?: boolean;
}

export interface AlignmentResult {
  align_queued?: boolean;
  align_error?: string;
  error?: string;
}

export function alignmentFailure(result: AlignmentResult) {
  return result.align_error || result.error || (result.align_queued === true ? "" : "对轴任务未被接受，请稍后重试。");
}

export interface LyricsSaveResult extends AlignmentResult {
  song: SongEntry;
  queued_align: boolean;
  lyrics_saved?: boolean;
}

export interface InstallStatus {
  state: "idle" | "running" | "failed" | "ready" | "local_required";
  device?: "cpu" | "cuda" | null;
  engines?: string[];
  upgrade_available?: boolean;
  dereverb_installed?: boolean;
  asr_model?: string;
  aligner_model?: string;
}

export interface SeparationStatus {
  runtime_installed: boolean;
  runtime_device: "cpu" | "cuda" | null;
  engines?: string[];
  upgrade_available?: boolean;
  dereverb_installed?: boolean;
  lyrics_installed?: boolean;
  asr_model?: string;
  aligner_model?: string;
  active_song_id: string;
  active_stage?: "separate" | "dereverb" | "transcribe" | "align" | "";
  active_engine?: string;
  active_detail?: string;
  queue: string[];
  progress: number;
  batch_total?: number;
  batch_completed?: number;
  tts_paused_for_gpu?: boolean;
  error: string;
  installation: InstallStatus;
  lyrics_installation?: InstallStatus;
}

export interface BatchUploadResult {
  imported: SongEntry[];
  matched_lrc: number;
  skipped: string[];
  errors: string[];
}

type SongEdit = Partial<Pick<SongEntry, "title" | "aliases" | "allow_spontaneous" | "highlight_start_s" | "highlight_end_s" | "vocal_offset_ms">> & {
  position?: number;
  reanalyze_highlight?: boolean;
  resume_auto?: boolean;
};

const songPath = (id: string) => "/" + encodeURIComponent(id);
function url(character: string, path: string) {
  return "/api/songs" + path + "?character_id=" + encodeURIComponent(character);
}
function json<T>(character: string, path: string, method: string, data: unknown, signal?: AbortSignal) {
  return requestJson<T>(url(character, path), {method, headers: {"Content-Type": "application/json"}, body: JSON.stringify(data), signal});
}

// A deadline covers both response headers and body decoding, even on a bridge
// that ignores fetch cancellation. Track changes cancel the same operation.
async function playbackJson<T>(path: string, parent: AbortSignal, timeoutMs: number) {
  const controller = new AbortController();
  const cancel = () => controller.abort();
  const cancelled = new Promise<never>((_, reject) => {
    controller.signal.addEventListener("abort", () => reject(new Error("播放数据请求已取消或超时")), {once:true});
  });
  parent.addEventListener("abort", cancel, {once:true});
  if (parent.aborted) cancel();
  const timer = setTimeout(cancel, timeoutMs);
  try {
    return await Promise.race([cancelled, requestJson<T>(path, {signal:controller.signal, cache:"no-store"})]);
  } finally {
    clearTimeout(timer);
    parent.removeEventListener("abort", cancel);
  }
}

async function fetchSongMouthCurve(character: string, id: string, signal: AbortSignal): Promise<VocalMouth> {
  const path = url(character, songPath(id) + "/vocal-mouth");
  const {shapes_b64, ...curve} = await playbackJson<VocalMouth & {shapes_b64?:string}>(path, signal, 5000);
  if (shapes_b64 && shapes_b64.length === curve.levels?.length * 4) {
    try {
      const bytes = atob(shapes_b64);
      if (bytes.length === curve.levels.length * 3) curve.shapes = Int8Array.from(bytes, c => c.charCodeAt(0));
    } catch { /* An older or malformed shape channel can still use the jaw. */ }
  }
  return curve;
}

async function installStatus(tool: "separation" | "lyrics", signal?: AbortSignal): Promise<InstallStatus> {
  try {
    return await requestJson<InstallStatus>(`/api/songs/${tool}/install`, {signal, headers: {"X-Tavern-Install": "1"}});
  } catch (error) {
    if ((error as {status?: number})?.status === 403) return {state: "local_required"};
    throw error;
  }
}

export const apiSongs = {
  list: (character: string) => requestJson<{songs: SongEntry[]}>(url(character, "")),
  upload: (character: string, file: File, kind: SongEntry["kind"]) => {
    const body = new FormData();
    body.append("file", file);
    body.append("kind", kind);
    return requestJson<SongEntry>(url(character, "/upload"), {method: "POST", body});
  },
  batchUpload: (character: string, files: File[], kind: SongEntry["kind"] = "song", overwriteLrc?: boolean) => {
    const body = new FormData();
    body.append("kind", kind);
    if (overwriteLrc !== undefined) body.append("overwrite_lrc", String(overwriteLrc));
    for (const f of files) body.append("files", f);
    return requestJson<BatchUploadResult>(url(character, "/batch_upload"), {method: "POST", body});
  },
  batchAction: (character: string, payload: {
    action: "separate" | "dereverb" | "delete" | "set_spontaneous" | "add_to_bgm" | "transcribe" | "align" | "pipeline";
    song_ids: string[];
    engine?: "auto" | "roformer" | "demucs";
    prefer_cpu?: boolean;
    overwrite?: boolean;
    protect_manual?: boolean;
    pause_tts_for_gpu?: boolean;
    allow_spontaneous?: boolean;
    track?: "instrumental" | "full";
  }) => json<Record<string, unknown>>(character, "/batch", "POST", payload),
  cancelQueue: (character: string, songId?: string) =>
    json<SeparationStatus>(character, "/queue/cancel", "POST", songId ? {song_id: songId} : {}),
  attach: (character: string, id: string, type: "vocal" | "lrc", file: File) => {
    const body = new FormData();
    body.append("file", file);
    return requestJson<SongEntry>(url(character, songPath(id) + "/" + type), {method: "POST", body});
  },
  deleteTrack: (character: string, id: string, track: "vocal" | "instrumental" | "lrc") =>
    requestJson<SongEntry>(url(character, songPath(id) + "/tracks/" + track), {method: "DELETE"}),
  alignVocalOffset: (character: string, id: string) =>
    requestJson<SongEntry & {confidence: number}>(url(character, songPath(id) + "/align_vocal_offset"), {method: "POST"}),
  edit: (character: string, id: string, patch: SongEdit) => json<SongEntry>(character, songPath(id), "PATCH", patch),
  remove: (character: string, id: string) => requestJson<{ok: boolean}>(url(character, songPath(id)), {method: "DELETE"}),
  lyrics: (character: string, id: string, signal?: AbortSignal) => {
    const path = url(character, songPath(id) + "/lyrics");
    return signal ? playbackJson<LyricsPayload>(path, signal, 1500) : requestJson<LyricsPayload>(path);
  },
  vocalMouth: fetchSongMouthCurve,
  vocalTiming: (character: string, id: string, signal: AbortSignal) =>
    playbackJson<VocalTiming>(url(character, songPath(id) + "/vocal-mouth") + "&timing_only=true", signal, 1500),
  editLyrics: (character: string, id: string, payload: {
    text: string;
    align?: boolean;
    prefer_cpu?: boolean;
    pause_tts_for_gpu?: boolean;
    audio_source?: "auto" | "vocal" | "full";
  }) => json<LyricsSaveResult>(character, songPath(id) + "/lyrics/edit", "POST", payload),
  restoreLyrics: (character: string, id: string) =>
    requestJson<SongEntry>(url(character, songPath(id) + "/lyrics/restore"), {method: "POST"}),
  transcribe: (character: string, id: string, opts: {prefer_cpu?: boolean; pause_tts_for_gpu?: boolean; audio_source?: "auto" | "vocal" | "full"} = {}) =>
    json<Omit<SeparationStatus, "installation">>(character, songPath(id) + "/transcribe", "POST", opts),
  alignLyrics: (character: string, id: string, opts: {prefer_cpu?: boolean; pause_tts_for_gpu?: boolean; audio_source?: "auto" | "vocal" | "full"} = {}) =>
    json<AlignmentResult>(character, songPath(id) + "/align", "POST", opts),
  dereverb: (character: string, id: string, opts: {prefer_cpu?: boolean; overwrite?: boolean; pause_tts_for_gpu?: boolean} = {}) =>
    json<Omit<SeparationStatus, "installation">>(character, songPath(id) + "/dereverb", "POST", opts),
  restoreVocal: (character: string, id: string) =>
    requestJson<SongEntry>(url(character, songPath(id) + "/vocal/restore"), {method: "POST"}),
  audio: (character: string, id: string, track: SongTrackKind) => url(character, songPath(id) + "/audio/" + track),
  separation: async (character: string, signal?: AbortSignal): Promise<SeparationStatus> => {
    const readStatus = () => requestJson<Omit<SeparationStatus, "installation">>(url(character, "/separation_status"), {signal});
    const status = await readStatus();
    const hasMobileBridge = typeof window !== "undefined" && Boolean((window as unknown as { __TAVERN_MOBILE_BRIDGE__?: unknown }).__TAVERN_MOBILE_BRIDGE__);
    const local = !hasMobileBridge && ["localhost", "127.0.0.1", "[::1]"].includes(window.location.hostname);
    let installation: InstallStatus = {state: "ready"};
    let latest = status;
    if (!status.runtime_installed || status.upgrade_available || status.dereverb_installed === false) {
      if (local) {
        installation = await installStatus("separation", signal);
      } else {
        installation = {state: "local_required"};
      }
      if (installation.state === "ready" && (!status.runtime_installed || status.dereverb_installed === false)) {
        latest = await readStatus();
      }
    }
    let lyrics_installation: InstallStatus = latest.lyrics_installed ? {state: "ready"} : {state: local ? "idle" : "local_required"};
    if (latest.lyrics_installed === false && local) {
      lyrics_installation = await installStatus("lyrics", signal);
    }
    return {...latest, installation, lyrics_installation};
  },
  install: (options?: {upgrade?: boolean; dereverb_only?: boolean}) => {
    const bodyObj: Record<string, boolean> = {};
    if (options?.upgrade) bodyObj.upgrade = true;
    if (options?.dereverb_only) bodyObj.dereverb_only = true;
    const hasBody = Object.keys(bodyObj).length > 0;
    return requestJson<InstallStatus>("/api/songs/separation/install", {
      method: "POST",
      headers: {"X-Tavern-Install": "1", ...(hasBody ? {"Content-Type": "application/json"} : {})},
      ...(hasBody ? {body: JSON.stringify(bodyObj)} : {}),
    });
  },
  installLyrics: (asrSize: "1.7b" | "0.6b" = "1.7b") => requestJson<InstallStatus>("/api/songs/lyrics/install", {
    method: "POST",
    headers: {"X-Tavern-Install": "1", "Content-Type": "application/json"},
    body: JSON.stringify({asr_size: asrSize}),
  }),
  separate: (
    character: string,
    id: string,
    preferCpuOrOpts: boolean | {
      prefer_cpu?: boolean;
      engine?: "auto" | "roformer" | "demucs";
      overwrite?: boolean;
      protect_manual?: boolean;
      pause_tts_for_gpu?: boolean;
    },
  ) => {
    const body = typeof preferCpuOrOpts === "boolean" ? {prefer_cpu: preferCpuOrOpts} : preferCpuOrOpts;
    return json<Omit<SeparationStatus, "installation">>(character, songPath(id) + "/separate_vocals", "POST", body);
  },
  cue: (character: string, id: string, mode: SongMode, session: string, branch: string, client: string) =>
    json<SongCuePayload>(character, songPath(id) + "/cue", "POST", {
      character_id: character, session_id: session, branch_id: branch, playback_client: client, mode,
    }),
  relay: (character: string, id: string, line: string, signal?: AbortSignal) =>
    json<{start_s: number; end_s: number; track: "vocal" | "full"}>(
      character, songPath(id) + "/relay", "POST", {character_id: character, line}, signal),
  event: (cue: SongCuePayload, outcome: SongOutcome, played_s: number, allowOutro = true) =>
    json(cue.character_id, "/event", "POST", {
      cue_id: cue.cue_id, character_id: cue.character_id,
      session_id: cue.session_id, branch_id: cue.branch_id, playback_client: cue.playback_client,
      song_id: cue.song_id, mode: cue.mode, outcome, played_s, allow_outro: allowOutro,
    }),
};
