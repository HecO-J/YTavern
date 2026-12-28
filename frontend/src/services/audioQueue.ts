import { AudioPrefetch } from "./audio/audioPrefetch.ts";
import { PlaybackProgress } from "./audio/playbackProgress.ts";
import { PlaybackTimeline, StreamPlayback, streamKey } from "./audio/streamPlayback.ts";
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
  pcm_format?: "float32" | "pcm16";
  emotion: string;
  intent?: string;
  avatar_cue?: Partial<AvatarStateEventData>;
}

const MAX_ABORTED_TRACKED = 64;
const OUTPUT_RECOVERY_MS = 4000;
const UNLOCK_EVENTS = ["pointerdown", "keydown", "touchend"] as const;

interface OutputRecovery {
  context: AudioContext;
  ready: Promise<boolean>;
  retry: () => void;
  cancel: () => void;
}

export interface AudioPlayerCallbacks {
  onAbort?: () => void;
  onPendingSpeechChange?: (waiting: boolean, afterPlayback?: boolean) => void;
  onAudioError?: (message: string) => void;
  getDefaultEmotion?: () => string;
  meterMode?: () => "off" | "rms" | "spectrum";
  needsClockRms?: () => boolean;
  onPlaybackClock?: (clip: string | null, position: number, rms: number, delivery?: SpeechPerformance) => void;
  onSegmentActive: (seg: QueuedAudioSegment | null) => void;
  onSpeakingStateChange: (speaking: boolean, seg: QueuedAudioSegment | null) => void;
  onAudioRmsTick: (rms: number, peak: number, freqBins?: Uint8Array, sampleRate?: number) => void;
}

/**
 * Web Audio 低延迟连续句音频调度器：
 * - 后台预拉取并提前解码下一句 AudioBuffer（消除句间加载卡顿）
 * - 严格尊重 pause_after_ms === 0 零停顿衔接
 * - 世代锁 epoch + AbortController 毫秒级急停，AnalyserNode 60fps 驱动 AvatarAdapter
 */
export class AudioQueuePlayer {
  // The call and the TTS graph have independent lifecycles. Resolve the
  // speaker at voice onset, never a preview from an earlier window or turn.
  private static speakers = new WeakMap<Window, AudioQueuePlayer>();
  static get activeSpeaker() { return AudioQueuePlayer.speakers.get(window); }

  // Manual reading and previews bypass the chat busy/turn signals.
  private static manualRequests = new WeakMap<Window, number>();
  static get manualGeneration() { return AudioQueuePlayer.manualRequests.get(window) ?? 0; }
  bumpManualGeneration(): number {
    if (typeof window === "undefined") return 0;
    const generation = AudioQueuePlayer.manualGeneration + 1;
    AudioQueuePlayer.manualRequests.set(window, generation);
    return generation;
  }

  private setPlaying(playing: boolean) {
    this.isPlaying = playing;
    if (typeof window === "undefined") return;
    if (playing) AudioQueuePlayer.speakers.set(window, this);
    else if (AudioQueuePlayer.activeSpeaker === this) AudioQueuePlayer.speakers.delete(window);
  }

  private ctx: AudioContext | null = null;
  private recovery?: OutputRecovery;
  private analyser: AnalyserNode | null = null;
  private gainNode: GainNode | null = null;
  private timeData: Float32Array<ArrayBuffer> | null = null;
  private freqData: Uint8Array<ArrayBuffer> | null = null;
  private timeline = new PlaybackTimeline();
  private queue: QueuedAudioSegment[] = [];
  private prefetch = new AudioPrefetch(() => this.ensureContext());
  private isPlaying = false;
  private waitingForStart = false;
  private afterPlayback = false;

  private waitForStart(waiting: boolean) {
    if (this.waitingForStart === waiting) return;
    this.waitingForStart = waiting;
    this.callbacks.onPendingSpeechChange?.(this.pendingSpeech, this.afterPlayback);
  }

