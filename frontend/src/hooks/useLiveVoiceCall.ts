import { useCallback, useLayoutEffect, useRef, useState } from "preact/hooks";
import { api } from "../services/api";
import { prepareAsr } from "../services/asrPreparation";
import { isBusySignal, isSingingSignal, isSpeakingSignal } from "../state/appStore";
import { currentSong, handleSingingInterjection, pendingSong } from "../services/singingControls";
import { classifySongRemark } from "../services/singingInteraction";
import { handleSongGameInput, songRound } from "../services/songGames";
import type { LiveVoiceSettings } from "../types";
import { encodeWav, LocalUtterance, measureSpeech } from "../utils/localVad";
import { uiError } from "../utils/uiError";

// Audio callbacks continue in the tray, where animation frames are suspended.
// Copy one block every ~20 ms. The unmodified output remains silent.
const pcmWorklet = `
class LivePcm extends AudioWorkletProcessor {
  constructor() {
    super();
    this.frame = new Float32Array(Math.max(128, Math.round(sampleRate * .02)));
    this.position = 0;
  }
  process(inputs) {
    const samples = inputs[0][0];
    if (samples) for (const sample of samples) {
      this.frame[this.position++] = sample;
      if (this.position === this.frame.length) {
        this.port.postMessage(this.frame, [this.frame.buffer]);
        this.frame = new Float32Array(this.position);
        this.position = 0;
      }
    }
    return true;
  }
}
registerProcessor("live-pcm", LivePcm);`;

export type MicState = "off" | "starting" | "listening" | "hearing" | "transcribing";
interface Options {
  settings?: LiveVoiceSettings;
  contextKey: string;
  hasPendingSpeech?: () => boolean;
  onInterrupt: () => void | Promise<void>;
  onTranscribed: (text: string, signal: AbortSignal) => void | Promise<void>;
  onError: (message: string) => void;
}
interface SpeechStart {
  singing: typeof currentSong.value;
  game: typeof songRound.value;
  followUpAfter?: number;
  interrupted?: Promise<boolean>;
}
type Utterance = SpeechStart & {audio: Blob};
// LocalUtterance limits each recording to 30 seconds. Keep at most two
// additional utterances in memory while the recognizer handles the first.
const MAX_WAITING = 2;
interface MicResources {stream?: MediaStream; context: AudioContext; node?: AudioWorkletNode; upload?: AbortController; queue: Utterance[]}

