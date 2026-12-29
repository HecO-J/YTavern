import type { StageQualityPreset } from "../../types/config";
import { UnityFrameDecoder } from "./unityFrameDecoder";

const STREAM_RETRY_MS = 800;
const RECONNECT_DELAY_MS = 1200;
const FIRST_FRAME_GRACE_MS = 10_000;
const WAITING_FOR_FRAME = "正在等待 Unity 舞台输出新画面";

function openSocket(path: string): WebSocket {
  const url = new URL(path, window.location.href);
  url.protocol = url.protocol === "https:" ? "wss:" : "ws:";
  return new WebSocket(url);
}

function parseMessage(data: string): Record<string, unknown> | undefined {
  try {
    const value: unknown = JSON.parse(data);
    if (value && typeof value === "object") return value as Record<string, unknown>;
  } catch { /* Unknown messages are ignored on control and retried on stream. */ }
}

export abstract class UnityControlTransport {
  protected controlSocket: WebSocket | null = null;
  private controlTimer = 0;

  protected abstract needsControl(): boolean;
  protected abstract onControlOpen(): void;
  protected abstract onControlMessage(message: Record<string, unknown>): void;

  protected send(message: Record<string, unknown>): void {
    if (this.controlSocket?.readyState === WebSocket.OPEN) this.controlSocket.send(JSON.stringify(message));
  }

  protected connectControl(): void {
    if (this.controlSocket || this.controlTimer || !this.needsControl()) return;
    const socket = this.controlSocket = openSocket("/api/stage/ws");
    socket.onopen = () => {
      if (this.controlSocket === socket) this.onControlOpen();
    };
    socket.onmessage = ({ data }) => {
      if (this.controlSocket !== socket || typeof data !== "string") return;
      const message = parseMessage(data);
      if (message) this.onControlMessage(message);
    };
    socket.onclose = () => {
      if (this.controlSocket !== socket) return;
      this.controlSocket = null;
      if (!this.needsControl()) return;
      this.controlTimer = window.setTimeout(() => {
        this.controlTimer = 0;
        this.connectControl();
      }, RECONNECT_DELAY_MS);
    };
  }

  protected disconnectControl(): void {
    window.clearTimeout(this.controlTimer);
    this.controlTimer = 0;
    const old = this.controlSocket;
    this.controlSocket = null;
    old?.close();
  }
}

type StreamMode = "webp" | "qoi";

function sequence(message: { seq?: unknown; frame_seq?: unknown }): number | undefined {
  const seq = message.seq ?? message.frame_seq;
  return typeof seq === "number" && Number.isSafeInteger(seq) && seq >= 0 ? seq : undefined;
}

interface StreamFrame {
  socket: WebSocket;
  epoch: number;
  data: unknown;
  buffer?: Promise<ArrayBuffer | null>;
  transfer: boolean;
  ack?: string;
}

export class UnityStream {
  private streamSocket: WebSocket | null = null;
  private readonly decoder: UnityFrameDecoder;
  private readonly resizeObserver?: ResizeObserver;
  private resolution?: MediaQueryList;
  private viewportTimer = 0;
  private lastViewport = "";
  private streamTimer = 0;
  private firstFrameTimer = 0;
  private starting = true;
  private epoch = 0;
  private requested = false;
  private supportsPush = false;
  private pushing = false;
  private nextSequence?: number;
  private decoding?: StreamFrame;
  private pending?: StreamFrame;
  private awaitingVisibleFrame = false;
  private frames = 0;
  private bytes = 0;
  private sampleTime?: number;
  private sampleFrames = 0;

  constructor(
    private readonly canvas: HTMLCanvasElement,
    private qualityPreset: StageQualityPreset,
    private streamMode: StreamMode | null,
    private readonly onStreamQualityChange: ((mode: StreamMode) => void) | undefined,
    private readonly report: (error: string, fps: number) => void,
    private pauseOnHidden = true,
    private readonly onOutfitStatus?: (message: Record<string, unknown>) => void,
  ) {
    this.decoder = new UnityFrameDecoder(canvas);
    if (typeof ResizeObserver !== "undefined") {
      this.resizeObserver = new ResizeObserver(this.scheduleViewport);
      if (canvas.parentElement) this.resizeObserver.observe(canvas.parentElement);
    } else {
      window.addEventListener("resize", this.scheduleViewport);
    }
    this.watchResolution();
    window.addEventListener("focus", this.sendActivity);
    window.addEventListener("blur", this.sendActivity);
  }

