import { useCallback, useLayoutEffect, useRef, useState } from "preact/hooks";
import { activeSessionSignal, captureCharacterContext, configSignal, isBusySignal, openingSessionSignal } from "../state/appStore";
import { composerDraft, updateComposerDraft } from "../state/conversationDraft";
import { uiError } from "../utils/uiError";
import { api } from "../services/api";
import { prepareAsr, preparingAsr } from "../services/asrPreparation";
import { hasOpenPopover } from "./usePopoverMenu";

interface UseAsrRecorderOpts {
  onInterrupt: () => void;
  /** A text override appends manually. No override sends the already persisted draft. */
  onTranscribed: (textOverride?: string) => void;
  onSendDraft?: () => void;
  onError: (msg: string) => void;
}

const MAX_UPLOADS = 2;
export const ASR_QUEUE_FULL_HINT = "两段待转写…";

function deliverTranscript(text: string, opts: UseAsrRecorderOpts, draftOnly: boolean) {
  if (draftOnly || !configSignal.peek()?.voice_settings?.asr_auto_send) {
    opts.onTranscribed(text);
    return;
  }
  // Send through the normal draft path. Only a successful admission clears
  // this text, and clearSentDraft protects edits made during the request.
  const draft = composerDraft.peek();
  updateComposerDraft({text: draft.text ? `${draft.text} ${text}` : text});
  if (draft.text.trim() || draft.attachments.length) {
    opts.onError("转写已追加到草稿，请确认后发送。");
    return;
  }
  if (isBusySignal.peek() || openingSessionSignal.peek()) {
    opts.onError("转写已保留在草稿，稍后可发送。");
    return;
  }
  (opts.onSendDraft ?? opts.onTranscribed)();
}

function pickRecorderMime(): { mimeType: string; ext: string } {
  if (typeof MediaRecorder === "undefined") return { mimeType: "", ext: "webm" };
  const cands = [
    { mimeType: "audio/webm;codecs=opus", ext: "webm" },
    { mimeType: "audio/webm", ext: "webm" },
    { mimeType: "audio/ogg;codecs=opus", ext: "ogg" },
    { mimeType: "audio/mp4", ext: "m4a" },
  ];
  for (const c of cands) {
    if (MediaRecorder.isTypeSupported(c.mimeType)) return c;
  }
  return { mimeType: "", ext: "webm" };
}

export interface TranscriptionHint {
  label: string;
  full: boolean;
  cancel: () => void;
}

type Phase = "opening_mic" | "recording";
interface Capture {
  pointer: number;
  phase: Phase;
  notReady: () => void;
  finish?: () => void;
  stream?: MediaStream;
  recorder?: MediaRecorder;
  timer?: number;
}

function releaseTracks(capture: Capture) {
  capture.stream?.getTracks().forEach(track => track.stop());
  capture.stream = undefined;
}

function releaseMic(capture: Capture) {
  window.clearTimeout(capture.timer);
  const rec = capture.recorder;
  if (rec) {
    rec.onstart = rec.ondataavailable = rec.onerror = rec.onstop = null;
    if (rec.state !== "inactive") {
      try { rec.stop(); } catch { /* Always release the actual tracks below. */ }
    }
  }
  releaseTracks(capture);
  capture.recorder = undefined;
}

