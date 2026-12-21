import type { AvatarAdapter, AvatarMountOptions, AvatarStageStatus, Portrait2DConfig } from "./AvatarAdapter";
import {
  pickUnityEngineTuning,
  syncUnityCanvasOffsetVars,
  type AvatarStateEventData,
  type AvatarTuningSettings,
  type SpeechPerformance,
  type StageAction,
} from "../types/avatar";
import { QoiWorkerClient } from "./qoiWorkerClient";
import type { StageQualityPreset } from "../types/config";
import { bindWarudoPointer } from "./warudoPointer";
import { WarudoTouchFeedback, type WarudoReactionAck } from "./warudoTouchFeedback";

export const UNITY_STAGE_ADAPTER = "unity_stage";

const TYPING_TIMEOUT_MS = 2500;
const PRESENCE_INTERVAL_MS = 2000;
const STREAM_RETRY_MS = 800;
const RECONNECT_DELAY_MS = 1200;
const POINTER_THROTTLE_MS = 65;
const REMOTE_WEBP_MODE = { format: "webp", max_width: 540, fps: 24, quality: 68 } as const;

function isWebpFrame(bytes: Uint8Array): boolean {
  return (
    bytes.byteLength >= 12 &&
    bytes[0] === 0x52 &&
    bytes[1] === 0x49 &&
    bytes[2] === 0x46 &&
    bytes[3] === 0x46 &&
    bytes[8] === 0x57 &&
    bytes[9] === 0x45 &&
    bytes[10] === 0x42 &&
    bytes[11] === 0x50
  );
}

async function decodeWebpFrame(bytes: Uint8Array, rawData: unknown): Promise<ImageBitmap | HTMLImageElement> {
  const blob =
    rawData instanceof ArrayBuffer
      ? new Blob([rawData], { type: "image/webp" })
      : new Blob([new Uint8Array(bytes)], { type: "image/webp" });
  if (typeof createImageBitmap === "function") {
    return await createImageBitmap(blob);
  }
  const url = URL.createObjectURL(blob);
  try {
    const img = new Image();
    img.decoding = "async";
    await new Promise<void>((resolve, reject) => {
      img.onload = () => resolve();
      img.onerror = () => reject(new Error("WebP image decode failed"));
      img.src = url;
    });
    return img;
  } finally {
    URL.revokeObjectURL(url);
  }
}

/** Streamed Unity 6 stage adapter over /api/stage/ws (control) and /api/stage/stream (QOI or WebP binary). */
export class UnityStageAdapter implements AvatarAdapter {
  readonly id = UNITY_STAGE_ADAPTER;

  private controlSocket: WebSocket | null = null;
  private streamSocket: WebSocket | null = null;
  private canvas: HTMLCanvasElement | null = null;
  private ctx: CanvasRenderingContext2D | null = null;
  private decoder?: QoiWorkerClient;
  private resizeObserver?: ResizeObserver;
  private viewportTimer = 0;
  private qualityPreset: StageQualityPreset = "hd60";
  private streamMode: "webp" | "qoi" | null = null;
  private onStreamQualityChange?: (mode: "webp" | "qoi") => void;
  private supportsPush = false;
  private pushing = false;
  private viewportVersion = 0;
  private report?: (status: AvatarStageStatus) => void;

  private controlTimer = 0;
  private streamTimer = 0;
  private presenceTimer = 0;
  private typingTimer = 0;
  private requested = false;
  private streamOpened = false;
  private awaitingPicture = true;
  private streamEpoch = 0;
  private playing = false;
  private frames = 0;
  private bytes = 0;
  private sampleTime = 0;
  private sampleFrames = 0;
  private lastFps = 0;

  private state: "idle" | "thinking" = "idle";
  private typing = false;
  private lastVoicedTurn = 0;
  private hasPicture = false;
  private portraitUrl = "";
  private disposed = false;

  private loadedName = "Unity 舞台";
  private activeOutfitId = "";
  private defaultEmotion = "neutral";
  private sentOutfitId: string | null = null;
  private latestTuning: Partial<AvatarTuningSettings> | null = null;
  private appearanceMode: "light" | "dark" | undefined;
  private lastTuningJson = "";
  private lookAtCursor = true;
  private lastPointerSentAt = 0;
  private lastPointerActive = false;
  private offsetXPct: number | null = null;
  private offsetYPct: number | null = null;