  setQualityPreset(preset?: StageQualityPreset): void {
    const next = preset === "eco30" || preset === "uhd2k" ? preset : "hd60";
    if (this.qualityPreset === next) return;
    this.qualityPreset = next;
    this.scheduleViewport();
  }

  private sendStreamMode(): void {
    if (this.streamSocket?.readyState !== WebSocket.OPEN || !this.streamMode) return;
    const payload = { format: this.streamMode };
    this.streamSocket.send(`stream_mode:${JSON.stringify(payload)}`);
  }

  setStreamMode(mode: "webp" | "qoi"): void {
    const next = mode === "qoi" ? "qoi" : "webp";
    if (this.streamMode === next) return;
    this.streamMode = next;
    this.sendStreamMode();
    this.onStreamQualityChange?.(next);
  }

  private get paused(): boolean {
    return this.pauseOnHidden && document.hidden;
  }

  setPauseOnHidden(pause: boolean): void {
    if (pause === this.pauseOnHidden) return;
    this.pauseOnHidden = pause;
    if (document.hidden) this.visibilityChanged();
  }

  private cancelViewport(): void {
    window.clearTimeout(this.viewportTimer);
    this.viewportTimer = 0;
  }

  private watchResolution(): void {
    this.resolution?.removeEventListener?.("change", this.onResolutionChange);
    this.resolution = window.matchMedia?.(`(resolution: ${window.devicePixelRatio}dppx)`);
    this.resolution?.addEventListener?.("change", this.onResolutionChange);
  }

  private onResolutionChange = (): void => {
    this.watchResolution();
    this.scheduleViewport();
  };

  private scheduleViewport = (): void => {
    this.cancelViewport();
    if (this.paused || this.streamSocket?.readyState !== WebSocket.OPEN) return;
    this.viewportTimer = window.setTimeout(() => {
      this.viewportTimer = 0;
      if (!this.paused) this.sendViewport();
    }, 200);
  };

  private sendViewport(force = false): void {
    if (this.paused || this.streamSocket?.readyState !== WebSocket.OPEN) return;
    const height = this.canvas.parentElement?.getBoundingClientRect().height ?? 0;
    if (height <= 0) return;
    const viewport = JSON.stringify({
      type: "set_viewport", display_height: Math.max(1, Math.round(height * window.devicePixelRatio)),
      quality_preset: this.qualityPreset,
    });
    const changed = viewport !== this.lastViewport;
    if (!force && !changed) return;
    this.lastViewport = viewport;
    this.streamSocket.send(viewport);
    if (changed && (this.decoding || this.pending)) {
      // A pull already on the wire still owns its response. A received
      // frame invalidated mid-decode needs a replacement request.
      this.discardReceivedFrames();
      if (!force) this.requestFrame();
    }
  }

  private sendActivity = (event?: Event): void => {
    if (this.streamSocket?.readyState !== WebSocket.OPEN) return;
    const focused = event?.type === "focus" || (event?.type !== "blur" && document.hasFocus());
    const activity = this.paused ? "hidden" : focused && !document.hidden ? "foreground" : "background";
    this.streamSocket.send(JSON.stringify({type: "activity_state", activity}));
  };

  visibilityChanged(): void {
    this.cancelViewport();
    if (this.paused) {
      this.cancelFirstFrameTimer();
      this.invalidate();
      this.pushing = false;
      this.sampleTime = undefined;
      this.sendActivity();
      if (this.streamSocket?.readyState === WebSocket.OPEN) this.streamSocket.send("hide");
    } else if (this.streamSocket) {
      this.sendActivity();
      this.sendViewport(true);
      this.requestFrame();
    } else this.connect();
  }

