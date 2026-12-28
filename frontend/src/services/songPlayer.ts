import type {LrcLine, SongCuePayload, SongOutcome, VocalMouth} from "./apiSongs";
import type {SongAudioFrame} from "../types/avatar";
import { acquireAudioOutput, releaseAudioOutput } from "./audioOutput.ts";
import { DuetMix } from "./songDuetMix.ts";

export const SONG_CLOCK_TICK_MS = 50;

export function vocalLevelAt(mouth: VocalMouth | undefined, time: number): number | undefined {
  return vocalFrameAt(mouth, time)?.vocalLevel;
}

export function vocalFrameAt(mouth: VocalMouth | undefined, time: number, offsetMs = mouth?.offset_ms ?? 0): SongAudioFrame | undefined {
  if (!mouth?.levels?.length) return undefined;
  // Positive offset means the stem starts later. Never accumulate elapsed
  // ticks: both seeking and transport stalls must follow the audible mix.
  const frame = (time + offsetMs / 1000) * mouth.fps;
  if (frame < 0 || frame >= mouth.levels.length) return {rms:0, peak:0, vocalLevel:0};
  const i = Math.floor(frame);
  const mix = (a:number, b = 0) => a + (b - a) * (frame - i);
  const vocalLevel = mix(mouth.levels[i], mouth.levels[i+1]) / 255;
  const shapes = mouth.shapes;
  if (!shapes || !vocalLevel) return {rms:0, peak:0, vocalLevel};
  const channel = (n:number) => mix(shapes[3*i+n], shapes[3*i+n+3]) / 127;
  return {rms:0, peak:0, vocalLevel, vocalShape:{form:channel(0), pucker:channel(1), tongue:channel(2)}};
}

export function findActiveLrcLine(lines: LrcLine[], timeS: number) {
  let low = 0, high = lines.length;
  while (low < high) {
    const mid = (low + high) >>> 1;
    if (lines[mid].time_s <= timeS) low = mid + 1;
    else high = mid;
  }
  return {current:lines[low-1]?.text ?? "", next:lines[low]?.text ?? ""};
}

export function findActiveLrcState(lines: LrcLine[], timeS: number): {
  current: LrcLine | null;
  next: LrcLine | null;
  countdownDots: number;
} {
  if (!lines.length) return {current: null, next: null, countdownDots: 0};
  let low = 0, high = lines.length;
  while (low < high) {
    const mid = (low + high) >>> 1;
    if (lines[mid].time_s <= timeS) low = mid + 1;
    else high = mid;
  }
  const current = low > 0 ? lines[low - 1] : null;
  const next = low < lines.length ? lines[low] : null;
  let countdownDots = 0;
  if (next && !next.is_meta) {
    const untilNext = next.time_s - timeS;
    const prevEnd = current?.end_s ?? (current ? current.time_s + 3.0 : 0);
    const inIntroOrLongGap = !current || current.is_meta || (next.time_s - prevEnd >= 4.0 && timeS >= prevEnd);
    if (inIntroOrLongGap && untilNext > 0 && untilNext <= 3.0) {
      countdownDots = Math.min(3, Math.max(1, Math.ceil(untilNext)));
    }
  }
  return {current, next, countdownDots};
}

