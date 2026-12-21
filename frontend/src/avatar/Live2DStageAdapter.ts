import type { AvatarAdapter, AvatarMountOptions, AvatarStageStatus, Portrait2DConfig } from "./AvatarAdapter";
import { Portrait2DAdapter } from "./AvatarAdapter";
import { P2LPlayer } from "./p2l/p2l.js";
import {
  clampUnit,
  decayLipSyncLevel,
  interpolateSpeechShape,
  live2DViewTransform,
  REST_SHAPE,
  resolveActionReaction,
  resolveEmotionReaction,
  resolveGazeTarget,
  resolvePoseGroups,
  speechOverrides,
  speechShape,
  stepLipSyncLevel,
  stepSpeechLevel,
} from "./live2dController";
import type {
  AvatarStateEventData,
  AvatarTuningSettings,
  Live2DManifestMeta,
  Live2DPoseGroup,
  Live2DRuntimeInfo,
  StageAction,
} from "../types/avatar";

export const LIVE2D_WEB_ADAPTER = "live2d_web";

const WASM_URL = "/live2d/p2l_runtime.wasm";
const BEHAVIOR_BLINK = 1;
const BEHAVIOR_BREATH = 2;
const BEHAVIOR_LOOK = 4;
const BEHAVIOR_LIP_SYNC = 8;

let cachedWasmModulePromise: Promise<WebAssembly.Module> | null = null;

async function getCompiledWasmModule(): Promise<WebAssembly.Module> {
  if (!cachedWasmModulePromise) {
    cachedWasmModulePromise = fetch(WASM_URL, { cache: "no-cache" })
      .then((res) => {
        if (!res.ok) throw new Error(`加载 P2LRT WASM 失败 (${res.status})`);
        return res.arrayBuffer();
      })
      .then((buf) => WebAssembly.compile(buf))
      .catch((err) => {
        cachedWasmModulePromise = null;
        throw err;
      });
  }
  return cachedWasmModulePromise;
}

/**
 * Character-neutral WebAssembly/WebGL Live2D stage adapter powered by MIT p2lrt.
 * Automatically degrades to Portrait2DAdapter when model loading or WebGL fails.
 */
export class Live2DStageAdapter implements AvatarAdapter {
  readonly id = LIVE2D_WEB_ADAPTER;

  private container: HTMLElement | null = null;
  private canvas: HTMLCanvasElement | null = null;
  private player: P2LPlayer | null = null;
  private fallback: Portrait2DAdapter | null = null;
  private mountOptions: AvatarMountOptions | null = null;
  private meta: Live2DManifestMeta | undefined;
  private disposed = false;
  private loadEpoch = 0;

  private rafId = 0;
  private lastFrameMs = 0;
  private fpsWindowStart = 0;
  private fpsFrames = 0;
  private currentFps = 0;

  private lipLevel = 0;
  private speech = REST_SHAPE;
  private speechTarget = REST_SHAPE;
  private speaking = false;
  private releaseMouthAt = 0;
  private suppressBlink = false;
  private parameterDefaults = new Map<string, number>();
  private poseGroups: Live2DPoseGroup[] = [];
  private activeView?: string;
  private resizeObserver: ResizeObserver | null = null;
  private typing = false;
  private lastAudioTickMs = 0;
  private lipsyncGain = 1.15;
  private lookAtCursor = true;
  private pauseOnHidden = true;
  private gazeStrength = 1.0;

  private targetGazeX = 0;
  private targetGazeY = 0;
  private currentGazeX = 0;
  private currentGazeY = 0;
  private activeGazeOverride = "user";
  private lastPointerMoveMs = 0;
  private transientClipTimer = 0;
  private idleClipId: string | null = null;

  private activeExpression: string | null = null;
  private activeClip: string | null = null;
  private activePoses: Record<string, string> = {};
  private advancedEnabled = false;
  private customParams: Record<string, number> = {};

  private loadedName = "动态 2D";
  private lastModelUrl = "";
  private motionPreference = typeof window !== "undefined" && typeof window.matchMedia === "function"
    ? window.matchMedia("(prefers-reduced-motion: reduce)")
    : null;

