import type { LiveVoiceSettings } from "../types/config";

type Event = "idle" | "speech_start" | "barge_in" | "speech_end";

// CPU-only microphone classifier. The voice-frequency crossing guard rejects DC,
// isolated clicks and much high-frequency noise before the sustained-speech gate.
export function measureSpeech(pcm: Float32Array, sampleRate: number) {
  let power = 0, crossings = 0;
  for (let i = 0; i < pcm.length; i++) {
    power += pcm[i] * pcm[i];
    if (i && (pcm[i] > 0) !== (pcm[i - 1] > 0)) crossings++;
  }
  const rms = Math.sqrt(power / pcm.length);
  const frequency = crossings * sampleRate / (2 * pcm.length);
  const speechProb = frequency >= 60 && frequency <= 3600 ? Math.min(1, rms / .045) : 0;
  return {rms, speechProb};
}

// A single sustained sinusoid (for example a device tone) satisfies
// x[n-1] - 2*x[n] + x[n+1] = k*x[n] for every sample, at any pitch or phase.
// Reject only near-perfect fits, not vowels with harmonics, breath or noise.
function isPureTone(pcm: Float32Array): boolean {
  if (pcm.length < 64) return false;
  let energy = 0, curvature = 0, cross = 0;
  for (let i = 1; i < pcm.length - 1; i++) {
    const value = pcm[i];
    const difference = pcm[i - 1] + pcm[i + 1] - 2 * value;
    energy += value * value;
    curvature += difference * difference;
    cross += difference * value;
  }
  return cross < 0 && cross * cross > .9999 * energy * curvature;
}

export class VadStateMachine {
  candidateSince: number | null = null;
  private started: number | null = null;
  private lastSpeech = 0;
  private previousFrameAt = 0;

  feedFrame(rms: number, speechProb: number, nowMs: number, opts: {
    isAiSpeaking: boolean; settings?: Partial<LiveVoiceSettings>;
  }): Event {
    // Worklet timestamps mark the end of a block. Count one block of audio
    // toward the 80 ms onset, but never reduce either playback guard.
    const blockMs = Math.min(20, Math.max(0, nowMs - this.previousFrameAt));
    this.previousFrameAt = nowMs;
    const settings = opts.settings ?? {};
    const guarded = opts.isAiSpeaking && this.started === null;
    if (guarded && (settings.barge_in_enabled === false || settings.barge_in_mode === "off")) {
      this.candidateSince = null;
      return "idle";
    }
    const speaker = guarded && settings.barge_in_mode !== "headset";
    const speech = rms >= (speaker ? .034 : .012) && speechProb >= (speaker ? .78 : .35);
    if (this.started !== null) {
      if (speech) this.lastSpeech = nowMs;
      if (nowMs - this.lastSpeech >= (settings.vad_silence_ms ?? 900) || nowMs - this.started >= 30000) {
        this.started = null;
        this.candidateSince = null;
        return "speech_end";
      }
    } else {
      const hold = speaker ? Math.max(350, settings.barge_in_min_ms ?? 350) : 80;
      const sustained = this.candidateSince !== null &&
        nowMs - this.candidateSince + (guarded ? 0 : blockMs) >= hold;
      // A fading vowel may finish the last block only. It cannot start a
      // candidate, bridge a pause, interrupt playback or extend a recording.
      const softEnding = !guarded && sustained && rms >= .010 && speechProb >= .20;
      if (!speech && !softEnding) {
        this.candidateSince = null;
      } else if (sustained) {
        this.lastSpeech = nowMs;
        this.started = nowMs;
        return guarded ? "barge_in" : "speech_start";
      } else this.candidateSince ??= nowMs;
    }
    return "idle";
  }
}

export class LocalUtterance {
  private vad = new VadStateMachine();
  private frames: Array<{time: number; pcm: Float32Array}> = [];
  private recording = false;

  feed(pcm: Float32Array, rms: number, probability: number, time: number, speaking: boolean, settings: Partial<LiveVoiceSettings>) {
    if (speaking && !this.recording && probability > 0 && isPureTone(pcm)) probability = 0;
    const event = this.vad.feedFrame(rms, probability, time, {isAiSpeaking: speaking, settings});
    this.frames.push({time, pcm});
    if (!this.recording) {
      const earliest = (this.vad.candidateSince ?? time) - 300;
      while (this.frames[0].time < earliest) this.frames.shift();
    }
    if (event === "speech_start" || event === "barge_in") this.recording = true;
    if (event === "speech_end") {
      this.recording = false;
      const frames = this.frames.map(frame => frame.pcm);
      this.frames = [];
      return {event, frames};
    }
    return {event, frames: undefined};
  }
}

export function encodeWav(frames: Float32Array[], rate: number) {
  const length = frames.reduce((n, f) => n + f.length, 0);
  const buffer = new ArrayBuffer(44 + length * 2);
  const view = new DataView(buffer);
  const bytes = new Uint8Array(buffer);
  const encoder = new TextEncoder();
  bytes.set(encoder.encode("RIFF"), 0);
  view.setUint32(4, 36 + length * 2, true);
  bytes.set(encoder.encode("WAVEfmt "), 8);
  view.setUint32(16, 16, true);
  view.setUint16(20, 1, true);
  view.setUint16(22, 1, true);
  view.setUint32(24, rate, true);
  view.setUint32(28, rate * 2, true);
  view.setUint16(32, 2, true);
  view.setUint16(34, 16, true);
  bytes.set(encoder.encode("data"), 36);
  view.setUint32(40, length * 2, true);
  let offset = 44;
  for (const frame of frames) for (const sample of frame) {
    view.setInt16(offset, Math.round(Math.max(-1, Math.min(1, sample)) * 32767), true);
    offset += 2;
  }
  return new Blob([buffer], {type: "audio/wav"});
}

export class ProactiveClock {
  private userTime: number | undefined;
  private next = 0;

  due(now: number, userTime: number, interval: number, max: number, unanswered: number, blocked: boolean) {
    if (this.userTime !== userTime) {
      this.userTime = userTime;
      this.next = Math.max(now, userTime) + interval;
    }
    if (blocked) this.next = now + interval;
    if (now < this.next || unanswered >= max) return false;
    this.next = now + interval;
    return true;
  }
}
