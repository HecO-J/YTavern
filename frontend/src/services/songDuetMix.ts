// Blend the mix with its matching instrumental. This keeps the backing at
// normal level and only reduces the singer, even without a separate dry vocal.
export class DuetMix {
  private track?: HTMLAudioElement;
  private source?: MediaElementAudioSourceNode;
  private gain?: GainNode;
  private lead: GainNode;
  private audio: HTMLAudioElement;
  private playAttempt = 0;

  constructor(ctx: AudioContext, audio: HTMLAudioElement, source: MediaElementAudioSourceNode,
    output: GainNode, instrumental?: string) {
    this.audio = audio;
    this.lead = ctx.createGain();
    source.connect(this.lead);
    this.lead.connect(output);
    this.lead.gain.value = .60;
    if (!instrumental) return;
    const track = this.track = new window.Audio();
    track.preload = "auto";
    this.source = ctx.createMediaElementSource(track);
    const gain = this.gain = ctx.createGain();
    gain.gain.value = 0;
    this.source.connect(gain);
    gain.connect(output);
    track.onplaying = () => {
      if (this.track !== track) return;
      if (this.audio.paused) { this.pause(); return; }
      this.sync();
      this.lead.gain.value = .35;
      gain.gain.value = .65;
    };
    track.onwaiting = track.onended = () => { this.lead.gain.value = .60; gain.gain.value = 0; };
    track.onerror = () => this.dropInstrumental();
    track.src = instrumental;
  }

  start() {
    const track = this.track;
    if (!track || this.audio.paused || !track.paused) return;
    const attempt = ++this.playAttempt;
    track.currentTime = this.audio.currentTime;
    void track.play().catch(() => {
      // A delayed rejection from before pause must not tear down a resumed mix.
      if (this.track === track && attempt === this.playAttempt && !this.audio.paused) this.dropInstrumental();
    });
  }

  sync() {
    const track = this.track;
    if (!track || track.seeking || Math.abs(track.currentTime - this.audio.currentTime) < .025) return;
    if (track.ended && this.audio.currentTime >= track.duration) return;
    track.currentTime = this.audio.currentTime;
  }

  pause() {
    ++this.playAttempt;
    this.track?.pause();
  }

  private dropInstrumental() {
    const track = this.track;
    if (!track) return;
    this.track = undefined;
    track.onplaying = track.onwaiting = track.onended = track.onerror = null;
    track.pause();
    track.removeAttribute("src");
    track.load();
    this.source?.disconnect();
    this.gain?.disconnect();
    this.lead.gain.value = .60;
  }

  dispose() {
    this.dropInstrumental();
    this.lead.disconnect();
  }
}