  mount(container: HTMLElement, options: AvatarMountOptions): void {
    this.dispose();
    this.disposed = false;
    this.container = container;
    this.mountOptions = options;
    this.meta = options.live2dMeta;
    this.loadedName = options.modelName || options.characterName || "动态 2D";
    this.applySettings(options.avatarSettings);

    document.addEventListener("visibilitychange", this.onVisibilityChange);

    if (!options.modelUrl) {
      this.activateFallback("未找到可用的动态 2D 模型");
      return;
    }

    this.lastModelUrl = options.modelUrl;
    void this.loadRig(options.modelUrl, this.loadedName);
  }

  private applySettings(settings?: Partial<AvatarTuningSettings>): void {
    if (!settings) return;
    if (typeof settings.lipsync_gain === "number") this.lipsyncGain = settings.lipsync_gain;
    if (typeof settings.look_at_cursor === "boolean") this.lookAtCursor = settings.look_at_cursor;
    if (typeof settings.pause_on_hidden === "boolean") this.pauseOnHidden = settings.pause_on_hidden;
    if (typeof settings.gaze_strength === "number") this.gazeStrength = settings.gaze_strength;
  }

  private applyCanvasLayout(cfg?: Portrait2DConfig): void {
    if (!this.canvas) return;
    const scaleVh = typeof cfg?.scaleVh === "number" ? clampUnit(cfg.scaleVh, 40, 100) : 70;
    const opacity = typeof cfg?.opacity === "number" ? clampUnit(cfg.opacity, 0.2, 1.0) : 1.0;
    const ox = typeof cfg?.offsetXPct === "number" ? cfg.offsetXPct : 0;
    const oy = typeof cfg?.offsetYPct === "number" ? cfg.offsetYPct : 0;
    const flip = cfg?.flipX ? -1 : 1;
    this.canvas.parentElement?.style.setProperty("--cutout-scale", `${scaleVh}vh`);
    this.canvas.style.setProperty("--cutout-opacity", String(opacity));
    this.canvas.style.setProperty("--live2d-offset-x", `${ox}vw`);
    this.canvas.style.setProperty("--live2d-offset-y", `${-oy}vh`);
    this.canvas.style.setProperty("--live2d-flip", String(flip));
  }

  private emitStatus(partial: Partial<AvatarStageStatus>): void {
    this.mountOptions?.onStatusChange?.({
      loading: false,
      loadedName: this.loadedName,
      fps: this.currentFps,
      motionName: this.activeClip,
      error: "",
      ...partial,
    });
  }

  private emitRuntimeInfo(): void {
    this.mountOptions?.onLive2DInfo?.(this.getLive2DInfo());
  }

  getLive2DInfo(): Live2DRuntimeInfo | null {
    if (this.fallback) {
      return {
        expressions: [],
        clips: [],
        poseGroups: [],
        activePoses: {},
        activeExpression: null,
        activeClip: null,
        advancedFeatures: 0,
        advancedEnabled: false,
        hitAreas: [],
        fallbackActive: true,
      };
    }
    if (!this.player) return null;
    return {
      expressions: [...this.player.expressions],
      clips: [...this.player.clips],
      poseGroups: this.poseGroups,
      activeView: this.activeView,
      activePoses: { ...this.activePoses },
      activeExpression: this.activeExpression,
      activeClip: this.activeClip,
      advancedFeatures: this.player.advancedFeatures,
      advancedEnabled: this.advancedEnabled,
      hitAreas: [...this.player.hitAreas],
      fallbackActive: false,
    };
  }

  private activateFallback(reason: string): void {
    if (this.disposed || !this.container || !this.mountOptions) return;
    console.warn("[Live2DStageAdapter] 降级回静态 2D 立绘:", reason);
    this.stopLoop();
    this.disposePlayer();
    const fb = new Portrait2DAdapter();
    this.fallback = fb;
    fb.mount(this.container, {
      ...this.mountOptions,
      onStatusChange: () => {
        this.emitStatus({
          loading: false,
          loadedName: "2D 立绘（动态 2D 降级）",
          fps: 0,
          motionName: null,
          error: "",
        });
      },
    });
    this.emitRuntimeInfo();
  }

