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
    // A seek can cancel a scheduled source before the audio clock advances.
    if (source && ctx.currentTime > began) used = true;
    source?.stop();
    source?.disconnect();
    source = undefined;
  }
  function sample() {
    if (!source || !buffer) return null;
    const data = buffer.getChannelData(0);
    const first = Math.floor((ctx.currentTime - began) * buffer.sampleRate);
    const end = Math.min(data.length, first + 1024);
    if (first < 0 || first >= end) return null;
    let sum = 0, peak = 0;
    for (let i = first; i < end; i++) {
      sum += data[i] * data[i];
      peak = Math.max(peak, Math.abs(data[i]));
    }
    return {rms:Math.sqrt(sum / (end - first)), peak};
  }
  return {
    tick(time: number, busy: boolean, gain: number, sink?: AvatarAudioSink | null) {
      if (signal.aborted || time < gap.start_s || time >= gap.end_s || busy || !gain) {
        stop();
        return false;
      }
      if (!buffer) return false;
      if (!source && !used && time + buffer.duration < gap.end_s) {
        const node = ctx.createBufferSource();
        node.buffer = buffer;
        node.connect(level);
        node.onended = () => {
          if (source !== node) return;
          used = true;
          node.disconnect();
          source = undefined;
        };
        began = ctx.currentTime;
        try {
          node.start();
          source = node;
        } catch {
          node.disconnect();
          return false;
        }
      }
      if (!source) return false;
      level.gain.value = gain;
      // Unity still receives a speech clip on the song clock. Live2D reads
      // the decoded speech buffer, never the backing track underneath it.
      sink?.onPlaybackClock?.(url, ctx.currentTime - began, sample()?.rms ?? 0, {
        emotion: cue.emotion || "default_warm", duration: buffer.duration, songAudio:sample,
      });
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