  private pausedTimer: number | null = null;
  private finishWait: (() => void) | null = null;
  private rafId: number | null = null;
  private clockTick?: () => void;
  private playbackTimer: number | null = null;
  private epoch = 0;
  private audition = false;
  private lastEmotion: string | null = null;
  private lastTurnId: number | null = null;
  private stream?: StreamPlayback;
  private abortedTurnIds = new Set<number>();
  private abortedStreamKeys = new Set<string>();
  private callbacks: AudioPlayerCallbacks;
  private progress: PlaybackProgress;

  constructor(callbacks: AudioPlayerCallbacks) {
    this.callbacks = callbacks;
    this.progress = new PlaybackProgress({
      ...callbacks,
      onPendingSpeechChange: (waiting, played) => {
        this.afterPlayback = !!played;
        callbacks.onPendingSpeechChange?.(waiting || this.waitingForStart, played);
      },
    }, turn => this.abortTurn(turn));
  }

  get pendingSpeech(): boolean { return this.waitingForStart || this.progress.pendingSpeech; }
  get activeServerTurn(): number | null { return this.progress.activeServerTurn(this.isPlaying); }
  get readingClient(): string | undefined { return this.progress.readingClient; }

  hasActivePlaybackForCall(): boolean {
    return this.progress.hasActivePlaybackForCall(this.isPlaying || this.waitingForStart || this.queue.length > 0);
  }

  bindReading(client: string, turn: number): void {
    this.progress.bindReading(client, turn);
  }

  private settled(turn: number, index: number): void {
    if (!this.abortedTurnIds.has(turn)) this.progress.settled(turn, index);
  }

  trackReading(request: Promise<{turn_id: number; queued_segments: number}>, client: string): Promise<number | undefined> {
    this.stopAudition();
    this.bumpManualGeneration();
    return this.progress.trackReading(request, client);
  }

  beginLivePlayback(target: PlaybackTarget, receipt?: (completed: number) => void): void {
    this.stopAudition();
    if (this.abortedTurnIds.has(target.turn_id)) return;
    const turn = this.progress.deliveryTurn;
    if (turn !== undefined && turn !== target.turn_id) this.stopSpeechOnly();
    this.progress.beginLivePlayback(target, receipt);
  }

  finishLiveTurn(turnId: number, lastSegment: number, plan?: number[]): void {
    this.progress.finishLiveTurn(turnId, lastSegment, plan);
  }

  setLivePlan(turnId: number, plan: number[]): void {
    this.progress.setLivePlan(turnId, plan);
  }

  getPlaybackCutState(): PlaybackCut | null {
    return this.progress.getPlaybackCutState(this.timeline.now(this.ctx));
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
        this.timeData = this.freqData = null;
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
    return this.ctx;
  }

  // resume() can reject, resolve before statechange or never settle. Share a
  // single deadline across all blocked PCM chunks, including Safari interruptions.
  private recoverOutput(context: AudioContext): Promise<boolean> {
    if (this.recovery?.context === context) return this.recovery.ready;
    this.recovery?.cancel();
    let resolve!: (running: boolean) => void;
    const ready = new Promise<boolean>(done => { resolve = done; });
    const finish = (running: boolean, cancelled = false) => {
      if (this.recovery?.ready !== ready) return;
      this.recovery = undefined;
      window.clearTimeout(timer);
      context.removeEventListener?.("statechange", check);
      for (const event of UNLOCK_EVENTS) window.removeEventListener?.(event, retry, true);
      if (!running && !cancelled && this.ctx === context && this.isPlaying) {
        this.failOutput("浏览器暂停了声音，点一下朗读即可重试。");
      }
      resolve(running);
    };
    const check = () => {
      if (context.state === "running" || context.state === "closed") finish(context.state === "running");
    };
    const retry = () => {
      const state: string = context.state;
      if (state !== "suspended" && state !== "interrupted") return check();
      try { void context.resume().then(check, check); } catch { check(); }
    };
    const timer = window.setTimeout(() => finish(context.state === "running"), OUTPUT_RECOVERY_MS);
    this.recovery = {context, ready, retry, cancel: () => finish(false, true)};
    context.addEventListener?.("statechange", check);
    for (const event of UNLOCK_EVENTS) window.addEventListener?.(event, retry, true);
    retry();
    return ready;
  }