  private disposePlayer(): void {
    this.resizeObserver?.disconnect();
    this.resizeObserver = null;
    this.clearTransientClipTimer();
    if (this.canvas) {
      this.canvas.removeEventListener("pointerdown", this.onCanvasPointerDown);
    }
    if (this.player) {
      try {
        this.player.dispose();
      } catch {
        // Ignore teardown errors during context loss
      }
      this.player = null;
    }
    this.canvas = null;
  }

  private async loadRig(modelUrl: string, name: string): Promise<void> {
    const epoch = ++this.loadEpoch;
    this.loadedName = name;
    this.emitStatus({ loading: true, loadedName: name, fps: 0, error: "" });

    try {
      const [wasmModule, rigRes] = await Promise.all([
        getCompiledWasmModule(),
        fetch(modelUrl, { cache: "no-cache" }),
      ]);
      if (!rigRes.ok) {
        throw new Error(`加载模型失败 (${rigRes.status})`);
      }
      const rigBytes = new Uint8Array(await rigRes.arrayBuffer());
      if (this.disposed || epoch !== this.loadEpoch || !this.container) return;

      const instance = await WebAssembly.instantiate(wasmModule, {});
      if (this.disposed || epoch !== this.loadEpoch || !this.container) return;

      this.fallback?.dispose();
      this.fallback = null;
      this.stopLoop();
      this.disposePlayer();

      const frame = document.createElement("div");
      frame.className = "portrait-stage-frame live2d-stage-frame";

      const canvas = document.createElement("canvas");
      canvas.className = "live2d-stage-canvas";
      canvas.setAttribute("aria-label", `${name} 动态 2D 舞台`);
      frame.appendChild(canvas);

      this.container.replaceChildren(frame);
      this.canvas = canvas;
      this.applyCanvasLayout(this.mountOptions?.portrait2D);

      const player = await P2LPlayer.fromBytes(canvas, instance.exports, rigBytes, this.meta?.mipmaps === true);
      if (this.disposed || epoch !== this.loadEpoch) {
        player.dispose();
        return;
      }

      this.player = player;
      this.parameterDefaults = new Map(player.parameterRanges().map((r) => [r.id, r.default]));
      this.activeExpression = null;
      this.activeClip = null;
      this.activePoses = {};
      const saved = this.mountOptions?.live2dModel;
      this.activeView = this.meta?.views?.find(view => view.name === saved?.view)?.name
        ?? this.meta?.default_view ?? this.meta?.views?.[0]?.name;
      this.resizeObserver = new ResizeObserver(this.updateView);
      this.resizeObserver.observe(frame);
      this.updateView();
      this.customParams = { ...(this.meta?.default_params || {}) };
      this.lipLevel = 0;
      this.lastAudioTickMs = 0;
      this.speaking = false;
      this.suppressBlink = false;
      this.releaseMouthAt = 0;
      this.speech = this.speechTarget = REST_SHAPE;

      // Enable blink, breath, look, and lip-sync behaviors by default.
      const reduced = Boolean(this.motionPreference?.matches);
      this.updateBehaviors();

      // Apply optional default pose groups from manifest (e.g. modular outfit layers).
      this.poseGroups = resolvePoseGroups(player.poseGroups(), this.meta?.pose_groups);
      for (const [i, group] of this.poseGroups.entries()) {
        const remembered = saved?.poses?.[group.name];
        const desired = remembered && group.entries.includes(remembered)
          ? remembered : this.meta?.default_pose_groups?.[group.name];
        if (desired && group.entries.includes(desired)) {
          player.showPose(i, group.entries.indexOf(desired));
          this.activePoses[group.name] = desired;
        } else if (group.entries.length > 0) {
          this.activePoses[group.name] = group.entries[0];
        }
      }

      // Optional live XPBD simulation when declared in manifest and supported by rig.
      this.advancedEnabled = Boolean(this.meta?.advanced_physics && player.advancedFeatures);
      if (this.advancedEnabled) {
        player.setAdvanced(player.advancedFeatures);
      }

      // Auto-play an idle clip if the rig provides one.
      this.idleClipId = reduced ? null : player.clips.find((c) => c.toLowerCase().includes("idle")) || null;
      if (this.idleClipId) {
        player.play(this.idleClipId);
        this.activeClip = this.idleClipId;
      }
      this.lastPointerMoveMs = 0;

      canvas.addEventListener("pointerdown", this.onCanvasPointerDown);
      this.startLoop();
      this.emitStatus({ loading: false, loadedName: name, fps: 60, motionName: this.activeClip, error: "" });
      this.emitRuntimeInfo();
    } catch (err) {
      if (this.disposed || epoch !== this.loadEpoch) return;
      this.activateFallback(err instanceof Error ? err.message : String(err));
    }
  }

