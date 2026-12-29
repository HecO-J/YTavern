import type { SessionEvent as BaseSessionEvent, TurnStatus } from "../types/sessionEvents";
import type { Usage } from "../types/chat";

type Completed = Extract<BaseSessionEvent, {type: "turn_completed"}>;
type UsageEvent = Pick<Completed, "turn_id" | "message_id" | "branch_id" | "epoch" | "playback_client" | "usage">
  & Partial<Usage> & {type: "usage"; swipe_id: string};
export type SessionEvent = Exclude<BaseSessionEvent, Completed> | (Completed & Partial<Usage>) | UsageEvent;

type Packet = Record<string, unknown>;
type Check = (value: unknown) => boolean;

const record = (v: unknown): v is Packet => !!v && typeof v === "object" && !Array.isArray(v);
const string = (v: unknown): v is string => typeof v === "string";
const id = (v: unknown) => string(v) && v.length > 0;
const boolean = (v: unknown) => typeof v === "boolean";
const number = (v: unknown): v is number => typeof v === "number" && Number.isFinite(v);
const index = (v: unknown): v is number => number(v) && Number.isSafeInteger(v) && v >= 0;
const positive = (v: unknown): v is number => index(v) && v > 0;
const indices = (v: unknown) => Array.isArray(v) && v.every(index);
const audio = (v: unknown) => string(v) && v.startsWith("/api/audio/");
const optional = (v: unknown, check: Check) => v === undefined || check(v);
const nullableString = (v: unknown) => v === null || string(v);
const waitingPhase = (v: unknown): v is TurnStatus["phase"] =>
  v === "waiting_headers" || v === "waiting_first_token" || v === "queued" || v === "reasoning";

function envelope(p: Packet) {
  return optional(p.turn_id, index) && optional(p.epoch, index) && optional(p.branch_id, string)
    && optional(p.message_id, string) && optional(p.swipe_id, string) && optional(p.playback_client, string);
}

function start(p: Packet) {
  return positive(p.turn_id) && id(p.message_id) && optional(p.source, string)
    && optional(p.tts_expected, boolean) && optional(p.track_playback, boolean)
    && optional(p.waiting_phase, waitingPhase) && optional(p.waiting_elapsed_ms, index)
    && optional(p.thought_text, string) && optional(p.display_text, string);
}

function voice(p: Packet) {
  return boolean(p.ready) && optional(p.character, nullableString) && optional(p.engine, nullableString)
    && optional(p.loading, boolean) && optional(p.failed, boolean) && optional(p.lora_available, boolean);
}

function snapshot(p: Packet) {
  return optional(p.session_id, string) && optional(p.server_id, string) && optional(p.generating, boolean)
    && optional(p.asr_enabled, boolean) && optional(p.asr_epoch, index) && optional(p.memory_sleep_notice, nullableString)
    && optional(p.voice_state, v => record(v) && voice(v))
    && (p.reply == null || (record(p.reply) && envelope(p.reply) && start(p.reply)));
}

function avatar(v: unknown, partial: boolean) {
  if (!record(v)) return false;
  const field = (value: unknown, check: Check) => partial && value === undefined || check(value);
  return field(v.state, s => s === "idle" || s === "thinking" || s === "speaking" || s === "preparing_voice")
    && field(v.emotion, string) && field(v.turn_id, index) && field(v.seg_idx, index)
    && field(v.gaze_target, string) && field(v.motion_cue, string) && field(v.blink_suppress, boolean)
    && field(v.mouth_form, number) && optional(v.expr, string)
    && optional(v.extras, e => record(e) && optional(e.playback_client, string));
}

function segment(p: Packet) {
  return positive(p.turn_id) && id(p.message_id) && index(p.seg_idx) && optional(p.emotion, string)
    && optional(p.intent, string) && optional(p.avatar_cue, v => avatar(v, true));
}

function segmentAudio(p: Packet) {
  return segment(p) && audio(p.audio_url) && optional(p.revision, index)
    && optional(p.display_text, string) && optional(p.tts_text, string) && optional(p.pause_after_ms, index)
    && optional(p.duration_ms, number) && optional(p.synthesis_ms, v => v === null || number(v));
}

function song(p: Packet) {
  return positive(p.turn_id) && id(p.cue_id) && id(p.song_id) && id(p.character_id)
    && id(p.session_id) && id(p.branch_id) && id(p.playback_client) && string(p.title)
    && (p.mode === "full" || p.mode === "acapella" || p.mode === "hum")
    && string(p.audio_url) && p.audio_url.startsWith("/api/songs/") && string(p.vocal_clip_key)
    && number(p.start_s) && number(p.end_s) && p.end_s > p.start_s && boolean(p.has_lrc)
    && indices(p.intro_seg_indices) && optional(p.spontaneous, boolean) && optional(p.emotion, string)
    && optional(p.gain_db, number) && optional(p.vocal_offset_ms, number) && optional(p.vocal_audio, string)
    && optional(p.vocal_revision, string)
    && optional(p.aside, v => record(v) && string(v.text) && number(v.start_s) && number(v.end_s))
    && optional(p.vocal_phrases, v => Array.isArray(v) && v.every(pair =>
      Array.isArray(pair) && pair.length === 2 && pair.every(number)));
}

function usage(v: unknown) {
  return record(v) && optional(v.prompt_tokens, index) && optional(v.cached_tokens, index)
    && optional(v.completion_tokens, index) && optional(v.cache_write_tokens, index) && optional(v.reasoning_tokens, index);
}

