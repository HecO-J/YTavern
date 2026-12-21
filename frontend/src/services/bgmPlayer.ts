import type { BgmSettings, BgmTrackItem } from "../types/config";
import { acquireAudioOutput, releaseAudioOutput } from "./audioOutput.ts";

export interface BgmPlaybackState {
  trackId: string;
  playing: boolean;
  wantsPlayback: boolean;
}

interface BgmCallbacks {
  audioUrl: (id: string) => string;
  onState: (state: BgmPlaybackState) => void;
  onError?: (message: string) => void;
}

function ramp(param: AudioParam, target: number, now: number, duration: number) {
  if (typeof param.cancelAndHoldAtTime === "function") {
    param.cancelAndHoldAtTime(now);
  } else {
    const current = param.value;
    param.cancelScheduledValues(now);
    param.setValueAtTime(current, now);
  }
  param.linearRampToValueAtTime(target, now + duration);
}

export class BgmAudioPlayer {
  private callbacks: BgmCallbacks;
  private tracks: BgmTrackItem[] = [];
  private trackId = "";
  private loopMode: BgmSettings["loop_mode"] = "list";
  private playing = false;
  private wantsPlayback = false;
  private volume = 0.5;
  private duckRatio = 0.25;
  private speaking = false;
  private ducked = false;
  private releaseTimer?: ReturnType<typeof setTimeout>;
  private audio?: HTMLAudioElement;
  private ctx?: AudioContext;
  private source?: MediaElementAudioSourceNode;
  private master?: GainNode;
  private duck?: GainNode;
  private loadedId = "";
  private attempt = 0;
  private pendingUnlock = false;
  private disposed = false;
  private pauseReasons = new Set<"tray" | "singing">();
  private pauseTimer?: ReturnType<typeof setTimeout>;

  constructor(callbacks: BgmCallbacks) {
    this.callbacks = callbacks;
  }

  private publish() {
    this.callbacks.onState({trackId: this.trackId, playing: this.playing, wantsPlayback: this.wantsPlayback});
  }

  private prepareAudio() {
    if (this.audio) return this.audio;
    const audio = new window.Audio();
    const ctx = acquireAudioOutput();
    try {
      const master = ctx.createGain();
      const duck = ctx.createGain();
      master.gain.value = this.volume;
      duck.gain.value = this.ducked ? this.duckRatio : 1;
      const source = ctx.createMediaElementSource(audio);
      source.connect(master);
      master.connect(duck);
      duck.connect(ctx.destination);
      this.ctx = ctx;
      this.audio = audio;
      this.master = master;
      this.duck = duck;
      this.source = source;
    } catch (error) {
      releaseAudioOutput(ctx);
      throw error;
    }
    audio.onerror = () => {
      if (audio.error && this.wantsPlayback && !this.disposed) this.reportError();
    };
    audio.onended = () => {
      if (this.wantsPlayback && !this.pauseReasons.size) void this.next();
    };
    return audio;
  }

  setPlaylist(tracks: BgmTrackItem[]) {
    const index = this.tracks.findIndex(track => track.id === this.trackId);
    this.tracks = tracks;
    if (tracks.some(track => track.id === this.trackId)) return;
    this.stopAudio();
    this.wantsPlayback = false;
    this.trackId = (tracks[index] ?? tracks[0])?.id ?? "";
    if (this.loadedId && this.audio) {
      this.audio.removeAttribute("src");
      this.audio.load();
      this.loadedId = "";
    }
    this.publish();
  }

  select(trackId: string) {
    if (!this.tracks.some(track => track.id === trackId)) return;
    this.stopAudio();
    this.wantsPlayback = false;
    this.trackId = trackId;
    this.publish();
  }

  setLoopMode(mode: BgmSettings["loop_mode"]) {
    this.loopMode = mode;
  }

  next() { return this.step(1); }
  prev() { return this.step(-1); }

  private async step(direction: number) {
    const count = this.tracks.length;
    if (!count) return;
    const index = this.tracks.findIndex(track => track.id === this.trackId);
    const nextIndex = this.loopMode === "single" ? index : (index + direction + count) % count;
    const id = this.tracks[nextIndex].id;
    if (id === this.loadedId && this.audio) this.audio.currentTime = 0;
    if (this.wantsPlayback) await this.play(id);
    else this.select(id);
  }

