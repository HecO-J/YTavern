import type { AvatarAdapter, AvatarMountOptions, AvatarStageStatus, ListeningState, Portrait2DConfig } from "./AvatarAdapter";
import {
  pickUnityEngineTuning,
  syncUnityCanvasOffsetVars,
  type AvatarStateEventData,
  type AvatarTuningSettings,
  type OutfitOverrideTuning,
  type SpeechPerformance,
  type StageAction,
} from "../types/avatar";
import { UnityControlTransport, UnityStream } from "./unity/unityTransport";
import type { StageQualityPreset } from "../types/config";
import { bindWarudoPointer } from "./warudoPointer";
import { WarudoTouchFeedback, type WarudoReactionAck } from "./warudoTouchFeedback";

export const UNITY_STAGE_ADAPTER = "unity_stage";

const TYPING_TIMEOUT_MS = 2500;
const PRESENCE_INTERVAL_MS = 2000;
const POINTER_THROTTLE_MS = 65;

function sentenceAction(cue: AvatarStateEventData): StageAction | undefined {
  if (cue.gaze_target === "shy_down" || cue.emotion === "shy") return "shy";
  if (cue.gaze_target === "thinking_away" || cue.motion_cue === "head_tilt") return "think";
  if (cue.emotion === "surprise" || cue.emotion === "excited_hype") return "surprise";
  if (cue.motion_cue === "laugh" || cue.motion_cue === "nod" || cue.emotion === "bright_smile"
      || cue.emotion === "happy" || cue.blink_suppress) return "happy";
  if (cue.motion_cue === "lean_in") return "greet";
}

/** Coordinates stage presence, performance and the portrait shown until first draw. */
export class UnityStageAdapter extends UnityControlTransport implements AvatarAdapter {
  readonly id = UNITY_STAGE_ADAPTER;
  private canvas: HTMLCanvasElement | null = null;
  private stream?: UnityStream;
  private qualityPreset: StageQualityPreset = "hd60";
  private report?: (status: AvatarStageStatus) => void;
  fallbackReason?: string;
  private presenceTimer = 0;
  private typingTimer = 0;
  private playing = false;
  private listening: ListeningState = "idle";
  private state: "idle" | "thinking" = "idle";
  private typing = false;
  private lastVoicedTurn = 0;
  private hasPicture = false;
  private streamError = "";
  private streamFps = 0;
  private outfitError = "";
  private outfitState: "loading" | "failed" | "confirmed" | "ready" = "ready";
  private outfitTimer = 0;
  private outfitRequest = 0;
  private playback?: Record<string, unknown>;
  private portraitUrl = "";
  private disposed = false;

  private loadedName = "Unity 舞台";
  private activeOutfitId = "";
  private defaultEmotion = "neutral";
  private speakingCue?: AvatarStateEventData;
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

  constructor(private readonly surface: "chat" | "avatar" = "chat") { super(); }

  get actualAdapterId(): string {
    return this.hasPicture && this.outfitState === "ready" ? this.id : this.surface === "chat" && this.portraitUrl ? "portrait_2d" : "";
  }

