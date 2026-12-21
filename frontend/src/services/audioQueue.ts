import type { AvatarStateEventData, SpeechPerformance } from "../types/avatar";
import { acquireAudioOutput, releaseAudioOutput } from "./audioOutput.ts";

export interface QueuedAudioSegment extends SpeechPerformance {
  turn_id: number;
  message_id: string;
  swipe_id: string;
  seg_idx: number;
  pause_after_ms: number;
  audio_url: string;
  avatar_cue?: Partial<AvatarStateEventData>;
}

type PlaybackTarget = Pick<QueuedAudioSegment, "turn_id" | "message_id" | "swipe_id">;

export interface PlaybackCut extends PlaybackTarget {
  last_completed_seg_idx: number;
  active_seg_idx: number | null;
  played_ratio: number;
}

export interface StreamAudioChunk {
  turn_id: number;
  message_id: string;
  swipe_id: string;
  seg_idx: number;
  seq: number;
  sample_rate: number;
  pcm_b64: string;
  emotion: string;
  intent?: string;
  avatar_cue?: Partial<AvatarStateEventData>;
}

const STREAM_INITIAL_LEAD_SEC = 0.12;
const STREAM_NEXT_LEAD_SEC = 0.015;
const MAX_ABORTED_TRACKED = 64;

function decodeFloat32PcmBase64(b64: string): Float32Array {
  if (!b64) return new Float32Array(0);
  let bin: string;
  try {
    bin = atob(b64);
  } catch {
    return new Float32Array(0);
  }
  const sampleCount = Math.floor(bin.length / 4);
  if (sampleCount <= 0) return new Float32Array(0);
  const bytes = new Uint8Array(sampleCount * 4);
  for (let i = 0; i < bytes.length; i++) {
    bytes[i] = bin.charCodeAt(i);
  }
  const view = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
  const out = new Float32Array(sampleCount);
  for (let i = 0; i < sampleCount; i++) {
    out[i] = view.getFloat32(i * 4, true);
  }
  return out;
}

export interface AudioPlayerCallbacks {
  onAbort?: () => void;
  onPendingSpeechChange?: (waiting: boolean, afterPlayback?: boolean) => void;
  onAudioError?: (message: string) => void;
  getDefaultEmotion?: () => string;
  onPlaybackClock?: (clip: string | null, position: number, rms: number, delivery?: SpeechPerformance) => void;
  onSegmentActive: (seg: QueuedAudioSegment | null) => void;
  onSpeakingStateChange: (speaking: boolean, seg: QueuedAudioSegment | null) => void;
  onAudioRmsTick: (rms: number, peak: number, freqBins?: Uint8Array, sampleRate?: number) => void;
}

interface PrefetchEntry {
  controller: AbortController;
  promise: Promise<AudioBuffer | null>;
}

// A delivered or failed segment is no longer waiting for synthesis. This is
// separate from the heard prefix, which advances only on actual playback.
interface SpeechDelivery {
  turn: number;
  client?: string;
  expected: number[] | number | null;
  settled: Set<number>;
  played?: boolean;
}

/**
 * Web Audio 低延迟连续句音频调度器：
 * - 后台预拉取并提前解码下一句 AudioBuffer（消除句间加载卡顿）
 * - 严格尊重 pause_after_ms === 0 零停顿衔接
 * - 世代锁 epoch + AbortController 毫秒级急停，AnalyserNode 60fps 驱动 AvatarAdapter
 */