  private startLoop(): void {
    this.stopLoop();
    if (this.disposed || !this.player) return;
    if (this.pauseOnHidden && document.hidden) return;
    this.lastFrameMs = performance.now();
    this.fpsWindowStart = this.lastFrameMs;
    this.fpsFrames = 0;

    const tick = (now: number) => {
      if (this.disposed || !this.player) return;
      const dt = Math.min(Math.max((now - this.lastFrameMs) / 1000, 0.001), 0.1);
      this.lastFrameMs = now;

      if (now - this.lastAudioTickMs > 35 && this.lipLevel > 0) {
        this.lipLevel = decayLipSyncLevel(this.lipLevel, dt);
        this.speechTarget = REST_SHAPE;
      }

      // Auto-recenter gaze softly back toward the user after 2.8s without pointer movement
      if (
        this.activeGazeOverride === "user"
        && !this.typing
        && this.lastPointerMoveMs > 0
        && now - this.lastPointerMoveMs > 2800
      ) {
        const drift = Math.min(1, dt * 1.4);
        this.targetGazeX += (0 - this.targetGazeX) * drift;
        this.targetGazeY += (0 - this.targetGazeY) * drift;
      }

      const gazeLerp = Math.min(1, dt * 6.5);
      this.currentGazeX += (this.targetGazeX - this.currentGazeX) * gazeLerp;
      this.currentGazeY += (this.targetGazeY - this.currentGazeY) * gazeLerp;
      this.player.lookAt(this.currentGazeX, this.currentGazeY);

      // Gentle upper-body & shoulder follow-through so the head feels organically attached to the torso
      this.player.setParameter("ParamBodyAngleX", this.currentGazeX * 6.0);
      this.player.setParameter("ParamBodyAngleZ", -this.currentGazeX * 2.4);

      for (const [paramId, val] of Object.entries(this.customParams)) {
        this.player.setParameter(paramId, val);
      }

      this.updateSpeech(this.player, now, dt);
      this.player.update(dt);
      this.player.draw();
      if (this.activeClip && this.activeClip !== this.idleClipId && this.player.clipFinished()) {
        this.clearTransientClipTimer();
        this.player.play(this.idleClipId);
        this.activeClip = this.idleClipId;
        this.emitRuntimeInfo();
      }

      this.fpsFrames += 1;
      const elapsed = now - this.fpsWindowStart;
      if (elapsed >= 1000) {
        this.currentFps = Math.round((this.fpsFrames * 1000) / elapsed);
        this.fpsFrames = 0;
        this.fpsWindowStart = now;
        this.emitStatus({ loading: false, fps: this.currentFps });
      }

      this.rafId = requestAnimationFrame(tick);
    };
    this.rafId = requestAnimationFrame(tick);
  }

  private stopLoop(): void {
    if (this.rafId) {
      cancelAnimationFrame(this.rafId);
      this.rafId = 0;
    }
  }