// Text generation and speech synthesis finish independently. A quiet gap
// between two still-pending intro segments is not the end of the introduction.
export class SongIntroQueue {
  private turn = -1;
  private finished = new Set<number>();
  private pending?: SongCuePayload;
  private accepted = false;
  private timer?: ReturnType<typeof setTimeout>;
  private delay = 0;
  private speechEnd?: number;
  private waitingSince?: number;
  private held = false;
  private preparation?: {
    duration: (cue: SongCuePayload) => number;
    waiting: (cue: SongCuePayload | null) => void;
    cancel: () => void;
  };
  private speaking: () => boolean;
  private play: (cue: SongCuePayload) => void;
  private onPending?: (cue: SongCuePayload | null) => void;
  constructor(speaking: () => boolean, play: (cue: SongCuePayload) => void, onPending?: (cue: SongCuePayload | null) => void,
    preparation?: SongIntroQueue["preparation"]) {
    this.speaking = speaking; this.play = play; this.onPending = onPending;
    this.preparation = preparation;
  }
  begin(turn: number) {
    this.stopTimer();
    if (this.pending) this.preparation?.cancel();
    this.speechEnd = undefined;
    this.held = false;
    this.turn = turn; this.finished.clear(); this.pending = undefined; this.accepted = false;
    this.onPending?.(null);
  }
  clear() {this.begin(-1);}
  get waitingForIntro() {return !!this.pending;}
  mayNeedIntroAudio(turn:number, segment:number) {
    return this.turn === turn && !this.finished.has(segment) &&
      (!this.accepted || !!this.pending?.intro_seg_indices.includes(segment));
  }
  settled(turn: number, segment: number) {
    if (turn === this.turn) { this.finished.add(segment); this.drain(); }
  }
  offer(cue: SongCuePayload) {
    if (cue.turn_id !== this.turn || this.accepted) return;
    this.accepted = true;
    this.pending = cue;
    this.delay = this.preparation?.duration(cue) ?? 0;
    this.onPending?.(cue);
    this.drain();
  }
  private stopTimer() {
    clearTimeout(this.timer);
    this.timer = undefined;
    if (this.waitingSince !== undefined) this.preparation?.waiting(null);
    this.waitingSince = undefined;
  }
  speechChanged(speaking: boolean) {
    if (speaking) {
      this.speechEnd = undefined;
      this.stopTimer();
    } else {
      this.speechEnd = performance.now();
      queueMicrotask(() => this.drain());
    }
  }
  hold(value: boolean) {
    this.held = value;
    if (value) this.stopTimer();
    else this.drain();
  }
  drain() {
    const cue = this.pending;
    if (cue && !this.held && !this.speaking() && cue.intro_seg_indices.every(i => this.finished.has(i))) {
      if (this.delay > 0) {
        this.waitingSince ??= this.speechEnd ?? performance.now();
        const remaining = this.delay - (performance.now() - this.waitingSince);
        if (remaining > 1) {
          if (this.timer === undefined) {
            this.preparation?.waiting(cue);
            this.timer = setTimeout(() => {
              this.timer = undefined;
              if (this.pending === cue) this.drain();
            }, remaining);
          }
          return;
        }
      }
      this.stopTimer();
      this.pending = undefined;
      this.onPending?.(null);
      this.play(cue);
    }
  }
}

interface Callbacks {
  onClock: (cue: SongCuePayload | null, time: number) => void;
  onState: (cue: SongCuePayload | null) => void;
  onPauseChange?: (paused: boolean) => void;
  onBufferingChange?: (buffering: boolean) => void;
  onEnd: (cue: SongCuePayload, outcome: SongOutcome, played: number) => void;
  onError: (message: string) => void;
}

function sampleVoice(ctx: AudioContext, source: MediaElementAudioSourceNode) {
  const meter = ctx.createAnalyser();
  // About 43 ms at 48 kHz. Overlap windows even at a 30 Hz render rate.
  meter.fftSize = 2048;
  meter.smoothingTimeConstant = .5;
  source.connect(meter);
  const samples = new Float32Array(meter.fftSize);
  const bins = new Uint8Array(meter.frequencyBinCount);
  return () => {
    meter.getFloatTimeDomainData(samples);
    meter.getByteFrequencyData(bins);
    let sum = 0, peak = 0;
    for (const sample of samples) {
      sum += sample * sample;
      peak = Math.max(peak, Math.abs(sample));
    }
    return {rms:Math.sqrt(sum / samples.length), peak, bins, rate:ctx.sampleRate};
  };
}

export class SongPlayer {
  private callbacks: Callbacks;
  private ctx?: AudioContext;
  private cue?: SongCuePayload;
  private audio?: HTMLAudioElement;
  private gain?: GainNode;
  private source?: MediaElementAudioSourceNode;
  private meter?: () => SongAudioFrame;
  private prepared?: {cue: SongCuePayload; audio: HTMLAudioElement};
  private mix?: DuetMix;
  private cancelSwitch?: () => void;
  private levelOffset = 0;
  private playAttempt = 0;
  private timer?: ReturnType<typeof setInterval>;
  private tickFn?: () => void;
  private clockPaused = false;
  private waiting = false;
  private seeking = false;
  private fullVolume = 0.72;
  private acapellaVolume = 0.55;
  constructor(callbacks: Callbacks) { this.callbacks = callbacks; }
  get currentTime(): number { return this.audio?.currentTime ?? 0; }
  get playbackGain(): number { return this.targetGain(); }
  get paused(): boolean { return this.audio?.paused ?? false; }
  get isActivelyPlaying(): boolean {
    const audio = this.audio;
    return !!audio && this.timer !== undefined && !audio.paused && !audio.ended
      && !audio.seeking && !this.seeking && !this.waiting && this.ctx?.state !== "suspended";
  }

