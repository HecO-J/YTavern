import type { QueuedAudioSegment, StreamAudioChunk } from "../audioQueue.ts";

const STREAM_INITIAL_LEAD_SEC = 0.12;
const STREAM_NEXT_LEAD_SEC = 0.015;

const littleEndian = new Uint8Array(new Uint32Array([1]).buffer)[0] === 1;

interface ScheduledClip {
  buffer: AudioBuffer;
  output: AudioNode;
  start: number;
  ended: () => void;
  source?: AudioBufferSourceNode;
}

// Web Audio sources are single-use. Keep their buffers and start times on a
// TTS-only timeline so a pause never suspends the shared music/song output.
export class PlaybackTimeline {
  private clips = new Set<ScheduledClip>();
  private offset = 0;
  private hold?: {time: number; token: symbol};

  get pauseToken() { return this.hold?.token; }
  get paused() { return !!this.hold; }
  get pending() { return this.clips.size > 0; }

  now(context: AudioContext | null): number {
    return this.hold?.time ?? (context?.currentTime ?? 0) - this.offset;
  }

  schedule(context: AudioContext, output: AudioNode, buffer: AudioBuffer, start: number, ended: () => void) {
    const clip = {buffer, output, start, ended};
    this.clips.add(clip);
    try {
      if (!this.hold) this.start(context, clip);
    } catch (error) {
      this.clips.delete(clip);
      throw error;
    }
  }

  private start(context: AudioContext, clip: ScheduledClip, resumeAt?: number) {
    const source = context.createBufferSource();
    clip.source = source;
    source.onended = () => {
      if (clip.source !== source) return;
      this.clips.delete(clip);
      clip.source = undefined;
      source.disconnect();
      clip.ended();
    };
    const start = clip.start + this.offset;
    try {
      source.buffer = clip.buffer;
      source.connect(clip.output);
      if (resumeAt !== undefined && start < resumeAt) source.start(resumeAt, resumeAt - start);
      else source.start(start);
    } catch (error) {
      this.clips.delete(clip);
      clip.source = undefined;
      source.onended = null;
      source.disconnect();
      throw error;
    }
  }

  private detach() {
    for (const clip of this.clips) {
      const source = clip.source;
      if (!source) continue;
      clip.source = undefined;
      source.onended = null;
      try { source.stop(); } catch { /* source already ended */ }
      source.disconnect();
    }
  }

  pause(context: AudioContext | null): symbol {
    if (!this.hold) {
      this.hold = {time: this.now(context), token: Symbol()};
      this.detach();
    }
    return this.hold.token;
  }

  resume(context: AudioContext | null, token?: symbol): boolean {
    if (!this.hold || (token && token !== this.hold.token)) return false;
    const now = context?.currentTime ?? 0;
    this.offset = now - this.hold.time;
    this.hold = undefined;
    if (context) for (const clip of this.clips) this.start(context, clip, now);
    return true;
  }

  clear() {
    this.detach();
    this.clips.clear();
  }

  reset() {
    this.clear();
    this.hold = undefined;
    this.offset = 0;
  }
}

/** One stream owns its sequence guard, lookahead and terminal metadata. */
export class StreamPlayback {
  readonly key: string;
  epoch = 0;
  segment: QueuedAudioSegment;
  ended = false;
  deferred: {chunk: StreamAudioChunk; buffer: AudioBuffer}[] = [];
  terminal?: {chunkCount?: number};
  private sequence = -1;
  private nextTime = 0;
  get started() { return this.sequence >= 0; }

  constructor(chunk: StreamAudioChunk, emotion: string) {
    this.key = streamKey(chunk);
    this.segment = {
      turn_id: chunk.turn_id, message_id: chunk.message_id, swipe_id: chunk.swipe_id,
      seg_idx: chunk.seg_idx, emotion, intent: chunk.intent, avatar_cue: chunk.avatar_cue,
      pause_after_ms: 0, audio_url: "",
    };
  }

  decode(chunk: StreamAudioChunk, context: () => AudioContext) {
    const last = this.deferred.at(-1)?.chunk.seq ?? this.sequence;
    if (this.ended || chunk.seq <= last || !Number.isSafeInteger(chunk.seq)
        || !Number.isFinite(chunk.sample_rate) || chunk.sample_rate <= 0) return;
    let bin: string;
    try { bin = atob(chunk.pcm_b64); } catch { return; }
    // The speech pipeline sends little-endian float32 unless explicitly
    // tagged PCM16. Write directly into Web Audio's channel storage.
    const stride = chunk.pcm_format === "pcm16" ? 2 : 4;
    if (!bin.length || bin.length % stride) return;
    const buffer = context().createBuffer(1, bin.length / stride, chunk.sample_rate);
    const samples = buffer.getChannelData(0);
    if (stride === 2) {
      for (let i = 0; i < samples.length; i++) {
        const value = bin.charCodeAt(2*i) | (bin.charCodeAt(2*i + 1) << 8);
        samples[i] = (value << 16 >> 16) / 32768;
      }
    } else {
      const bytes = new Uint8Array(samples.buffer, samples.byteOffset, samples.byteLength);
      for (let i = 0; i < bytes.length; i++) bytes[littleEndian ? i : i ^ 3] = bin.charCodeAt(i);
    }
    return buffer;
  }

  schedule(context: AudioContext, output: AudioNode, timeline: PlaybackTimeline,
    seq: number, buffer: AudioBuffer, ended: () => void): number {
    const first = !this.started;
    const lead = first ? STREAM_INITIAL_LEAD_SEC : STREAM_NEXT_LEAD_SEC;
    const start = Math.max(timeline.now(context) + lead, this.nextTime);
    if (!first && start > this.nextTime + .005) {
      // Ease in after an underrun, but leave contiguous PCM unmodified.
      const samples = buffer.getChannelData(0);
      const fade = Math.min(samples.length, Math.round(buffer.sampleRate * .005));
      if (fade > 1) for (let i = 0; i < fade; i++) samples[i] *= i / (fade - 1);
    }
    timeline.schedule(context, output, buffer, start, ended);
    this.sequence = seq;
    this.nextTime = start + buffer.duration;
    return start;
  }
}

export function streamKey(segment: Pick<StreamAudioChunk, "turn_id" | "seg_idx">) {
  return `${segment.turn_id}:${segment.seg_idx}`;
}
