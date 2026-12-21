import { useCallback, useLayoutEffect, useRef, useState } from "preact/hooks";
import { apiVision, type VisionFrame } from "../services/apiVision";
import type { VisionSettings } from "../types/config";

interface Options {
  settings?: Partial<VisionSettings>;
  scope: string;
  canWatch: () => boolean;
  onWatch: (frames: VisionFrame[], signal: AbortSignal) => Promise<unknown>;
  onError: (message: string) => void;
}

function drawCamera(video: HTMLVideoElement, width: number, height: number) {
  if (!video.videoWidth || !video.videoHeight || video.readyState < 2) return null;
  const canvas = document.createElement("canvas");
  canvas.width = width;
  canvas.height = height;
  const ctx = canvas.getContext("2d");
  if (!ctx) return null;
  ctx.drawImage(video, 0, 0, width, height);
  return ctx;
}

function cameraFrame(video: HTMLVideoElement): VisionFrame | null {
  const scale = Math.min(1, 1024 / Math.max(1, video.videoWidth, video.videoHeight));
  const width = Math.max(1, Math.round(video.videoWidth * scale));
  const height = Math.max(1, Math.round(video.videoHeight * scale));
  const ctx = drawCamera(video, width, height);
  if (!ctx) return null;
  const encoded = ctx.canvas.toDataURL("image/jpeg", .8);
  return {source: "camera", mime: "image/jpeg", b64_jpeg: encoded.slice(encoded.indexOf(",") + 1), width, height};
}

function cameraGray(video: HTMLVideoElement) {
  const pixels = drawCamera(video, 32, 32)?.getImageData(0, 0, 32, 32).data;
  if (!pixels) return null;
  const gray = new Uint8Array(1024);
  for (let i = 0; i < gray.length; i++) {
    gray[i] = (pixels[4*i] * 77 + pixels[4*i+1] * 150 + pixels[4*i+2] * 29) >> 8;
  }
  return gray;
}

export function computeCanvasGrayDiff(prev: Uint8Array | null, curr: Uint8Array): number {
  if (!prev || !curr.length || prev.length !== curr.length) return 0;
  // Remove a uniform exposure change before measuring movement in the scene.
  let shift = 0;
  for (let i = 0; i < curr.length; i++) shift += curr[i] - prev[i];
  shift /= curr.length;
  let total = 0;
  for (let i = 0; i < curr.length; i++) total += Math.abs(curr[i] - prev[i] - shift);
  return Math.min(1, total / (255 * curr.length));
}