function completed(p: Packet) {
  return positive(p.turn_id) && optional(p.cancelled, boolean) && optional(p.singing_notice, string)
    && optional(p.last_voice_seg_idx, index) && optional(p.speech_plan, indices)
    && optional(p.display_text, string) && optional(p.thought_text, string) && optional(p.raw_content, string)
    && optional(p.reply_status, s => s === "stopped" || s === "interrupted" || s === "failed" || s === "retry_failed")
    && optional(p.usage, usage);
}

const validators: Record<SessionEvent["type"], (p: Packet) => boolean> = {
  access_revoked: () => true,
  speech_stopped: () => true,
  voice_state: voice,
  asr_state: p => boolean(p.asr_enabled) && optional(p.asr_epoch, index),
  connected: snapshot,
  stream_resync: snapshot,
  memory_sleep_paused: p => string(p.notice),
  plugins_changed: p => optional(p.active_character_id, string),
  turn_started: start,
  usage: p => positive(p.turn_id) && id(p.swipe_id) && usage(p) && optional(p.usage, usage)
    && (p.usage !== undefined || p.cache_write_tokens !== undefined || p.reasoning_tokens !== undefined
      || p.prompt_tokens !== undefined || p.completion_tokens !== undefined || p.cached_tokens !== undefined),
  turn_status: p => positive(p.turn_id) && waitingPhase(p.phase) && optional(p.elapsed_ms, index),
  reading_started: p => positive(p.turn_id) && id(p.playback_client),
  speech_plan: p => positive(p.turn_id) && indices(p.segments),
  thought_delta: p => positive(p.turn_id) && string(p.delta),
  content_delta: p => positive(p.turn_id) && string(p.delta),
  avatar_state: p => avatar(p.data, false),
  plugin_voice: p => audio(p.audio_url) && optional(p.emotion_id, string),
  song_cue: song,
  segment_stream_chunk: p => segment(p) && id(p.swipe_id) && index(p.seq) && positive(p.sample_rate) && id(p.pcm_b64),
  // Older intro-only streams have no stored swipe or chunk count.
  segment_stream_end: p => segmentAudio(p) && optional(p.chunk_count, index),
  segment_ready: p => segmentAudio(p) && id(p.swipe_id),
  message_truncated: p => positive(p.turn_id) && id(p.message_id) && id(p.swipe_id)
    && (index(p.last_completed_seg_idx) || p.last_completed_seg_idx === -1) && string(p.display_text) && string(p.raw_content),
  turn_completed: p => completed(p) && usage(p),
  turn_skipped: completed,
  turn_aborted: p => optional(p.keep_generated, boolean),
  tts_error: p => optional(p.seg_idx, index) && optional(p.code, string),
  turn_error: p => completed(p) && optional(p.code, string) && optional(p.notice, string) && optional(p.retry_swipe_id, nullableString)
    && optional(p.phase, string) && optional(p.retryable, boolean) && optional(p.finish_reason, string),
};

function knownType(v: unknown): v is SessionEvent["type"] {
  return string(v) && Object.hasOwn(validators, v);
}

function valid(value: unknown): value is SessionEvent {
  return record(value) && knownType(value.type) && envelope(value) && validators[value.type](value);
}

export function decodeSessionEvent(value: unknown): SessionEvent | null {
  return valid(value) ? value : null;
}

// A rejected body must never reach the normal handlers. Only a verified
// turn identity can release an outstanding admission.
export function terminalEnvelope(value: unknown, branch?: string | null) {
  if (!record(value) || !positive(value.turn_id) || !optional(value.epoch, index)
      || !optional(value.branch_id, string) || (branch && value.branch_id && branch !== value.branch_id)) return null;
  const {type, turn_id, epoch} = value;
  switch (type) {
    case "turn_completed": case "turn_skipped": case "turn_aborted":
    case "turn_error": case "error": case "message_truncated":
      return {type, turn_id, epoch: index(epoch) ? epoch : undefined};
    default: return null;
  }
}

const SAFE_ERROR_CODES = new Set([
  "timeout", "reasoning_timeout", "reasoning_limit", "credential", "billing", "model", "limit",
  "blocked", "empty", "interrupted", "protocol", "vision", "context_budget", "network", "unknown",
  "connection", "context", "format", "storage_busy", "preset_rule", "world_rule", "key_missing",
  "selection", "catalog_size", "unsupported_tool", "request", "memory_updated", "storage",
]);
const SAFE_ERROR_PHASES = new Set(["connect", "headers", "first_token", "stream", "tail"]);

// Never serialize an arbitrary error name, payload, stack, URL or message.
export function eventErrorContext(value: unknown, error: unknown) {
  const p = record(value) ? value : {};
  const data = p.type === "avatar_state" && record(p.data) ? p.data : p;
  const name = error instanceof Error ? error.name : "";
  return {
    type: knownType(p.type) ? p.type : "unknown",
    code: string(p.code) && SAFE_ERROR_CODES.has(p.code) ? p.code : undefined,
    phase: string(p.phase) && (waitingPhase(p.phase) || SAFE_ERROR_PHASES.has(p.phase)) ? p.phase : undefined,
    error: ["TypeError", "RangeError", "SyntaxError", "ReferenceError", "AbortError", "InvalidStateError"].includes(name)
      ? name : "Error",
    turn_id: index(data.turn_id) ? data.turn_id : undefined,
    seg_idx: index(data.seg_idx) ? data.seg_idx : undefined,
  };
}