  private unbindPointer?: () => void;
  private feedback: WarudoTouchFeedback | null = null;
  private readonly motionPreference = window.matchMedia("(prefers-reduced-motion: reduce)");

  constructor(private readonly surface: "chat" | "avatar" = "chat") {}

  mount(container: HTMLElement, options: AvatarMountOptions): void {
    this.disconnect();
    document.removeEventListener("visibilitychange", this.onVisibility);
    window.clearInterval(this.presenceTimer);
    this.presenceTimer = 0;
    this.unbindPointer?.();
    this.feedback?.dispose();
    this.disposed = false;
    this.decoder = new QoiWorkerClient();
    this.setQualityPreset(options.stageQualityPreset);
    this.resizeObserver = new ResizeObserver(this.scheduleViewport);
    this.resizeObserver.observe(container);
    window.addEventListener("focus", this.sendActivity);
    window.addEventListener("blur", this.sendActivity);
    this.frames = 0;
    this.bytes = 0;
    this.sampleTime = 0;
    this.sampleFrames = 0;
    this.lastFps = 0;
    this.sentOutfitId = null;
    this.lastTuningJson = "";

    this.loadedName = options.modelName || "Unity 舞台";
    this.activeOutfitId = options.manifestId || "";
    this.defaultEmotion = options.defaultEmotion || "neutral";
    this.latestTuning = options.avatarSettings ? pickUnityEngineTuning(options.avatarSettings) : null;
    this.appearanceMode = options.appearanceMode;
    this.lookAtCursor = options.avatarSettings?.look_at_cursor !== false;
    this.streamMode = options.remoteStreamMode ?? (options.remoteCompressedStream ? "webp" : null);
    this.onStreamQualityChange = options.onStreamQualityChange;

    const canvas = document.createElement("canvas");
    canvas.className = "warudo-stage-canvas unity-stage-canvas";
    canvas.tabIndex = 0;
    canvas.setAttribute("role", "button");
    canvas.setAttribute("aria-label", `摸摸${options.characterName || "角色"}`);
    if (this.offsetXPct !== null && this.offsetYPct !== null) {
      syncUnityCanvasOffsetVars(this.offsetXPct, this.offsetYPct, canvas);
    }
    this.canvas = canvas;
    this.ctx = canvas.getContext("2d", { alpha: true });
    this.updatePortraitConfig(options.portrait2D ?? {portraitUrl: options.portraitUrl});

    this.feedback =
      this.surface === "chat"
        ? new WarudoTouchFeedback(
            () => this.canvas,
            (container.closest(".app-shell") as HTMLElement | null) ?? document.body,
          )
        : null;
    this.feedback?.setSpeaking(this.playing);

    this.unbindPointer = bindWarudoPointer(
      canvas,
      (input) => {
        if (
          this.hasPicture &&
          (!document.hidden || input.phase === "end") &&
          this.controlSocket?.readyState === WebSocket.OPEN
        ) {
          this.controlSocket.send(JSON.stringify({ type: "interaction", ...input }));
          this.sendPointer3D(input.x, input.y, input.phase, input.phase !== "end");
        }
      },
      {
        enableCursor: this.surface === "chat",
        onVisual: this.surface === "chat" ? (event) => this.feedback?.onPointerVisual(event) : undefined,
      },
    );

    container.replaceChildren(canvas);
    this.report = options.onStatusChange;
    this.status("", true);
    document.addEventListener("visibilitychange", this.onVisibility);
    this.onVisibility();
  }

  private status(error: string, loading = false, fps = this.lastFps): void {
    this.lastFps = fps;
    this.report?.({
      error,
      loading,
      fps,
      loadedName: this.loadedName,
      motionName: null,
    });
  }

  updatePortraitConfig(config: Portrait2DConfig): void {
    if (this.surface !== "chat") return;
    this.portraitUrl = config.portraitUrl;
    this.syncPlaceholder();
  }

  private syncPlaceholder(): void {
    // Keep the outfit's calibrated position and leave the avatar output transparent.
    if (!this.canvas || this.surface !== "chat") return;
    this.canvas.style.backgroundImage = this.hasPicture || !this.portraitUrl
      ? "" : `url(${JSON.stringify(this.portraitUrl)})`;
  }