  private reportBuffering() {
    this.callbacks.onBufferingChange?.(this.waiting || this.seeking || !!this.audio?.seeking);
  }

  // Pull from the Live2D render loop, never the coarse lyric / Unity timer.
  // Other stages need neither an analyser nor a second animation loop.
  sampleAudio(): SongAudioFrame | null {
    if (!this.isActivelyPlaying || !this.source ||
        !this.ctx || typeof this.ctx.createAnalyser !== "function") return null;
    this.meter ??= sampleVoice(this.ctx, this.source);
    return this.meter();
  }

  preload(cue: SongCuePayload) {
    this.cancelPreload();
    this.levelOffset = 0;
    const audio = new window.Audio();
    this.prepared = {cue, audio};
    audio.preload = "auto";
    audio.src = cue.audio_url;
    if (cue.start_s) audio.currentTime = cue.start_s;
  }

  cancelPreload() {
    const audio = this.prepared?.audio;
    this.prepared = undefined;
    if (audio) { audio.removeAttribute("src"); audio.load(); }
  }

  private targetGain(cue?: SongCuePayload): number {
    const c = cue ?? this.cue;
    if (!c) return this.fullVolume;
    const raw = c.mode === "full" ? this.fullVolume : this.acapellaVolume;
    const db = Number.isFinite(c.gain_db) ? Math.max(-6, Math.min(3, c.gain_db!)) : 0;
    const level = Math.max(0, Math.min(1, (Number.isFinite(raw) ? raw : .72) + this.levelOffset));
    return Math.min(1, level * Math.pow(10, db / 20));
  }

  adjustVolume(delta: number) {
    const value = (this.cue ?? this.prepared?.cue)?.mode === "full" ? this.fullVolume : this.acapellaVolume;
    const level = Math.min(1, Math.max(0, value + this.levelOffset + delta));
    this.levelOffset = level - value;
    this.applyGainEnvelope();
    return Math.round(level * 100);
  }

  private applyGainEnvelope() {
    const cue = this.cue;
    const audio = this.audio;
    const master = this.gain;
    const ctx = this.ctx;
    if (!cue || !audio || !master || !ctx) return;
    const level = this.targetGain(cue);
    const now = ctx.currentTime;
    master.gain.cancelScheduledValues(now);
    if ((cue.mode === "full" && cue.cue_id) || audio.paused) {
      master.gain.setValueAtTime(level, now);
      return;
    }
    const remaining = Math.max(0, cue.end_s - audio.currentTime);
    // Keep the attack and last sung syllable intact. Actual playback can
    // start long after preload, so schedule using the audio's own position.
    const tail = Math.max(.001, Math.min(.18, (cue.end_s - cue.start_s) / 4));
    const attack = Math.min(.024, tail);
    const elapsed = Math.max(0, audio.currentTime - cue.start_s);
    master.gain.setValueAtTime(level * Math.min(1, remaining / tail, elapsed / attack), now);
    if (elapsed < attack) master.gain.linearRampToValueAtTime(level, now + attack - elapsed);
    if (remaining > tail) master.gain.setValueAtTime(level, now + remaining - tail);
    master.gain.linearRampToValueAtTime(0, now + remaining);
  }

  setVolumes(fullVolume: number, acapellaVolume: number) {
    if (Number.isFinite(fullVolume)) this.fullVolume = Math.max(0, Math.min(1, fullVolume));
    if (Number.isFinite(acapellaVolume)) this.acapellaVolume = Math.max(0, Math.min(1, acapellaVolume));
    this.applyGainEnvelope();
  }

  private startClock() {
    if (!this.tickFn || this.timer !== undefined) return;
    this.clockPaused = false;
    this.reportBuffering();
    this.callbacks.onPauseChange?.(false);
    this.timer = setInterval(this.tickFn, SONG_CLOCK_TICK_MS);
    this.tickFn();
  }

  private pauseClock(audio: HTMLAudioElement) {
    this.clockPaused = true;
    this.mix?.pause();
    clearInterval(this.timer);
    this.timer = undefined;
    this.applyGainEnvelope();
    this.callbacks.onPauseChange?.(true);
    this.callbacks.onClock(null, audio.currentTime);
  }

