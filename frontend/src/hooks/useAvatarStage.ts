import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "preact/hooks";
import { effect, signal } from "@preact/signals";
import { reportStageView } from "./useMobileRemoteMode";
import { createAvatarAdapter, type AvatarAdapter, type AvatarStageStatus, type ListeningState } from "../avatar/AvatarAdapter";
import { LIVE2D_WEB_ADAPTER } from "../avatar/Live2DStageAdapter";
import { UNITY_STAGE_ADAPTER, UnityStageAdapter } from "../avatar/UnityStageAdapter";
import { api } from "../services/api";
import { songBuffering, songPaused } from "../services/singingControls";
import {
  activeCharacterSignal, avatarAdaptersSignal, captureCharacterContext, characterGeneration,
  configSignal, patchCurrentConfig, refreshAvatars, statusNoticeSignal, switchingCharacterSignal, syncStageOutfitInStore,
} from "../state/appStore";
import { packAssetUrl, previewImageUrl } from "../services/apiAssets";
import {
  DEFAULT_AVATAR_TUNING,
  pickUnityEngineTuning,
  resolveOutfitTuning,
  syncUnityCanvasOffsetVars,
  type AvatarManifestItem,
  type AvatarStateEventData,
  type AvatarTuningSettings,
  type Live2DRuntimeInfo,
  type OutfitOverrideTuning,
} from "../types/avatar";
import type { PortraitPlacement, ThemeSettings } from "../types/config";

export interface UseAvatarStageParams {
  characterName?: string;
  characterId?: string;
  showCutoutLayer: boolean;
  avatarAdapterId: string;
  avatarManifestId?: string;
  avatarManifests: AvatarManifestItem[];
  studioCutoutUrl: string;
  themeSettings?: ThemeSettings;
  appearanceMode: "light" | "dark";
  remoteCompressedStream?: boolean;
  remoteStreamMode?: "webp" | "qoi";
  onStreamQualityChange?: (mode: "webp" | "qoi") => void;
}

export const stageListeningState = signal<ListeningState>("idle");
const TYPING_GAZE_MS = 4000;

// The existing status prop reaches both settings surfaces, including the
// drawer, without exposing the adapter or relying on global canvas selectors.
export interface StageViewStatus extends AvatarStageStatus {
  desiredMode?: string;
  preparingMode?: string;
  activeMode?: string;
  manifestLoading?: boolean;
  outfitFailed?: boolean;
  previewPlacement?: (patch?: PortraitPlacement) => void;
  previewOutfit?: (id: string, patch: Partial<OutfitOverrideTuning>) => void;
  savePlacement?: (patch: Partial<ThemeSettings>) => Promise<void>;
}

interface PerformanceSnapshot {
  cue?: AvatarStateEventData;
  waiting: boolean;
  listening: ListeningState;
  playback?: Parameters<NonNullable<AvatarAdapter["onPlaybackClock"]>>;
  audio?: Parameters<AvatarAdapter["onAudioTick"]>;
  paused: boolean;
}

function capturePerformance(adapter: AvatarAdapter, snapshot: PerformanceSnapshot, current: () => boolean) {
  // The audio queue and singing service both address the current adapter
  // directly. Ignore their final stop calls on a previously detached sink.
  const state = adapter.onStateEvent.bind(adapter);
  const waiting = adapter.onAwaitingReply?.bind(adapter);
  const playback = adapter.onPlaybackClock?.bind(adapter);
  const audio = adapter.onAudioTick.bind(adapter);
  adapter.onStateEvent = cue => {
    if (!current()) return;
    snapshot.cue = cue;
    snapshot.waiting = false;
    state(cue);
  };
  adapter.onAwaitingReply = value => {
    if (!current()) return;
    const wasWaiting = snapshot.waiting;
    snapshot.waiting = value;
    if (!value && (snapshot.cue?.state === "thinking" || snapshot.cue?.state === "preparing_voice")) {
      snapshot.cue = undefined;
    }
    if (waiting) waiting(value);
    else if (!snapshot.playback && (value || wasWaiting)) state({
      state: value ? "thinking" : "idle", turn_id: 0, seg_idx: 0, emotion: "neutral",
      gaze_target: value ? "thinking_away" : "user", motion_cue: "idle_breath",
      blink_suppress: false, mouth_form: 0,
    });
  };
  adapter.onPlaybackClock = (...args) => {
    if (!current()) return;
    snapshot.playback = args[0] ? args : undefined;
    if (!args[0]) {
      snapshot.audio = undefined;
      if (snapshot.cue?.state === "speaking") snapshot.cue = undefined;
    } else snapshot.waiting = false;
    playback?.(...args);
  };
  adapter.onAudioTick = (...args) => {
    if (!current()) return;
    snapshot.audio = args[0] || args[1] ? args : undefined;
    audio(...args);
  };
  return () => {
    if (snapshot.waiting) adapter.onAwaitingReply?.(true);
    else if (snapshot.cue && !snapshot.paused) state(snapshot.cue);
    if (snapshot.playback && !snapshot.paused) {
      playback?.(...snapshot.playback);
      if (snapshot.audio) audio(...snapshot.audio);
    }
  };
}