  reconnectStream(): void {
    if (this.disposed || !this.canvas || this.hasPicture) return;
    this.clearStreamTimer();
    const old = this.streamSocket;
    this.streamSocket = null;
    this.requested = false;
    old?.close();
    this.status("", true, 0);
    this.connectStream();
  }

  private clearTypingTimer(): void {
    window.clearTimeout(this.typingTimer);
    this.typingTimer = 0;
  }

  private clearControlTimer(): void {
    window.clearTimeout(this.controlTimer);
    this.controlTimer = 0;
  }

  private clearStreamTimer(): void {
    window.clearTimeout(this.streamTimer);
    this.streamTimer = 0;
  }

  private sendPresence = (): void => {
    if (
      this.controlSocket?.readyState === WebSocket.OPEN &&
      (!document.hidden || (this.surface === "chat" && this.state === "thinking"))
    ) {
      const typing = this.typing && this.surface === "chat" && this.state === "idle" && !document.hidden;
      this.controlSocket.send(
        JSON.stringify({
          type: "presence",
          surface: this.surface,
          state: this.state,
          reducedMotion: this.motionPreference.matches,
          visible: !document.hidden,
          typing,
        }),
      );
    }
  };

  setTyping(typing: boolean): void {
    this.clearTypingTimer();
    const next = Boolean(typing) && this.surface === "chat" && this.state === "idle" && !document.hidden;
    if (next) {
      this.typingTimer = window.setTimeout(() => {
        this.typingTimer = 0;
        if (!this.typing) return;
        this.typing = false;
        this.sendPresence();
      }, TYPING_TIMEOUT_MS);
    }
    if (this.typing === next) return;
    this.typing = next;
    this.sendPresence();
  }

  private sendPointer3D(
    nx: number,
    ny: number,
    phase: "hover" | "tap" | "start" | "hold" | "end",
    active: boolean,
  ): void {
    if (this.controlSocket?.readyState !== WebSocket.OPEN) return;
    if (document.hidden && phase !== "end") return;
    const clampedX = Number.isFinite(nx) ? Math.max(-1, Math.min(1, nx)) : 0;
    const clampedY = Number.isFinite(ny) ? Math.max(-1, Math.min(1, ny)) : 0;
    this.controlSocket.send(
      JSON.stringify({
        type: "pointer_3d",
        nx: clampedX,
        ny: clampedY,
        phase,
        active: Boolean(active),
      }),
    );
  }

  setPointer(nx: number, ny: number, typingFocused: boolean): void {
    if (this.disposed || this.surface !== "chat") return;
    const active = this.lookAtCursor && !typingFocused && !document.hidden;
    if (!active && !this.lastPointerActive) return;
    const now = performance.now();
    if (active && this.lastPointerActive && now - this.lastPointerSentAt < POINTER_THROTTLE_MS) {
      return;
    }
    this.lastPointerActive = active;
    this.lastPointerSentAt = now;
    this.sendPointer3D(active ? nx : 0, active ? ny : typingFocused ? -0.35 : 0, "hover", active);
  }

  private buildTuningPayload(
    tuning: Partial<AvatarTuningSettings> | null,
    appearance?: "light" | "dark",
  ): Record<string, unknown> {
    const payload: Record<string, unknown> = tuning ? { ...pickUnityEngineTuning(tuning) } : {};
    // A later lighting or outfit update must not undo the 30 fps viewport cap.
    if (this.qualityPreset === "eco30" && payload.fps_limit === 60) payload.fps_limit = 30;
    if (appearance === "light" || appearance === "dark") {
      payload.appearance_mode = appearance;
    }
    return payload;
  }

  private sendTuningIfChanged(force = false): void {
    if (this.controlSocket?.readyState !== WebSocket.OPEN) return;
    if (!this.latestTuning && !this.appearanceMode) return;
    const payload = this.buildTuningPayload(this.latestTuning, this.appearanceMode);
    if (Object.keys(payload).length === 0) return;
    const json = JSON.stringify({ type: "set_tuning", ...payload });
    if (!force && json === this.lastTuningJson) return;
    this.lastTuningJson = json;
    this.controlSocket.send(json);
  }

  private sendOutfitIfNeeded(force = false): void {
    if (!this.activeOutfitId || this.controlSocket?.readyState !== WebSocket.OPEN) return;
    if (!force && this.sentOutfitId === this.activeOutfitId) return;
    this.sentOutfitId = this.activeOutfitId;
    this.controlSocket.send(
      JSON.stringify({
        type: "load_outfit",
        outfit_id: this.activeOutfitId,
      }),
    );
  }

