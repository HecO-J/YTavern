import { useEffect, useLayoutEffect, useMemo, useRef } from "preact/hooks";
import { AudioQueuePlayer } from "../services/audioQueue";
import { playbackClient } from "../services/api";
import { requestJson } from "../services/apiHttp";
import { stopSinging } from "../services/singingControls";
import { activeCharacterSignal, activeSegmentSignal, isSpeakingSignal, mascotStateHintSignal,
  pendingSpeechSignal, speechGapSignal, statusNoticeSignal } from "../state/appStore";
import type { AvatarStateEventData, SpeechPerformance } from "../types/avatar";

export interface AvatarAudioSink {
  onStateEvent: (evt: AvatarStateEventData) => void;
  onAudioTick: (rms: number, peak: number, freqBins?: Uint8Array, sampleRate?: number) => void;
  onPlaybackClock?: (clip: string | null, time: number, rms: number, delivery?: SpeechPerformance) => void;
}

let presenceSequence = 0;

/** Playback can continue after the server has finished generating every sentence. */
export function usePlaybackPresence(active: boolean) {
  useLayoutEffect(() => {
    if (!active) return;
    const report = (active: boolean) => {
      void requestJson("/api/voice/playback-presence", {
        method: "POST", headers: {"Content-Type": "application/json"}, keepalive: true,
        body: JSON.stringify({client: playbackClient, sequence: ++presenceSequence, active}),
      }).catch(() => {}); // Lost reports expire on the server.
    };
    const refresh = () => report(true);
    const stop = () => report(false);
    refresh();
    const timer = window.setInterval(refresh, 15000);
    window.addEventListener("pagehide", stop);
    window.addEventListener("pageshow", refresh);
    return () => {
      window.clearInterval(timer);
      window.removeEventListener("pagehide", stop);
      window.removeEventListener("pageshow", refresh);
      stop();
    };
  }, [active]);
}

export function useTavernAudio() {
  const mascotImgRef = useRef<HTMLImageElement>(null);
  const avatarAdapterHookRef = useRef<{ current: AvatarAudioSink | null }>({ current: null });

  const audioPlayer = useMemo(
    () =>
      new AudioQueuePlayer({
        onAbort: () => stopSinging(),
        onPendingSpeechChange: (waiting, played) => {
          speechGapSignal.value = waiting && !!played;
          pendingSpeechSignal.value = waiting;
        },
        onAudioError: message => { statusNoticeSignal.value = message; },
        getDefaultEmotion: () => activeCharacterSignal.value?.default_emotion || "neutral",
        onPlaybackClock: (clip, time, rms, delivery) =>
          avatarAdapterHookRef.current.current?.onPlaybackClock?.(clip, time, rms, delivery),
        onSegmentActive: (seg) => {
          activeSegmentSignal.value = seg ? { swipeId: seg.swipe_id, segIdx: seg.seg_idx } : null;
        },
        onSpeakingStateChange: (speaking, seg) => {
          isSpeakingSignal.value = speaking;
          mascotStateHintSignal.value = speaking ? `♪ ${seg?.emotion || "语音中"}` : "";
          const cue = seg?.avatar_cue;
          avatarAdapterHookRef.current.current?.onStateEvent({
            state: speaking ? "speaking" : "idle",
            emotion: cue?.emotion || seg?.emotion || activeCharacterSignal.value?.default_emotion || "neutral",
            turn_id: seg?.turn_id || 0,
            seg_idx: seg?.seg_idx || 0,
            gaze_target: cue?.gaze_target || "user",
            blink_suppress: Boolean(cue?.blink_suppress),
            motion_cue: cue?.motion_cue || (speaking ? "nod" : "idle_breath"),
            mouth_form: typeof cue?.mouth_form === "number" ? cue.mouth_form : 0.25,
            extras: cue?.extras,
          });
          if (!speaking && mascotImgRef.current) mascotImgRef.current.style.transform = "";
        },
        onAudioRmsTick: (rms, peak, freqBins, sampleRate) => {
          avatarAdapterHookRef.current.current?.onAudioTick(rms, peak, freqBins, sampleRate);
          const img = mascotImgRef.current;
          if (!img) return;
          if (rms < 0.005) {
            img.style.transform = "";
            return;
          }
          const lift = Math.min(5.0, rms * 20.0);
          const scale = 1.0 + Math.min(0.03, rms * 0.1);
          img.style.transform = `translate3d(0, ${(-lift).toFixed(2)}px, 0) scale(${scale.toFixed(4)})`;
        },
      }),
    []
  );

  useEffect(() => () => audioPlayer.dispose(), [audioPlayer]);

  return { audioPlayer, mascotImgRef, avatarAdapterHookRef };
}