const IDLE_STATUS: AvatarStageStatus = {
  loading: false,
  loadedName: "",
  fps: 0,
  motionName: null,
  error: "",
};

export function useNarrowViewport(maxWidth: number) {
  const query = useMemo(() => window.matchMedia?.(`(max-width: ${maxWidth}px)`), [maxWidth]);
  const [matches, setMatches] = useState(!!query?.matches);
  useEffect(() => {
    const update = () => setMatches(!!query?.matches);
    query?.addEventListener("change", update);
    update();
    return () => query?.removeEventListener("change", update);
  }, [query]);
  return matches;
}

export function useAvatarStage(params: UseAvatarStageParams) {
  const {
    characterName,
    characterId,
    showCutoutLayer,
    avatarAdapterId: configuredMode,
    avatarManifestId,
    avatarManifests,
    studioCutoutUrl,
    themeSettings,
    appearanceMode,
    remoteCompressedStream,
    remoteStreamMode,
    onStreamQualityChange,
  } = params;

  const generation = characterGeneration.value;
  const [choice, setChoice] = useState<{ mode: string; generation: number } | null>(null);
  const lastChoice = useRef(0);
  const desiredMode = choice?.generation === generation ? choice.mode : configuredMode;
  const avatarAdapterId = desiredMode;
  const snapshot = useMemo<PerformanceSnapshot>(() => ({
    waiting: false, listening: stageListeningState.peek(), paused: false,
  }), [characterId, generation]);
  const stageContainerRef = useRef<HTMLDivElement>(null);
  const avatarAdapterRef = useRef<AvatarAdapter | null>(null);
  const [reportedStatus, setStageStatus] = useState<AvatarStageStatus>(IDLE_STATUS);
  const [live2dInfo, setLive2dInfo] = useState<Live2DRuntimeInfo | null>(null);

  const tuning = useMemo<AvatarTuningSettings>(
    () => ({ ...DEFAULT_AVATAR_TUNING, ...(themeSettings?.avatar_settings || {}) }),
    [themeSettings?.avatar_settings]
  );

  const stageManifests = useMemo(
    () =>
      avatarManifests.filter(
        (m) =>
          m.adapter_id === UNITY_STAGE_ADAPTER &&
          m.available
      ),
    [avatarManifests]
  );

  const live2dManifests = useMemo(
    () =>
      avatarManifests.filter(
        (m) =>
          m.adapter_id === LIVE2D_WEB_ADAPTER &&
          m.available
      ),
    [avatarManifests]
  );

  const rememberedId = (avatarAdapterId === UNITY_STAGE_ADAPTER
    ? themeSettings?.unity_manifest_id : themeSettings?.live2d_manifest_id) || avatarManifestId;
  const selectedManifest = useMemo(() => {
    const matching = avatarAdapterId === LIVE2D_WEB_ADAPTER
      ? live2dManifests
      : stageManifests.filter((m) => m.adapter_id === avatarAdapterId);
    return (
      matching.find((m) => m.id === rememberedId)
      || (avatarAdapterId === UNITY_STAGE_ADAPTER
        ? matching.find((m) => m.id === activeCharacterSignal.value?.default_stage_outfit_id)
        : undefined)
      || matching.find((m) => m.recommended)
      || matching[0]
      || null
    );
  }, [avatarAdapterId, rememberedId, stageManifests, live2dManifests, characterId]);

  const effectiveAdapterId =
    avatarAdapterId === UNITY_STAGE_ADAPTER && stageManifests.length > 0
      ? UNITY_STAGE_ADAPTER
      : avatarAdapterId === LIVE2D_WEB_ADAPTER && live2dManifests.length > 0
      ? LIVE2D_WEB_ADAPTER
      : "portrait_2d";

  // The workspace reset publishes empty lists before the new character's catalog.
  // Count subsequent catalog deliveries (even empty ones) only for this workspace.
  const catalogReceived = useMemo(() => signal(false), [characterId, generation]);
  useLayoutEffect(() => {
    if (!characterId) return;
    let initial = true;
    const stop = avatarAdaptersSignal.subscribe(() => {
      if (!initial && !switchingCharacterSignal.peek() && generation === characterGeneration.peek()
          && characterId === activeCharacterSignal.peek()?.id) catalogReceived.value = true;
    });
    initial = false;
    return stop;
  }, [characterId, generation, catalogReceived]);
  const manifestLoading = !!characterId && effectiveAdapterId !== desiredMode && !avatarManifests.length
    && !avatarAdaptersSignal.value.length && !catalogReceived.value;
  const stageStatus = reportedStatus.desiredAdapterId === desiredMode && !manifestLoading
    ? reportedStatus : { ...IDLE_STATUS, desiredAdapterId: desiredMode, loading: showCutoutLayer,
        actualAdapterId: manifestLoading ? "portrait_2d" : undefined };

  const live2dModel = selectedManifest && effectiveAdapterId === LIVE2D_WEB_ADAPTER
    ? themeSettings?.live2d_models?.[selectedManifest.id] : undefined;
  const placement = effectiveAdapterId === LIVE2D_WEB_ADAPTER ? live2dModel : themeSettings;
  const compact = useNarrowViewport(900);
  const portraitUrl = packAssetUrl(themeSettings?.portrait_2d_url || studioCutoutUrl, characterId);
  const portrait2D = useMemo(
    () => ({
      portraitUrl: compact ? previewImageUrl(portraitUrl, 1152) : portraitUrl,
      scaleVh: Number(placement?.cutout_scale ?? 70),
      opacity: Number(placement?.cutout_opacity ?? 1),
      offsetXPct: Number(placement?.portrait_2d_x_pct ?? 0),
      offsetYPct: Number(placement?.portrait_2d_y_pct ?? 0),
      flipX: Boolean(placement?.portrait_2d_flip),
    }),
    [portraitUrl, compact, placement?.cutout_scale,
      placement?.cutout_opacity, placement?.portrait_2d_x_pct, placement?.portrait_2d_y_pct, placement?.portrait_2d_flip]
  );

  const outfitTuning = useMemo<OutfitOverrideTuning>(
    () => resolveOutfitTuning(selectedManifest),
    [selectedManifest]
  );

  const unityEngineSettings = useMemo<AvatarTuningSettings>(
    () => ({ ...DEFAULT_AVATAR_TUNING, ...pickUnityEngineTuning(tuning) }),
    [tuning]
  );

  useEffect(() => {
    const container = stageContainerRef.current;
    if (!showCutoutLayer || !container) {
      avatarAdapterRef.current?.dispose();
      avatarAdapterRef.current = null;
      setStageStatus(IDLE_STATUS);
      setLive2dInfo(null);
      return;
    }
    setStageStatus(IDLE_STATUS);
    setLive2dInfo(null);
    const adapter = createAvatarAdapter(effectiveAdapterId);
    const missingModel = !manifestLoading && effectiveAdapterId !== avatarAdapterId;
    const retryLoad = () => {
      if (avatarAdapterRef.current !== adapter) return;
      if (missingModel) void refreshAvatars();
      else adapter.retryLoad?.();
    };
    avatarAdapterRef.current = adapter;
    const replay = capturePerformance(adapter, snapshot, () => avatarAdapterRef.current === adapter);
    const stopPause = effect(() => {
      snapshot.paused = songPaused.value || songBuffering.value;
    });
    adapter.mount(container, {
      stageQualityPreset: themeSettings?.stage_quality_preset,
      characterName,
      defaultEmotion: activeCharacterSignal.value?.default_emotion,
      portraitUrl: portrait2D.portraitUrl,
      portrait2D,
      manifestId: selectedManifest?.id || avatarManifestId,
      modelUrl: selectedManifest?.model_url,
      modelName: selectedManifest?.name,
      appearanceMode,
      avatarSettings: effectiveAdapterId === UNITY_STAGE_ADAPTER ? unityEngineSettings : tuning,
      motions: selectedManifest?.motions,
      showStatusBadge: false,
      remoteCompressedStream,
      remoteStreamMode,
      onStreamQualityChange,
      live2dMeta: selectedManifest?.live2d_meta,
      live2dModel,
      onLive2DInfo: (info) => {
        if (avatarAdapterRef.current !== adapter) return;
        setLive2dInfo(info);
      },
      onStatusChange: (st) => {
        if (avatarAdapterRef.current !== adapter) return;
        const fallbackReason = missingModel ? "暂无可用的舞台模型" : st.fallbackReason ?? adapter.fallbackReason;
        const status: AvatarStageStatus = {
          ...st, desiredAdapterId: avatarAdapterId, loading: manifestLoading || st.loading,
          actualAdapterId: st.actualAdapterId ?? adapter.actualAdapterId ?? adapter.id,
          fallbackReason,
          retryLoad: st.retryLoad ?? (missingModel || (fallbackReason && adapter.retryLoad) ? retryLoad : undefined),
        };
        reportStageView(status);
        setStageStatus(status);
      },
    });
    if (effectiveAdapterId === UNITY_STAGE_ADAPTER) {
      adapter.setCanvasOffset?.(outfitTuning.offset_x_pct, outfitTuning.offset_y_pct);
    }
    const stopListening = effect(() => {
      snapshot.listening = stageListeningState.value;
      adapter.setListeningState?.(snapshot.listening);
    });
    replay();
    return () => {
      stopListening();
      stopPause();
      if (avatarAdapterRef.current === adapter) {
        avatarAdapterRef.current = null;
        reportStageView(IDLE_STATUS);
      }
      adapter.dispose();
    };
  }, [showCutoutLayer, avatarAdapterId, effectiveAdapterId, characterId, manifestLoading, snapshot,
    effectiveAdapterId === LIVE2D_WEB_ADAPTER ? selectedManifest?.id : undefined,
    effectiveAdapterId === LIVE2D_WEB_ADAPTER ? selectedManifest?.model_url : undefined]);

  useEffect(() => {
    const container = stageContainerRef.current;
    if (!container || !showCutoutLayer || effectiveAdapterId !== UNITY_STAGE_ADAPTER) return;
    // The static portrait's CSS variables must not rescale a calibrated Unity outfit.
    container.style.setProperty("--cutout-scale", `${themeSettings?.unity_cutout_scale ?? 70}vh`);
    container.style.setProperty("--cutout-opacity", String(themeSettings?.unity_cutout_opacity ?? 1));
    return () => {
      container.style.removeProperty("--cutout-scale");
      container.style.removeProperty("--cutout-opacity");
    };
  }, [showCutoutLayer, effectiveAdapterId, themeSettings?.unity_cutout_scale, themeSettings?.unity_cutout_opacity]);

  useEffect(() => {
    const adapter = avatarAdapterRef.current;
    if (!adapter || effectiveAdapterId !== UNITY_STAGE_ADAPTER || !remoteStreamMode) return;
    adapter.setStreamMode?.(remoteStreamMode);
  }, [effectiveAdapterId, remoteStreamMode]);

  useEffect(() => {
    const adapter = avatarAdapterRef.current;
    if (!adapter) return;
    if (effectiveAdapterId === UNITY_STAGE_ADAPTER) {
      adapter.updatePortraitConfig?.(portrait2D);
      adapter.setQualityPreset?.(themeSettings?.stage_quality_preset);
      adapter.updateTuning?.(
        unityEngineSettings,
        appearanceMode,
        selectedManifest?.model_url,
        selectedManifest?.name,
        selectedManifest?.id || avatarManifestId
      );
      adapter.setCanvasOffset?.(outfitTuning.offset_x_pct, outfitTuning.offset_y_pct);
    } else if (effectiveAdapterId === LIVE2D_WEB_ADAPTER) {
      adapter.updatePortraitConfig?.(portrait2D);
      adapter.updateTuning?.(
        tuning,
        appearanceMode,
        selectedManifest?.model_url,
        selectedManifest?.name,
        selectedManifest?.id || avatarManifestId
      );
    } else {
      adapter.updatePortraitConfig?.(portrait2D);
    }
  }, [
    effectiveAdapterId,
    themeSettings?.stage_quality_preset,
    tuning,
    unityEngineSettings,
    outfitTuning.offset_x_pct,
    outfitTuning.offset_y_pct,
    appearanceMode,
    selectedManifest?.model_url,
    selectedManifest?.name,
    selectedManifest?.id,
    avatarManifestId,
    portrait2D,
  ]);

  useEffect(() => {
    if (
      !showCutoutLayer ||
      effectiveAdapterId !== UNITY_STAGE_ADAPTER ||
      selectedManifest?.source !== "user" ||
      Boolean(selectedManifest?.thumb_url) ||
      stageStatus.loading ||
      Boolean(stageStatus.error)
    ) {
      return;
    }
    const timer = window.setTimeout(() => {
      void refreshAvatars();
    }, 1100);
    return () => window.clearTimeout(timer);
  }, [
    showCutoutLayer,
    effectiveAdapterId,
    selectedManifest?.id,
    selectedManifest?.source,
    selectedManifest?.thumb_url,
    stageStatus.loading,
    stageStatus.error,
  ]);

  useEffect(() => {
    if (!showCutoutLayer || (effectiveAdapterId !== UNITY_STAGE_ADAPTER && effectiveAdapterId !== LIVE2D_WEB_ADAPTER)) return;
    const live = effectiveAdapterId === LIVE2D_WEB_ADAPTER;
    const activeOffsetX = live ? portrait2D.offsetXPct : outfitTuning.offset_x_pct;
    let typingTimer = 0;
    let moveFrame = 0;
    let x = 0, y = 0, width = 1, height = 1, anchor = .5, inputX = .5;
    const container = stageContainerRef.current;
    let canvas: HTMLCanvasElement | null = null;
    let dirty = true;
    const invalidate = () => { dirty = true; };
    const resize = typeof ResizeObserver !== "undefined" ? new ResizeObserver(invalidate) : null;
    if (container) resize?.observe(container);
    const attachCanvas = () => {
      const next = container?.querySelector("canvas") ?? null;
      if (canvas === next) return;
      if (canvas) resize?.unobserve(canvas);
      canvas = next;
      if (canvas) resize?.observe(canvas);
      invalidate();
    };
    // Live2D installs/replaces its canvas asynchronously, including on retry.
    let layout: MutationObserver | undefined;
    if (container && typeof MutationObserver !== "undefined") {
      const attributes = { attributes: true, attributeFilter: ["style", "class", "data-layout",
        "data-desktop-mode", "data-stage-mode", "data-portrait-3d", "hidden", "open", "aria-expanded"] };
      // A sibling can move the entire stage without resizing it. Observe its box
      // and visibility, but avoid subscribing to changes inside the chat history.
      const watchSibling = (node: Node) => {
        if (!(node instanceof HTMLElement) || node.contains(container)) return;
        layout?.observe(node, attributes);
        resize?.observe(node);
      };
      layout = new MutationObserver(records => {
        for (const record of records) {
          if (record.type !== "childList") continue;
          if (container.contains(record.target)) attachCanvas();
          else {
            record.addedNodes.forEach(watchSibling);
            record.removedNodes.forEach(node => { if (node instanceof HTMLElement) resize?.unobserve(node); });
          }
        }
        invalidate();
      });
      layout.observe(container, { ...attributes, childList: true, subtree: true });
      for (let parent = container.parentElement; parent; parent = parent.parentElement) {
        layout.observe(parent, { ...attributes, childList: true });
        for (const sibling of parent.children) watchSibling(sibling);
      }
    }
    attachCanvas();
    // Transforms and margin transitions can move the anchor on every frame
    // without producing a ResizeObserver entry. Only measure while input arrives.
    const transitions = new Set<Animation>();
    const trackTransition = (event: TransitionEvent) => {
      const target = event.target;
      if (!container || !(target instanceof Element)
          || !(container.contains(target) || target.parentElement?.contains(container))) return;
      for (const animation of target.getAnimations?.() ?? []) {
        if (!("transitionProperty" in animation) || transitions.has(animation)) continue;
        transitions.add(animation);
        const finish = () => { transitions.delete(animation); invalidate(); };
        void animation.finished.then(finish, finish);
      }
      invalidate();
    };
    const measure = () => {
      if (!dirty && !transitions.size) return;
      dirty = false;
      width = Math.max(1, window.innerWidth);
      height = Math.max(1, window.innerHeight);
      const rect = canvas?.getBoundingClientRect();
      anchor = rect && rect.width > 0 ? (rect.left + rect.width / 2) / width : .5 + activeOffsetX / 100;
      if (live && typingTimer) {
        const input = document.activeElement?.getBoundingClientRect();
        if (input) inputX = (input.left + input.width / 2) / width;
      }
    };
    const gaze = (px: number, py: number, typing: boolean) => {
      const nx = Math.max(-1, Math.min(1, ((live && typing ? inputX : px) - anchor) * 2.2));
      avatarAdapterRef.current?.setPointer?.(nx, py, typing);
    };
    const forwardMove = () => {
      moveFrame = 0;
      if (document.hidden) return;
      measure();
      gaze(x / width, Math.max(-1, Math.min(1, (0.36 - y / height) * 2.2)), typingTimer !== 0);
    };
    const onMove = (e: PointerEvent) => {
      x = e.clientX;
      y = e.clientY;
      if (!moveFrame) moveFrame = window.requestAnimationFrame(forwardMove);
    };
    const cancelMove = () => {
      if (moveFrame) window.cancelAnimationFrame(moveFrame);
      moveFrame = 0;
    };
    const resetGaze = (event?: Event) => {
      cancelMove();
      if (!typingTimer) return;
      window.clearTimeout(typingTimer);
      typingTimer = 0;
      const adapter = avatarAdapterRef.current;
      adapter?.setTyping?.(false);
      if (event?.type !== "blur" && !document.hidden && document.hasFocus()) adapter?.setPointer?.(0, 0, false);
    };
    const onInput = (event: Event) => {
      const input = document.activeElement;
      if (event.target !== input || !(input instanceof HTMLTextAreaElement) || input.id !== "chat-composer-input") return;
      if (!input.value.trim()) return resetGaze();
      window.clearTimeout(typingTimer);
      typingTimer = window.setTimeout(resetGaze, TYPING_GAZE_MS);
      cancelMove();
      invalidate();
      measure();
      gaze(0.5, -0.35, true);
    };
    window.addEventListener("resize", invalidate);
    window.addEventListener("scroll", invalidate, true);
    window.addEventListener("transitionrun", trackTransition, true);
    window.addEventListener("transitionend", invalidate, true);
    window.addEventListener("transitioncancel", invalidate, true);
    window.addEventListener("pointermove", onMove, { passive: true });
    window.addEventListener("input", onInput);
    window.addEventListener("focusin", onInput);
    window.addEventListener("focusout", resetGaze);
    window.addEventListener("pointerleave", cancelMove);
    window.addEventListener("blur", resetGaze);
    document.addEventListener("visibilitychange", resetGaze);
    return () => {
      window.clearTimeout(typingTimer);
      cancelMove();
      resize?.disconnect();
      layout?.disconnect();
      window.removeEventListener("resize", invalidate);
      window.removeEventListener("scroll", invalidate, true);
      window.removeEventListener("transitionrun", trackTransition, true);
      window.removeEventListener("transitionend", invalidate, true);
      window.removeEventListener("transitioncancel", invalidate, true);
      window.removeEventListener("pointermove", onMove);
      window.removeEventListener("input", onInput);
      window.removeEventListener("focusin", onInput);
      window.removeEventListener("focusout", resetGaze);
      window.removeEventListener("pointerleave", cancelMove);
      window.removeEventListener("blur", resetGaze);
      document.removeEventListener("visibilitychange", resetGaze);
    };
  }, [showCutoutLayer, effectiveAdapterId, characterId, selectedManifest?.id,
    outfitTuning.offset_x_pct, portrait2D.offsetXPct]);

  const switchMode = useCallback(async (mode: string, manifestId?: string) => {
    const current = captureCharacterContext();
    if (!current()) return;
    const revision = ++lastChoice.current;
    setChoice({ mode, generation });
    // api.patchConfig serializes writes. Ignore stale responses even when
    // both clicks preceded the next render.
    const latest = () => current() && revision === lastChoice.current;
    try {
      await patchCurrentConfig({ theme_settings: {
        show_studio_cutout: true, avatar_adapter_id: mode,
        ...(manifestId ? { avatar_manifest_id: manifestId } : {}),
      } }, latest);
    } catch {
      if (latest()) statusNoticeSignal.value = "形象切换未能保存，请重试。";
    } finally {
      if (latest()) setChoice(null);
    }
  }, [generation]);

  const switchTo3D = useCallback(async () => {
    const cfg = configSignal.value;
    if (!cfg || stageManifests.length === 0) return;
    const saved = stageManifests.find((m) => m.id === (cfg.theme_settings.unity_manifest_id || cfg.theme_settings.avatar_manifest_id));
    const pick =
      saved
      || stageManifests.find((m) => m.id === activeCharacterSignal.value?.default_stage_outfit_id)
      || stageManifests.find((m) => m.recommended)
      || stageManifests[0];
    await switchMode(pick.adapter_id, pick.id);
  }, [stageManifests, switchMode]);

  const switchTo2D = useCallback(async () => {
    if (configSignal.value) await switchMode("portrait_2d");
  }, [switchMode]);

  const switchToLive2D = useCallback(async () => {
    const cfg = configSignal.value;
    if (!cfg || live2dManifests.length === 0) return;
    const saved = live2dManifests.find((m) => m.id === (cfg.theme_settings.live2d_manifest_id || cfg.theme_settings.avatar_manifest_id));
    const pick =
      saved
      || live2dManifests.find((m) => m.recommended)
      || live2dManifests[0];
    await switchMode(LIVE2D_WEB_ADAPTER, pick.id);
  }, [live2dManifests, switchMode]);

  const switchModel = useCallback(async (manifestId: string) => {
    const cfg = configSignal.value;
    const choices = effectiveAdapterId === LIVE2D_WEB_ADAPTER ? live2dManifests : stageManifests;
    const pick = choices.find((m) => m.id === manifestId);
    if (!cfg || !pick) return;
    await patchCurrentConfig({
      theme_settings: {
        show_studio_cutout: true,
        avatar_adapter_id: pick.adapter_id,
        avatar_manifest_id: manifestId,
      },
    });
  }, [effectiveAdapterId, stageManifests, live2dManifests]);

  const patchOutfitOverrides = useCallback(
    async (outfitId: string, patch: Partial<OutfitOverrideTuning>) => {
      const current = captureCharacterContext();
      if (!current()) return;
      const res = await api.patchOutfitOverrides(outfitId, patch, activeCharacterSignal.peek()?.id);
      if (!current()) return;
      syncStageOutfitInStore(res.outfit);
      const resolved = resolveOutfitTuning(res.outfit);
      if (effectiveAdapterId === UNITY_STAGE_ADAPTER) {
        if (avatarAdapterRef.current?.setCanvasOffset) {
          avatarAdapterRef.current.setCanvasOffset(resolved.offset_x_pct, resolved.offset_y_pct);
        } else {
          syncUnityCanvasOffsetVars(resolved.offset_x_pct, resolved.offset_y_pct);
        }
      }
      return res.outfit;
    },
    [effectiveAdapterId],
  );

  const setCameraPreset = useCallback(
    async (preset: AvatarTuningSettings["camera_preset"]) => {
      if (effectiveAdapterId === UNITY_STAGE_ADAPTER && selectedManifest) {
        await patchOutfitOverrides(selectedManifest.id, { camera_preset: preset });
        return;
      }
      const cfg = configSignal.value;
      if (!cfg) return;
      await patchCurrentConfig({
        theme_settings: { avatar_settings: { ...tuning, camera_preset: preset } },
      });
    },
    [effectiveAdapterId, selectedManifest, patchOutfitOverrides, tuning]
  );

  const setPhysicsMode = useCallback(
    async (mode: OutfitOverrideTuning["physics_mode"]) => {
      if (effectiveAdapterId === UNITY_STAGE_ADAPTER && selectedManifest) {
        await patchOutfitOverrides(selectedManifest.id, { physics_mode: mode });
        return;
      }
      const cfg = configSignal.value;
      if (!cfg) return;
      await patchCurrentConfig({
        theme_settings: { avatar_settings: { ...tuning, physics_mode: mode } },
      });
    },
    [effectiveAdapterId, selectedManifest, patchOutfitOverrides, tuning]
  );

  const cycleCameraPreset = useCallback(async () => {
    const order: Array<AvatarTuningSettings["camera_preset"]> = ["stream_bust", "bust", "full"];
    const activePreset = effectiveAdapterId === UNITY_STAGE_ADAPTER ? outfitTuning.camera_preset : tuning.camera_preset;
    const nextCam = order[(order.indexOf(activePreset) + 1) % order.length];
    await setCameraPreset(nextCam);
  }, [effectiveAdapterId, outfitTuning.camera_preset, tuning.camera_preset, setCameraPreset]);

  const resetAvatarPose = useCallback(() => {
    avatarAdapterRef.current?.resetPose?.();
  }, []);

  const previewFrame = useRef(0);
  const previewTarget = avatarAdapterRef.current;
  useEffect(() => () => {
    window.cancelAnimationFrame(previewFrame.current);
    previewFrame.current = 0;
  }, [effectiveAdapterId, selectedManifest?.id, characterId, showCutoutLayer]);
  const preview = (apply: (adapter: AvatarAdapter) => void) => {
    const adapter = avatarAdapterRef.current;
    if (!adapter || adapter !== previewTarget) return;
    window.cancelAnimationFrame(previewFrame.current);
    previewFrame.current = window.requestAnimationFrame(() => {
      previewFrame.current = 0;
      if (avatarAdapterRef.current === adapter) apply(adapter);
    });
  };
  const activeMode = stageStatus.actualAdapterId ?? (stageStatus.loading ? undefined : effectiveAdapterId);
  const view: StageViewStatus = {
    ...stageStatus, manifestLoading, desiredMode, activeMode,
    preparingMode: stageStatus.loading ? desiredMode : undefined,
    previewPlacement: (patch) => preview(adapter => {
      if (adapter.id === UNITY_STAGE_ADAPTER) return;
      adapter.updatePortraitConfig?.({
        ...portrait2D,
        scaleVh: patch?.cutout_scale ?? portrait2D.scaleVh,
        opacity: patch?.cutout_opacity ?? portrait2D.opacity,
        offsetXPct: patch?.portrait_2d_x_pct ?? portrait2D.offsetXPct,
        offsetYPct: patch?.portrait_2d_y_pct ?? portrait2D.offsetYPct,
        flipX: patch?.portrait_2d_flip ?? portrait2D.flipX,
      });
    }),
    previewOutfit: (id, patch) => preview(adapter => {
      if (!(adapter instanceof UnityStageAdapter) || selectedManifest?.id !== id) return;
      adapter.previewOutfit(id, patch);
    }),
    savePlacement: patch => patchCurrentConfig({theme_settings: patch}),
  };

  return {
    stageContainerRef,
    avatarAdapterRef,
    effectiveAdapterId,
    selectedManifest,
    stageManifests,
    live2dManifests,
    has3dModels: stageManifests.length > 0,
    hasLive2dModels: live2dManifests.length > 0,
    stageStatus: view,
    live2dInfo,
    tuning,
    outfitTuning,
    portrait2D,
    switchTo3D,
    switchToLive2D,
    switchTo2D,
    switchModel,
    patchOutfitOverrides,
    setCameraPreset,
    setPhysicsMode,
    cycleCameraPreset,
    resetAvatarPose,
  };
}