  setCanvasOffset(xPct: number, yPct: number): void {
    const x = Number.isFinite(xPct) ? Math.max(-35, Math.min(35, xPct)) : 22;
    const y = Number.isFinite(yPct) ? Math.max(-25, Math.min(25, yPct)) : 0;
    this.offsetXPct = x;
    this.offsetYPct = y;
    if (this.canvas) {
      syncUnityCanvasOffsetVars(x, y, this.canvas);
    }
  }

  updateTuning(
    next: AvatarTuningSettings,
    appearance?: "light" | "dark",
    _modelUrl?: string,
    modelName?: string,
    manifestId?: string,
  ): void {
    if (this.disposed) return;
    this.latestTuning = pickUnityEngineTuning(next);
    this.appearanceMode = appearance;
    this.lookAtCursor = next.look_at_cursor !== false;
    if (!this.lookAtCursor && this.lastPointerActive) {
      this.lastPointerActive = false;
      this.sendPointer3D(0, 0, "hover", false);
    }
    if (modelName) {
      this.loadedName = modelName;
    }
    if (manifestId && manifestId !== this.activeOutfitId) {
      this.activeOutfitId = manifestId;
      this.sendOutfitIfNeeded(true);
    }
    this.sendTuningIfChanged(false);
  }

  setQualityPreset(preset?: StageQualityPreset): void {
    const next = preset === "eco30" || preset === "uhd2k" ? preset : "hd60";
    if (this.qualityPreset === next) return;
    this.qualityPreset = next;
    this.scheduleViewport();
  }

  private sendStreamMode(): void {
    if (this.streamSocket?.readyState !== WebSocket.OPEN || !this.streamMode) return;
    const payload = this.streamMode === "webp" ? REMOTE_WEBP_MODE : { format: "qoi" };
    this.streamSocket.send(`stream_mode:${JSON.stringify(payload)}`);
  }

  setStreamMode(mode: "webp" | "qoi"): void {
    const next = mode === "qoi" ? "qoi" : "webp";
    if (this.streamMode === next) return;
    this.streamMode = next;
    this.sendStreamMode();
    this.onStreamQualityChange?.(next);
  }

  private scheduleViewport = (): void => {
    window.clearTimeout(this.viewportTimer);
    this.viewportTimer = window.setTimeout(() => {
      const height = this.canvas?.parentElement?.getBoundingClientRect().height ?? 0;
      if (height <= 0 || this.streamSocket?.readyState !== WebSocket.OPEN) return;
      this.viewportVersion++;
      this.streamSocket.send(JSON.stringify({
        type: "set_viewport", display_height: Math.max(1, Math.round(height * window.devicePixelRatio)),
        quality_preset: this.qualityPreset,
      }));
    }, 200);
  };

  private sendActivity = (event?: Event): void => {
    if (this.streamSocket?.readyState !== WebSocket.OPEN) return;
    const focused = event?.type === "focus" || (event?.type !== "blur" && document.hasFocus());
    const activity = document.hidden ? "hidden" : focused ? "foreground" : "background";
    this.streamSocket.send(JSON.stringify({type: "activity_state", activity}));
  };

  private onVisibility = (): void => {
    if (this.disposed) return;
    window.clearInterval(this.presenceTimer);
    this.presenceTimer = 0;

    this.sendActivity();
    if (document.hidden) {
      this.streamEpoch++;
      this.pushing = false;
      this.clearTypingTimer();
      this.typing = false;
      this.clearStreamTimer();
      this.requested = false;
      if (this.lastPointerActive) {
        this.lastPointerActive = false;
        this.sendPointer3D(0, 0, "hover", false);
      }
      if (this.streamSocket?.readyState === WebSocket.OPEN) {
        this.streamSocket.send("hide");
      }
      if (!this.playing && this.state !== "thinking") {
        if (this.controlSocket?.readyState === WebSocket.OPEN) {
          this.controlSocket.send(JSON.stringify({ type: "hide" }));
        }
        return;
      }
      if (this.surface === "chat" && this.state === "thinking") {
        this.presenceTimer = window.setInterval(this.sendPresence, PRESENCE_INTERVAL_MS);
      }
      if (!this.controlSocket) this.connectControl();
      this.sendPresence();
      return;
    }

    this.presenceTimer = window.setInterval(this.sendPresence, PRESENCE_INTERVAL_MS);
    if (!this.controlSocket) this.connectControl();
    if (!this.streamSocket) this.connectStream();
    this.sendPresence();
    this.requestFrame();
  };

