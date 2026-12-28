import type {
  AvatarMotionClip,
  AvatarStateEventData,
  AvatarTuningSettings,
  Live2DManifestMeta,
  Live2DRuntimeInfo,
  SpeechPerformance,
  StageAction,
} from "../types/avatar";
import { LIVE2D_WEB_ADAPTER, Live2DStageAdapter } from "./Live2DStageAdapter";
import { UNITY_STAGE_ADAPTER, UnityStageAdapter } from "./UnityStageAdapter";

export type ListeningState = "idle" | "listening" | "transcribing" | "waiting_first_audio";

export interface AvatarStageStatus {
  desiredAdapterId?: string;
  actualAdapterId?: string;
  fallbackReason?: string;
  retryLoad?: () => void;
  loading: boolean;
  loadedName: string;
  fps: number;
  motionName: string | null;
  error: string;
}

export interface Portrait2DConfig {
  portraitUrl: string;
  scaleVh?: number;
  opacity?: number;
  offsetXPct?: number;
  offsetYPct?: number;
  flipX?: boolean;
}

export interface AvatarMountOptions {
  stageQualityPreset?: import("../types/config").StageQualityPreset;
  characterName?: string;
  defaultEmotion?: string;
  portraitUrl: string;
  portrait2D?: Portrait2DConfig;
  manifestId?: string;
  modelUrl?: string;
  modelName?: string;
  appearanceMode?: "light" | "dark";
  avatarSettings?: Partial<AvatarTuningSettings>;
  motions?: AvatarMotionClip[];
  showStatusBadge?: boolean;
  remoteCompressedStream?: boolean;
  remoteStreamMode?: "webp" | "qoi";
  onStreamQualityChange?: (mode: "webp" | "qoi") => void;
  onStatusChange?: (s: AvatarStageStatus) => void;
  live2dMeta?: Live2DManifestMeta;
  live2dModel?: import("../types/config").Live2DModelSettings;
  onLive2DInfo?: (info: Live2DRuntimeInfo | null) => void;
}

export interface AvatarAdapter {
  readonly id: string;
  readonly actualAdapterId?: string;
  readonly fallbackReason?: string;
  retryLoad?(): void;
  setListeningState?(state: ListeningState): void;
  mount(container: HTMLElement, options: AvatarMountOptions): void;
  onStateEvent(evt: AvatarStateEventData): void;
  onAwaitingReply?(waiting: boolean): void;
  onAudioTick(rms: number, peak: number, freqBins?: Uint8Array, sampleRate?: number): void;
  onPlaybackClock?(clip: string | null, time: number, rms: number, delivery?: SpeechPerformance): void;
  updatePortraitUrl?(url: string): void;
  updatePortraitConfig?(cfg: Portrait2DConfig): void;
  updateTuning?(
    next: AvatarTuningSettings,
    appearance?: "light" | "dark",
    modelUrl?: string,
    modelName?: string,
    manifestId?: string,
  ): void;
  setQualityPreset?(preset?: import("../types/config").StageQualityPreset): void;
  setStreamMode?(mode: "webp" | "qoi"): void;
  reconnectStream?(): void;
  setCanvasOffset?(xPct: number, yPct: number): void;
  setPointer?(nx: number, ny: number, typingFocused: boolean): void;
  setTyping?(typing: boolean): void;
  playMotion?(vmdUrl: string, name?: string): Promise<void>;
  stopMotion?(): void;
  resetPose?(): void;
  triggerAction?(action: StageAction): void;
  triggerCue?(cueKey: string, durationMs?: number): void;
  setLive2DExpression?(exprId: string | null): void;
  setLive2DClip?(clipId: string | null): void;
  setLive2DPose?(group: string, entry: string): void;
  setLive2DView?(name: string): void;
  setLive2DAdvanced?(enabled: boolean): void;
  getLive2DInfo?(): Live2DRuntimeInfo | null;
  dispose(): void;
}

const DEFAULT_STATE_LABEL: Record<AvatarStateEventData["state"], string> = {
  idle: "安静陪伴",
  thinking: "正在琢磨",
  preparing_voice: "组织语气",
  speaking: "语音中",
};