export class AudioQueuePlayer {
  private ctx: AudioContext | null = null;
  private analyser: AnalyserNode | null = null;
  private gainNode: GainNode | null = null;
  private timeData: Float32Array<ArrayBuffer> | null = null;
  private freqData: Uint8Array<ArrayBuffer> | null = null;
  private currentSource: AudioBufferSourceNode | null = null;
  private queue: QueuedAudioSegment[] = [];
  private prefetchCache = new Map<string, PrefetchEntry>();
  private isPlaying = false;
  private pausedTimer: number | null = null;
  private finishWait: (() => void) | null = null;
  private rafId: number | null = null;
  private playbackTimer: number | null = null;
  private epoch = 0;
  private audition = false;
  private lastEmotion: string | null = null;
  private lastTurnId: number | null = null;
  private activeStreamKey: string | null = null;
  private activeStreamTurnId: number | null = null;
  private activeStreamSegment: QueuedAudioSegment | null = null;
  private activeStreamNodes = new Set<AudioBufferSourceNode>();
  private streamNextTime = 0;
  private streamEpoch = 0;
  private streamEnded = false;
  private streamSeq = -1;
  private pendingStreamEndMeta: QueuedAudioSegment | null = null;
  private abortedTurnIds = new Set<number>();
  private abortedStreamKeys = new Set<string>();
  private live: PlaybackTarget | null = null;
  private delivery?: SpeechDelivery;
  private receipt?: (completed: number) => void;
  private completed = 0;
  private plan: number[] | undefined;
  private heard = new Set<number>();
  private finalSegment: number | null = null;
  private playingSegment: number | null = null;
  private windows: { start: number; duration: number }[] = [];
  private durationKnown = false;
  private streamIntact = true;
  private callbacks: AudioPlayerCallbacks;

  get pendingSpeech(): boolean {
    const job = this.delivery;
    if (!job) return false;
    if (job.expected === null) return true;
    if (typeof job.expected === "number") return job.settled.size < job.expected;
    return job.expected.some(idx => !job.settled.has(idx));
  }

  get activeServerTurn(): number | null {
    if (this.live) return this.live.turn_id;
    if (!this.isPlaying && !this.pendingSpeech) return null;
    return this.delivery?.turn || null;
  }

  get readingClient(): string | undefined {
    return this.delivery?.client;
  }

  bindReading(client: string, turn: number): void {
    const job = this.delivery;
    if (client && client === job?.client && turn > 0 && !job.turn) job.turn = turn;
  }

  private settled(turn: number, index: number): void {
    const job = this.delivery;
    if (!job || turn <= 0 || index <= 0 || this.abortedTurnIds.has(turn)) return;
    if (!job.turn) job.turn = turn;
    if (job.turn !== turn) return;
    job.settled.add(index);
    this.callbacks.onPendingSpeechChange?.(this.pendingSpeech, job.played);
  }

  async trackReading(request: Promise<{turn_id: number; queued_segments: number}>, client: string): Promise<number | undefined> {
    // A fast clip may arrive over SSE before the HTTP acknowledgement.
    const job: SpeechDelivery = {turn: 0, client, expected: null, settled: new Set()};
    this.delivery = job;
    this.callbacks.onPendingSpeechChange?.(true);
    try {
      const result = await request;
      if (this.delivery !== job) {
        this.abortTurn(result.turn_id);
        return;
      }
      if (job.turn !== result.turn_id) job.settled.clear();
      job.turn = result.turn_id;
      job.expected = result.queued_segments;
      return result.queued_segments;
    } catch (error) {
      // A cancelled or replaced admission can still return a queue error.
      if (this.delivery === job) throw error;
    } finally {
      if (this.delivery === job) {
        if (job.expected === null) this.delivery = undefined;
        this.callbacks.onPendingSpeechChange?.(this.pendingSpeech, job.played);
      }
    }
  }

  beginLivePlayback(target: PlaybackTarget, receipt?: (completed: number) => void): void {
    this.stopAudition();
    if (this.abortedTurnIds.has(target.turn_id)) return;
    if (this.delivery && this.delivery.turn !== target.turn_id) this.abortAll();
    this.delivery = {turn: target.turn_id, expected: 0, settled: new Set()};
    this.receipt = receipt;
    this.live = { ...target };
    this.completed = 0;
    this.plan = undefined;
    this.heard.clear();
    this.finalSegment = null;
    this.clearCutClock();
  }

  finishLiveTurn(turnId: number, lastSegment: number, plan?: number[]): void {
    if (this.live?.turn_id !== turnId) return;
    if (this.delivery?.turn === turnId) {
      this.delivery.expected = plan ?? lastSegment;
      this.callbacks.onPendingSpeechChange?.(this.pendingSpeech, this.delivery.played);
    }
    this.finalSegment = lastSegment;
    if (plan) this.setLivePlan(turnId, plan);
    if (this.completed >= lastSegment) this.live = null;
  }

  setLivePlan(turnId: number, plan: number[]): void {
    if (this.live?.turn_id !== turnId) return;
    this.plan = plan;
    this.advanceHeardPrefix();
  }

