import type { AvatarAdapter, AvatarMountOptions, AvatarStageStatus, ListeningState, Portrait2DConfig } from "./AvatarAdapter";
import { Portrait2DAdapter } from "./AvatarAdapter";
import { Live2DExpressionEngine } from "./live2dExpressionEngine";
import { P2LPlayer } from "./p2l/p2l.js";
import {
  clampUnit,
  decayLipSyncLevel,
  finiteParameters,
  finiteSpeechShape,
  interpolateSpeechShape,
  live2DViewTransform,
  REST_SHAPE,
  resolveActionReaction,
  resolveEmotionReaction,
  resolvePoseGroups,
  speechOverrides,
  speechShape,
  stepLipSyncLevel,
  stepSingingLevel,
  stepSpeechLevel,
} from "./live2dController";
import type {
  AvatarStateEventData,
  AvatarTuningSettings,
  Live2DManifestMeta,
  Live2DPoseGroup,
  Live2DRuntimeInfo,
  SongAudioFrame,
  SpeechPerformance,
  StageAction,
} from "../types/avatar";

export const LIVE2D_WEB_ADAPTER = "live2d_web";

const WASM_URL = "/live2d/p2l_runtime.wasm";
const BEHAVIOR_BREATH = 2;
const BEHAVIOR_LIP_SYNC = 8;
const TOUCH_DELAY_MS = 95;
const TOUCH_MAX_AGE_MS = 500;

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
  private activeUntil = 0;
  private listening: ListeningState = "idle";
  private covered = false;
  private overlayObserver?: MutationObserver;
  private fpsWindowStart = 0;
  private fpsFrames = 0;
  private currentFps = 0;

  private lipLevel = 0;
  private speech = REST_SHAPE;
  private speechTarget = REST_SHAPE;
  private speaking = false;
  private releaseMouthAt = 0;
  private textMouthUntil = 0;
  private engine = new Live2DExpressionEngine();
  private songMode?: "sing_full" | "sing_soft";
  private manualExpression = false;
  private playerModelUrl = "";
  private winkUntil = 0;
  private pendingTouch?: { at: number; clip: string };
  private preparedReaction?: ReturnType<typeof resolveEmotionReaction>;
  private loading = false;
  fallbackReason?: string;

  get actualAdapterId(): string {
    return this.fallback?.id ?? (this.player ? this.id : "");
  }

  retryLoad = (): void => {
    if (this.disposed || this.loading || !this.fallback || !this.lastModelUrl) return;
    void this.loadRig(this.lastModelUrl, this.loadedName);
  };
  private parameterDefaults = new Map<string, number>();
  private poseGroups: Live2DPoseGroup[] = [];
  private activeView?: string;
  private resizeObserver: ResizeObserver | null = null;
  private lastAudioTickMs = 0;
  private songClip: string | null = null;
  private songAudio?: SpeechPerformance["songAudio"];
  private latestState?: AvatarStateEventData;
  private lipsyncGain = 1.15;
  private lookAtCursor = true;
  private pauseOnHidden = true;
  private gazeStrength = 1.0;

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
    this.mountOptions = { ...options };
    this.meta = options.live2dMeta;
    this.loadedName = options.modelName || options.characterName || "动态 2D";
    this.applySettings(options.avatarSettings);

    document.addEventListener("visibilitychange", this.onVisibilityChange);
    if (typeof MutationObserver !== "undefined") {
      // Non-modal quick controls can stay open during active performance.
      const overlay = 'dialog[open],[aria-modal="true"]';
      const refresh = () => { this.covered = !!document.querySelector(overlay); };
      refresh();
      this.overlayObserver = new MutationObserver(records => {
        for (const record of records) {
          if (record.type === "attributes" || [...record.addedNodes, ...record.removedNodes].some(node =>
            node instanceof Element && (node.matches(overlay) || node.querySelector(overlay)))) {
            refresh();
            break;
          }
        }
      });
      this.overlayObserver.observe(document.documentElement, {
        childList: true, subtree: true, attributes: true, attributeFilter: ["open", "aria-modal"],
      });
    }
    this.motionPreference?.addEventListener?.("change", this.onMotionPreferenceChange);

    this.lastModelUrl = options.modelUrl ?? "";
    if (!options.modelUrl) {
      this.activateFallback("未找到可用的动态 2D 模型");
      return;
    }

    void this.loadRig(options.modelUrl, this.loadedName);
  }

  private applySettings(settings?: Partial<AvatarTuningSettings>): void {
    if (!settings) return;
    if (typeof settings.lipsync_gain === "number" && Number.isFinite(settings.lipsync_gain)) this.lipsyncGain = settings.lipsync_gain;
    if (typeof settings.look_at_cursor === "boolean") this.lookAtCursor = settings.look_at_cursor;
    if (typeof settings.pause_on_hidden === "boolean") this.pauseOnHidden = settings.pause_on_hidden;
    if (typeof settings.gaze_strength === "number" && Number.isFinite(settings.gaze_strength)) this.gazeStrength = settings.gaze_strength;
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
      desiredAdapterId: this.id,
      actualAdapterId: this.actualAdapterId,
      fallbackReason: this.fallbackReason,
      retryLoad: this.fallback && this.lastModelUrl ? this.retryLoad : undefined,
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
    ++this.loadEpoch;
    this.loading = false;
    this.fallbackReason = reason;
    this.fallback?.dispose();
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
    if (this.latestState) fb.onStateEvent(this.latestState);
    this.emitRuntimeInfo();
  }

  private disposePlayer(): void {
    this.resizeObserver?.disconnect();
    this.resizeObserver = null;
    window.removeEventListener?.("resize", this.updateView);
    this.pendingTouch = undefined;
    this.preparedReaction = undefined;
    this.winkUntil = 0;
    if (this.canvas) {
      this.canvas.removeEventListener("webglcontextlost", this.onContextLost);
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
    this.loading = true;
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
      this.fallbackReason = undefined;
      this.stopLoop();
      this.disposePlayer();

      const frame = document.createElement("div");
      frame.className = "portrait-stage-frame live2d-stage-frame";

      const canvas = document.createElement("canvas");
      this.canvas = canvas;
      canvas.addEventListener("webglcontextlost", this.onContextLost);
      canvas.className = "live2d-stage-canvas";
      canvas.setAttribute("aria-label", `${name} 动态 2D 舞台`);
      frame.appendChild(canvas);

      this.container.replaceChildren(frame);
      this.applyCanvasLayout(this.mountOptions?.portrait2D);

      const player = await P2LPlayer.fromBytes(canvas, instance.exports, rigBytes, this.meta?.mipmaps === true);
      if (this.disposed || epoch !== this.loadEpoch) {
        player.dispose();
        return;
      }

      this.player = player;
      this.parameterDefaults = new Map(player.parameterRanges().map((r) => [r.id, r.default]));
      // Player teardown also runs on context loss. Keep the lock only for a compatible retry.
      const locked = this.manualExpression && this.playerModelUrl === modelUrl
        && this.activeExpression && player.expressions.includes(this.activeExpression)
        ? this.activeExpression : null;
      this.playerModelUrl = modelUrl;
      this.manualExpression = locked !== null;
      this.activeExpression = locked;
      if (locked) player.expression(locked);
      this.activeClip = null;
      this.activePoses = {};
      const saved = this.mountOptions?.live2dModel;
      this.activeView = this.meta?.views?.find(view => view.name === saved?.view)?.name
        ?? this.meta?.default_view ?? this.meta?.views?.[0]?.name;
      if (typeof ResizeObserver !== "undefined") {
        this.resizeObserver = new ResizeObserver(this.updateView);
        this.resizeObserver.observe(frame);
      } else {
        window.addEventListener("resize", this.updateView);
      }
      this.updateView();
      this.customParams = finiteParameters(this.meta?.default_params);
      this.resetMouth();
      this.speaking = false;
      // Apply optional default pose groups from manifest (e.g. modular outfit layers).
      this.poseGroups = resolvePoseGroups(player.poseGroups(), this.meta?.pose_groups);
      for (const [i, group] of this.poseGroups.entries()) {
        const desired = this.meta?.default_pose_groups?.[group.name];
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

      this.syncMotionPreference();
      // The idle clip can set its own poses. Restore explicit user choices last.
      for (const [group, entry] of Object.entries(saved?.poses ?? {})) this.applyPose(group, entry);
      this.loading = false;
      canvas.addEventListener("pointerdown", this.onCanvasPointerDown);
      if (this.latestState) this.applyStateEvent(this.latestState);
      this.startLoop();
      this.emitStatus({ loading: false, loadedName: name, fps: 0, motionName: this.activeClip, error: "" });
      this.emitRuntimeInfo();
    } catch (err) {
      if (this.disposed || epoch !== this.loadEpoch) return;
      const message = err instanceof Error ? err.message : String(err);
      // Keep raw URLs, filesystem paths and shader logs out of the status chip.
      this.activateFallback(/WebGL/i.test(message) ? "浏览器不支持所需的 WebGL 功能"
        : /WASM|WebAssembly/i.test(message) ? "动态运行库加载失败"
        : /rig could not be loaded/i.test(message) ? "模型文件无法读取"
        : /^加载模型失败 \(\d+\)$/.test(message) ? message : "动态模型加载失败");
    }
  }

  private startLoop(): void {
    this.stopLoop();
    if (this.disposed || !this.player) return;
    if (this.pauseOnHidden && document.hidden) return;
    this.lastFrameMs = performance.now();
    this.fpsWindowStart = this.lastFrameMs;
    this.fpsFrames = 0;

    let nextDraw = 0;
    let interval = 0;
    let sampledAt = this.lastFrameMs;
    const tick = (now: number) => {
      this.rafId = 0;
      const player = this.player;
      if (this.disposed || !player || (document.hidden && this.pauseOnHidden)) return;
      try {
        // Audio runs on the media clock even on skipped GPU frames. Keep
        // both filters at native RAF cadence for all four mouth channels.
        const audioDt = clampUnit((now - sampledAt) / 1000, .001, .1);
        sampledAt = now;
        if (this.songAudio) {
          const frame = this.songAudio();
          if (frame) this.applySongFrame(frame, audioDt);
          else this.resetMouth();
        } else if (now - this.lastAudioTickMs > (this.songClip ? 150 : 35) && this.lipLevel > 0) {
          this.lipLevel = decayLipSyncLevel(this.lipLevel, audioDt);
          this.speechTarget = REST_SHAPE;
        }
        if (this.meta?.speech_spectrum && !this.textMouthUntil) {
          this.speech = interpolateSpeechShape(this.speech, this.speechTarget, audioDt);
        }
        const active = this.songClip || this.speaking || this.lipLevel > 0 || now < this.releaseMouthAt
          || this.listening !== "idle" || this.latestState && this.latestState.state !== "idle"
          || this.pendingTouch || this.winkUntil || now < this.activeUntil
          || this.activeClip && this.activeClip !== this.idleClipId;
        const step = 1000 / (active && !this.covered ? 60 : 30);
        if (step !== interval) {
          nextDraw = Math.min(nextDraw, this.lastFrameMs + step);
          interval = step;
        }
        if (now + .25 >= nextDraw) {
          // Accumulate fractional intervals (e.g. 144 Hz) without catch-up bursts.
          nextDraw = nextDraw && now - nextDraw < step ? nextDraw + step : now + step;
          const dt = clampUnit((now - this.lastFrameMs) / 1000, .001, .1);
          this.lastFrameMs = now;
          this.drawFrame(player, now, dt);
        } else if (this.songClip) {
          this.updateSpeech(player, now);
        }
        if (this.activeClip && this.activeClip !== this.idleClipId && player.clipFinished()) {
          this.playClip(this.idleClipId);
          this.emitRuntimeInfo();
        }
      } catch {
        if (player === this.player) this.activateFallback("动态 2D 渲染中断");
        return;
      }
      if (player === this.player && !this.disposed && !this.rafId) this.rafId = requestAnimationFrame(tick);
    };
    this.rafId = requestAnimationFrame(tick);
  }

  private drawFrame(player: P2LPlayer, now: number, dt: number): void {
    if (this.pendingTouch && now - this.pendingTouch.at >= TOUCH_DELAY_MS) {
      const { at, clip } = this.pendingTouch;
      this.pendingTouch = undefined;
      if (!document.hidden && !this.motionPreference?.matches && now - at <= TOUCH_MAX_AGE_MS) {
        this.playTransientClip(clip);
        this.emitRuntimeInfo();
      }
    }
    if (this.winkUntil && now >= this.winkUntil) {
      this.winkUntil = 0;
      player.expression(null);
      this.activeExpression = null;
      this.emitRuntimeInfo();
    }
    this.engine.apply(player, now, dt, this.lipLevel, this.songMode, this.gazeStrength,
      this.lookAtCursor, Boolean(this.motionPreference?.matches));
    for (const [paramId, val] of Object.entries(this.customParams)) {
      player.setParameter(paramId, val);
    }

    this.updateSpeech(player, now);
    player.update(dt);
    player.draw();

    this.fpsFrames += 1;
    const elapsed = now - this.fpsWindowStart;
    if (elapsed >= 1000) {
      this.currentFps = Math.round((this.fpsFrames * 1000) / elapsed);
      this.fpsFrames = 0;
      this.fpsWindowStart = now;
      if (!this.loading) this.emitStatus({ fps: this.currentFps });
    }
  }

  private stopLoop(): void {
    if (this.rafId) {
      cancelAnimationFrame(this.rafId);
      this.rafId = 0;
    }
  }

  private updateBehaviors(): void {
    const motion = this.motionPreference?.matches ? 0 : BEHAVIOR_BREATH;
    this.player?.behaviors(motion | BEHAVIOR_LIP_SYNC);
  }

  private syncMotionPreference(): void {
    if (!this.player) return;
    this.updateBehaviors();
    if (this.motionPreference?.matches) this.pendingTouch = undefined;
    this.idleClipId = this.motionPreference?.matches ? null
      : this.player.clips.find(c => c.toLowerCase().includes("idle")) ?? null;
    if (this.activeClip !== this.idleClipId) this.playClip(this.idleClipId);
  }

  private onMotionPreferenceChange = (): void => {
    this.syncMotionPreference();
    this.emitRuntimeInfo();
  };

  private onContextLost = (): void => {
    this.activateFallback("WebGL 连接中断");
  };

  private updateSpeech(player: P2LPlayer, now: number): void {
    if (this.textMouthUntil) {
      if (!this.songClip && now < this.textMouthUntil) {
        player.overrideParameter("ParamMouthOpenY", 0, 1);
        player.lipSync(0, false);
        return;
      }
      player.overrideParameter("ParamMouthOpenY", 0, 0);
      this.textMouthUntil = 0;
    }
    if (!this.meta?.speech_spectrum) {
      if (this.songClip) player.overrideParameter("ParamMouthOpenY", this.lipLevel, 1);
      player.lipSync(this.lipLevel, false);
      return;
    }
    const active = !!this.songClip || this.speaking || now < this.releaseMouthAt || this.lipLevel > 0;
    const mouth = speechOverrides(this.speech, this.lipLevel, this.customParams.ParamMouthForm ?? 0, active);
    player.overrideParameter("ParamMouthOpenY", mouth.opening, active ? 1 : 0);
    player.overrideParameter("ParamMouthForm", mouth.form, mouth.weight);
    player.overrideParameter("ParamPucker", this.speech.pucker, mouth.weight);
    player.overrideParameter("ParamTongue", this.speech.tongue, mouth.weight);
    player.lipSync(mouth.opening, false);
  }

  private onVisibilityChange = (): void => {
    this.pendingTouch = undefined;
    if (!this.player || this.disposed) return;
    if (this.pauseOnHidden && document.hidden) {
      this.stopLoop();
    } else if (!this.rafId) {
      this.startLoop();
    }
  };

  private playClip(clip: string | null): void {
    if (!this.player) return;
    if (clip) {
      for (const [group, entry] of Object.entries(this.meta?.clip_poses?.[clip] ?? {})) this.applyPose(group, entry);
    }
    this.player.play(clip);
    this.activeClip = clip;
  }

  private playTransientClip(clip: string): void {
    // Native clipFinished() follows the actual playhead, including hidden-tab pauses.
    if (clip !== this.activeClip) this.playClip(clip);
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
    if (!bounds || !bounds.width || !bounds.height) return;
    const now = performance.now();
    this.activeUntil = now + 1800;
    const strength = this.engine.touch(2 * (x - bounds.left) / bounds.width - 1,
      1 - 2 * (e.clientY - bounds.top) / bounds.height, now);
    if (reactionClip && strength > .56 && !this.motionPreference?.matches) {
      this.pendingTouch = { at: now, clip: reactionClip };
    }
  };

  onStateEvent(evt: AvatarStateEventData): void {
    if (this.disposed) return;
    const previous = this.latestState;
    this.latestState = evt;
    if (this.fallback) {
      this.fallback.onStateEvent(evt);
      return;
    }
    this.applyStateEvent(evt, previous);
  }

  // A rig replay must stay local. The stage hook records public events for the next adapter.
  private applyStateEvent(evt: AvatarStateEventData, previous?: AvatarStateEventData): void {
    if (!this.player) return;

    if (this.speaking && evt.state !== "speaking") this.releaseMouthAt = performance.now() + 320;
    const silent = evt.extras?.text_only_cue === true || evt.extras?.mouth_closed === true
      || evt.extras?.text_only === true || ("text_only_cue" in evt && evt.text_only_cue === true)
      || ("mouth_closed" in evt && evt.mouth_closed === true);
    this.speaking = evt.state === "speaking" && !silent;
    if (silent && !this.songClip) {
      this.resetMouth();
      this.textMouthUntil = performance.now() + 1400;
    } else if (!silent && this.textMouthUntil && ["idle", "speaking", "singing"].includes(evt.state)) {
      this.resetMouth();
    }
    this.engine.onStateEvent(evt, performance.now());
    const reaction = resolveEmotionReaction(
      evt,
      this.player.expressions,
      this.player.clips,
      this.meta?.emotion_map,
    );
    // Speech may arrive after a long synthesis delay, even after a short
    // preparation clip or wink has already run to completion.
    const prepared = evt.state === "speaking" && previous?.state === "preparing_voice"
      && previous.turn_id === evt.turn_id && previous.seg_idx === evt.seg_idx
      ? this.preparedReaction : undefined;
    this.preparedReaction = evt.state === "preparing_voice" ? reaction : undefined;
    if (!this.manualExpression && reaction.expression !== undefined && reaction.expression !== this.activeExpression
        && reaction.expression !== prepared?.expression) {
      this.player.expression(reaction.expression);
      this.activeExpression = reaction.expression;
      this.winkUntil = reaction.expression && /wink/i.test(reaction.expression)
        ? performance.now() + 2200 + Math.random() * 1300 : 0;
    }
    if (reaction.clip !== undefined && reaction.clip !== prepared?.clip && !this.motionPreference?.matches) {
      if (reaction.clip && reaction.clip !== this.idleClipId) this.playTransientClip(reaction.clip);
      else if (reaction.clip !== this.activeClip && (!reaction.clip || !this.activeClip)) this.playClip(reaction.clip);
    }
    for (const id of Object.keys(this.customParams)) {
      if (!(id in reaction.params)) {
        const value = this.parameterDefaults.get(id);
        if (value !== undefined && Number.isFinite(value)) this.player.setParameter(id, value);
      }
    }
    this.customParams = {
      ...finiteParameters(this.meta?.default_params),
      ...reaction.params,
    };
    this.emitRuntimeInfo();
  }

  private resetMouth(): void {
    if (this.textMouthUntil) this.player?.overrideParameter("ParamMouthOpenY", 0, 0);
    this.textMouthUntil = this.lipLevel = this.lastAudioTickMs = this.releaseMouthAt = 0;
    this.speech = this.speechTarget = REST_SHAPE;
  }

  onPlaybackClock(clip: string | null, _time: number, _rms: number, delivery?: SpeechPerformance): void {
    if (this.disposed) return;
    if (clip && this.textMouthUntil) this.resetMouth();
    const mode = delivery?.performance_mode;
    const isSong = !!delivery?.songAudio || mode === "sing_full" || mode === "sing_soft";
    const next = isSong ? clip : null;
    if (!clip) {
      this.speaking = false;
      if (this.latestState?.state === "speaking") {
        this.latestState = undefined;
        this.engine.endSpeech();
        this.resetMouth();
      }
    }
    if (this.songClip !== next) {
      this.resetMouth();
      if (!next) this.player?.overrideParameter("ParamMouthOpenY", 0, 0);
      this.songClip = next;
    }
    this.songMode = next && mode !== "speech" ? (mode === "sing_soft" ? mode : "sing_full") : undefined;
    this.songAudio = next ? delivery?.songAudio : undefined;
  }

  private applySongFrame({rms, peak, bins, rate, vocalLevel, vocalShape}: SongAudioFrame, dt: number): void {
    this.lipLevel = stepSingingLevel(this.lipLevel, rms, peak, this.lipsyncGain, dt, vocalLevel);
    if (!this.meta?.speech_spectrum) return;
    this.speechTarget = vocalLevel === undefined ? speechShape(bins, rate ?? 48000, rms)
      : Number.isFinite(vocalLevel) && vocalLevel > 0 && vocalShape
        ? finiteSpeechShape({ ...vocalShape, aperture: 1 }) : REST_SHAPE;
  }

  onAudioTick(rms: number, peak: number, freqBins?: Uint8Array, sampleRate = 48000): void {
    if (this.fallback || !this.player || this.songAudio) return;
    const now = performance.now();
    const dt = (now - this.lastAudioTickMs) / 1000;
    this.lastAudioTickMs = now;
    if (this.songClip) {
      this.applySongFrame({rms, peak, bins:freqBins, rate:sampleRate}, dt);
    } else if (this.meta?.speech_spectrum) {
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
    const paused = this.pauseOnHidden;
    this.applySettings(next);
    if (document.hidden && paused !== this.pauseOnHidden) this.onVisibilityChange();
    if (modelUrl && modelUrl !== this.lastModelUrl) {
      this.lastModelUrl = modelUrl;
      void this.loadRig(modelUrl, modelName || this.loadedName);
    }
  }

  setPointer(nx: number, ny: number, typingFocused: boolean): void {
    if (!this.lookAtCursor || this.fallback || !this.player) return;
    this.activeUntil = performance.now() + 2800;
    this.engine.setPointer(this.mountOptions?.portrait2D?.flipX ? -nx : nx, ny, typingFocused, performance.now());
  }

  setTyping(typing: boolean): void {
    if (typing) this.activeUntil = performance.now() + 1800;
    this.engine.setTyping(typing, performance.now());
  }

  setListeningState(state: ListeningState): void {
    this.listening = state;
    this.engine.setListeningState(state, performance.now());
  }

  triggerAction(action: StageAction): void {
    if (this.fallback || !this.player) return;
    this.activeUntil = performance.now() + 1800;
    const { clip, expression } = resolveActionReaction(
      action,
      this.player.expressions,
      this.player.clips,
    );
    if (expression && !this.manualExpression) {
      this.winkUntil = 0;
      this.player.expression(expression);
      this.activeExpression = expression;
    }
    if (clip) {
      this.playTransientClip(clip);
    }
    this.emitRuntimeInfo();
  }

  resetPose(): void {
    if (this.fallback || !this.player) return;
    this.pendingTouch = undefined;
    this.preparedReaction = undefined;
    this.engine = new Live2DExpressionEngine();
    this.engine.setListeningState(this.listening, performance.now());
    this.manualExpression = false;
    this.winkUntil = 0;
    for (const range of this.player.parameterRanges()) {
      if (Number.isFinite(range.default)) this.player.setParameter(range.id, range.default);
    }
    for (const group of this.poseGroups) {
      const desired = this.meta?.default_pose_groups?.[group.name];
      this.applyPose(group.name, desired && group.entries.includes(desired) ? desired : group.entries[0]);
    }
    this.activeView = this.meta?.default_view ?? this.meta?.views?.[0]?.name;
    if (this.mountOptions) this.mountOptions.live2dModel = {
      ...this.mountOptions.live2dModel, view: this.activeView, poses: { ...this.activePoses },
    };
    this.updateView();
    this.customParams = finiteParameters(this.meta?.default_params);
    this.player.expression(null);
    this.activeExpression = null;
    this.player.resetSimulation();
    this.playClip(this.idleClipId);
    this.emitRuntimeInfo();
  }

  setLive2DExpression(exprId: string | null): void {
    if (!this.player) return;
    this.activeUntil = performance.now() + 1800;
    this.manualExpression = exprId !== null;
    this.winkUntil = 0;
    this.player.expression(exprId);
    this.activeExpression = exprId;
    this.emitRuntimeInfo();
  }

  setLive2DClip(clipId: string | null): void {
    if (!this.player) return;
    if (clipId !== null && !this.player.clips.includes(clipId)) return;
    this.pendingTouch = undefined;
    this.playClip(clipId);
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
    if (this.mountOptions && this.activePoses[group] === entry) {
      const saved = this.mountOptions.live2dModel;
      // A clip may have temporarily changed other groups. Remember only this edit.
      this.mountOptions.live2dModel = { ...saved, poses: { ...saved?.poses, [group]: entry } };
    }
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
    if (this.mountOptions) this.mountOptions.live2dModel = { ...this.mountOptions.live2dModel, view: name };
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
    this.manualExpression = false;
    this.songClip = null;
    this.songAudio = undefined;
    this.latestState = undefined;
    this.resetMouth();
    this.speaking = false;
    this.loadEpoch += 1;
    this.loading = false;
    this.fallbackReason = undefined;
    this.songMode = undefined;
    this.engine = new Live2DExpressionEngine();
    this.overlayObserver?.disconnect();
    this.overlayObserver = undefined;
    this.activeUntil = 0;
    this.listening = "idle";
    this.covered = false;
    document.removeEventListener("visibilitychange", this.onVisibilityChange);
    this.motionPreference?.removeEventListener?.("change", this.onMotionPreferenceChange);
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
