import type {AvatarAudioSink} from "../hooks/useTavernAudio";
import type {SongCuePayload} from "./apiSongs";
import {apiAssets} from "./apiAssets";
import {acquireAudioOutput, releaseAudioOutput} from "./audioOutput";

/** One locally synthesized line, only in a measured instrumental gap. Never queue it late. */
export function prepareSongAside(cue: SongCuePayload) {
  const gap = cue.aside;
  if (!gap || !cue.cue_id || cue.mode !== "full" || !gap.text || gap.end_s <= gap.start_s) return;
  const ctx = acquireAudioOutput();
  const controller = new AbortController();
  const {signal} = controller;
  let buffer: AudioBuffer | undefined;
  let url = "";
  let source: AudioBufferSourceNode | undefined;
  let used = false, began = 0;
  const level = ctx.createGain();
  level.connect(ctx.destination);
  void (async () => {
    try {
      const line = await apiAssets.auditionEmotion({
        emotion_id: cue.emotion || "default_warm", text: gap.text,
      }, cue.character_id, signal);
      if (signal.aborted || !line?.audio_url || line.duration_ms > (gap.end_s - gap.start_s) * 1000) return;
      url = line.audio_url;
      const response = await fetch(url, {signal});
      if (response.ok && !signal.aborted) buffer = await ctx.decodeAudioData(await response.arrayBuffer());
    } catch { /* Optional speech must never interrupt the song. */ }
  })();

  function stop() {
    source?.stop();
    source?.disconnect();
    source = undefined;
  }
  return {
    tick(time: number, busy: boolean, gain: number, sink?: AvatarAudioSink | null) {
      if (time < gap.start_s || time >= gap.end_s || busy || !gain) {
        stop();
        if (time >= gap.start_s) used = true;
        return false;
      }
      if (!buffer) return false;
      if (!used && time + buffer.duration < gap.end_s) {
        used = true;
        const node = source = ctx.createBufferSource();
        node.buffer = buffer;
        node.connect(level);
        node.onended = () => {if (source === node) source = undefined;};
        began = ctx.currentTime;
        node.start();
      }
      if (!source) return false;
      level.gain.value = gain;
      const at = ctx.currentTime - began;
      const data = buffer.getChannelData(0);
      const first = Math.floor(at * buffer.sampleRate);
      let sum = 0, peak = 0;
      for (let i = first; i < Math.min(data.length, first + 1024); i++) {
        sum += data[i] * data[i];
        peak = Math.max(peak, Math.abs(data[i]));
      }
      const rms = Math.sqrt(sum / 1024);
      sink?.onAudioTick(rms, peak);
      sink?.onPlaybackClock?.(url, at, rms, {emotion: cue.emotion || "default_warm", duration: buffer.duration});
      return true;
    },
    stop,
    dispose() {
      controller.abort();
      stop();
      level.disconnect();
      releaseAudioOutput(ctx);
    },
  };
}