  private nextPlannedSegment(): number | undefined {
    return this.plan ? this.plan.find(idx => idx > this.completed) : this.completed + 1;
  }

  private advanceHeardPrefix(): void {
    let next = this.nextPlannedSegment();
    const previous = this.completed;
    while (next !== undefined && this.heard.delete(next)) {
      this.completed = next;
      next = this.nextPlannedSegment();
    }
    if (this.completed !== previous) this.receipt?.(this.completed);
    if (this.completed === this.finalSegment) this.live = null;
  }

  private clearCutClock(): void {
    this.playingSegment = null;
    this.windows = [];
    this.durationKnown = false;
    this.streamIntact = true;
  }

  private matchesLive(seg: PlaybackTarget): boolean {
    return !!this.live && this.live.turn_id === seg.turn_id && this.live.message_id === seg.message_id
      && this.live.swipe_id === seg.swipe_id;
  }

  private completeCutSegment(seg: QueuedAudioSegment): void {
    // The first clip has really finished. A pending request now means a gap
    // between spoken sentences, including during manual re-reads.
    if (this.delivery?.turn === seg.turn_id && !this.delivery.played) {
      this.delivery.played = true;
      if (this.pendingSpeech) this.callbacks.onPendingSpeechChange?.(true, true);
    }
    if (this.matchesLive(seg) && this.playingSegment === seg.seg_idx && this.durationKnown) {
      this.heard.add(seg.seg_idx);
      this.clearCutClock();
      this.advanceHeardPrefix();
    }
  }

  getPlaybackCutState(): PlaybackCut | null {
    if (!this.live) return null;
    const active = this.playingSegment === this.nextPlannedSegment() ? this.playingSegment : null;
    const now = this.ctx?.currentTime ?? 0;
    let played = 0;
    let duration = 0;
    for (const window of this.windows) {
      played += Math.min(window.duration, Math.max(0, now - window.start));
      duration += window.duration;
    }
    if (active !== null && this.durationKnown && duration > 0 && played >= duration) {
      return { ...this.live, last_completed_seg_idx: active, active_seg_idx: null, played_ratio: 0 };
    }
    return { ...this.live, last_completed_seg_idx: this.completed, active_seg_idx: active,
      played_ratio: active !== null && this.durationKnown && duration > 0 ? played / duration : 0 };
  }

  constructor(callbacks: AudioPlayerCallbacks) {
    this.callbacks = callbacks;
  }

  private ensureContext(): AudioContext {
    if (!this.ctx || this.ctx.state === "closed") {
      const context = acquireAudioOutput();
      try {
        const analyser = context.createAnalyser();
        analyser.fftSize = 1024;
        analyser.smoothingTimeConstant = 0.28;
        analyser.maxDecibels = -12;
        const gain = context.createGain();
        this.timeData = new Float32Array(new ArrayBuffer(analyser.fftSize * 4));
        this.freqData = new Uint8Array(new ArrayBuffer(analyser.frequencyBinCount));
        gain.connect(analyser);
        analyser.connect(context.destination);
        this.ctx = context;
        this.analyser = analyser;
        this.gainNode = gain;
      } catch (error) {
        releaseAudioOutput(context);
        throw error;
      }
    }
    if (this.ctx.state === "suspended") {
      const ctx = this.ctx;
      void ctx.resume().catch(() => {
        if (ctx === this.ctx) this.callbacks.onAudioError?.("浏览器暂停了声音，点一下朗读即可重试。");
      });
    }
    return this.ctx;
  }

  unlock(): void {
    try {
      this.ensureContext();
    } catch {
      // A blocked or missing audio device must not prevent sending text.
      this.callbacks.onAudioError?.("暂时无法启动声音，仍可继续文字对话。");
    }
  }

  private rememberAbortedStream(key: string | null, turnId: number | null): void {
    if (key) {
      this.abortedStreamKeys.add(key);
      if (this.abortedStreamKeys.size > MAX_ABORTED_TRACKED) {
        const oldest = this.abortedStreamKeys.values().next().value;
        if (oldest !== undefined) this.abortedStreamKeys.delete(oldest);
      }
    }
    if (turnId !== null && turnId > 0) {
      this.abortedTurnIds.add(turnId);
      if (this.abortedTurnIds.size > MAX_ABORTED_TRACKED) {
        const oldest = this.abortedTurnIds.values().next().value;
        if (oldest !== undefined) this.abortedTurnIds.delete(oldest);
      }
    }
  }

