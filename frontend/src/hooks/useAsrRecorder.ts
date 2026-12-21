import { useCallback, useEffect, useRef, useState } from "preact/hooks";
import { uiError } from "../utils/uiError";
import { api } from "../services/api";
import { prepareAsr, preparingAsr } from "../services/asrPreparation";

interface UseAsrRecorderOpts {
  onInterrupt: () => void;
  onTranscribed: (text: string) => void;
  onError: (msg: string) => void;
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

type Phase = "starting" | "recording" | "finishing" | "transcribing";
interface Capture {
  pointer: number;
  phase: Phase;
  onError: UseAsrRecorderOpts["onError"];
  stream?: MediaStream;
  recorder?: MediaRecorder;
  timer?: number;
  upload?: AbortController;
}

function releaseMic(capture: Capture) {
  window.clearTimeout(capture.timer);
  const rec = capture.recorder;
  if (rec) {
    rec.ondataavailable = rec.onerror = rec.onstop = null;
    if (rec.state !== "inactive") {
      try { rec.stop(); } catch { /* Always release the actual tracks below. */ }
    }
  }
  capture.stream?.getTracks().forEach(track => track.stop());
  capture.stream = capture.recorder = undefined;
}

export function useAsrRecorder(opts: UseAsrRecorderOpts) {
  const [phase, setPhase] = useState<Phase | null>(null);
  const active = useRef<Capture | null>(null);

  const cancelRecording = useCallback(() => {
    const current = active.current;
    if (!current) return;
    active.current = null;
    current.upload?.abort();
    releaseMic(current);
    setPhase(null);
  }, []);

  const cancelPress = useCallback((pointer: number) => {
    const current = active.current;
    if (current?.pointer === pointer && (current.phase === "recording" || current.phase === "starting")) {
      cancelRecording();
    }
  }, [cancelRecording]);

  // pointerup may bubble to window and is followed by lostpointercapture.
  // Neither may invalidate the final dataavailable/stop events in flight.
  const stopRecording = useCallback((pointer: number) => {
    const current = active.current;
    if (!current || current.pointer !== pointer) return;
    if (current.phase === "starting") { cancelRecording(); return; }
    if (current.phase !== "recording" || !current.recorder) return;
    current.phase = "finishing";
    setPhase("finishing");
    window.clearTimeout(current.timer);
    const failStop = () => {
      if (active.current !== current) return;
      cancelRecording();
      current.onError("录音中断，请再试一次。");
    };
    current.timer = window.setTimeout(failStop, 5000);
    try {
      if (current.recorder.state !== "inactive") current.recorder.stop();
    } catch {
      failStop();
    }
  }, [cancelRecording]);

  useEffect(() => {
    const up = (e: PointerEvent) => stopRecording(e.pointerId);
    const abort = (e: PointerEvent) => cancelPress(e.pointerId);
    const blur = () => { if (active.current) cancelPress(active.current.pointer); };
    const escape = (e: KeyboardEvent) => {
      if (e.key !== "Escape" || e.isComposing || e.defaultPrevented || !active.current) return;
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
    if (active.current && active.current.phase !== "transcribing") return;
    if (!navigator.mediaDevices?.getUserMedia || typeof MediaRecorder === "undefined") {
      opts.onError("这个窗口不能录音，请用桌面窗口或支持录音的浏览器。");
      return;
    }
    cancelRecording();
    const capture: Capture = {pointer, phase:"starting", onError:opts.onError};
    active.current = capture;
    setPhase(capture.phase);
    const current = () => active.current === capture;
    const fail = (message: string) => {
      if (!current()) return;
      cancelRecording();
      opts.onError(message);
    };
    try {
      opts.onInterrupt();
      prepareAsr();
      const stream = await navigator.mediaDevices.getUserMedia({
        audio: {echoCancellation:true, noiseSuppression:true, channelCount:1},
      });
      if (!current()) { stream.getTracks().forEach(track => track.stop()); return; }
      capture.stream = stream;
      const {mimeType, ext} = pickRecorderMime();
      const rec = capture.recorder = mimeType ? new MediaRecorder(stream, {mimeType}) : new MediaRecorder(stream);
      const chunks: Blob[] = [];
      const started = performance.now();
      rec.ondataavailable = e => {
        if (current() && e.data.size) chunks.push(e.data);
      };
      rec.onerror = () => fail("录音中断，请再试一次。");
      rec.onstop = async () => {
        if (!current()) return;
        const duration = performance.now() - started;
        const recording = new Blob(chunks, {type:rec.mimeType || "audio/webm"});
        chunks.length = 0;
        releaseMic(capture);
        if (duration < 200 || recording.size < 200) {
          fail("录音太短，说完一句再松手。");
          return;
        }
        capture.phase = "transcribing";
        setPhase(capture.phase);
        const upload = capture.upload = new AbortController();
        try {
          const result = await api.transcribeAsrAudio(recording, `voice.${ext}`, upload.signal);
          if (!current()) return;
          const text = (result.text || "").trim();
          if (!text) opts.onError("没听清这句话，请靠近麦克风再试一次。");
          else opts.onTranscribed(text);
        } catch (error) {
          if (current()) opts.onError(uiError("转写失败，请再说一次。", error, "voice"));
        } finally {
          if (current()) {
            active.current = null;
            setPhase(null);
          }
        }
      };
      rec.start(120);
      capture.phase = "recording";
      setPhase(capture.phase);
      // Leave a margin below the decoder's 65-second limit.
      capture.timer = window.setTimeout(() => { if (current()) stopRecording(pointer); }, 64000);
    } catch (error) {
      fail(uiError("无法录音，请检查麦克风。", error, "voice"));
    }
  }

  return {
    micInUse: phase === "starting" || phase === "recording",
    isRecordingAsr: phase === "recording",
    hint: phase === "starting" ? "准备录音…" : phase === "recording" ? "录音中…" :
      phase ? (preparingAsr.value ? "准备识别…" : "转写中…") : "",
    startRecording: (pointer: number) => void start(pointer),
    stopRecording,
    cancelPress,
    cancelRecording,
  };
}