  private updateBehaviors(): void {
    const blink = this.suppressBlink ? 0 : BEHAVIOR_BLINK;
    const motion = this.motionPreference?.matches ? 0 : BEHAVIOR_BREATH | BEHAVIOR_LOOK;
    this.player?.behaviors(blink | motion | BEHAVIOR_LIP_SYNC);
  }

  private updateSpeech(player: P2LPlayer, now: number, dt: number): void {
    if (!this.meta?.speech_spectrum) {
      player.lipSync(this.lipLevel, false);
      return;
    }
    this.speech = interpolateSpeechShape(this.speech, this.speechTarget, dt);
    const active = this.speaking || now < this.releaseMouthAt || this.lipLevel > 0;
    const mouth = speechOverrides(this.speech, this.lipLevel, this.customParams.ParamMouthForm ?? 0, active);
    player.overrideParameter("ParamMouthOpenY", mouth.opening, active ? 1 : 0);
    player.overrideParameter("ParamMouthForm", mouth.form, mouth.weight);
    player.overrideParameter("ParamPucker", this.speech.pucker, mouth.weight);
    player.overrideParameter("ParamTongue", this.speech.tongue, mouth.weight);
    player.lipSync(mouth.opening, false);
  }

  private onVisibilityChange = (): void => {
    if (!this.player || this.disposed) return;
    if (this.pauseOnHidden && document.hidden) {
      this.stopLoop();
    } else if (!this.rafId) {
      this.startLoop();
    }
  };

  private clearTransientClipTimer(): void {
    if (this.transientClipTimer) {
      window.clearTimeout(this.transientClipTimer);
      this.transientClipTimer = 0;
    }
  }

  private playTransientClip(clipId: string | null | undefined, holdMs = 1600): void {
    if (!this.player || !clipId) return;
    this.clearTransientClipTimer();
    this.player.play(clipId);
    this.activeClip = clipId;
    if (clipId !== this.idleClipId) {
      this.transientClipTimer = window.setTimeout(() => {
        this.transientClipTimer = 0;
        if (this.disposed || !this.player) return;
        this.player.play(this.idleClipId);
        this.activeClip = this.idleClipId;
        this.emitRuntimeInfo();
      }, holdMs);
    }
  }

  private onCanvasPointerDown = (e: PointerEvent): void => {
    if (!this.player || e.button !== 0) return;
    const bounds = this.canvas?.getBoundingClientRect();
    const x = this.mountOptions?.portrait2D?.flipX && bounds ? bounds.left + bounds.right - e.clientX : e.clientX;
    const hit = this.player.hitTest(x, e.clientY);
    if (!hit) return;
    const custom = this.meta?.hit_clips?.[hit];
    const reactionClip =
      (custom && this.player.clips.includes(custom) ? custom : null)
      || this.player.clips.find((c) => c.toLowerCase().includes("nod"))
      || this.player.clips.find((c) => c.toLowerCase().includes("shake"))
      || null;
    if (reactionClip) {
      this.playTransientClip(reactionClip, 1500);
      this.emitRuntimeInfo();
    }
  };