  private clearActiveStreamNodes(): void {
    for (const node of this.activeStreamNodes) {
      try {
        node.onended = null;
        node.stop();
        node.disconnect();
      } catch {
        // ignore stopped source
      }
    }
    this.activeStreamNodes.clear();
  }

  private resetStreamState(): void {
    this.activeStreamKey = null;
    this.activeStreamTurnId = null;
    this.activeStreamSegment = null;
    this.streamNextTime = 0;
    this.streamEnded = false;
    this.streamSeq = -1;
    this.pendingStreamEndMeta = null;
  }

  abortTurn(turnId: number | null | undefined): void {
    if (typeof turnId === "number" && Number.isFinite(turnId) && turnId > 0) {
      this.rememberAbortedStream(null, turnId);
    }
  }

  /** Turn numbers are local to one backend process and can repeat after restart. */
  resetServer(): void {
    this.abortAll();
    this.abortedTurnIds.clear();
    this.abortedStreamKeys.clear();
  }

  private pause(ms: number): Promise<void> {
    return new Promise(resolve => {
      this.finishWait = resolve;
      this.pausedTimer = window.setTimeout(() => {
        this.pausedTimer = null;
        this.finishWait = null;
        resolve();
      }, ms);
    });
  }

  private stopWholePlayback(): void {
    for (const entry of this.prefetchCache.values()) entry.controller.abort();
    this.prefetchCache.clear();
    if (this.pausedTimer !== null) window.clearTimeout(this.pausedTimer);
    this.pausedTimer = null;
    const source = this.currentSource;
    this.currentSource = null;
    if (source) {
      source.onended = null;
      try { source.stop(); } catch { /* already stopped */ }
      source.disconnect();
    }
    // Source.onended and pause timers normally release playNext(). On an
    // interrupt neither will fire. Resolve without reporting a heard segment.
    this.finishWait?.();
    this.finishWait = null;
  }

  stopAudition(): void {
    if (this.audition) this.abortAll();
  }

  abortAll(): void {
    this.audition = false;
    if (this.delivery?.turn) this.abortTurn(this.delivery.turn);
    this.delivery = undefined;
    this.callbacks.onPendingSpeechChange?.(false);
    this.live = null;
    this.receipt = undefined;
    this.plan = undefined;
    this.heard.clear();
    this.clearCutClock();
    this.callbacks.onAbort?.();
    this.stopPlaybackClock();
    this.epoch += 1;
    if (this.activeStreamKey) {
      this.rememberAbortedStream(this.activeStreamKey, this.activeStreamTurnId);
    }
    this.clearActiveStreamNodes();
    this.resetStreamState();
    this.queue = [];
    this.stopWholePlayback();
    this.isPlaying = false;
    this.lastEmotion = null;
    this.lastTurnId = null;
    this.stopMeterLoop();
    this.callbacks.onAudioRmsTick(0, 0);
    this.callbacks.onSegmentActive(null);
    this.callbacks.onSpeakingStateChange(false, null);
  }