  togglePause(): boolean {
    const audio = this.audio;
    const cue = this.cue;
    if (!audio || !cue) return false;
    // A pause can reject the original play() after a newer resume has begun.
    const attempt = ++this.playAttempt;
    if (audio.paused) {
      void Promise.all([this.ctx?.state === "suspended" ? this.ctx.resume() : undefined, audio.play()]).then(() => {
        if (this.audio === audio && this.cue === cue && !audio.paused && attempt === this.playAttempt) {
          this.mix?.start();
          this.applyGainEnvelope();
          this.startClock();
        }
      }).catch(() => {
        if (this.audio === audio && attempt === this.playAttempt) this.fail();
      });
      return false;
    }
    audio.pause();
    this.pauseClock(audio);
    return true;
  }

  seek(timeS: number) {
    const audio = this.audio;
    const cue = this.cue;
    if (!audio || !cue || !Number.isFinite(timeS)) return;
    const clamped = Math.max(cue.start_s, Math.min(Math.max(cue.start_s, cue.end_s - 0.05), timeS));
    audio.currentTime = clamped;
    if (audio.seeking) {
      this.seeking = true;
      this.reportBuffering();
    }
    this.mix?.sync();
    this.applyGainEnvelope();
    this.callbacks.onClock(audio.paused ? null : cue, clamped);
  }

  // Keep the old source audible while the replacement is fetched and decoded.
  // The candidate is silent until the owner revalidates the request after play().
  async switchCue(cue: SongCuePayload, valid: () => boolean, commit: () => void) {
    this.cancelSwitch?.();
    if (!valid()) return;
    const audio = new window.Audio();
    const cancel = () => {
      this.cancelSwitch = undefined;
      audio.pause();
      audio.removeAttribute("src");
      audio.load();
    };
    this.cancelSwitch = cancel;
    try {
      const ctx = this.ctx ??= acquireAudioOutput();
      audio.muted = true;
      audio.src = cue.audio_url;
      audio.currentTime = cue.start_s;
      await Promise.all([ctx.state === "suspended" ? ctx.resume() : undefined, audio.play()]);
      if (this.cancelSwitch !== cancel || !valid() || audio.paused || audio.ended) return;
      commit();
      if (this.cancelSwitch !== cancel || !valid()) return;
      this.cancelSwitch = undefined;
      await this.playCue(cue, undefined, audio);
    } catch (error) {
      if (this.cancelSwitch === cancel && valid()) throw error;
    } finally {
      if (this.cancelSwitch === cancel) cancel();
    }
  }