  mount(container: HTMLElement, options: AvatarMountOptions): void {
    this.dispose();
    this.disposed = false;
    this.qualityPreset = options.stageQualityPreset ?? "hd60";
    this.loadedName = options.modelName || "Unity 舞台";
    this.activeOutfitId = options.manifestId || "";
    this.outfitState = this.activeOutfitId ? "loading" : "ready";
    this.outfitError = this.streamError = "";
    this.streamFps = 0;
    this.defaultEmotion = options.defaultEmotion || "neutral";
    this.latestTuning = options.avatarSettings ? pickUnityEngineTuning(options.avatarSettings) : null;
    this.appearanceMode = options.appearanceMode;
    this.lookAtCursor = options.avatarSettings?.look_at_cursor !== false;

    const canvas = document.createElement("canvas");
    canvas.className = "warudo-stage-canvas unity-stage-canvas";
    canvas.tabIndex = 0;
    canvas.setAttribute("role", "button");
    canvas.setAttribute("aria-label", `摸摸${options.characterName || "角色"}`);
    if (this.offsetXPct !== null && this.offsetYPct !== null) {
      syncUnityCanvasOffsetVars(this.offsetXPct, this.offsetYPct, canvas);
    }
    this.canvas = canvas;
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
          this.send({ type: "interaction", ...input });
          this.sendPointer3D(input.x, input.y, input.phase, input.phase !== "end");
        }
      },
      {
        enableCursor: this.surface === "chat",
        onVisual: this.surface === "chat" ? (event) => this.feedback?.onPointerVisual(event) : undefined,
      },
    );

    container.replaceChildren(canvas);
    this.stream = new UnityStream(canvas, this.qualityPreset,
      options.remoteStreamMode ?? (options.remoteCompressedStream ? "webp" : null),
      options.onStreamQualityChange, (error, fps) => {
        if (!error && this.outfitState === "confirmed") {
          this.outfitState = "ready";
          this.outfitError = "";
        }
        this.hasPicture = !error;
        this.syncPlaceholder();
        this.streamError = error;
        this.streamFps = fps;
        this.status();
      }, this.pauseOnHidden, this.onOutfitStatus);
    this.report = options.onStatusChange;
    this.status();
    canvas.addEventListener("pointerleave", this.endPointer);
    document.documentElement.addEventListener("pointerleave", this.endPointer);
    document.addEventListener("pointerleave", this.endPointer);
    window.addEventListener("pointerleave", this.endPointer);
    window.addEventListener("blur", this.endPointer);
    document.addEventListener("visibilitychange", this.onVisibility);
    this.onVisibility();
  }

  private status(): void {
    const error = this.outfitError || this.streamError;
    const loading = !error && (!this.hasPicture || this.outfitState !== "ready");
    const fps = this.streamFps;
    this.fallbackReason = error || undefined;
    const status: AvatarStageStatus & { outfitFailed: boolean } = {
      outfitFailed: !!this.outfitError,
      desiredAdapterId: this.id, actualAdapterId: this.actualAdapterId,
      fallbackReason: this.fallbackReason, retryLoad: error ? this.retryLoad : undefined,
      error, loading, fps, loadedName: this.loadedName, motionName: null,
    };
    this.report?.(status);
  }

  updatePortraitConfig(config: Portrait2DConfig): void {
    if (this.surface !== "chat") return;
    this.portraitUrl = config.portraitUrl;
    this.syncPlaceholder();
  }

  private syncPlaceholder(): void {
    // Keep the outfit's calibrated position and leave the avatar output transparent.
    if (!this.canvas || this.surface !== "chat") return;
    this.canvas.style.backgroundImage = (this.hasPicture && !this.outfitError) || !this.portraitUrl
      ? "" : `url(${JSON.stringify(this.portraitUrl)})`;
  }

  retryLoad = (): void => this.reconnectStream();

  reconnectStream(): void {
    if (this.disposed || !this.stream) return;
    if (this.outfitState !== "ready") {
      this.outfitState = "loading";
      this.sendOutfit();
    } else if (this.hasPicture) return;
    this.streamError = "";
    this.status();
    if (!this.hasPicture) this.stream.reconnect();
    this.connectControl();
  }

  private get pauseOnHidden(): boolean {
    return this.latestTuning?.pause_on_hidden !== false;
  }

  private get paused(): boolean {
    return document.hidden && this.pauseOnHidden;
  }

  protected needsControl(): boolean {
    return !!this.canvas && !this.disposed && (!this.paused || this.playing || this.thinking);
  }

  protected onControlOpen(): void {
    this.sendPresence(this.speakingCue);
    this.sendOutfit();
    this.sendTuningIfChanged(true);
    if (this.playback) this.send(this.playback);
  }

  protected onControlMessage(message: Record<string, unknown>): void {
    if (message.type === "reaction") this.feedback?.onReactionAck(message as unknown as WarudoReactionAck);
    else this.onOutfitStatus(message);
  }

  private get thinking(): boolean {
    return this.state === "thinking" || (this.listening !== "idle" && !this.playing);
  }

  private sendPresence = (cue?: AvatarStateEventData, silent = false): void => {
    if (this.paused && !(this.surface === "chat" && this.thinking)) return;
    // The director accepts idle/thinking and enters its listening pose on the transition.
    this.send({
      type: "presence", surface: this.surface, state: this.thinking ? "thinking" : "idle",
      listening_state: this.listening, reducedMotion: this.motionPreference.matches,
      visible: !this.paused, typing: this.typing && !this.thinking && !document.hidden,
      avatar_state: cue && {
        state: cue.state, turn_id: cue.turn_id, seg_idx: cue.seg_idx,
        emotion: cue.emotion, motion_cue: cue.motion_cue, gaze_target: cue.gaze_target,
        blink_suppress: cue.blink_suppress, mouth_form: cue.mouth_form,
        text_only_cue: silent, mouth_closed: silent,
      },
    });
  };

  setListeningState(state: ListeningState): void {
    if (this.disposed || this.surface !== "chat" || this.listening === state) return;
    this.listening = state;
    this.refreshPresence();
  }

  private clearTypingTimer(): void {
    window.clearTimeout(this.typingTimer);
    this.typingTimer = 0;
  }

  setTyping(typing: boolean): void {
    this.clearTypingTimer();
    const next = Boolean(typing) && this.surface === "chat" && !this.thinking && !document.hidden;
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

  private endPointer = (): void => {
    if (this.lastPointerActive) this.sendPointer3D(0, 0, "end", false);
  };

  private sendPointer3D(x: number, y: number, phase: "hover" | "tap" | "start" | "hold" | "end", active: boolean): void {
    if (document.hidden && phase !== "end") return;
    const clamp = (n: number) => Number.isFinite(n) ? Math.max(-1, Math.min(1, n)) : 0;
    this.lastPointerActive = active;
    this.send({ type: "pointer_3d", nx: clamp(x), ny: clamp(y), phase, active });
  }

  setPointer(nx: number, ny: number, typingFocused: boolean): void {
    if (this.disposed || this.surface !== "chat") return;
    const active = this.lookAtCursor && !typingFocused && !document.hidden;
    if (!active && !this.lastPointerActive) return;
    const now = performance.now();
    if (active && this.lastPointerActive && now - this.lastPointerSentAt < POINTER_THROTTLE_MS) {
      return;
    }
    this.lastPointerSentAt = now;
    this.sendPointer3D(active ? nx : 0, active ? ny : typingFocused ? -0.35 : 0, "hover", active);
  }

  private sendTuningIfChanged(force = false): void {
    if (this.controlSocket?.readyState !== WebSocket.OPEN) return;
    const payload: Record<string, unknown> = { ...this.latestTuning };
    if (this.qualityPreset === "eco30" && payload.fps_limit === 60) payload.fps_limit = 30;
    if (this.appearanceMode) payload.appearance_mode = this.appearanceMode;
    if (!Object.keys(payload).length) return;
    const json = JSON.stringify({ type: "set_tuning", ...payload });
    if (!force && json === this.lastTuningJson) return;
    this.lastTuningJson = json;
    this.controlSocket.send(json);
  }

  private onOutfitStatus = (message: Record<string, unknown>): void => {
    if (!this.activeOutfitId || this.disposed) return;
    const diagnostic = String(message.error || message.message || "");
    const reportedId = message.outfit_id || message.active_outfit_id;
    const id = reportedId || /outfit '([^']+)'/i.exec(diagnostic)?.[1];
    if (id && id !== this.activeOutfitId) return;
    if (message.type === "outfit_error" || (id && (message.type === "error" || message.error))) {
      // Unity diagnostics can contain absolute paths. Only show a safe message.
      this.outfitError = "服装加载失败，请重试或切换服装。";
      this.outfitState = "failed";
    } else if (reportedId && (message.type === "outfit_loaded" || (!this.outfitError && message.type === "stats"))) {
      if (this.outfitState === "ready" || this.outfitState === "confirmed") return;
      this.outfitState = "confirmed";
      this.hasPicture = false;
      this.stream?.requireFreshPicture();
    } else return;
    this.syncPlaceholder();
    ++this.outfitRequest;
    window.clearTimeout(this.outfitTimer);
    this.status();
  };

  private sendOutfit(): void {
    if (!this.activeOutfitId || this.controlSocket?.readyState !== WebSocket.OPEN) return;
    this.send({ type: "load_outfit", outfit_id: this.activeOutfitId });
    if (this.outfitState !== "loading") return;
    // The current server exposes the *requested* id on the supervisor and
    // the worn id in loaded_outfit_id (nested player stats on older servers).
    // Some remote servers may not expose telemetry.
    const request = ++this.outfitRequest;
    window.clearTimeout(this.outfitTimer);
    const check = async () => {
      if (this.paused || request !== this.outfitRequest) return;
      try {
        const response = await fetch("/api/stage/status");
        const stats = (await response.json())?.player_stats;
        if (request !== this.outfitRequest) return;
        if (typeof stats?.loaded_outfit_id === "string" || stats?.player_stats) {
          // The supervisor relays outfit_loaded through loaded_outfit_id on ACK-capable
          // players. A legacy heartbeat or the requested id alone cannot clear an error.
          if (stats.loaded_outfit_id === this.activeOutfitId && !stats.error
              && stats.active_outfit_id === this.activeOutfitId && stats.capabilities?.includes("outfit_ack")) {
            this.onOutfitStatus({ type: "outfit_loaded", outfit_id: this.activeOutfitId });
          } else if (!this.outfitError && (stats.loaded_outfit_id ?? stats.player_stats?.active_outfit_id) === this.activeOutfitId) {
            this.onOutfitStatus({ type: "stats", active_outfit_id: this.activeOutfitId });
          } else {
            this.outfitTimer = window.setTimeout(check, 1000);
          }
          return;
        }
      } catch { /* The picture stream still works without status discovery. */ }
      if (request !== this.outfitRequest || this.outfitError) return;
      this.outfitState = "ready";
      this.status();
    };
    this.outfitTimer = window.setTimeout(check, 350);
  }

  previewOutfit(outfitId: string, patch: Partial<OutfitOverrideTuning>): void {
    if (this.disposed || outfitId !== this.activeOutfitId) return;
    if (patch.offset_x_pct !== undefined || patch.offset_y_pct !== undefined) {
      this.setCanvasOffset(patch.offset_x_pct ?? this.offsetXPct ?? 22, patch.offset_y_pct ?? this.offsetYPct ?? 0);
    }
    const { zoom_scale, light_intensity, physics_stiffness } = patch;
    if (zoom_scale !== undefined || light_intensity !== undefined || physics_stiffness !== undefined) {
      this.send({ type: "set_tuning", outfit_id: outfitId, zoom_scale, light_intensity, physics_stiffness });
    }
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
    const wasPaused = this.paused;
    this.latestTuning = pickUnityEngineTuning(next);
    this.stream?.setPauseOnHidden(this.pauseOnHidden);
    if (wasPaused !== this.paused) {
      this.refreshPresence();
      if (!this.paused && this.outfitState === "loading") this.sendOutfit();
    }
    this.appearanceMode = appearance;
    this.lookAtCursor = next.look_at_cursor !== false;
    if (!this.lookAtCursor) this.endPointer();
    if (modelName) {
      this.loadedName = modelName;
    }
    if (manifestId && manifestId !== this.activeOutfitId) {
      this.activeOutfitId = manifestId;
      ++this.outfitRequest;
      this.outfitError = "";
      this.outfitState = "loading";
      this.status();
      this.sendOutfit();
    }
    this.sendTuningIfChanged(false);
  }

  setQualityPreset(preset?: StageQualityPreset): void {
    this.qualityPreset = preset ?? "hd60";
    this.stream?.setQualityPreset(preset);
    this.sendTuningIfChanged();
  }

  setStreamMode(mode: "webp" | "qoi"): void {
    this.stream?.setStreamMode(mode);
  }

  private onVisibility = (): void => {
    if (this.disposed) return;
    if (document.hidden) this.endPointer();
    this.refreshPresence();
    this.stream?.visibilityChanged();
    if (!this.paused && this.outfitState === "loading") this.sendOutfit();
  };

  private refreshPresence(cue?: AvatarStateEventData, silent = false): void {
    window.clearInterval(this.presenceTimer);
    if (document.hidden || this.thinking) {
      this.clearTypingTimer();
      this.typing = false;
    }
    if (!this.needsControl()) {
      this.send({ type: "hide" });
      return;
    }
    this.connectControl();
    if (!this.paused || (this.surface === "chat" && this.thinking)) {
      this.presenceTimer = window.setInterval(this.sendPresence, PRESENCE_INTERVAL_MS);
      this.sendPresence(cue, silent);
    }
  }

  onPlaybackClock(clip: string | null, time: number, rms: number, delivery?: SpeechPerformance): void {
    if (this.disposed) return;
    this.playing = clip !== null;
    if (!clip) this.speakingCue = undefined;
    this.feedback?.setSpeaking(this.playing);
    if (clip) this.setState("idle");
    if (this.playing) this.connectControl();
    this.playback = clip ? {
      type: "playback", clip, time, rms, duration: delivery?.duration,
      performance_mode: delivery?.performance_mode,
      emotion: delivery?.emotion || this.speakingCue?.emotion || this.defaultEmotion,
      intent: delivery?.intent || "", expression: delivery?.expression || this.speakingCue?.expr,
    } : undefined;
    this.send(this.playback ?? { type: "stop" });
    if (!this.playing && document.hidden && !this.thinking) this.refreshPresence();
  }

  onAudioTick(): void {}

  onAwaitingReply(waiting: boolean): void {
    this.setState(waiting ? "thinking" : "idle");
  }

  onStateEvent(event: AvatarStateEventData): void {
    if (this.disposed) return;
    const silent = event.extras?.text_only_cue === true || event.extras?.mouth_closed === true
      || event.extras?.text_only === true || ("text_only_cue" in event && event.text_only_cue === true)
      || ("mouth_closed" in event && event.mouth_closed === true);
    const speaking = event.state === "speaking" && !silent;
    const repeat = this.speakingCue?.turn_id === event.turn_id && this.speakingCue.seg_idx === event.seg_idx;
    this.speakingCue = speaking ? event : undefined;
    if (speaking || event.extras?.voice_failed) this.lastVoicedTurn = event.turn_id;
    const queued = event.state === "preparing_voice" || event.extras?.voice_queued;
    const waiting = event.state === "thinking" || (queued && event.turn_id !== this.lastVoicedTurn);
    this.setState(!silent && waiting ? "thinking" : "idle", event, silent);
    // The existing director reads only the coarse presence state. Use its supported
    // gesture vocabulary for sentence accents without driving a synthetic mouth clock.
    const accent = speaking && !repeat && event.motion_cue !== "idle_breath";
    if ((accent || (silent && !this.playing)) && !document.hidden && !this.motionPreference.matches) {
      const action = sentenceAction(event);
      if (action) this.triggerAction(action);
    }
  }

  private setState(next: "idle" | "thinking", cue?: AvatarStateEventData, silent = false): void {
    if (this.disposed) return;
    if (this.state === next) {
      if (cue) this.sendPresence(cue, silent);
      return;
    }
    this.state = next;
    this.refreshPresence(cue, silent);
  }

  resetPose(): void {
    this.playback = undefined;
    this.send({ type: "stop" });
  }

  triggerAction(action: StageAction): void {
    this.send({ type: "stage_action", action });
  }

  triggerCue(cueKey: string): void {
    if (cueKey === "pat_head") {
      this.send({ type: "interaction", kind: "pet", zone: "head", phase: "tap", x: 0, y: 1, distance: 0 });
    }
  }

  dispose(): void {
    if (this.disposed) return;
    this.disposed = true;
    document.removeEventListener("visibilitychange", this.onVisibility);
    window.removeEventListener("blur", this.endPointer);
    window.removeEventListener("pointerleave", this.endPointer);
    document.documentElement.removeEventListener("pointerleave", this.endPointer);
    document.removeEventListener("pointerleave", this.endPointer);
    this.canvas?.removeEventListener("pointerleave", this.endPointer);
    window.clearInterval(this.presenceTimer);
    this.clearTypingTimer();
    this.unbindPointer?.();
    this.unbindPointer = undefined;
    this.endPointer();
    this.feedback?.dispose();
    this.feedback = null;
    ++this.outfitRequest;
    window.clearTimeout(this.outfitTimer);
    this.playback = undefined;
    this.stream?.dispose();
    this.stream = undefined;
    this.disconnectControl();
    this.canvas?.remove();
    this.canvas = null;
    this.typing = this.playing = this.hasPicture = false;
    this.state = this.listening = "idle";
    this.lastVoicedTurn = 0;
    this.speakingCue = undefined;
    this.report = undefined;
  }
}