  onStateEvent(evt: AvatarStateEventData): void {
    if (this.fallback) {
      this.fallback.onStateEvent(evt);
      return;
    }
    if (!this.player) return;

    if (this.speaking && evt.state !== "speaking") this.releaseMouthAt = performance.now() + 320;
    this.speaking = evt.state === "speaking";
    this.suppressBlink = Boolean(evt.blink_suppress);
    this.updateBehaviors();
    const previousGaze = this.activeGazeOverride;
    this.activeGazeOverride = evt.state === "thinking" ? "thinking_away" : evt.gaze_target || "user";
    if (this.typing && this.lookAtCursor) {
      // A reply can start while the next message is already being typed.
      this.targetGazeY = resolveGazeTarget(0, 0, true, "user", this.gazeStrength).y;
    } else if (evt.state === "thinking") {
      const gaze = resolveGazeTarget(0, 0, false, "thinking_away", this.gazeStrength);
      this.targetGazeX = gaze.x;
      this.targetGazeY = gaze.y;
    } else if (evt.gaze_target && evt.gaze_target !== "user") {
      const gaze = resolveGazeTarget(0, 0, false, evt.gaze_target, this.gazeStrength);
      this.targetGazeX = gaze.x;
      this.targetGazeY = gaze.y;
    } else if (previousGaze !== "user") {
      this.targetGazeX = this.targetGazeY = 0;
    }

    const reaction = resolveEmotionReaction(
      evt,
      this.player.expressions,
      this.player.clips,
      this.meta?.emotion_map,
    );
    if (reaction.expression !== undefined) {
      this.player.expression(reaction.expression);
      this.activeExpression = reaction.expression;
    }
    if (reaction.clip !== undefined) {
      if (reaction.clip === null || reaction.clip === this.idleClipId) {
        this.clearTransientClipTimer();
        if (reaction.clip !== this.activeClip) this.player.play(reaction.clip);
        this.activeClip = reaction.clip;
      } else {
        this.playTransientClip(reaction.clip, 1700);
      }
    }
    for (const id of Object.keys(this.customParams)) {
      if (!(id in reaction.params)) {
        const value = this.parameterDefaults.get(id);
        if (value !== undefined) this.player.setParameter(id, value);
      }
    }
    this.customParams = {
      ...(this.meta?.default_params || {}),
      ...reaction.params,
    };
    this.emitRuntimeInfo();
  }

  onAudioTick(rms: number, peak: number, freqBins?: Uint8Array, sampleRate = 48000): void {
    if (this.fallback || !this.player) return;
    const now = performance.now();
    const dt = (now - this.lastAudioTickMs) / 1000;
    this.lastAudioTickMs = now;
    if (this.meta?.speech_spectrum) {
      this.lipLevel = stepSpeechLevel(this.lipLevel, rms, peak, this.lipsyncGain, dt);
      this.speechTarget = speechShape(freqBins, sampleRate, rms);
      // The queue emits an explicit zero without FFT data on stop or abort.
      // Begin release on the next frame instead of waiting for a lost tick.
      if (!freqBins && rms === 0 && peak === 0) this.lastAudioTickMs = 0;
    } else {
      this.lipLevel = stepLipSyncLevel(this.lipLevel, rms, peak, this.lipsyncGain);
    }
  }

  updatePortraitConfig(cfg: Portrait2DConfig): void {
    if (this.mountOptions) {
      this.mountOptions = { ...this.mountOptions, portrait2D: cfg };
    }
    if (this.fallback) {
      this.fallback.updatePortraitConfig?.(cfg);
      return;
    }
    this.applyCanvasLayout(cfg);
  }

  updateTuning(
    next: AvatarTuningSettings,
    _appearance?: "light" | "dark",
    modelUrl?: string,
    modelName?: string,
  ): void {
    this.applySettings(next);
    if (modelUrl && modelUrl !== this.lastModelUrl) {
      this.lastModelUrl = modelUrl;
      void this.loadRig(modelUrl, modelName || this.loadedName);
    }
  }

  setPointer(nx: number, ny: number, typingFocused: boolean): void {
    if (!this.lookAtCursor || this.fallback || !this.player) return;
    this.lastPointerMoveMs = performance.now();
    this.typing = typingFocused;
    const gaze = resolveGazeTarget(this.mountOptions?.portrait2D?.flipX ? -nx : nx, ny,
      typingFocused, this.activeGazeOverride, this.gazeStrength);
    this.targetGazeX = gaze.x;
    this.targetGazeY = gaze.y;
  }

  setTyping(typing: boolean): void {
    this.typing = typing;
    if (!this.lookAtCursor || this.fallback || !this.player) return;
    if (typing) {
      this.lastPointerMoveMs = performance.now();
      const gaze = resolveGazeTarget(0, -0.35, true, "user", this.gazeStrength);
      this.targetGazeX = gaze.x;
      this.targetGazeY = gaze.y;
    }
  }