  async playCue(cue: SongCuePayload, duet?: {instrumental?: string}, started?: HTMLAudioElement) {
    const ready = this.prepared?.cue === cue ? this.prepared.audio : null;
    if (ready) this.prepared = undefined;
    this.stop("stopped");
    this.cue = cue;
    const attempt = ++this.playAttempt;
    if (!ready) this.levelOffset = 0;
    this.callbacks.onPauseChange?.(false);
    this.callbacks.onBufferingChange?.(true);
    this.callbacks.onState(cue);
    try {
      const ctx = this.ctx ??= acquireAudioOutput();
      const audio = this.audio = started ?? ready ?? new window.Audio();
      const master = this.gain = ctx.createGain();
      master.gain.setValueAtTime(cue.mode === "full" && cue.cue_id ? this.targetGain(cue) : 0, ctx.currentTime);
      this.source = ctx.createMediaElementSource(audio);
      if (duet) this.mix = new DuetMix(ctx, audio, this.source, master, duet.instrumental);
      else this.source.connect(master);
      master.connect(ctx.destination);
      const tick = () => {
        if (this.cue !== cue || this.audio !== audio || audio.paused) return;
        if (audio.currentTime >= cue.end_s && this.isActivelyPlaying) this.finish("completed");
        else {
          this.mix?.sync();
          this.callbacks.onClock(cue, audio.currentTime);
        }
      };
      this.tickFn = tick;
      const scheduleFade = () => {
        if (this.audio !== audio) return;
        this.applyGainEnvelope();
      };
      audio.onended = () => { if (this.audio === audio) this.finish("completed"); };
      audio.onerror = () => { if (this.audio === audio) this.fail(); };
      audio.ontimeupdate = tick;
      audio.onwaiting = () => {
        if (this.audio !== audio) return;
        this.waiting = true;
        this.mix?.pause();
        this.reportBuffering();
      };
      audio.onstalled = () => {
        if (this.audio === audio && !audio.paused && audio.readyState < 3) {
          this.waiting = true;
          this.reportBuffering();
        }
      };
      const leaveWaiting = () => {
        const wasWaiting = this.waiting;
        this.waiting = false;
        this.reportBuffering();
        if (wasWaiting && this.isActivelyPlaying) tick();
      };
      audio.oncanplay = () => {
        if (this.audio === audio) leaveWaiting();
      };
      // Native media controls can bypass togglePause. Ignore the queued
      // pause event from our own button, an ended clip or a newer resume.
      audio.onpause = () => {
        if (this.audio === audio && audio.paused && !audio.ended && this.timer !== undefined) {
          this.pauseClock(audio);
        }
      };
      audio.onplaying = () => {
        if (this.audio === audio && !audio.paused) {
          this.mix?.start();
          leaveWaiting();
          scheduleFade();
          if (this.clockPaused) this.startClock();
        }
      };
      audio.onseeking = () => {
        if (this.audio !== audio) return;
        this.seeking = true;
        this.reportBuffering();
      };
      audio.onseeked = () => {
        if (this.audio === audio) {
          this.seeking = false;
          if (audio.readyState < 3) this.waiting = true;
          this.reportBuffering();
          scheduleFade();
          if (this.isActivelyPlaying) tick();
        }
      };
      if (cue.start_s > 0) {
        audio.onloadedmetadata = () => {
          if (this.audio === audio && audio.currentTime < cue.start_s - 0.5) {
            audio.currentTime = cue.start_s;
          }
        };
      }
      if (started) {
        if (audio.currentTime - cue.start_s > .05) audio.currentTime = cue.start_s;
        audio.muted = false;
      } else {
        if (!ready) audio.src = cue.audio_url;
        if (!ready || Math.abs(audio.currentTime - cue.start_s) > .05) audio.currentTime = cue.start_s;
        await Promise.all([ctx.state === "suspended" ? ctx.resume() : undefined, audio.play()]);
      }
      if (this.audio !== audio || audio.paused || this.playAttempt !== attempt) return;
      this.mix?.start();
      scheduleFade();
      this.startClock();
    } catch {
      // Our pause/resume buttons change the attempt. An external AbortError on
      // the active attempt must still clear the buffering state and the cue.
      if (this.cue === cue && attempt === this.playAttempt) this.fail();
    }
  }
  private fail() {
    this.finish("stopped");
    this.callbacks.onError("未能开始演唱，请检查音频文件，再从点歌台播放。");
  }
  stop(reason: "stopped" | "barge_in" | "switch") {
    this.cancelSwitch?.();
    this.cancelPreload();
    this.finish(reason === "switch" ? "stopped" : reason);
  }
  private finish(outcome: SongOutcome) {
    const cue = this.cue;
    if (!cue) return;
    this.cue = undefined;
    const audio = this.audio;
    this.audio = undefined;
    clearInterval(this.timer);
    this.mix?.dispose();
    this.mix = undefined;
    this.timer = undefined;
    this.tickFn = undefined;
    this.clockPaused = false;
    this.waiting = this.seeking = false;
    const time = Math.min(cue.end_s, audio?.currentTime ?? cue.start_s);
    if (audio) {
      audio.onloadedmetadata = audio.onplaying = audio.onpause = audio.onended = audio.ontimeupdate = audio.onseeking = audio.onseeked = audio.onerror = audio.onwaiting = audio.onstalled = audio.oncanplay = null;
      audio.pause(); audio.removeAttribute("src"); audio.load();
    }
    this.source?.disconnect(); this.gain?.disconnect();
    this.meter = undefined;
    this.source = undefined; this.gain = undefined;
    this.callbacks.onPauseChange?.(false);
    this.callbacks.onBufferingChange?.(false);
    this.callbacks.onClock(null,0);
    this.callbacks.onState(null);
    this.callbacks.onEnd(cue,outcome,Math.max(0,time-cue.start_s));
  }
  dispose() {
    this.stop("switch");
    if (this.ctx) releaseAudioOutput(this.ctx);
    this.ctx = undefined;
  }
}