  private discardReceivedFrames(): void {
    if (this.decoding) this.acknowledgeFrame(this.decoding);
    if (this.pending) this.acknowledgeFrame(this.pending);
    this.pending = undefined;
    ++this.epoch;
    this.nextSequence = undefined;
  }

  private invalidate(): void {
    this.discardReceivedFrames();
    window.clearTimeout(this.streamTimer);
    this.streamTimer = 0;
    this.requested = false;
  }

  requireFreshPicture(): void {
    // A decode or queued Blob received before the acknowledgement cannot prove recovery.
    this.discardReceivedFrames();
    this.awaitingVisibleFrame = true;
    this.sampleTime = undefined;
    this.requestFrame();
  }

  private cancelFirstFrameTimer(): void {
    window.clearTimeout(this.firstFrameTimer);
    this.firstFrameTimer = 0;
  }

  private unavailable(error: string): void {
    // The adapter already shows its loading portrait. Never report a waiting
    // packet as a successful draw or restart the deadline on each pull.
    if (this.firstFrameTimer && (error === WAITING_FOR_FRAME || error === WAITING_FOR_FRAME + "。")) return;
    this.starting = false;
    this.cancelFirstFrameTimer();
    this.invalidate();
    this.sampleTime = undefined;
    this.decoder.clear();
    this.report(error, 0);
  }

  private retry(callback: () => void, delay: number): void {
    if (this.paused) return;
    window.clearTimeout(this.streamTimer);
    this.streamTimer = window.setTimeout(() => {
      this.streamTimer = 0;
      callback();
    }, delay);
  }

  reconnect(): void {
    this.disconnect();
    this.connect();
  }

  private connect(): void {
    if (this.streamSocket || this.streamTimer || this.paused) return;
    const socket = this.streamSocket = openSocket("/api/stage/stream");
    socket.binaryType = "arraybuffer";
    this.supportsPush = this.pushing = false;
    void fetch("/api/stage/status").then(response => response.json()).then(status => {
      if (this.streamSocket === socket) this.supportsPush = status?.player_stats?.stream_push === true;
    }).catch(() => { /* Stay in pull mode when discovery is unavailable. */ });

    socket.onopen = () => {
      if (this.streamSocket !== socket) return;
      this.sendStreamMode();
      this.visibilityChanged();
    };
    socket.onmessage = event => {
      if (this.streamSocket !== socket) return;
      if (this.paused) return;
      if (typeof event.data !== "string") return this.receiveFrame(socket, event);
      const message = parseMessage(event.data);
      if (message && (message.type === "outfit_loaded" || message.type === "stats"
          || message.type === "outfit_error" || message.outfit_id && (message.error || message.type === "error"))) {
        this.onOutfitStatus?.(message);
        if (!this.pushing && (message.error || message.type === "outfit_error" || message.type === "error")) {
          this.requested = false;
          this.retry(() => this.requestFrame(), STREAM_RETRY_MS);
        }
        return;
      }
      const seq = message && sequence(message);
      if (seq !== undefined && !message?.error) {
        this.nextSequence = seq;
        return;
      }
      const error = message?.error;
      // Older servers forward the player's load diagnostic without its outfit_id.
      const outfitError = typeof error === "string" && /outfit|服装|衣装/i.test(error);
      if (outfitError) this.onOutfitStatus?.({ type: "outfit_error", error });
      else this.unavailable(typeof error === "string" && error ? error : "正在等待 Unity 舞台画面。");
      this.requested = false;
      if (!this.pushing) this.retry(() => this.requestFrame(), STREAM_RETRY_MS);
    };
    socket.onclose = () => this.closed(socket);
  }

  private closed(socket: WebSocket): void {
    if (this.streamSocket !== socket) return;
    this.streamSocket = null;
    this.cancelViewport();
    this.unavailable("舞台连接已断开，正在重连。");
    this.retry(() => this.connect(), RECONNECT_DELAY_MS);
  }

  private acknowledgeFrame(frame: StreamFrame): void {
    if (!frame.ack || this.streamSocket !== frame.socket || frame.socket.readyState !== WebSocket.OPEN) return;
    frame.socket.send(frame.ack);
    frame.ack = undefined;
  }