  enqueueStreamChunk(chunk: StreamAudioChunk): void {
    const key = `${chunk.turn_id}:${chunk.seg_idx}`;
    if ((chunk.turn_id > 0 && this.abortedTurnIds.has(chunk.turn_id)) || this.abortedStreamKeys.has(key)) {
      return;
    }
    if (!Number.isFinite(chunk.sample_rate) || chunk.sample_rate <= 0 || !Number.isSafeInteger(chunk.seq) || chunk.seq < 0) {
      return;
    }
    if (this.activeStreamKey === key && (this.streamEnded || chunk.seq <= this.streamSeq)) return;
    let samples = decodeFloat32PcmBase64(chunk.pcm_b64);
    if (samples.length === 0) {
      return;
    }

    let ctx: AudioContext;
    let audioBuf: AudioBuffer;
    try {
      ctx = this.ensureContext();
      audioBuf = ctx.createBuffer(1, samples.length, chunk.sample_rate);
    } catch {
      this.callbacks.onAudioError?.("这段声音暂时无法播放，可以继续看文字。");
      return;
    }
    const isFirstChunk = this.activeStreamKey !== key;
    if (chunk.turn_id > 0) this.stopAudition();
    if (isFirstChunk) {
      const hadActivePlayback =
        this.isPlaying || this.currentSource !== null || this.pausedTimer !== null || this.playbackTimer !== null;
      this.stopWholePlayback();
      this.queue = this.queue.filter(s => s.turn_id === chunk.turn_id && s.seg_idx > chunk.seg_idx);
      if (this.activeStreamKey) this.rememberAbortedStream(this.activeStreamKey, null);
      if (this.activeStreamNodes.size > 0) {
        this.clearActiveStreamNodes();
      }
      if (hadActivePlayback) {
        this.stopPlaybackClock();
      }
      this.epoch += 1;
      this.activeStreamKey = key;
      this.activeStreamTurnId = chunk.turn_id;
      this.streamEpoch = this.epoch;
      this.streamEnded = false;
      this.pendingStreamEndMeta = null;
      this.streamNextTime = 0;
      this.isPlaying = true;
      this.lastTurnId = chunk.turn_id;
      const emotion = chunk.emotion || this.callbacks.getDefaultEmotion?.() || "neutral";
      this.lastEmotion = emotion;
      const streamSeg: QueuedAudioSegment = {
        turn_id: chunk.turn_id,
        message_id: chunk.message_id,
        swipe_id: chunk.swipe_id,
        seg_idx: chunk.seg_idx,
        emotion,
        intent: chunk.intent,
        pause_after_ms: 0,
        audio_url: "",
        avatar_cue: chunk.avatar_cue,
      };
      this.activeStreamSegment = streamSeg;
      if (this.matchesLive(chunk) && chunk.seg_idx > this.completed) {
        this.clearCutClock();
        this.playingSegment = chunk.seg_idx;
      }
      this.callbacks.onSegmentActive(streamSeg);
      this.callbacks.onSpeakingStateChange(true, streamSeg);
      this.startMeterLoop();
    }

    const lead = isFirstChunk ? STREAM_INITIAL_LEAD_SEC : STREAM_NEXT_LEAD_SEC;
    const startAt = Math.max(ctx.currentTime + lead, this.streamNextTime);
    const hadUnderrunGap = !isFirstChunk && startAt > this.streamNextTime + 0.005;
    if (hadUnderrunGap) {
      const fadeSamples = Math.min(samples.length, Math.max(1, Math.round(chunk.sample_rate * 0.005)));
      if (fadeSamples > 1) {
        samples = samples.slice();
        for (let i = 0; i < fadeSamples; i += 1) {
          samples[i] *= i / (fadeSamples - 1);
        }
      }
    }

    this.streamSeq = chunk.seq;
    audioBuf.getChannelData(0).set(samples);

    const src = ctx.createBufferSource();
    src.buffer = audioBuf;
    src.connect(this.gainNode!);
    this.activeStreamNodes.add(src);

    const myEpoch = this.streamEpoch;
    const myStreamKey = key;
    src.onended = () => {
      try {
        src.disconnect();
      } catch {
        // ignore
      }
      this.activeStreamNodes.delete(src);
      if (myEpoch !== this.epoch || this.activeStreamKey !== myStreamKey) return;
      this.maybeCompleteActiveStream(myEpoch);
    };

    src.start(startAt);
    if (this.matchesLive(chunk) && this.playingSegment === chunk.seg_idx) {
      if (chunk.seq !== this.windows.length) this.streamIntact = false;
      this.windows.push({ start: startAt, duration: audioBuf.duration });
    }
    this.streamNextTime = startAt + audioBuf.duration;
    if (isFirstChunk && this.activeStreamSegment) {
      const streamClipUrl = `/api/audio/stream_${chunk.turn_id}_${chunk.seg_idx}.wav`;
      this.startStreamPlaybackClock(streamClipUrl, startAt, {
        emotion: this.activeStreamSegment.emotion,
        intent: this.activeStreamSegment.intent,
        expression: this.activeStreamSegment.avatar_cue?.expr,
      });
    }
  }

