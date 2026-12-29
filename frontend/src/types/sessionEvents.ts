import type { SongCuePayload } from "../services/apiSongs";
import type { AvatarStateEventData } from "./avatar";
import type { SwipeItem, Usage } from "./chat";

interface Envelope {
  turn_id?: number;
  branch_id?: string;
  message_id?: string;
  swipe_id?: string;
  playback_client?: string;
  epoch?: number;
}

export interface TurnStatus {
  turn_id: number;
  phase: "waiting_headers" | "waiting_first_token" | "queued" | "reasoning";
  elapsed_ms?: number;
}

export interface ReplyStart extends Envelope {
  turn_id: number;
  message_id: string;
  source?: string;
  tts_expected?: boolean;
  track_playback?: boolean;
  thought_text?: string;
  display_text?: string;
  waiting_phase?: TurnStatus["phase"];
  waiting_elapsed_ms?: number;
}

export interface ReplyText {
  message_id?: string | null;
  swipe_id?: string;
  display_text?: string;
  thought_text?: string;
  raw_content?: string;
  cancelled?: boolean;
  reply_status?: SwipeItem["reply_status"];
  usage?: Partial<Usage>;
}

export interface TurnError extends ReplyText {
  turn_id: number;
  code?: string;
  notice?: string;
  retry_swipe_id?: string | null;
  phase?: string;
  retryable?: boolean;
  finish_reason?: string;
}

export interface VoiceState {
  ready: boolean;
  character?: string | null;
  engine?: string | null;
  loading?: boolean;
  failed?: boolean;
  lora_available?: boolean;
}

interface Snapshot {
  session_id?: string;
  server_id?: string;
  asr_enabled?: boolean;
  asr_epoch?: number;
  voice_state?: VoiceState;
  generating?: boolean;
  reply?: ReplyStart | null;
  memory_sleep_notice?: string | null;
}

interface Segment {
  turn_id: number;
  message_id: string;
  seg_idx: number;
  emotion?: string;
  intent?: string;
  avatar_cue?: Partial<AvatarStateEventData>;
}

interface SegmentAudio extends Segment {
  audio_url: string;
  revision?: number;
  display_text?: string;
  tts_text?: string;
  duration_ms?: number;
  synthesis_ms?: number | null;
  pause_after_ms?: number;
}

interface Completed extends ReplyText {
  turn_id: number;
  last_voice_seg_idx?: number;
  speech_plan?: number[];
  singing_notice?: string;
}

interface Payloads {
  access_revoked: unknown;
  speech_stopped: unknown;
  voice_state: VoiceState;
  asr_state: {asr_enabled: boolean; asr_epoch?: number};
  connected: Snapshot;
  stream_resync: Snapshot;
  memory_sleep_paused: {notice: string};
  plugins_changed: {active_character_id?: string};
  turn_started: ReplyStart;
  turn_status: TurnStatus;
  reading_started: {turn_id: number; playback_client: string};
  speech_plan: {turn_id: number; segments: number[]};
  thought_delta: {turn_id: number; delta: string};
  content_delta: {turn_id: number; delta: string};
  avatar_state: {data: AvatarStateEventData};
  plugin_voice: {audio_url: string; emotion_id?: string};
  song_cue: SongCuePayload;
  segment_stream_chunk: Segment & {swipe_id: string; seq: number; sample_rate: number; pcm_b64: string};
  segment_stream_end: SegmentAudio & {chunk_count?: number};
  segment_ready: SegmentAudio & {swipe_id: string};
  message_truncated: {turn_id: number; message_id: string; swipe_id: string; last_completed_seg_idx: number;
    display_text: string; raw_content: string};
  turn_completed: Completed;
  turn_skipped: Completed;
  turn_aborted: {keep_generated?: boolean};
  tts_error: {seg_idx?: number; code?: string};
  turn_error: TurnError;
}

export type SessionEvent = {
  [K in keyof Payloads]: Envelope & {type: K} & Payloads[K]
}[keyof Payloads];

export type SegmentEvent = Extract<SessionEvent, {type: "segment_stream_end" | "segment_ready"}>;