  private receiveFrame(socket: WebSocket, event: MessageEvent<unknown> & { seq?: number; frame_seq?: number }) {
    const seq = sequence(event) ?? this.nextSequence;
    this.nextSequence = undefined;
    this.requested = false;
    const frame: StreamFrame = {
      socket, epoch: this.epoch, data: event.data, transfer: event.isTrusted,
      ack: !this.pushing ? undefined : seq === undefined ? "stream_ack" : `stream_ack:${JSON.stringify({ seq })}`,
    };
    if (!this.decoding) return this.decodeFrame(frame);
    // Never cancel a valid decode just because a newer frame arrived.
    // Keep one waiting frame and return credit for each discarded delivery.
    if (this.pending) {
      this.acknowledgeFrame(this.decoding);
      this.acknowledgeFrame(this.pending);
    }
    // A Blob may arrive while the worker is still drawing the preceding
    // QOI. Start its asynchronous read on receipt, but defer codec work
    // until this slot becomes active. Discarded reads must never reject.
    if (frame.data instanceof Blob) frame.buffer = frame.data.arrayBuffer().catch(() => null);
    this.pending = frame;
  }

  private async decodeFrame(frame: StreamFrame): Promise<void> {
    this.decoding = frame;
    const { socket, epoch } = frame;
    const current = () => epoch === this.epoch && this.streamSocket === socket && !this.paused;
    try {
      const data = frame.buffer ? await frame.buffer : frame.data;
      if (!current()) return;
      const size = await this.decoder.draw(data, frame.transfer, current, () => {
        // Overlap the next encode and network transfer with this WebP decode.
        if (current()) this.acknowledgeFrame(frame);
      });
      if (!current() || socket.readyState !== WebSocket.OPEN) return;
      if (size !== undefined) this.recordFrame(size);
      if (this.pushing) this.acknowledgeFrame(frame);
      else if (this.supportsPush) {
        socket.send("stream_push");
        this.pushing = true;
      } else if (!this.pending) this.requestFrame();
    } catch {
      if (!current()) return;
      socket.close();
      this.closed(socket);
    } finally {
      this.decoding = undefined;
      const latest = this.pending;
      this.pending = undefined;
      if (latest) void this.decodeFrame(latest);
    }
  }

  private recordFrame(size: number): void {
    if (this.starting) {
      this.starting = false;
      this.cancelFirstFrameTimer();
    }
    this.canvas.dataset.frames = String(++this.frames);
    this.canvas.dataset.bytes = String(this.bytes += size);
    if (this.awaitingVisibleFrame) {
      if (!this.decoder.hasVisiblePixels()) return;
      this.awaitingVisibleFrame = false;
    }
    const now = performance.now();
    if (this.sampleTime !== undefined && now - this.sampleTime < 1000) return;
    const fps = this.sampleTime === undefined ? 0
      : Math.round((1000 * (this.frames - this.sampleFrames)) / (now - this.sampleTime));
    this.sampleFrames = this.frames;
    this.sampleTime = now;
    this.report("", fps);
  }

  private requestFrame(): void {
    if (this.pushing || this.requested || this.paused || this.streamSocket?.readyState !== WebSocket.OPEN) return;
    if (this.starting && !this.firstFrameTimer) {
      this.firstFrameTimer = window.setTimeout(() => {
        this.firstFrameTimer = 0;
        if (!this.paused) this.report(WAITING_FOR_FRAME + "。", 0);
        this.starting = false;
      }, FIRST_FRAME_GRACE_MS);
    }
    this.requested = true;
    this.streamSocket.send("frame");
  }

  private disconnect(): void {
    this.cancelViewport();
    this.invalidate();
    this.sampleTime = undefined;
    const old = this.streamSocket;
    this.streamSocket = null;
    old?.close();
  }

  dispose(): void {
    this.cancelFirstFrameTimer();
    this.disconnect();
    this.decoder.dispose();
    this.resizeObserver?.disconnect();
    this.resolution?.removeEventListener?.("change", this.onResolutionChange);
    window.removeEventListener("resize", this.scheduleViewport);
    window.removeEventListener("focus", this.sendActivity);
    window.removeEventListener("blur", this.sendActivity);
  }
}