  private failOutput(message: string): void {
    // Drop only the blocked output. Keep the real heard prefix and settle
    // the stream even when its terminal packet hasn't arrived yet.
    this.progress.freezeCutClock(this.timeline.now(this.ctx));
    if (this.stream) {
      const {key, segment} = this.stream;
      this.rememberAbortedStream(key, null);
      this.settled(segment.turn_id, segment.seg_idx);
      this.stream = undefined;
    }
    ++this.epoch;
    this.queue = [];
    this.stopPlaybackClock();
    this.stopWholePlayback();
    this.timeline.reset();
    this.callbacks.onAudioError?.(message);
    void this.playNext();
  }

  unlock(): void {
    try {
      const context = this.ensureContext();
      if (context.state !== "running") {
        if (this.recovery?.context === context) this.recovery.retry();
        else void this.recoverOutput(context);
      }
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
    this.recovery?.cancel();
    this.prefetch.clear();
    if (this.pausedTimer !== null) window.clearTimeout(this.pausedTimer);
    this.pausedTimer = null;
    this.timeline.clear();
    // Source.onended and pause timers normally release playNext(). On an
    // interrupt neither will fire. Resolve without reporting a heard segment.
    this.finishWait?.();
    this.finishWait = null;
  }

  /** Keep the token to avoid resuming a replacement turn after a late ASR result. */
  softPause(): symbol {
    if (this.timeline.pauseToken) return this.timeline.pauseToken;
    const token = this.timeline.pause(this.ctx);
    this.stopMeterLoop();
    this.callbacks.onAudioRmsTick(0, 0);
    this.callbacks.onPlaybackClock?.(null, 0, 0);
    return token;
  }

  ownsSoftPause(token: symbol): boolean {
    return this.timeline.pauseToken === token;
  }

  resumeSoftPause(token?: symbol): boolean {
    const held = this.timeline.pauseToken;
    if (!held || (token && held !== token)) return false;
    if (this.ctx && this.ctx.state !== "running" && this.timeline.pending) {
      void this.recoverOutput(this.ctx).then(ready => {
        if (ready && this.ownsSoftPause(held)) this.resumeSoftPause(held);
      });
      return true;
    }
    try {
      if (!this.timeline.resume(this.ctx, token)) return false;
      const gain = this.gainNode?.gain;
      if (this.ctx && gain && this.timeline.pending) {
        const now = this.ctx.currentTime;
        gain.cancelScheduledValues?.(now);
        gain.setValueAtTime?.(0, now);
        gain.linearRampToValueAtTime?.(1, now + .008);
      }
      this.clockTick?.();
      return true;
    } catch {
      this.failOutput("这段声音未能继续播放，可点朗读重试。");
      return false;
    }
  }

  stopAudition(): void {
    if (this.audition) this.stopSpeechOnly();
  }

  abortAll(): void {
    this.stopAllMedia();
  }

  stopAllMedia(): void {
    this.stopSpeechOnly();
    this.callbacks.onAbort?.();
  }

  stopSpeechOnly(): void {
    const playing = this.isPlaying;
    this.audition = false;
    this.waitingForStart = false;
    this.progress.reset();
    if (this.clockTick) this.stopPlaybackClock();
    this.epoch += 1;
    if (this.stream) this.rememberAbortedStream(this.stream.key, this.stream.segment.turn_id);
    this.stream = undefined;
    this.timeline.reset();
    this.queue = [];
    this.stopWholePlayback();
    this.setPlaying(false);
    this.lastEmotion = null;
    this.lastTurnId = null;
    this.stopMeterLoop();
    if (playing) {
      this.callbacks.onAudioRmsTick(0, 0);
      this.callbacks.onSegmentActive(null);
      this.callbacks.onSpeakingStateChange(false, null);
    }
  }

  enqueueStreamChunk(chunk: StreamAudioChunk): void {
    const key = streamKey(chunk);
    if (this.abortedTurnIds.has(chunk.turn_id) || this.abortedStreamKeys.has(key)) return;
    const stream = this.stream?.key === key ? this.stream : new StreamPlayback(
      chunk, chunk.emotion || this.callbacks.getDefaultEmotion?.() || "neutral");
    let buffer: AudioBuffer | undefined;
    try {
      buffer = stream.decode(chunk, () => this.ensureContext());
    } catch {
      this.settled(chunk.turn_id, chunk.seg_idx);
      this.callbacks.onAudioError?.("这段声音暂时无法播放，可以继续看文字。");
      return;
    }
    if (!buffer || !this.ctx) return;
    const ctx = this.ctx;
    if (chunk.turn_id > 0) this.stopAudition();
    const first = this.stream !== stream;
    if (first) {
      this.stopWholePlayback();
      this.queue = this.queue.filter(s => s.turn_id === chunk.turn_id && s.seg_idx > chunk.seg_idx);
      if (this.stream) this.rememberAbortedStream(this.stream.key, null);
      if (this.isPlaying || this.playbackTimer !== null) this.stopPlaybackClock();
      stream.epoch = ++this.epoch;
      this.stream = stream;
      this.setPlaying(true);
      this.lastTurnId = chunk.turn_id;
      this.lastEmotion = stream.segment.emotion;
      this.waitForStart(true);
    }

    if (ctx.state !== "running" || stream.deferred.length) {
      stream.deferred.push({chunk, buffer});
      if (stream.deferred.length === 1) void this.drainStream(stream, ctx);
      return;
    }
    this.scheduleChunk(stream, ctx, chunk, buffer);
  }

  private async drainStream(stream: StreamPlayback, context: AudioContext): Promise<void> {
    if (!await this.recoverOutput(context) || this.stream !== stream || stream.epoch !== this.epoch) return;
    const deferred = stream.deferred;
    stream.deferred = [];
    for (const {chunk, buffer} of deferred) {
      if (this.stream !== stream) return;
      this.scheduleChunk(stream, context, chunk, buffer);
    }
    if (this.stream === stream && stream.terminal) {
      this.progress.finishStream(stream.segment, stream.terminal.chunkCount);
    }
    this.maybeCompleteActiveStream(stream);
  }

  private scheduleChunk(stream: StreamPlayback, ctx: AudioContext, chunk: StreamAudioChunk, buffer: AudioBuffer): void {
    const first = !stream.started;
    let startAt: number;
    try {
      startAt = stream.schedule(ctx, this.gainNode!, this.timeline, chunk.seq, buffer,
        () => this.maybeCompleteActiveStream(stream));
    } catch {
      this.callbacks.onAudioError?.("这段声音未能播放，可点朗读重试。");
      if (first) {
        this.settled(chunk.turn_id, chunk.seg_idx);
        this.stream = undefined;
        void this.playNext();
      }
      return;
    }
    if (first) this.progress.startSegment(stream.segment);
    this.progress.addChunk(chunk, startAt, buffer.duration);
    if (first) {
      const streamClipUrl = `/api/audio/stream_${chunk.turn_id}_${chunk.seg_idx}.wav`;
      this.startPlaybackClock(stream.segment, startAt, streamClipUrl);
    }
  }

  finishStreamSegment(seg: QueuedAudioSegment, recoverMissing = false, chunkCount?: number): void {
    this.settled(seg.turn_id, seg.seg_idx);
    const key = streamKey(seg);
    if (this.abortedTurnIds.has(seg.turn_id) || this.abortedStreamKeys.has(key)) return;
    if (this.stream?.key !== key) {
      if (recoverMissing && seg.audio_url) this.enqueue(seg);
      return;
    }
    this.stream.ended = true;
    this.stream.segment = seg;
    this.stream.terminal = {chunkCount};
    if (!this.stream.deferred.length) this.progress.finishStream(seg, chunkCount);
    this.lastTurnId = seg.turn_id;
    this.lastEmotion = seg.emotion;
    this.maybeCompleteActiveStream(this.stream);
  }

  finishInterruptedStream(): void {
    const segment = this.stream?.segment;
    if (segment) this.failStreamSegment(segment.turn_id, segment.seg_idx);
  }

  failStreamSegment(turnId: number, segIdx: number): void {
    this.settled(turnId, segIdx);
    if (this.stream?.key !== `${turnId}:${segIdx}`) return;
    this.stream.ended = true;
    this.maybeCompleteActiveStream(this.stream);
  }

  private maybeCompleteActiveStream(stream: StreamPlayback): void {
    if (this.stream !== stream || stream.epoch !== this.epoch || !stream.ended
        || stream.deferred.length || this.timeline.pending) return;
    const myEpoch = this.epoch;
    this.stopPlaybackClock();
    this.progress.completeCutSegment(stream.segment);
    this.rememberAbortedStream(stream.key, null);
    this.stream = undefined;
    const gap = Math.max(0, Math.min(1800, stream.segment.pause_after_ms ?? 260));
    if (this.queue.length && gap > 0) {
      this.pausedTimer = window.setTimeout(() => {
        this.pausedTimer = null;
        if (myEpoch === this.epoch) void this.playNext();
      }, gap);
    } else if (myEpoch === this.epoch) void this.playNext();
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
      this.prefetch.prefetch(this.queue[0].audio_url);
    }
    if (!this.isPlaying) {
      void this.playNext();
    }
  }

