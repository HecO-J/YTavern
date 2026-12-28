import { effect } from "@preact/signals";
import { useCallback, useLayoutEffect, useRef, useState } from "preact/hooks";
import { AudioQueuePlayer } from "../services/audioQueue";
import type { ListeningState } from "../avatar/AvatarAdapter";
import { api } from "../services/api";
import { prepareAsr } from "../services/asrPreparation";
import { isBusySignal, isSingingSignal, isSpeakingSignal, pendingSpeechSignal, speechGapSignal, streamingTurnIdSignal } from "../state/appStore";
import { composerDraft, updateComposerDraft } from "../state/conversationDraft";
import { currentSong, handleSingingInterjection, pendingSong } from "../services/singingControls";
import { classifySongRemark } from "../services/singingInteraction";
import { handleSongGameInput, songRound, songRoundId } from "../services/songGames";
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
  releaseMicrophoneOnly?: () => void;
  hasPendingSpeech?: () => boolean;
  onInterrupt: () => void | Promise<void>;
  onTranscribed: (text: string, signal: AbortSignal) => void | Promise<void>;
  onError: (message: string) => void;
}
interface SpeechPause {
  player: AudioQueuePlayer;
  token: symbol;
  users: number;
  timer: number;
  expired?: boolean;
}

interface SpeechStart {
  singing: typeof currentSong.value;
  game: typeof songRound.value;
  roundId: number | null;
  followUpAfter?: number;
  bargeAt?: number;
  generation: number;
  pause?: SpeechPause;
  interrupted?: Promise<boolean>;
}
type Utterance = SpeechStart & {audio: Blob};
// LocalUtterance limits each recording to 30 seconds. Keep at most two
// additional utterances in memory while the recognizer handles the first.
const MAX_WAITING = 2;
const MAX_PAUSE_MS = 5000;
const SUSTAINED_VOICE_MS = 700;
interface MicResources {
  stream?: MediaStream;
  context: AudioContext;
  node?: AudioWorkletNode;
  upload?: AbortController;
  queue: Utterance[];
  pause?: SpeechPause;
}

function releasePause(active: MicResources, resume = true) {
  const pause = active.pause;
  if (!pause) return;
  active.pause = undefined;
  window.clearTimeout(pause.timer);
  if (resume) pause.player.resumeSoftPause(pause.token);
}