  private scheduleControlReconnect(): void {
    if (this.disposed || this.controlTimer) return;
    if (document.hidden && !this.playing && this.state !== "thinking") return;
    this.controlTimer = window.setTimeout(() => {
      this.controlTimer = 0;
      if (!this.disposed) this.connectControl();
    }, RECONNECT_DELAY_MS);
  }

  private scheduleStreamRetry(callback: () => void, delay: number): void {
    this.clearStreamTimer();
    this.streamTimer = window.setTimeout(() => {
      this.streamTimer = 0;
      if (!this.disposed) callback();
    }, delay);
  }

  private connectControl(): void {
    if (this.disposed || !this.canvas || this.controlSocket || this.controlTimer) return;
    const url = new URL("/api/stage/ws", window.location.href);
    url.protocol = url.protocol === "https:" ? "wss:" : "ws:";
    const socket = new WebSocket(url);
    this.controlSocket = socket;

    socket.onopen = () => {
      if (this.controlSocket !== socket || this.disposed) return;
      this.sentOutfitId = null;
      this.lastTuningJson = "";
      this.sendPresence();
      if (this.activeOutfitId) {
        this.sendOutfitIfNeeded(true);
      }
      this.sendTuningIfChanged(true);
    };

    socket.onmessage = ({ data }) => {
      if (this.controlSocket !== socket || this.disposed || typeof data !== "string") return;
      let parsed: Record<string, unknown> | null = null;
      try {
        const value = JSON.parse(data);
        if (value && typeof value === "object") parsed = value as Record<string, unknown>;
      } catch {
        parsed = null;
      }
      if (parsed?.type === "reaction") {
        this.feedback?.onReactionAck(parsed as unknown as WarudoReactionAck);
      }
    };

    socket.onclose = () => {
      if (this.controlSocket !== socket) return;
      this.controlSocket = null;
      this.sentOutfitId = null;
      this.lastTuningJson = "";
      this.scheduleControlReconnect();
    };
  }

  private handleStreamClose(socket: WebSocket): void {
    if (this.streamSocket !== socket) return;
    this.streamSocket = null;
    this.streamOpened = false;
    this.hasPicture = false;
    this.syncPlaceholder();
    this.requested = false;
    this.awaitingPicture = true;
    if (this.canvas && this.ctx) {
      this.ctx.clearRect(0, 0, this.canvas.width, this.canvas.height);
    }
    this.status("舞台连接已断开，正在重连。", false, 0);
    if (!this.disposed && !document.hidden) {
      this.scheduleStreamRetry(() => this.connectStream(), RECONNECT_DELAY_MS);
    }
  }

