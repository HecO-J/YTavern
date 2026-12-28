import type { AudioPlayerCallbacks, PlaybackCut, QueuedAudioSegment, StreamAudioChunk } from "../audioQueue.ts";

type PlaybackTarget = Pick<QueuedAudioSegment, "turn_id" | "message_id" | "swipe_id">;

// A delivered or failed segment is no longer waiting for synthesis. This is
// separate from the heard prefix, which advances only on actual playback.
interface SpeechDelivery {
  turn: number;
  client?: string;
  expected: number[] | number | null;
  settled: Set<number>;
  played?: boolean;
}

export class PlaybackProgress {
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
  private stoppedAt?: number;
  private streamIntact = true;
  private callbacks: AudioPlayerCallbacks;
  private abortTurn: (turn: number) => void;

  constructor(callbacks: AudioPlayerCallbacks, abortTurn: (turn: number) => void) {
    this.callbacks = callbacks;
    this.abortTurn = abortTurn;
  }

  get deliveryTurn() { return this.delivery?.turn; }

  reset() {
    if (this.delivery?.turn) this.abortTurn(this.delivery.turn);
    this.delivery = undefined;
    this.callbacks.onPendingSpeechChange?.(false);
    this.live = null;
    this.receipt = undefined;
    this.plan = undefined;
    this.heard.clear();
    this.clearCutClock();
  }

  get pendingSpeech(): boolean {
    const job = this.delivery;
    if (!job) return false;
    if (job.expected === null) return true;
    if (typeof job.expected === "number") return job.settled.size < job.expected;
    return job.expected.some(idx => !job.settled.has(idx));
  }

  // A failed segment settles synthesis but can never extend the heard prefix.
  // Retain the receipt for an explicit cut without treating it as a speaker.
  hasActivePlaybackForCall(playing: boolean): boolean {
    if (playing || this.pendingSpeech) return true;
    // Incremental speech_plan events can precede turn_completed.
    const job = this.delivery;
    return !!job && this.live?.turn_id === job.turn && this.finalSegment === null
      && !!this.plan?.some(index => !job.settled.has(index));
  }

  activeServerTurn(isPlaying: boolean): number | null {
    if (this.live) return this.live.turn_id;
    if (!isPlaying && !this.pendingSpeech) return null;
    return this.delivery?.turn || null;
  }

  get readingClient(): string | undefined {
    return this.delivery?.client;
  }

  bindReading(client: string, turn: number): void {
    const job = this.delivery;
    if (client && client === job?.client && turn > 0 && !job.turn) job.turn = turn;
  }

  settled(turn: number, index: number): void {
    const job = this.delivery;
    if (!job || turn <= 0 || index <= 0) return;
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
    this.stoppedAt = undefined;
    this.playingSegment = null;
    this.windows = [];
    this.durationKnown = false;
    this.streamIntact = true;
  }

  freezeCutClock(now: number): void {
    if (this.playingSegment !== null) this.stoppedAt ??= now;
  }

  private matchesLive(seg: PlaybackTarget): boolean {
    return !!this.live && this.live.turn_id === seg.turn_id && this.live.message_id === seg.message_id
      && this.live.swipe_id === seg.swipe_id;
  }

  completeCutSegment(seg: QueuedAudioSegment): void {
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

  getPlaybackCutState(now: number): PlaybackCut | null {
    if (!this.live) return null;
    now = this.stoppedAt ?? now;
    const active = this.playingSegment === this.nextPlannedSegment() ? this.playingSegment : null;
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

  startSegment(segment: QueuedAudioSegment, whole?: {start: number; duration: number}) {
    if (!this.matchesLive(segment) || segment.seg_idx <= this.completed) return;
    this.clearCutClock();
    this.playingSegment = segment.seg_idx;
    if (whole) {
      this.windows.push(whole);
      this.durationKnown = true;
    }
  }

  addChunk(chunk: StreamAudioChunk, start: number, duration: number) {
    if (!this.matchesLive(chunk) || this.playingSegment !== chunk.seg_idx) return;
    if (chunk.seq !== this.windows.length) this.streamIntact = false;
    this.windows.push({start, duration});
  }

  finishStream(seg: QueuedAudioSegment, chunkCount?: number) {
    if (this.matchesLive(seg) && this.playingSegment === seg.seg_idx) {
      this.durationKnown = this.streamIntact && (chunkCount === undefined || chunkCount === this.windows.length);
    }
  }
}