export function useLiveVoiceCall(opts: Options) {
  const latest = useRef(opts);
  latest.current = opts;
  const [micState, setMicState] = useState<MicState>("off");
  const resource = useRef<MicResources | null>(null);
  const revision = useRef(0);
  const stopLiveCall = useCallback(() => {
    revision.current++;
    const active = resource.current;
    resource.current = null;
    if (active) active.queue.length = 0;
    active?.upload?.abort();
    if (active?.node) {
      active.node.port.onmessage = null;
      active.node.port.close();
      active.node.disconnect();
    }
    active?.stream?.getTracks().forEach(track => { track.onended = null; track.stop(); });
    if (active && active.context.state !== "closed") void active.context.close().catch(() => {});
    setMicState("off");
  }, []);
  useLayoutEffect(() => {
    window.addEventListener("pagehide", stopLiveCall);
    return () => { window.removeEventListener("pagehide", stopLiveCall); stopLiveCall(); };
  }, [opts.contextKey, stopLiveCall]);

  async function toggleLiveCall() {
    if (resource.current) { stopLiveCall(); return; }
    const request = ++revision.current;
    const key = opts.contextKey;
    const current = () => revision.current === request && latest.current.contextKey === key;
    try {
      if (!navigator.mediaDevices?.getUserMedia) throw new Error("Microphone unavailable");
      prepareAsr();
      // This worklet only reads the mic. Supporting browsers can process it
      // without opening a second hardware output or routing the mic to speakers.
      const captureOptions = { latencyHint: "interactive", sinkId: { type: "none" } } as const;
      const context = new AudioContext(captureOptions);
      const active: MicResources = {context, queue: []};
      resource.current = active;
      setMicState("starting");
      // Resume during the user's gesture, before permission and worklet awaits.
      const ready = context.resume();
      void ready.catch(() => {});
      const stream = await navigator.mediaDevices.getUserMedia({
        audio: {channelCount: 1, echoCancellation: true, noiseSuppression: true, autoGainControl: true},
      });
      if (!current()) { stream.getTracks().forEach(track => track.stop()); return; }
      active.stream = stream;
      for (const track of stream.getAudioTracks()) track.onended = () => {
        if (current()) { stopLiveCall(); latest.current.onError("麦克风已断开，通话已结束。"); }
      };
      const url = URL.createObjectURL(new Blob([pcmWorklet], {type: "text/javascript"}));
      try { await Promise.all([ready, context.audioWorklet.addModule(url)]); }
      finally { URL.revokeObjectURL(url); }
      if (!current()) return;
      const node = new AudioWorkletNode(context, "live-pcm", {channelCount: 1, channelCountMode: "explicit"});
      active.node = node;
      const source = context.createMediaStreamSource(stream);
      source.connect(node).connect(context.destination);
      const utterance = new LocalUtterance();
      let elapsed = 0;
      let transcribing = false;
      let dispatched = 0;
      let stopping: Promise<boolean> | undefined;
      let recording: SpeechStart | undefined;
      const replying = () => isSpeakingSignal.peek() || isBusySignal.peek() || !!latest.current.hasPendingSpeech?.();
      // A new speech start and an older transcript may both need the same cut.
      const interrupt = () => stopping ??= Promise.resolve()
        .then(() => { if (current()) return latest.current.onInterrupt(); })
        .then(() => true, () => false)
        .finally(() => { stopping = undefined; });
      async function transcribe({audio, singing, game, interrupted, followUpAfter}: Utterance) {
        const upload = active.upload = new AbortController();
        try {
          const [result, cutSaved] = await Promise.all([
            api.transcribeAsrAudio(audio, "voice.wav", upload.signal),
            interrupted,
          ]);
          if (cutSaved === false) {
            if (current()) latest.current.onError("未能确认上一句的播放进度，本次语音未发送。");
            return;
          }
          const text = result.text.trim();
          if (!current()) return;
          if (!text) {
            if (interrupted) latest.current.onError("刚才没听清，回复已停止。可以再说一次，或点消息上的朗读重新听。");
            return;
          }
          const now = currentSong.peek() ?? pendingSong.peek();
          const round = songRound.peek();
          // A typed correction may have replaced this lyric while ASR was in flight.
          if (game?.kind !== round?.kind || game?.relayInput !== round?.relayInput) return;
          if (game?.kind === "relay" && game.phase !== "playing" && round?.phase === "playing") return;
          if (now && singing !== now) return;
          if (singing && !now && classifySongRemark(text)) return;
          if (handleSingingInterjection(text)) return;
          // Keep the noise gate for isolated fillers, but accept clear one-word replies.
          const words = text.replace(/[\p{P}\p{Z}\s]/gu, "");
          const accepted = words.length >= 2 || /^[好行是否对错不别要没能会有在想懂停等来去听唱]$/u.test(words);
          if (game?.kind === "relay" && !accepted) return;
          if ((game || now) && handleSongGameInput(text)) return;
          if (game?.kind === "duet") return;
          if (accepted) {
            // A reply to the first utterance may have started while this
            // follow-up was waiting. Never send into a busy, uncut turn.
            // An earlier cut belongs to the reply heard at capture time.
            // A queued sentence may since have started a different reply.
            const lateReply = followUpAfter !== undefined && (!interrupted || followUpAfter !== dispatched)
              && !singing && replying();
            const settings = latest.current.settings;
            if (lateReply && (settings?.barge_in_enabled === false || settings?.barge_in_mode === "off")) {
              latest.current.onError("上一句还在回复，打断已关闭。请等回复结束后再说一次。");
              return;
            }
            if ((singing && singing === now) || lateReply) {
              if (!await interrupt()) {
                if (current()) latest.current.onError("未能确认上一句的播放进度，本次语音未发送。");
                return;
              }
              if (!current()) return;
            }
            dispatched++;
            try { await latest.current.onTranscribed(text, upload.signal); }
            catch (err) { if (current()) latest.current.onError(uiError("语音消息未能发送。", err, "voice")); }
          }
        } catch (err) {
          if (!current()) return;
          // The settings event may have been missed while the stream was offline.
          if ((err as {status?: number} | null)?.status === 409) {
            stopLiveCall();
            latest.current.onError("语音识别设置已更改，通话已结束。请检查通话设置。");
          } else latest.current.onError(uiError("未能转写这段语音，请检查语音识别设置。", err, "voice"));
        } finally {
          active.upload = undefined;
        }
      }
      node.port.onmessage = async ({data}: MessageEvent<Float32Array>) => {
        if (!current()) return;
        elapsed += data.length * 1000 / context.sampleRate;
        const {rms, speechProb} = measureSpeech(data, context.sampleRate);
        // Detect speech on the capture clock, even while ASR is busy. A later
        // playback state must not change the echo guard for earlier samples.
        const state = utterance.feed(data, rms, speechProb, elapsed,
          replying() || isSingingSignal.peek(), latest.current.settings ?? {});
        if (state.event === "barge_in" || state.event === "speech_start") {
          setMicState("hearing");
          recording = {singing: currentSong.peek() ?? pendingSong.peek(), game: songRound.peek(),
            followUpAfter: transcribing ? dispatched : undefined};
          // Applause and song commands need a transcript before stopping the song.
          if (!recording.singing && state.event === "barge_in" && active.queue.length < MAX_WAITING) {
            recording.interrupted = interrupt();
          }
        }
        if (!state.frames || !recording) return;
        const started = recording;
        recording = undefined;
        setMicState("transcribing");
        if (active.queue.length >= MAX_WAITING) {
          latest.current.onError("语音积压，刚才这句未能发送。请等转写完成后再说一次。");
          return;
        }
        active.queue.push({...started, audio: encodeWav(state.frames, context.sampleRate)});
        if (transcribing) return;
        transcribing = true;
        try {
          while (current() && active.queue.length) await transcribe(active.queue.shift()!);
        } finally {
          transcribing = false;
          if (current() && !recording) setMicState("listening");
        }
      };
      node.onprocessorerror = () => {
        if (current()) { stopLiveCall(); latest.current.onError("麦克风录音中断，请重新开启通话。"); }
      };
      setMicState("listening");
    } catch (err) {
      if (current()) { stopLiveCall(); latest.current.onError(uiError("无法开始通话，请检查麦克风和录音权限。", err, "voice")); }
    }
  }
  return {liveCallActive: micState !== "off", micState, toggleLiveCall, stopLiveCall};
}