export function useAsrRecorder(opts: UseAsrRecorderOpts) {
  const [phase, setPhase] = useState<Phase | null>(null);
  const active = useRef<Capture | null>(null);
  const uploads = useRef(new Set<AbortController>());
  const draftOnly = useRef(new WeakSet<AbortController>());
  const tail = useRef(Promise.resolve());
  const [pending, setPending] = useState(0);

  const releaseCapture = useCallback(() => {
    const current = active.current;
    if (!current) return;
    active.current = null;
    releaseMic(current);
    setPhase(null);
  }, []);

  // Only explicit cancellation or a context change invalidates uploads.
  // A new press, permission failure or lost pointer affects just the mic.
  const cancelTranscription = useCallback(() => {
    for (const request of uploads.current) request.abort();
    uploads.current.clear();
    tail.current = Promise.resolve();
    setPending(0);
  }, []);

  const cancelRecording = useCallback(() => {
    releaseCapture();
    cancelTranscription();
  }, [releaseCapture, cancelTranscription]);

  const releaseMicrophoneOnly = useCallback(() => {
    releaseCapture();
    // A handoff to a live call must not auto-send an earlier PTT utterance.
    for (const upload of uploads.current) draftOnly.current.add(upload);
  }, [releaseCapture]);

  const cancelPress = useCallback((pointer: number) => {
    const current = active.current;
    if (current?.pointer === pointer) {
      releaseCapture();
    }
  }, [releaseCapture]);

  // pointerup may bubble to window and is followed by lostpointercapture.
  // Neither may invalidate the final dataavailable/stop events in flight.
  const stopRecording = useCallback((pointer: number) => {
    const current = active.current;
    if (!current || current.pointer !== pointer) return;
    if (current.phase === "opening_mic") {
      releaseCapture();
      current.notReady();
      return;
    }
    current.finish?.();
  }, [releaseCapture]);

  useLayoutEffect(() => {
    const up = (e: PointerEvent) => stopRecording(e.pointerId);
    const abort = (e: PointerEvent) => cancelPress(e.pointerId);
    const blur = () => { if (active.current) cancelPress(active.current.pointer); };
    const escape = (e: KeyboardEvent) => {
      if (e.key !== "Escape" || e.repeat || e.isComposing || e.keyCode === 229 || e.defaultPrevented
          || (!active.current && !uploads.current.size)) return;
      if (hasOpenPopover() || document.querySelector(
        "dialog[open], [role=dialog]:not(dialog):not([hidden]), [aria-modal=true]:not(dialog), .apple-select-menu, .avatar-gear-popover, .floor-dropdown, .galgame-overflow-menu"
      )) return;
      cancelRecording();
      e.preventDefault();
    };
    window.addEventListener("pointerup", up);
    window.addEventListener("pointercancel", abort);
    window.addEventListener("keydown", escape);
    window.addEventListener("blur", blur);
    window.addEventListener("pagehide", cancelRecording);
    return () => {
      window.removeEventListener("pointerup", up);
      window.removeEventListener("pointercancel", abort);
      window.removeEventListener("keydown", escape);
      window.removeEventListener("blur", blur);
      window.removeEventListener("pagehide", cancelRecording);
      cancelRecording();
    };
  }, [stopRecording, cancelRecording, cancelPress]);

  async function start(pointer: number) {
    if (active.current || uploads.current.size >= MAX_UPLOADS) return;
    if (!navigator.mediaDevices?.getUserMedia || typeof MediaRecorder === "undefined") {
      opts.onError("这个窗口不能录音，请用桌面窗口或支持录音的浏览器。");
      return;
    }
    const sameSession = captureCharacterContext(activeSessionSignal.peek()?.id ?? null);
    const capture: Capture = {pointer, phase:"opening_mic", notReady: () => {
      if (sameSession()) opts.onError("麦克风尚未就绪，请再按住说话");
    }};
    active.current = capture;
    setPhase(capture.phase);
    const current = () => active.current === capture;
    const fail = (message: string) => {
      if (!current()) return;
      releaseCapture();
      opts.onError(message);
    };
    try {
      prepareAsr();
      const stream = await navigator.mediaDevices.getUserMedia({
        audio: {echoCancellation:true, noiseSuppression:true, channelCount:1},
      });
      if (!current() || !sameSession()) {
        stream.getTracks().forEach(track => track.stop());
        if (current()) releaseCapture();
        return;
      }
      capture.stream = stream;
      const {mimeType, ext} = pickRecorderMime();
      const rec = capture.recorder = mimeType ? new MediaRecorder(stream, {mimeType}) : new MediaRecorder(stream);
      const chunks: Blob[] = [];
      let started = performance.now();
      let settle: ((blob: Blob | null) => void) | undefined;
      rec.ondataavailable = e => {
        if (e.data.size) chunks.push(e.data);
      };
      const failRecorder = rec.onerror = () => {
        if (!settle) return fail("录音中断，请再试一次。");
        settle(null);
        if (sameSession()) opts.onError("录音中断，请再试一次。");
      };
      // Reserve the slot at pointerup, before the asynchronous final data
      // and stop events. A later recorder can finish first without overtaking.
      capture.finish = () => {
        if (!current()) return;
        active.current = null;
        setPhase(null);
        window.clearTimeout(capture.timer);
        const duration = performance.now() - started;
        const upload = new AbortController();
        const ready = new Promise<Blob | null>(resolve => {
          settle = blob => {
            upload.signal.onabort = null;
            releaseMic(capture);
            resolve(blob);
          };
        });
        upload.signal.onabort = () => settle?.(null);
        uploads.current.add(upload);
        setPending(uploads.current.size);
        tail.current = tail.current.then(async () => {
          const valid = () => !upload.signal.aborted && sameSession();
          try {
            const recording = await ready;
            if (!recording || !valid()) return;
            if (duration < 200 || recording.size < 200) {
              opts.onError("录音太短，说完一句再松手。");
              return;
            }
            const result = await api.transcribeAsrAudio(recording, `voice.${ext}`, upload.signal);
            if (!valid()) return;
            const text = (result.text || "").trim();
            if (!text) opts.onError("没听清这句话，请靠近麦克风再试一次。");
            else deliverTranscript(text, opts, draftOnly.current.has(upload));
          } catch (error) {
            if (valid()) opts.onError(uiError("转写失败，请再说一次。", error, "voice"));
          } finally {
            if (uploads.current.delete(upload)) setPending(uploads.current.size);
          }
        });
        capture.timer = window.setTimeout(failRecorder, 5000);
        try {
          if (rec.state !== "inactive") rec.stop();
        } catch {
          failRecorder();
        } finally {
          // Keep dataavailable/onstop attached, but release the device now.
          releaseTracks(capture);
        }
      };
      rec.onstop = () => {
        if (current() && capture.phase === "opening_mic") return fail("录音中断，请再试一次。");
        if (current()) capture.finish?.();
        settle?.(new Blob(chunks, {type:rec.mimeType || "audio/webm"}));
        chunks.length = 0;
      };
      // Some browsers report a device/encoder failure asynchronously,
      // after start() returns but before the recorder emits "start".
      const reportsStart = "onstart" in rec;
      const interrupt = () => {
        if (!current()) return;
        if (!sameSession()) { releaseCapture(); return; }
        if (rec.state !== "recording" || capture.phase === "recording") return;
        started = performance.now();
        capture.phase = "recording";
        setPhase(capture.phase);
        opts.onInterrupt();
      };
      if (reportsStart) rec.onstart = interrupt;
      rec.start(120);
      if (!current()) return;
      if (!reportsStart) interrupt();
      // Leave a margin below the decoder's 65-second limit.
      capture.timer = window.setTimeout(() => { if (current()) stopRecording(pointer); }, 64000);
    } catch (error) {
      fail(uiError("无法录音，请检查麦克风。", error, "voice"));
    }
  }

  const label = phase === "opening_mic" ? "正在打开麦克风…" : phase === "recording" ? "录音中…" :
    pending >= MAX_UPLOADS ? ASR_QUEUE_FULL_HINT : preparingAsr.value ? "准备识别…" : "转写中…";
  const hint: string | TranscriptionHint = pending
    ? {label, full: pending >= MAX_UPLOADS, cancel: cancelTranscription}
    : phase ? label : "";

  return {
    phase,
    micInUse: phase !== null,
    isRecordingAsr: phase === "recording",
    isTranscribingAsr: pending > 0,
    asrQueueFull: pending >= MAX_UPLOADS,
    hint,
    startRecording: (pointer: number) => void start(pointer),
    stopRecording,
    cancelPress,
    releaseMicrophoneOnly,
    cancelRecording,
  };
}
