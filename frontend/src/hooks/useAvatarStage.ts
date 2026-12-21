import { useCallback, useEffect, useMemo, useRef, useState } from "preact/hooks";
import { createAvatarAdapter, type AvatarAdapter, type AvatarStageStatus } from "../avatar/AvatarAdapter";
import { LIVE2D_WEB_ADAPTER } from "../avatar/Live2DStageAdapter";
import { UNITY_STAGE_ADAPTER } from "../avatar/UnityStageAdapter";
import { api } from "../services/api";
import { activeCharacterSignal, captureCharacterContext, configSignal, patchCurrentConfig, refreshAvatars, syncStageOutfitInStore } from "../state/appStore";
import { packAssetUrl, previewImageUrl } from "../services/apiAssets";
import {
  DEFAULT_AVATAR_TUNING,
  pickUnityEngineTuning,
  resolveOutfitTuning,
  syncUnityCanvasOffsetVars,
  type AvatarManifestItem,
  type AvatarTuningSettings,
  type Live2DRuntimeInfo,
  type OutfitOverrideTuning,
} from "../types/avatar";
import type { ThemeSettings } from "../types/config";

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
    avatarAdapterId,
    avatarManifestId,
    avatarManifests,
    studioCutoutUrl,
    themeSettings,
    appearanceMode,
    remoteCompressedStream,
    remoteStreamMode,
    onStreamQualityChange,
  } = params;

  const stageContainerRef = useRef<HTMLDivElement>(null);
  const avatarAdapterRef = useRef<AvatarAdapter | null>(null);
  const [stageStatus, setStageStatus] = useState<AvatarStageStatus>(IDLE_STATUS);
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
    avatarAdapterRef.current = adapter;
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
        setStageStatus((prev) => ({ ...prev, ...st }));
      },
    });
    if (effectiveAdapterId === UNITY_STAGE_ADAPTER) {
      adapter.setCanvasOffset?.(outfitTuning.offset_x_pct, outfitTuning.offset_y_pct);
    }
    return () => {
      if (avatarAdapterRef.current === adapter) avatarAdapterRef.current = null;
      adapter.dispose();
    };
  }, [showCutoutLayer, effectiveAdapterId, characterId,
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
    const activeOffsetX = effectiveAdapterId === UNITY_STAGE_ADAPTER
      ? outfitTuning.offset_x_pct
      : (effectiveAdapterId === LIVE2D_WEB_ADAPTER ? (portrait2D.offsetXPct || 0) : tuning.offset_x_pct);
    const live = effectiveAdapterId === LIVE2D_WEB_ADAPTER;
    const editing = () => {
      const node = document.activeElement as HTMLElement | null;
      if (!node) return false;
      if (!live) return node.tagName === "TEXTAREA" || node.tagName === "INPUT";
      return node.isContentEditable || node.matches('textarea, input:not([type]), input[type="text"], input[type="search"]');
    };
    const gaze = (x: number, y: number, typing: boolean) => {
      const w = Math.max(1, window.innerWidth);
      const canvasRect = stageContainerRef.current?.querySelector("canvas")?.getBoundingClientRect();
      const anchor = canvasRect && canvasRect.width > 0
        ? (canvasRect.left + canvasRect.width / 2) / w
        : 0.5 + activeOffsetX / 100;
      if (live && typing) {
        const input = document.activeElement?.getBoundingClientRect();
        if (input) x = (input.left + input.width / 2) / w;
      }
      const nx = Math.max(-1, Math.min(1, (x - anchor) * 2.2));
      avatarAdapterRef.current?.setPointer?.(nx, y, typing);
    };
    const onMove = (e: PointerEvent) => {
      const w = Math.max(1, window.innerWidth);
      const h = Math.max(1, window.innerHeight);
      const ny = Math.max(-1, Math.min(1, (0.36 - e.clientY / h) * 2.2));
      gaze(e.clientX / w, ny, editing());
    };
    const onFocusChange = () => {
      const typing = editing();
      if (live && typing) gaze(0.5, -0.35, true);
      else avatarAdapterRef.current?.setPointer?.(0, typing ? -0.35 : 0, typing);
    };
    window.addEventListener("pointermove", onMove, { passive: true });
    window.addEventListener("focusin", onFocusChange);
    window.addEventListener("focusout", onFocusChange);
    return () => {
      window.removeEventListener("pointermove", onMove);
      window.removeEventListener("focusin", onFocusChange);
      window.removeEventListener("focusout", onFocusChange);
    };
  }, [showCutoutLayer, effectiveAdapterId, outfitTuning.offset_x_pct, tuning.offset_x_pct, portrait2D.offsetXPct]);

  const switchTo3D = useCallback(async () => {
    const cfg = configSignal.value;
    if (!cfg || stageManifests.length === 0) return;
    const saved = stageManifests.find((m) => m.id === (cfg.theme_settings.unity_manifest_id || cfg.theme_settings.avatar_manifest_id));
    const pick =
      saved
      || stageManifests.find((m) => m.id === activeCharacterSignal.value?.default_stage_outfit_id)
      || stageManifests.find((m) => m.recommended)
      || stageManifests[0];
    await patchCurrentConfig({
      theme_settings: {
        show_studio_cutout: true,
        avatar_adapter_id: pick.adapter_id,
        avatar_manifest_id: pick.id,
      },
    });
  }, [stageManifests]);

  const switchTo2D = useCallback(async () => {
    const cfg = configSignal.value;
    if (!cfg) return;
    await patchCurrentConfig({
      theme_settings: {
        show_studio_cutout: true,
        avatar_adapter_id: "portrait_2d",
      },
    });
  }, []);

  const switchToLive2D = useCallback(async () => {
    const cfg = configSignal.value;
    if (!cfg || live2dManifests.length === 0) return;
    const saved = live2dManifests.find((m) => m.id === (cfg.theme_settings.live2d_manifest_id || cfg.theme_settings.avatar_manifest_id));
    const pick =
      saved
      || live2dManifests.find((m) => m.recommended)
      || live2dManifests[0];
    await patchCurrentConfig({
      theme_settings: {
        show_studio_cutout: true,
        avatar_adapter_id: LIVE2D_WEB_ADAPTER,
        avatar_manifest_id: pick.id,
      },
    });
  }, [live2dManifests]);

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

  return {
    stageContainerRef,
    avatarAdapterRef,
    effectiveAdapterId,
    selectedManifest,
    stageManifests,
    live2dManifests,
    has3dModels: stageManifests.length > 0,
    hasLive2dModels: live2dManifests.length > 0,
    stageStatus,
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