/**
 * 内置 2D 官方立绘舞台适配器：保持纯净静止（不随语音弹动），支持自定义立绘图/大小/位置/镜像与透明度实时微调。
 */
export class Portrait2DAdapter implements AvatarAdapter {
  readonly id = "portrait_2d";
  private container: HTMLElement | null = null;
  private imgEl: HTMLImageElement | null = null;
  private badgeEl: HTMLElement | null = null;

  mount(container: HTMLElement, options: AvatarMountOptions): void {
    this.dispose();
    this.container = container;
    this.container.replaceChildren();

    const frame = document.createElement("div");
    frame.className = "portrait-stage-frame";

    const img = document.createElement("img");
    const portraitUrl = options.portrait2D?.portraitUrl || options.portraitUrl;
    if (portraitUrl) img.src = portraitUrl;
    img.alt = `${options.characterName || "角色"}立绘`;
    img.className = "portrait-stage-img";
    img.decoding = "async";

    frame.appendChild(img);

    if (options.showStatusBadge) {
      const badge = document.createElement("div");
      badge.className = "portrait-stage-status mono";
      badge.textContent = "安静陪伴";
      frame.appendChild(badge);
      this.badgeEl = badge;
    }

    this.container.appendChild(frame);
    this.imgEl = img;
    if (options.portrait2D) {
      this.applyStyles(options.portrait2D);
    }
    options.onStatusChange?.({ loading: false, loadedName: "2D 官方立绘", fps: 0, motionName: null, error: "" });
  }

  private applyStyles(cfg: Portrait2DConfig): void {
    if (!this.imgEl) return;
    if (cfg.portraitUrl && this.imgEl.getAttribute("src") !== cfg.portraitUrl) {
      this.imgEl.src = cfg.portraitUrl;
    }
    if (typeof cfg.scaleVh === "number") {
      const scale = Math.max(40, Math.min(96, cfg.scaleVh));
      this.imgEl.style.setProperty("--cutout-scale", `${scale}vh`);
      // 背景构图在 70% 时取默认近景，快捷菜单拉到 45% 时可重新看到全身。
      this.imgEl.style.setProperty("--portrait-zoom", String((scale - 30) / 40));
    }
    if (typeof cfg.opacity === "number") {
      this.imgEl.style.setProperty("--cutout-opacity", String(Math.max(0.2, Math.min(1.0, cfg.opacity))));
    }
    const tx = typeof cfg.offsetXPct === "number" ? cfg.offsetXPct : 0;
    const ty = typeof cfg.offsetYPct === "number" ? cfg.offsetYPct : 0;
    const sx = cfg.flipX ? -1 : 1;
    this.imgEl.style.setProperty("--portrait-offset-x", `${tx}vw`);
    this.imgEl.style.setProperty("--portrait-offset-y", `${-ty}vh`);
    this.imgEl.style.setProperty("--portrait-flip", String(sx));
  }

  updatePortraitUrl(url: string): void {
    if (this.imgEl && url) {
      this.imgEl.src = url;
    }
  }

  updatePortraitConfig(cfg: Portrait2DConfig): void {
    this.applyStyles(cfg);
  }

  onStateEvent(evt: AvatarStateEventData): void {
    if (!this.container) return;
    this.container.dataset.avatarState = evt.state;
    this.container.dataset.emotion = evt.emotion;

    if (this.badgeEl) {
      const label = DEFAULT_STATE_LABEL[evt.state] || "安静陪伴";
      this.badgeEl.textContent = evt.state === "idle" ? label : `${label} · ${evt.emotion}`;
    }
  }

  onAudioTick(_rms: number, _peak: number): void {
    // 2D 官方立绘保持纯净静止，不随音频振幅上下弹动
  }

  dispose(): void {
    if (this.container) {
      this.container.replaceChildren();
    }
    this.container = null;
    this.imgEl = null;
    this.badgeEl = null;
  }
}

export function createAvatarAdapter(adapterId: string): AvatarAdapter {
  switch (adapterId) {
    case UNITY_STAGE_ADAPTER:
      return new UnityStageAdapter();
    case LIVE2D_WEB_ADAPTER:
      return new Live2DStageAdapter();
    case "portrait_2d":
    default:
      return new Portrait2DAdapter();
  }
}