export function useLiveVoiceCall(opts: Options) {
  const latest = useRef(opts);
  latest.current = opts;
  const [micState, setMicState] = useState<MicState>("off");
  const [checking, setChecking] = useState(false);
  const [recognizing, setRecognizing] = useState(false);
  const [queuedUtterances, setQueuedUtterances] = useState(0);
  const [awaitingReply, setAwaitingReply] = useState(false);
  const resource = useRef<MicResources | null>(null);
  const revision = useRef(0);
  const chatGeneration = useRef(0);
  const generation = () => chatGeneration.current + AudioQueuePlayer.manualGeneration;
  useLayoutEffect(() => {
    // Observe admission synchronously, even when a reply starts and ends
    // between renders. Assigning its first server id keeps the same request.
    let busy = false;
    let turn: number | null = null;
    return effect(() => {
      const nextBusy = isBusySignal.value;
      const nextTurn = streamingTurnIdSignal.value;
      if ((nextBusy && !busy) || (turn !== null && nextTurn !== null && turn !== nextTurn)) {
        chatGeneration.current++;
      }
      busy = nextBusy;
      turn = nextTurn;
    });
  }, []);
  const stopLiveCall = useCallback(() => {
    revision.current++;
    const active = resource.current;
    resource.current = null;
    if (active) {
      active.queue.length = 0;
      releasePause(active);
    }
    setChecking(false);
    setRecognizing(false);
    setQueuedUtterances(0);
    setAwaitingReply(false);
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
      latest.current.releaseMicrophoneOnly?.();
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
      let strongVoiceMs = 0;
      let transcribing = false;
      let dispatched = 0;
      let dispatchedGeneration = -1;
      let stopping: {generation: number; result: Promise<boolean>} | undefined;
      let recording: SpeechStart | undefined;
      const replying = () => isBusySignal.peek() || isSpeakingSignal.peek() || pendingSpeechSignal.peek()
        || (latest.current.hasPendingSpeech?.() ?? !!AudioQueuePlayer.activeSpeaker?.hasActivePlaybackForCall());
      function holdSpeech(): SpeechPause | undefined {
        const player = AudioQueuePlayer.activeSpeaker;
        if (!player) return;
        const token = player.softPause();
        if (active.pause?.token === token) {
          active.pause.users++;
          return active.pause;
        }
        releasePause(active);
        setChecking(true);
        // A cold or stalled ASR worker must not leave the speaker muted.
        const timer = window.setTimeout(() => {
          if (active.pause?.token !== token) return;
          active.pause.expired = player.ownsSoftPause(token);
          releasePause(active);
          if (current()) setChecking(false);
        }, MAX_PAUSE_MS);
        active.pause = {player, token, timer, users: 1};
        return active.pause;
      }

      // A new speech start and an older transcript may both need the same cut.
      function interrupt(target: number): Promise<boolean> {
        if (stopping?.generation === target) return stopping.result;
        const held = active.pause;
        const result = Promise.resolve().then(async () => {
          if (!current() || generation() !== target) return false;
          // handleAbort reads the frozen cut before abortAll invalidates it.
          setChecking(false);
          try {
            await latest.current.onInterrupt();
            if (active.pause === held) releasePause(active, false);
            return true;
          } catch {
            if (active.pause === held) releasePause(active);
            return false;
          }
        }).finally(() => { if (stopping?.result === result) stopping = undefined; });
        stopping = {generation: target, result};
        return result;
      }

      async function transcribe({generation: origin, audio, singing, game, roundId, bargeAt, pause, interrupted, followUpAfter}: Utterance) {
        const upload = active.upload = new AbortController();
        setRecognizing(true);
        try {
          const [result, cutSaved] = await Promise.all([
            api.transcribeAsrAudio(audio, "voice.wav", upload.signal),
            interrupted,
          ]);
          if (!current() || roundId !== songRoundId.peek()) return;
          if (cutSaved === false) {
            latest.current.onError("未能确认上一句的播放进度，本次语音未发送。");
            return;
          }
          const text = result.text.trim();
          if (!text) {
            if (interrupted) latest.current.onError("刚才没听清，回复已停止。可以再说一次，或点消息上的朗读重新听。");
            return;
          }
          // Only a queued follow-up may target a newer reply from this call.
          const followUp = followUpAfter !== undefined && followUpAfter !== dispatched;
          const target = followUp ? dispatchedGeneration : origin;
          if (generation() !== target) return;
          const now = currentSong.peek() ?? pendingSong.peek();
          const round = songRound.peek();
          // A typed correction may have replaced this lyric while ASR was in flight.
          if (game?.kind !== round?.kind || game?.relayInput !== round?.relayInput) return;
          if (game?.kind === "relay" && game.phase !== "playing" && round?.phase === "playing") return;
          if (now && singing !== now) return;
          if (singing && !now && classifySongRemark(text)) return;
          // Keep the noise gate for isolated fillers, but accept clear one-word replies.
          const words = text.replace(/[\p{P}\p{Z}\s]/gu, "");
          const accepted = words.length >= 2 || /^[好行是否对错不别要没能会有在想懂停等来去听唱]$/u.test(words);
          const keepDraft = (reason: string) => {
            const draft = composerDraft.peek().text;
            updateComposerDraft({text: draft ? `${draft} ${text}` : text});
            latest.current.onError(reason + "转写已保留在草稿。");
          };
          // Expiry belongs to this utterance, not to a later pause on the
          // same player. A delayed answer cannot cut the resumed sentence.
          if (pause?.expired && !interrupted) {
            if (accepted) keepDraft("朗读已继续，");
            return;
          }
          if (handleSingingInterjection(text)) return;
          if (game?.kind === "relay" && !accepted) return;
          if ((game || now) && handleSongGameInput(text, roundId ?? undefined)) return;
          if (game?.kind === "duet") return;
          if (accepted) {
            const lateReply = followUpAfter !== undefined && (!interrupted || followUp)
              && !singing && replying();
            const settings = latest.current.settings;
            if (lateReply && (settings?.barge_in_enabled === false || settings?.barge_in_mode === "off")) {
              keepDraft("上一句还在回复，打断已关闭。");
              return;
            }
            const barge = bargeAt !== undefined && !interrupted && (replying() || stopping?.generation === target);
            if (barge || (singing && singing === now) || lateReply) {
              if (!await interrupt(target)) {
                if (current()) latest.current.onError("未能确认上一句的播放进度，本次语音未发送。");
                return;
              }
              if (!current() || generation() !== target || roundId !== songRoundId.peek()) return;
            }
            dispatched++;
            setRecognizing(false);
            if (!recording && !active.queue.length) setMicState("listening");
            setAwaitingReply(true);
            try {
              const sent = latest.current.onTranscribed(text, upload.signal);
              dispatchedGeneration = generation();
              await sent;
            }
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
          if (current()) setRecognizing(false);
          if (pause && active.pause === pause && --pause.users === 0) {
            releasePause(active);
            if (current()) setChecking(false);
          }
          active.upload = undefined;
        }
      }
      node.port.onmessage = async ({data}: MessageEvent<Float32Array>) => {
        if (!current()) return;
        const frameMs = data.length * 1000 / context.sampleRate;
        elapsed += frameMs;
        const {rms, speechProb} = measureSpeech(data, context.sampleRate);
        // Detect speech on the capture clock, even while ASR is busy. A later
        // playback state must not change the echo guard for earlier samples.
        const state = utterance.feed(data, rms, speechProb, elapsed,
          replying() || isSingingSignal.peek(), latest.current.settings ?? {});
        if (state.event === "barge_in" || state.event === "speech_start") {
          setMicState("hearing");
          recording = {generation: generation(), singing: currentSong.peek() ?? pendingSong.peek(), game: songRound.peek(),
            roundId: songRoundId.peek(),
            followUpAfter: transcribing ? dispatched : undefined};
          // Applause and song commands need a transcript before stopping the song.
          if (!recording.singing && state.event === "barge_in" && active.queue.length < MAX_WAITING) {
            recording.bargeAt = elapsed;
            recording.pause = holdSpeech();
          }
        }
        strongVoiceMs = speechProb >= .95 ? strongVoiceMs + frameMs : 0;
        // Sustained strong voice can commit before endpointing. Short sounds
        // stay reversible until the normal transcript filter accepts them.
        if (recording?.bargeAt !== undefined && elapsed - recording.bargeAt >= 200
            && !recording.interrupted && strongVoiceMs >= SUSTAINED_VOICE_MS
            && !recording.pause?.expired && recording.roundId === songRoundId.peek()
            && recording.generation === generation()) {
          recording.interrupted = interrupt(recording.generation);
        }
        if (!state.frames || !recording) return;
        strongVoiceMs = 0;
        const started = recording;
        recording = undefined;
        setMicState("transcribing");
        if (active.queue.length >= MAX_WAITING) {
          latest.current.onError("语音积压，刚才这句未能发送。请等转写完成后再说一次。");
          return;
        }
        active.queue.push({...started, audio: encodeWav(state.frames, context.sampleRate)});
        if (transcribing) {
          setQueuedUtterances(active.queue.length);
          return;
        }
        transcribing = true;
        try {
          while (current() && active.queue.length) {
            const next = active.queue.shift()!;
            setQueuedUtterances(active.queue.length);
            await transcribe(next);
          }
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
  const waiting = awaitingReply && !isSpeakingSignal.value && !speechGapSignal.value
    && (isBusySignal.value || pendingSpeechSignal.value);
  useLayoutEffect(() => {
    if (awaitingReply && !waiting) setAwaitingReply(false);
  }, [awaitingReply, waiting]);
  const listeningStage: ListeningState = micState === "hearing" ? "listening"
    : recognizing ? "transcribing" : waiting ? "waiting_first_audio" : "idle";
  return {liveCallActive: micState !== "off", micState, listeningStage, checking, transcribing: recognizing,
    queuedUtterances, waitingForReply: waiting, toggleLiveCall, stopLiveCall};
}