export function useVisionCompanion(options: Options) {
  const latest = useRef(options);
  latest.current = options;
  const settings = options.settings;
  const target = settings?.screen_target ?? "primary";
  const [screenActive, setScreenActive] = useState(false);
  const [cameraActive, setCameraActive] = useState(false);
  const [cameraPending, setCameraPending] = useState(false);
  const screenAllowed = useRef(false);
  const cameraWanted = useRef(false);
  const cameraVersion = useRef(0);
  const video = useRef<HTMLVideoElement | null>(null);
  const stream = useRef<MediaStream | null>(null);
  const pendingCapture = useRef<AbortController | null>(null);
  const pendingWatch = useRef<AbortController | null>(null);
  const lastComment = useRef(-Infinity);

  const cancelCapture = useCallback(() => {
    pendingCapture.current?.abort();
    pendingWatch.current?.abort();
  }, []);

  const setScreenEnabled = useCallback((on: boolean) => {
    if (screenAllowed.current === on) return;
    cancelCapture();
    screenAllowed.current = on;
    setScreenActive(on);
  }, []);

  const closeCamera = useCallback(() => {
    cameraVersion.current++;
    cameraWanted.current = false;
    cancelCapture();
    stream.current?.getTracks().forEach(track => { track.onended = null; track.stop(); });
    stream.current = null;
    if (video.current) {
      video.current.pause();
      video.current.srcObject = null;
      video.current = null;
    }
    setCameraPending(false);
    setCameraActive(false);
  }, []);

  const setCameraEnabled = useCallback(async (on: boolean) => {
    if (on === cameraWanted.current) return;
    if (!on) { closeCamera(); return; }
    const revision = ++cameraVersion.current;
    cameraWanted.current = true;
    setCameraPending(true);
    try {
      const media = await navigator.mediaDevices.getUserMedia({video: true, audio: false});
      if (revision !== cameraVersion.current) { media.getTracks().forEach(track => track.stop()); return; }
      stream.current = media;
      for (const track of media.getVideoTracks()) track.onended = closeCamera;
      const element = document.createElement("video");
      element.muted = true;
      element.playsInline = true;
      video.current = element;
      element.srcObject = media;
      await element.play();
      if (revision !== cameraVersion.current) return;
      setCameraPending(false);
      setCameraActive(true);
    } catch {
      if (revision === cameraVersion.current) {
        closeCamera();
        latest.current.onError("无法打开摄像头，请检查设备和摄像头权限。");
      }
    }
  }, []);

  const stopVision = useCallback(() => {
    setScreenEnabled(false);
    closeCamera();
  }, []);
  useLayoutEffect(() => {
    lastComment.current = -Infinity;
    window.addEventListener("pagehide", stopVision);
    return () => { window.removeEventListener("pagehide", stopVision); stopVision(); };
  }, [options.scope]);

  useLayoutEffect(() => () => { pendingCapture.current?.abort(); }, [target, settings?.on_demand_capture]);
  const captureActiveFrames = useCallback(async () => {
    pendingCapture.current?.abort();
    const request = new AbortController();
    pendingCapture.current = request;
    const prefs = latest.current.settings;
    const screenTarget = prefs?.screen_target ?? "primary";
    const frames: VisionFrame[] = [];
    if (prefs?.on_demand_capture !== false) {
      if (screenAllowed.current) {
        try { frames.push(await apiVision.captureScreen(screenTarget, request.signal)); }
        catch { if (!request.signal.aborted) latest.current.onError("无法读取所选屏幕或窗口，请检查窗口是否可见。"); }
      }
      if (!request.signal.aborted && video.current && cameraWanted.current) {
        const frame = cameraFrame(video.current);
        if (frame) frames.push(frame);
      }
    }
    return {captureScreen: false, screenTarget, visionFrames: request.signal.aborted ? [] : frames};
  }, []);

  const watchScreen = screenActive && !!settings?.timed_screen_watch;
  const watchCamera = cameraActive && !!settings?.timed_camera_watch;
  const interval = Math.min(120, Math.max(15, settings?.watch_interval_s ?? 30)) * 1000;
  const cooldown = Math.max(60, settings?.watch_cooldown_s ?? 60) * 1000;
  const screenThreshold = settings?.watch_diff_threshold ?? .12;
  const cameraThreshold = settings?.camera_diff_threshold ?? .22;
  useLayoutEffect(() => {
    if (!watchScreen && !watchCamera) return;
    let stopped = false;
    let previousScreen: string | null = null;
    let previousCamera: Uint8Array | null = null;
    let timer: number;
    async function check() {
      if (stopped) return;
      const request = new AbortController();
      pendingWatch.current = request;
      try {
        if (request.signal.aborted || !latest.current.canWatch() || Date.now() - lastComment.current < cooldown) return;
        const frames: VisionFrame[] = [];
        if (watchScreen && screenAllowed.current) {
          try {
            const change = await apiVision.checkScreenChange(target, previousScreen, screenThreshold, request.signal);
            previousScreen = change.gray;
            if (change.changed && change.frame) frames.push(change.frame);
          } catch {
            if (!request.signal.aborted) latest.current.onError("暂时无法观察所选窗口，请检查窗口是否可见。");
          }
        }
        if (request.signal.aborted) return;
        if (watchCamera && video.current && cameraWanted.current) {
          const gray = cameraGray(video.current);
          if (gray) {
            if (computeCanvasGrayDiff(previousCamera, gray) > cameraThreshold) {
              const frame = cameraFrame(video.current);
              if (frame) frames.push(frame);
            }
            previousCamera = gray;
          }
        }
        if (frames.length && latest.current.canWatch()) {
          lastComment.current = Date.now();
          await latest.current.onWatch(frames, request.signal);
        }
      } catch {
        if (!request.signal.aborted) latest.current.onError("画面观察未能完成，请检查视觉模型设置。");
      } finally {
        if (pendingWatch.current === request) pendingWatch.current = null;
        if (!stopped) timer = window.setTimeout(check, interval);
      }
    }
    timer = window.setTimeout(check, interval);
    return () => {
      stopped = true;
      pendingWatch.current?.abort();
      window.clearTimeout(timer);
    };
  }, [options.scope, target, watchCamera, watchScreen, interval, cooldown, screenThreshold, cameraThreshold, cameraActive, screenActive]);

  return {screenActive, cameraActive, cameraPending, setScreenEnabled, setCameraEnabled, stopVision, captureActiveFrames};
}