  private connectStream(): void {
    if (this.disposed || !this.canvas || this.streamSocket || this.streamTimer || document.hidden) return;
    const url = new URL("/api/stage/stream", window.location.href);
    url.protocol = url.protocol === "https:" ? "wss:" : "ws:";
    const socket = new WebSocket(url);
    socket.binaryType = "arraybuffer";
    this.streamSocket = socket;
    this.streamOpened = false;
    this.supportsPush = false;
    this.pushing = false;
    void fetch("/api/stage/status").then(response => response.json()).then(status => {
      if (this.streamSocket === socket) this.supportsPush = status?.player_stats?.stream_push === true;
    }).catch(() => { /* Continue pulling when capability discovery is unavailable. */ });
    this.awaitingPicture = true;

    socket.onopen = () => {
      if (this.streamSocket !== socket || this.disposed) return;
      this.streamOpened = true;
      if (document.hidden) {
        this.sendActivity();
        socket.send("hide");
        return;
      }
      this.sendStreamMode();
      this.requestFrame();
      this.sendActivity();
      this.scheduleViewport();
    };

    socket.onmessage = async (event) => {
      if (this.streamSocket !== socket || !this.canvas || !this.ctx || this.disposed) return;

      const {data} = event;
      if (typeof data === "string") {
        let parsed: Record<string, unknown> | null = null;
        try {
          const value = JSON.parse(data);
          if (value && typeof value === "object") parsed = value as Record<string, unknown>;
        } catch {
          parsed = null;
        }
        this.streamEpoch++;
        this.hasPicture = false;
        this.syncPlaceholder();
        this.requested = false;
        this.awaitingPicture = true;
        this.ctx.clearRect(0, 0, this.canvas.width, this.canvas.height);
        const errorMessage =
          typeof parsed?.error === "string" && parsed.error ? parsed.error : "正在等待 Unity 舞台画面。";
        this.status(errorMessage, false, 0);
        if (!this.pushing && !document.hidden) {
          this.scheduleStreamRetry(() => this.requestFrame(), STREAM_RETRY_MS);
        }
        return;
      }

      if (document.hidden) return;
      const epoch = ++this.streamEpoch;
      const viewport = this.viewportVersion;
      try {
        let bytes: Uint8Array;
        if (data instanceof ArrayBuffer) {
          bytes = new Uint8Array(data);
        } else if (ArrayBuffer.isView(data)) {
          bytes = new Uint8Array(data.buffer, data.byteOffset, data.byteLength);
        } else if (data instanceof Blob) {
          bytes = new Uint8Array(await data.arrayBuffer());
        } else {
          throw new TypeError("Unsupported binary stream frame payload");
        }

        if (this.streamSocket !== socket || !this.canvas || !this.ctx || epoch !== this.streamEpoch || this.disposed) {
          return;
        }

        const byteLength = bytes.byteLength;
        const isWebp = isWebpFrame(bytes);
        let ackedEarly = false;
        if (isWebp && this.pushing && this.supportsPush && socket.readyState === WebSocket.OPEN && !document.hidden) {
          // Overlap server WebP encode & cellular RTT with local GPU image decode.
          socket.send("stream_ack");
          ackedEarly = true;
        }
        const decoded = isWebp
          ? await decodeWebpFrame(bytes, data)
          : await this.decoder?.decode(bytes, event.isTrusted);
        if (!decoded) return;
        try {
          if (this.streamSocket !== socket || epoch !== this.streamEpoch || this.disposed || document.hidden) return;
          if (viewport !== this.viewportVersion) {
            if (!ackedEarly) this.afterFrame();
            return;
          }
          if (this.canvas.width !== decoded.width || this.canvas.height !== decoded.height) {
            this.canvas.width = decoded.width;
            this.canvas.height = decoded.height;
          }
          if ("rgba" in decoded) {
            const pixels = new Uint8ClampedArray(decoded.rgba.buffer as ArrayBuffer, decoded.rgba.byteOffset, decoded.rgba.length);
            this.ctx.putImageData(new ImageData(pixels, decoded.width, decoded.height), 0, 0);
          } else {
            this.ctx.clearRect(0, 0, decoded.width, decoded.height);
            this.ctx.drawImage(decoded, 0, 0);
          }
        } finally {
          if ("close" in decoded && typeof decoded.close === "function") decoded.close();
        }

        if (!this.hasPicture) {
          this.hasPicture = true;
          this.syncPlaceholder();
        }
        this.frames++;
        this.bytes += byteLength;
        this.canvas.dataset.frames = String(this.frames);
        this.canvas.dataset.bytes = String(this.bytes);

        const now = performance.now();
        if (this.awaitingPicture || now - this.sampleTime >= 1000) {
          const fps = this.awaitingPicture
            ? 0
            : Math.round((1000 * (this.frames - this.sampleFrames)) / Math.max(1, now - this.sampleTime));
          this.status("", false, fps);
          this.awaitingPicture = false;
          this.sampleFrames = this.frames;
          this.sampleTime = now;
        }

        if (!ackedEarly) this.afterFrame();
      } catch {
        if (this.streamSocket === socket && epoch === this.streamEpoch && !this.disposed) {
          this.hasPicture = false;
          this.requested = false;
          socket.close();
          if (this.streamSocket === socket && socket.readyState === WebSocket.CLOSED) {
            this.handleStreamClose(socket);
          }
        }
      }
    };

    socket.onclose = () => {
      this.handleStreamClose(socket);
    };
  }

  private afterFrame(): void {
    this.requested = false;
    if (this.supportsPush && this.streamSocket?.readyState === WebSocket.OPEN) {
      this.streamSocket.send(this.pushing ? "stream_ack" : "stream_push");
      this.pushing = true;
    } else {
      this.requestFrame();
    }
  }