  async play(trackId = this.trackId) {
    if (this.disposed || !this.tracks.some(track => track.id === trackId)) return;
    if (trackId !== this.trackId) this.stopAudio();
    this.trackId = trackId;
    this.wantsPlayback = true;
    this.publish();
    if (this.pauseReasons.size === 0) await this.startAudio();
  }

  private async startAudio() {
    const attempt = ++this.attempt;
    this.pendingUnlock = false;
    try {
      const audio = this.prepareAudio();
      if (this.loadedId !== this.trackId) {
        audio.src = this.callbacks.audioUrl(this.trackId);
        this.loadedId = this.trackId;
      }
      const ctx = this.ctx!;
      // Both calls need the original user gesture. resume() can remain pending
      // before the first interaction, even when the media element can play.
      const resume = ctx.state === "running" ? undefined : ctx.resume();
      await Promise.all([resume, audio.play()]);
      if (this.attempt !== attempt) return;
      this.playing = true;
      this.publish();
    } catch (error) {
      if (this.attempt !== attempt) return;
      if (error instanceof DOMException && error.name === "NotAllowedError") {
        this.pendingUnlock = true;
        this.playing = false;
        this.publish();
      } else {
        this.reportError();
      }
    }
  }

  private reportError() {
    this.pause();
    this.callbacks.onError?.("这首背景音乐无法播放，请换一首或重新导入。");
  }

  async unlock() {
    if (!this.disposed && this.wantsPlayback && !this.pauseReasons.size
        && (this.pendingUnlock || this.ctx?.state === "suspended")) {
      await this.startAudio();
    }
  }

  private stopAudio() {
    ++this.attempt;
    clearTimeout(this.pauseTimer);
    this.pendingUnlock = false;
    this.audio?.pause();
    this.playing = false;
  }

  pause() {
    this.stopAudio();
    this.wantsPlayback = false;
    this.publish();
  }

  setExternalPause(reason: "tray" | "singing", paused: boolean) {
    const wasLocked = this.pauseReasons.size > 0;
    if (paused) this.pauseReasons.add(reason);
    else this.pauseReasons.delete(reason);
    if (wasLocked === (this.pauseReasons.size > 0) || this.disposed) return;
    clearTimeout(this.pauseTimer);
    if (paused) {
      ++this.attempt;
      if (this.playing && this.master && this.ctx) {
        ramp(this.master.gain, 0, this.ctx.currentTime, 0.12);
        this.pauseTimer = setTimeout(() => { this.stopAudio(); this.publish(); }, 120);
      } else {
        this.stopAudio();
      }
    } else {
      if (this.master && this.ctx) ramp(this.master.gain, this.volume, this.ctx.currentTime, 0.18);
      if (this.wantsPlayback) void this.startAudio();
    }
  }

  setVolume(volume: number) {
    this.volume = Math.min(1, Math.max(0, volume));
    if (this.master && this.ctx && !this.pauseReasons.size) {
      ramp(this.master.gain, this.volume, this.ctx.currentTime, 0.04);
    }
  }

  setDucking(active: boolean, ratio = this.duckRatio) {
    const newRatio = Math.min(1, Math.max(0, ratio));
    if (this.speaking === active && newRatio === this.duckRatio) return;
    const wasSpeaking = this.speaking;
    this.speaking = active;
    this.duckRatio = newRatio;
    if (active) {
      clearTimeout(this.releaseTimer);
      this.ducked = true;
      if (this.ctx && this.duck) ramp(this.duck.gain, newRatio, this.ctx.currentTime, 0.25);
    } else if (wasSpeaking) {
      this.releaseTimer = setTimeout(() => {
        this.ducked = false;
        if (this.ctx && this.duck) ramp(this.duck.gain, 1, this.ctx.currentTime, 0.6);
      }, 400);
    }
  }

  dispose() {
    this.disposed = true;
    clearTimeout(this.releaseTimer);
    this.stopAudio();
    if (this.audio) {
      this.audio.onerror = null;
      this.audio.onended = null;
      this.audio.removeAttribute("src");
      this.audio.load();
    }
    this.source?.disconnect?.();
    this.master?.disconnect?.();
    this.duck?.disconnect?.();
    if (this.ctx) releaseAudioOutput(this.ctx);
    this.audio = this.ctx = this.source = this.master = this.duck = undefined;
  }
}