  replayCachedSpeech(segments: QueuedAudioSegment | readonly QueuedAudioSegment[]): void {
    const clips = "audio_url" in segments ? [segments] : segments;
    if (!clips.length) return;
    this.bumpManualGeneration();
    this.stopAllMedia();
    this.unlock();
    for (const clip of clips) this.enqueue(clip);
  }

  private beginAudition(): boolean {
    if (!this.audition && this.hasActivePlaybackForCall()) return false;
    this.stopSpeechOnly();
    this.bumpManualGeneration();
    this.audition = true;
    return true;
  }

  async playSingleUrl(url: string, meta?: Partial<QueuedAudioSegment>): Promise<void> {
    const clip = {
      turn_id: meta?.turn_id ?? 0,
      message_id: meta?.message_id ?? "",
      swipe_id: meta?.swipe_id ?? "",
      seg_idx: meta?.seg_idx ?? 1,
      emotion: meta?.emotion || this.callbacks.getDefaultEmotion?.() || "neutral",
      intent: meta?.intent,
      avatar_cue: meta?.avatar_cue,
      pause_after_ms: 0,
      audio_url: url,
    };
    if (meta) this.replayCachedSpeech(clip);
    else if (this.beginAudition()) this.enqueue(clip);
  }

  async playSequence(urls: Array<{ url: string; emotion?: string; pause_after_ms?: number }>): Promise<void> {
    if (!urls.length) return this.stopAudition();
    if (!this.beginAudition()) return;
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

  private async playNext(): Promise<void> {
    if (this.stream) return;
    const myEpoch = this.epoch;
    const next = this.queue.shift();
    if (!next) {
      this.audition = false;
      this.setPlaying(false);
      this.waitForStart(false);
      this.stopMeterLoop();
      this.callbacks.onAudioRmsTick(0, 0);
      this.callbacks.onSegmentActive(null);
      this.callbacks.onSpeakingStateChange(false, null);
      return;
    }

    this.setPlaying(true);
    this.waitForStart(true);

    // 播放当前段的同时预拉取下一段，消灭跨句网络解码微卡顿
    if (this.queue.length > 0) {
      this.prefetch.prefetch(this.queue[0].audio_url);
    }

    try {
      const audioBuf = await this.prefetch.load(next.audio_url);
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

      const context = this.ctx;
      if (context.state !== "running" && !await this.recoverOutput(context)) return;
      if (myEpoch !== this.epoch) return;
      await new Promise<void>((resolve) => {
        this.finishWait = resolve;
        const startedAt = this.timeline.now(context);
        this.timeline.schedule(context, this.gainNode!, audioBuf, startedAt, () => {
          if (this.finishWait === resolve) this.finishWait = null;
          if (myEpoch === this.epoch) {
            this.progress.completeCutSegment(next);
            this.stopPlaybackClock();
          }
          resolve();
        });
        this.progress.startSegment(next, {start: startedAt, duration: audioBuf.duration});
        this.startPlaybackClock(next, startedAt, next.audio_url, audioBuf);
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

  private startPlaybackClock(seg: QueuedAudioSegment, startedAt: number, clip: string, audio?: AudioBuffer): void {
    let announced = false;
    if (this.playbackTimer !== null) window.clearInterval(this.playbackTimer);
    const delivery: SpeechPerformance = {
      emotion: seg.emotion, intent: seg.intent, expression: seg.avatar_cue?.expr,
    };
    if (audio) delivery.duration = audio.duration;
    const tick = () => {
      if (this.timeline.paused) return;
      const context = this.ctx;
      if (!context || context.state !== "running") {
        this.stopMeterLoop();
        this.callbacks.onPlaybackClock?.(null, 0, 0);
        if (context && !this.recovery) void this.recoverOutput(context);
        return;
      }
      if (!announced && this.timeline.now(this.ctx) >= startedAt) {
        announced = true;
        this.callbacks.onSegmentActive(seg);
        this.callbacks.onSpeakingStateChange(true, seg);
        this.waitForStart(false);
      }
      if (announced) this.startMeterLoop();
      if (!this.callbacks.onPlaybackClock) return;
      const position = Math.max(0, Math.min(audio?.duration ?? Infinity, this.timeline.now(this.ctx) - startedAt));
      let rms = 0;
      const needsRms = this.callbacks.needsClockRms?.() ?? true;
      if (needsRms && audio) {
        const samples = audio.getChannelData(0);
        const start = Math.floor(position * audio.sampleRate);
        const end = Math.min(start + Math.round(audio.sampleRate * .016), samples.length);
        let squares = 0;
        for (let i = start; i < end; i++) squares += samples[i] * samples[i];
        rms = Math.sqrt(squares / Math.max(1, end - start)) * (this.gainNode?.gain.value ?? 1);
      } else if (needsRms && this.analyser) {
        this.timeData ??= new Float32Array(this.analyser.fftSize);
        this.analyser.getFloatTimeDomainData(this.timeData);
        let squares = 0;
        for (const value of this.timeData) squares += value * value;
        rms = Math.sqrt(squares / this.timeData.length);
      }
      this.callbacks.onPlaybackClock?.(clip, position, rms, delivery);
    };
    this.clockTick = tick;
    this.playbackTimer = window.setInterval(tick, 125);
    tick();
  }

  private stopPlaybackClock(): void {
    this.clockTick = undefined;
    if (this.playbackTimer !== null) {
      window.clearInterval(this.playbackTimer);
      this.playbackTimer = null;
    }
    this.callbacks.onPlaybackClock?.(null, 0, 0);
  }

  private startMeterLoop(): void {
    if (this.timeline.paused || this.rafId !== null || this.callbacks.meterMode?.() === "off") return;
    const tick = () => {
      this.rafId = null;
      const mode = this.callbacks.meterMode?.() ?? "rms";
      if (mode === "off" || !this.isPlaying || this.timeline.paused || !this.analyser
          || this.ctx?.state !== "running") return;
      this.timeData ??= new Float32Array(this.analyser.fftSize);
      this.analyser.getFloatTimeDomainData(this.timeData);
      let bins: Uint8Array<ArrayBuffer> | undefined;
      if (mode === "spectrum") {
        bins = this.freqData ??= new Uint8Array(this.analyser.frequencyBinCount);
        this.analyser.getByteFrequencyData(bins);
      }
      let sum = 0;
      let peak = 0;
      for (let i = 0; i < this.timeData.length; i++) {
        const v = Math.abs(this.timeData[i]);
        sum += v * v;
        if (v > peak) peak = v;
      }
      const rms = Math.sqrt(sum / this.timeData.length);
      this.callbacks.onAudioRmsTick(rms, peak, bins, this.analyser.context.sampleRate);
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