  private requestFrame(): void {
    if (
      this.disposed ||
      !this.streamOpened ||
      this.pushing ||
      this.requested ||
      document.hidden ||
      this.streamSocket?.readyState !== WebSocket.OPEN
    ) {
      return;
    }
    this.requested = true;
    this.streamSocket.send("frame");
  }

  onPlaybackClock(clip: string | null, time: number, rms: number, delivery?: SpeechPerformance): void {
    this.playing = clip !== null;
    this.feedback?.setSpeaking(this.playing);
    if (clip) this.setState("idle");
    if (this.playing && !this.controlSocket) this.connectControl();
    if (this.controlSocket?.readyState === WebSocket.OPEN) {
      this.controlSocket.send(
        JSON.stringify(
          clip
            ? {
                type: "playback",
                clip,
                time,
                rms,
                duration: delivery?.duration,
                performance_mode: delivery?.performance_mode,
                emotion: delivery?.emotion || this.defaultEmotion,
                intent: delivery?.intent || "",
                expression: delivery?.expression,
              }
            : { type: "stop" },
        ),
      );
    }
    if (!this.playing && document.hidden && this.state === "idle") {
      this.onVisibility();
    }
  }

  onAudioTick(): void {}

  onAwaitingReply(waiting: boolean): void {
    this.setState(waiting ? "thinking" : "idle");
  }

  onStateEvent(event: AvatarStateEventData): void {
    if (event.state === "speaking") {
      this.lastVoicedTurn = event.turn_id;
      return;
    }
    if (event.extras?.voice_failed) this.lastVoicedTurn = event.turn_id;
    const awaitingFirst = Boolean(event.extras?.voice_queued) && event.turn_id !== this.lastVoicedTurn;
    const preparing = event.state === "preparing_voice" && event.turn_id !== this.lastVoicedTurn;
    this.setState(event.state === "thinking" || preparing || awaitingFirst ? "thinking" : "idle");
  }

  private setState(next: "idle" | "thinking"): void {
    if (this.state === next) return;
    this.state = next;
    if (next === "thinking") {
      this.clearTypingTimer();
      this.typing = false;
    }
    if (document.hidden) {
      this.onVisibility();
    } else {
      this.sendPresence();
    }
  }

  resetPose(): void {
    if (this.disposed) return;
    if (this.controlSocket?.readyState === WebSocket.OPEN) {
      this.controlSocket.send(JSON.stringify({ type: "stop" }));
    }
  }

  triggerAction(action: StageAction): void {
    if (this.disposed || this.controlSocket?.readyState !== WebSocket.OPEN) return;
    this.controlSocket.send(JSON.stringify({ type: "stage_action", action }));
  }

  triggerCue(cueKey: string): void {
    if (this.disposed || this.controlSocket?.readyState !== WebSocket.OPEN) return;
    if (cueKey === "pat_head") {
      this.controlSocket.send(
        JSON.stringify({ type: "interaction", kind: "pet", zone: "head", phase: "tap", x: 0, y: 1, distance: 0 }),
      );
    }
  }

  private disconnect(): void {
    this.decoder?.dispose();
    this.resizeObserver?.disconnect();
    window.clearTimeout(this.viewportTimer);
    window.removeEventListener("focus", this.sendActivity);
    window.removeEventListener("blur", this.sendActivity);
    this.clearControlTimer();
    this.clearStreamTimer();
    const prevControl = this.controlSocket;
    this.controlSocket = null;
    const prevStream = this.streamSocket;
    this.streamSocket = null;
    this.streamOpened = false;
    this.hasPicture = false;
    this.requested = false;
    prevStream?.close();
    prevControl?.close();
  }

  dispose(): void {
    if (this.disposed) return;
    this.disposed = true;
    document.removeEventListener("visibilitychange", this.onVisibility);
    window.clearInterval(this.presenceTimer);
    this.presenceTimer = 0;
    this.clearTypingTimer();
    this.typing = false;
    this.unbindPointer?.();
    this.unbindPointer = undefined;
    this.feedback?.dispose();
    this.feedback = null;
    this.disconnect();
    this.decoder = undefined;
    this.ctx = null;
    this.canvas?.remove();
    this.canvas = null;
  }
}