  finishStreamSegment(seg: QueuedAudioSegment, recoverMissing = false, chunkCount?: number): void {
    this.settled(seg.turn_id, seg.seg_idx);
    const key = `${seg.turn_id}:${seg.seg_idx}`;
    if ((seg.turn_id > 0 && this.abortedTurnIds.has(seg.turn_id)) || this.abortedStreamKeys.has(key)) {
      return;
    }
    if (this.activeStreamKey !== key) {
      if (recoverMissing && seg.audio_url) this.enqueue(seg);
      return;
    }
    this.streamEnded = true;
    this.pendingStreamEndMeta = seg;
    if (this.matchesLive(seg) && this.playingSegment === seg.seg_idx) {
      this.durationKnown = this.streamIntact && (chunkCount === undefined || chunkCount === this.windows.length);
    }
    this.activeStreamSegment = seg;
    this.lastTurnId = seg.turn_id;
    this.lastEmotion = seg.emotion;
    this.maybeCompleteActiveStream(this.streamEpoch);
  }

  finishInterruptedStream(): void {
    const segment = this.activeStreamSegment;
    if (segment) this.failStreamSegment(segment.turn_id, segment.seg_idx);
  }

  failStreamSegment(turnId: number, segIdx: number): void {
    this.settled(turnId, segIdx);
    const key = `${turnId}:${segIdx}`;
    if (this.activeStreamKey !== key) {
      return;
    }
    this.streamEnded = true;
    if (!this.pendingStreamEndMeta && this.activeStreamSegment) {
      this.pendingStreamEndMeta = { ...this.activeStreamSegment, pause_after_ms: 0 };
    }
    this.maybeCompleteActiveStream(this.streamEpoch);
  }

  private maybeCompleteActiveStream(myEpoch: number): void {
    if (myEpoch !== this.epoch) return;
    if (!this.streamEnded || this.activeStreamNodes.size > 0) return;

    const meta = this.pendingStreamEndMeta ?? this.activeStreamSegment;
    this.stopPlaybackClock();
    if (meta) this.completeCutSegment(meta);
    this.rememberAbortedStream(this.activeStreamKey, null);
    this.resetStreamState();

    const gap = Math.max(0, Math.min(1800, meta?.pause_after_ms ?? 260));
    if (this.queue.length > 0 && gap > 0) {
      if (this.pausedTimer !== null) {
        window.clearTimeout(this.pausedTimer);
      }
      this.pausedTimer = window.setTimeout(() => {
        this.pausedTimer = null;
        if (myEpoch === this.epoch) {
          void this.playNext();
        }
      }, gap);
      return;
    }
    if (myEpoch === this.epoch) {
      void this.playNext();
    }
  }

  enqueue(seg: QueuedAudioSegment): void {
    if (seg.turn_id > 0 && this.abortedTurnIds.has(seg.turn_id)) {
      return;
    }
    if (seg.turn_id > 0) this.stopAudition();
    this.settled(seg.turn_id, seg.seg_idx);
    this.queue.push(seg);
    this.queue.sort((a, b) => a.seg_idx - b.seg_idx);
    if (this.isPlaying && this.queue.length > 0) {
      this.prefetchSegment(this.queue[0]);
    }
    if (!this.isPlaying) {
      void this.playNext();
    }
  }

  async playSingleUrl(url: string, meta?: Partial<QueuedAudioSegment>): Promise<void> {
    this.abortAll();
    this.audition = !meta;
    this.enqueue({
      turn_id: meta?.turn_id ?? 0,
      message_id: meta?.message_id ?? "",
      swipe_id: meta?.swipe_id ?? "",
      seg_idx: meta?.seg_idx ?? 1,
      emotion: meta?.emotion || this.callbacks.getDefaultEmotion?.() || "neutral",
      intent: meta?.intent,
      avatar_cue: meta?.avatar_cue,
      pause_after_ms: 0,
      audio_url: url,
    });
  }

  async playSequence(urls: Array<{ url: string; emotion?: string; pause_after_ms?: number }>): Promise<void> {
    this.abortAll();
    this.audition = urls.length > 0;
    urls.forEach((item, idx) => {
      this.enqueue({
        turn_id: 0,
        message_id: "",
        swipe_id: `ab_${idx}`,
        seg_idx: idx + 1,
        emotion: item.emotion || this.callbacks.getDefaultEmotion?.() || "neutral",
        pause_after_ms: item.pause_after_ms ?? 220,
        audio_url: item.url,
      });
    });
  }