  triggerAction(action: StageAction): void {
    if (this.fallback || !this.player) return;
    const { clip, expression } = resolveActionReaction(
      action,
      this.player.expressions,
      this.player.clips,
    );
    if (expression) {
      this.player.expression(expression);
      this.activeExpression = expression;
    }
    if (clip) {
      this.playTransientClip(clip, 1600);
    }
    this.emitRuntimeInfo();
  }

  resetPose(): void {
    if (this.fallback || !this.player) return;
    this.clearTransientClipTimer();
    this.targetGazeX = 0;
    this.targetGazeY = 0;
    this.lastPointerMoveMs = 0;
    this.activeGazeOverride = "user";
    this.typing = false;
    for (const range of this.player.parameterRanges()) this.player.setParameter(range.id, range.default);
    for (const group of this.poseGroups) {
      const desired = this.meta?.default_pose_groups?.[group.name];
      this.applyPose(group.name, desired && group.entries.includes(desired) ? desired : group.entries[0]);
    }
    this.activeView = this.meta?.default_view ?? this.meta?.views?.[0]?.name;
    this.updateView();
    this.customParams = { ...(this.meta?.default_params || {}) };
    this.player.expression(null);
    this.activeExpression = null;
    this.player.resetSimulation();
    this.player.play(this.idleClipId);
    this.activeClip = this.idleClipId;
    this.emitRuntimeInfo();
  }

  setLive2DExpression(exprId: string | null): void {
    if (!this.player) return;
    this.player.expression(exprId);
    this.activeExpression = exprId;
    this.emitRuntimeInfo();
  }

  setLive2DClip(clipId: string | null): void {
    if (!this.player) return;
    if (clipId !== null && !this.player.clips.includes(clipId)) return;
    this.clearTransientClipTimer();
    if (clipId) {
      for (const [name, entry] of Object.entries(this.meta?.clip_poses?.[clipId] ?? {})) this.applyPose(name, entry);
    }
    this.player.play(clipId);
    this.activeClip = clipId;
    this.emitRuntimeInfo();
  }

  private applyPose(group: string, entry: string): void {
    if (!this.player) return;
    const i = this.poseGroups.findIndex((g) => g.name === group);
    const j = this.poseGroups[i]?.entries.indexOf(entry) ?? -1;
    if (i < 0 || j < 0 || !this.player.showPose(i, j)) return;
    this.activePoses[group] = entry;
  }

  setLive2DPose(group: string, entry: string): void {
    this.applyPose(group, entry);
    this.emitRuntimeInfo();
  }

  private updateView = (): void => {
    if (!this.player || !this.canvas?.parentElement) return;
    const view = this.meta?.views?.find((v) => v.name === this.activeView);
    this.canvas.parentElement.classList.toggle("is-close", !!view && view.box[3] < 0.5);
    // Render up to 20% past each side of the camera without enlarging its subject.
    this.canvas.style.width = view ? `${Math.min(1.4, 1 / view.box[2]) * 100}%` : "100%";
    this.player.view = live2DViewTransform(view, this.canvas.clientWidth, this.canvas.clientHeight,
      this.player.width, this.player.height, this.canvas.parentElement.clientWidth);
  };

  setLive2DView(name: string): void {
    if (!this.player || !this.meta?.views?.some((v) => v.name === name)) return;
    this.activeView = name;
    this.updateView();
    this.emitRuntimeInfo();
  }

  setLive2DAdvanced(enabled: boolean): void {
    if (!this.player) return;
    this.advancedEnabled = Boolean(enabled && this.player.advancedFeatures);
    this.player.setAdvanced(this.advancedEnabled ? this.player.advancedFeatures : 0);
    this.emitRuntimeInfo();
  }

  dispose(): void {
    this.disposed = true;
    this.loadEpoch += 1;
    this.clearTransientClipTimer();
    document.removeEventListener("visibilitychange", this.onVisibilityChange);
    this.stopLoop();
    this.disposePlayer();
    this.fallback?.dispose();
    this.fallback = null;
    if (this.container) {
      this.container.replaceChildren();
    }
    this.container = null;
    this.mountOptions = null;
  }
}