  private prefetchSegment(seg: QueuedAudioSegment | undefined): void {
    if (!seg || !seg.audio_url || this.prefetchCache.has(seg.audio_url)) return;
    const myEpoch = this.epoch;
    const controller = new AbortController();
    const promise = (async () => {
      const timeout = window.setTimeout(() => controller.abort(), 20000);
      try {
        const ctx = this.ensureContext();
        const resp = await fetch(seg.audio_url, { signal: controller.signal });
        if (!resp.ok || myEpoch !== this.epoch) return null;
        const arr = await resp.arrayBuffer();
        if (myEpoch !== this.epoch) return null;
        return await ctx.decodeAudioData(arr);
      } catch {
        return null;
      } finally {
        window.clearTimeout(timeout);
      }
    })();
    this.prefetchCache.set(seg.audio_url, { controller, promise });
  }

  private async loadDecodedAudio(seg: QueuedAudioSegment): Promise<AudioBuffer | null> {
    this.prefetchSegment(seg);
    const entry = this.prefetchCache.get(seg.audio_url);
    if (!entry) return null;
    try {
      return await entry.promise;
    } finally {
      // An interrupted replay can request the same URL again before this
      // fetch settles. Do not delete the new controller.
      if (this.prefetchCache.get(seg.audio_url) === entry) this.prefetchCache.delete(seg.audio_url);
    }
  }

  private async playNext(): Promise<void> {
    if (this.activeStreamKey !== null) return;
    const myEpoch = this.epoch;
    const next = this.queue.shift();
    if (!next) {
      this.audition = false;
      this.isPlaying = false;
      this.stopMeterLoop();
      this.callbacks.onAudioRmsTick(0, 0);
      this.callbacks.onSegmentActive(null);
      this.callbacks.onSpeakingStateChange(false, null);
      return;
    }

    this.isPlaying = true;
    this.callbacks.onSegmentActive(next);
    this.callbacks.onSpeakingStateChange(true, next);
    this.startMeterLoop();

    // 播放当前段的同时预拉取下一段，消灭跨句网络解码微卡顿
    if (this.queue.length > 0) {
      this.prefetchSegment(this.queue[0]);
    }

    try {
      const audioBuf = await this.loadDecodedAudio(next);
      if (myEpoch !== this.epoch || !audioBuf || !this.ctx) {
        if (myEpoch === this.epoch) {
          this.callbacks.onAudioError?.("这段声音未能加载，可点朗读重试。");
          void this.playNext();
        }
        return;
      }

      if (next.turn_id !== 0 && this.lastTurnId === next.turn_id && this.lastEmotion && this.lastEmotion !== next.emotion) {
        await this.pause(90);
        if (myEpoch !== this.epoch) return;
      }
      this.lastTurnId = next.turn_id;
      this.lastEmotion = next.emotion;

      const src = this.ctx.createBufferSource();
      src.buffer = audioBuf;
      src.connect(this.gainNode!);
      this.currentSource = src;

      await new Promise<void>((resolve) => {
        this.finishWait = resolve;
        src.onended = () => {
          if (this.finishWait === resolve) this.finishWait = null;
          if (this.currentSource === src) this.completeCutSegment(next);
          if (this.currentSource === src) this.stopPlaybackClock();
          try {
            src.disconnect();
          } catch {
            // ignore
          }
          if (this.currentSource === src) {
            this.currentSource = null;
          }
          resolve();
        };
        const startedAt = this.ctx!.currentTime;
        src.start(startedAt);
        if (this.matchesLive(next) && next.seg_idx > this.completed) {
          this.playingSegment = next.seg_idx;
          this.windows = [{ start: startedAt, duration: audioBuf.duration }];
          this.durationKnown = true;
        }
        this.startPlaybackClock(next, audioBuf, startedAt);
      });

      if (myEpoch !== this.epoch) return;

      const gap = Math.max(0, Math.min(1800, next.pause_after_ms ?? 260));
      if (this.queue.length > 0 && gap > 0) {
        await this.pause(gap);
      }
      if (myEpoch === this.epoch) void this.playNext();
    } catch {
      if (myEpoch === this.epoch) {
        this.stopWholePlayback();
        this.callbacks.onAudioError?.("这段声音未能播放，可点朗读重试。");
        void this.playNext();
      }
    }
  }

  private startStreamPlaybackClock(clipUrl: string, startedAt: number, delivery: SpeechPerformance): void {
    if (!this.callbacks.onPlaybackClock) return;
    if (this.playbackTimer !== null) {
      window.clearInterval(this.playbackTimer);
      this.playbackTimer = null;
    }
    const tick = () => {
      if (!this.ctx || this.ctx.state !== "running") {
        this.callbacks.onPlaybackClock?.(null, 0, 0);
        return;
      }
      const position = Math.max(0, this.ctx.currentTime - startedAt);
      let rms = 0;
      if (this.analyser && this.timeData) {
        this.analyser.getFloatTimeDomainData(this.timeData);
        let squares = 0;
        for (let i = 0; i < this.timeData.length; i++) {
          const v = this.timeData[i];
          squares += v * v;
        }
        rms = Math.sqrt(squares / this.timeData.length);
      }
      this.callbacks.onPlaybackClock?.(clipUrl, position, rms, delivery);
    };
    tick();
    this.playbackTimer = window.setInterval(tick, 125);
  }

  private startPlaybackClock(seg: QueuedAudioSegment, audio: AudioBuffer, startedAt: number): void {
    if (!this.callbacks.onPlaybackClock) return;
    const delivery = { emotion: seg.emotion, intent: seg.intent, expression: seg.avatar_cue?.expr, duration: audio.duration };
    const tick = () => {
      if (!this.ctx || this.ctx.state !== "running") {
        this.callbacks.onPlaybackClock?.(null, 0, 0);
        return;
      }
      const position = Math.max(0, Math.min(audio.duration, this.ctx.currentTime - startedAt));
      const samples = audio.getChannelData(0);
      const start = Math.floor(position * audio.sampleRate);
      const end = Math.min(start + Math.round(audio.sampleRate * 0.016), samples.length);
      let squares = 0;
      for (let i = start; i < end; i++) squares += samples[i] * samples[i];
      const rms = Math.sqrt(squares / Math.max(1, end - start)) * (this.gainNode?.gain.value ?? 1);
      this.callbacks.onPlaybackClock?.(seg.audio_url, position, rms, delivery);
    };
    tick();
    this.playbackTimer = window.setInterval(tick, 125);
  }

  private stopPlaybackClock(): void {
    if (this.playbackTimer !== null) {
      window.clearInterval(this.playbackTimer);
      this.playbackTimer = null;
    }
    this.callbacks.onPlaybackClock?.(null, 0, 0);
  }

  private startMeterLoop(): void {
    if (this.rafId !== null) return;
    const tick = () => {
      if (!this.isPlaying || !this.analyser || !this.timeData) {
        this.rafId = null;
        return;
      }
      this.analyser.getFloatTimeDomainData(this.timeData);
      if (this.freqData) {
        this.analyser.getByteFrequencyData(this.freqData);
      }
      let sum = 0;
      let peak = 0;
      for (let i = 0; i < this.timeData.length; i++) {
        const v = Math.abs(this.timeData[i]);
        sum += v * v;
        if (v > peak) peak = v;
      }
      const rms = Math.sqrt(sum / this.timeData.length);
      this.callbacks.onAudioRmsTick(rms, peak, this.freqData || undefined, this.analyser.context.sampleRate);
      this.rafId = window.requestAnimationFrame(tick);
    };
    this.rafId = window.requestAnimationFrame(tick);
  }

  private stopMeterLoop(): void {
    if (this.rafId !== null) {
      window.cancelAnimationFrame(this.rafId);
      this.rafId = null;
    }
  }

  dispose(): void {
    this.abortAll();
    if (this.ctx) {
      this.gainNode?.disconnect?.();
      this.analyser?.disconnect?.();
      releaseAudioOutput(this.ctx);
      this.ctx = null;
    }
    this.gainNode = this.analyser = null;
    this.timeData = this.freqData = null;
  }
}
