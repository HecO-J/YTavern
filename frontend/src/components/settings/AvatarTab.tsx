import { currentScene, portraitOptions, portraitThemePatch, selectedWallpaper } from "../../utils/appearance";
import { uiError } from "../../utils/uiError";
import { useEffect, useLayoutEffect, useRef, useState } from "preact/hooks";
import {
  DEFAULT_AVATAR_TUNING,
  mergeStageOutfitIntoManifests,
  resolveOutfitTuning,
  sortUnityManifests,
  syncUnityCanvasOffsetVars,
  type AvatarAdapterDescriptor,
  type AvatarManifestItem,
  type AvatarMotionClip,
  type AvatarTuningSettings,
  type OutfitOverrideTuning,
  type StageOutfitItem,
} from "../../types/avatar";
import type { PortraitPlacement, ThemePack, ThemeSettings, ThemesManifest } from "../../types/config";
import type { StageViewStatus } from "../../hooks/useAvatarStage";
import { useDebouncedSettings } from "../../hooks/useDebouncedSave";
import { useImageSelection } from "../../hooks/useImageSelection";
import { api } from "../../services/api";
import { activeCharacterSignal, captureCharacterContext, removeStageOutfitInStore, syncStageOutfitInStore } from "../../state/appStore";
import { AppleSelect } from "../AppleSelect";
import { TermTip } from "../TermTip";
import { UiIcon } from "../UiIcon";
import { OutfitThumb } from "../OutfitThumb";
import { UNITY_STAGE_ADAPTER } from "../../avatar/UnityStageAdapter";
import { setWarudoTouchSfxEnabled, warudoTouchSfxEnabled } from "../../avatar/warudoTouchSfx";
import { ConfirmDeleteButton, type SettingsTabContextProps } from "./SettingsShared";

interface AvatarTabProps extends SettingsTabContextProps {
  page?: "avatar" | "stage";
  activePack?: ThemePack;
  themes: ThemesManifest | null;
  avatars: AvatarAdapterDescriptor[];
  avatarManifests: AvatarManifestItem[];
  stageStatus: StageViewStatus;
  onThemesUpdated: (th: ThemesManifest) => void;
  onRefreshAvatars?: () => Promise<void>;
  onPlayMotion: (m: AvatarMotionClip) => void;
  onStopMotion: () => void;
  onResetPose: () => void;
  onTriggerCue: (cueKey: string) => void;
}

type NumericTuningKey =
  | "offset_x_pct" | "offset_y_pct" | "zoom_scale" | "arm_relax_deg" | "outline_thickness" | "light_intensity"
  | "breath_amp" | "sway_amp" | "blink_rate" | "gaze_strength" | "lipsync_gain" | "prosody_nod_amp" | "gag_expr_intensity";

type OutfitSliderKey = "offset_x_pct" | "offset_y_pct" | "zoom_scale" | "light_intensity" | "physics_stiffness";

interface SliderSpec<K extends string = NumericTuningKey> {
  key: K;
  label: string;
  min: number;
  max: number;
  step: number;
  fmt: (v: number) => string;
}

const MAX_VRM_BYTES = 120 * 1024 * 1024;

const SERIES_FILTERS = [
  { id: "all", label: "全部" },
  { id: "planetarium", label: "天文馆" },
  { id: "classic", label: "经典" },
  { id: "daily_punk", label: "日常与朋克" },
  { id: "stage", label: "舞台" },
  { id: "custom", label: "自定义" },
] as const;

const UNITY_OUTFIT_SLIDERS: SliderSpec<OutfitSliderKey>[] = [
  { key: "offset_x_pct", label: "左右位置", min: -35, max: 35, step: 1, fmt: (v) => `${v > 0 ? "右" : v < 0 ? "左" : "中"} ${Math.abs(v)}%` },
  { key: "offset_y_pct", label: "上下位置", min: -25, max: 25, step: 1, fmt: (v) => `${v}%` },
  { key: "zoom_scale", label: "镜头远近", min: 0.65, max: 1.6, step: 0.05, fmt: (v) => `${v.toFixed(2)}x` },
  { key: "light_intensity", label: "灯光亮度", min: 0.5, max: 1.5, step: 0.05, fmt: (v) => `${Math.round(v * 100)}%` },
  { key: "physics_stiffness", label: "摆动硬度", min: 0.2, max: 2.0, step: 0.05, fmt: (v) => `${v.toFixed(2)}x` },
];

const UNITY_PHYSICS_OPTIONS: Array<{ id: OutfitOverrideTuning["physics_mode"]; label: string }> = [
  { id: "full", label: "完整" },
  { id: "lite", label: "轻量" },
  { id: "off", label: "关闭" },
];


function matchesSeriesFilter(item: AvatarManifestItem, filter: string): boolean {
  if (filter === "all") return true;
  const s = (item.series || "").toLowerCase();
  if (filter === "daily_punk") return s === "daily" || s === "punk";
  if (filter === "custom") return s === "custom" || item.source === "user";
  return s === filter;
}

function validateVrmFile(file: File): string | null {
  if (!/\.vrm$/i.test(file.name)) return "仅支持上传 .vrm 格式模型文件";
  if (file.size > MAX_VRM_BYTES) return "VRM 文件大小不能超过 120 MiB";
  return null;
}

export function AvatarTab(props: AvatarTabProps) {
  const portraitSelection = useImageSelection();
  const currentPack = captureCharacterContext();
  const {
    activePack, config, themes, avatars, avatarManifests, stageStatus, updateCfg, flashStatus,
    onThemesUpdated, onRefreshAvatars, onResetPose,
  } = props;
  const placementRevision = useRef(0);
  const placementDraft = useRef<PortraitPlacement>({});
  const [ts, updateTheme, flushTheme] = useDebouncedSettings(config.theme_settings, async patch => {
    const revision = placementRevision.current;
    try {
      await updateCfg({theme_settings: patch});
    } catch (err) {
      if (currentPack() && revision === placementRevision.current) {
        if (stageStatus.activeMode === "portrait_2d") stageStatus.previewPlacement?.();
        flashStatus(uiError("形象设置未能保存，已恢复原设置，请重试。", err));
      }
    } finally {
      if (revision === placementRevision.current) placementDraft.current = {};
    }
  }, 220);
  const preview2D = (patch: PortraitPlacement) => {
    ++placementRevision.current;
    placementDraft.current = { ...placementDraft.current, ...patch };
    if (stageStatus.activeMode === "portrait_2d") stageStatus.previewPlacement?.(placementDraft.current);
    updateTheme(patch);
  };
  const page = props.page ?? (ts.avatar_adapter_id === UNITY_STAGE_ADAPTER ? "stage" : "avatar");
  const [av, setAv] = useState<AvatarTuningSettings>({ ...DEFAULT_AVATAR_TUNING, ...(ts.avatar_settings || {}) });
  const [localManifests, setLocalManifests] = useState<AvatarManifestItem[]>(avatarManifests);
  const [optimisticManifestId, setOptimisticManifestId] = useState<string | null>(null);
  const [seriesFilter, setSeriesFilter] = useState<string>("all");
  const [uploading2D, setUploading2D] = useState(false);
  const [uploadingVrm, setUploadingVrm] = useState(false);
  const [dragActive, setDragActive] = useState(false);
  const [vrmError, setVrmError] = useState("");
  const [deletingOutfitId, setDeletingOutfitId] = useState("");
  const [resettingOutfit, setResettingOutfit] = useState(false);
  const pendingOutfitPatchRef = useRef<{
    outfitId: string;
    patch: Partial<OutfitOverrideTuning>;
    timer: number;
    submit: () => void;
  } | null>(null);
  const deletedOutfitIdsRef = useRef<Set<string>>(new Set());
  const mutationEpochRef = useRef(0);

  useEffect(() => {
    setAv({ ...DEFAULT_AVATAR_TUNING, ...(ts.avatar_settings || {}) });
  }, [ts.avatar_settings]);

  useEffect(() => {
    setLocalManifests(
      avatarManifests.filter(
        (m) => !(m.adapter_id === UNITY_STAGE_ADAPTER && deletedOutfitIdsRef.current.has(m.id)),
      ),
    );
  }, [avatarManifests]);

  useEffect(() => {
    setOptimisticManifestId(null);
  }, [ts.avatar_manifest_id]);

  const cancelPendingOutfitPatch = () => {
    const pending = pendingOutfitPatchRef.current;
    if (pending) {
      window.clearTimeout(pending.timer);
      pendingOutfitPatchRef.current = null;
    }
  };

  useLayoutEffect(() => () => {
    const pending = pendingOutfitPatchRef.current;
    cancelPendingOutfitPatch();
    pending?.submit();
  }, []);

  const mergeLatestTs = (patch: Partial<ThemeSettings>, themeId?: string) => {
    if (!currentPack()) return;
    if (patch.portrait_2d_url !== undefined || patch.avatar_adapter_id !== undefined || patch.show_studio_cutout !== undefined) portraitSelection.current++;
    if (themeId) {
      flushTheme();
      void updateCfg({theme_settings: patch, active_theme_id: themeId}).catch(err => flashStatus(uiError("形象设置未能保存。", err)));
    } else {
      updateTheme(patch, true);
    }
  };


  const patchAvImmediate = (patch: Partial<AvatarTuningSettings>) => {
    const next = { ...av, ...patch };
    setAv(next);
    mergeLatestTs({ avatar_settings: next });
  };


  const activeAdapterId = ts.avatar_adapter_id || "portrait_2d";
  const unityManifests = sortUnityManifests(
    localManifests.filter((m) => m.adapter_id === UNITY_STAGE_ADAPTER && m.available),
  );
  const unityReady = unityManifests.length > 0;
  const defaultUnityManifest = unityManifests.find((m) => m.id === activeCharacterSignal.value?.default_stage_outfit_id);
  const targetUnityId = optimisticManifestId || ts.unity_manifest_id || ts.avatar_manifest_id;
  const currentUnityManifest =
    unityManifests.find((m) => m.id === targetUnityId)
    || defaultUnityManifest
    || unityManifests.find((m) => m.recommended)
    || unityManifests[0];
  const currentUnityManifestId = currentUnityManifest?.id || "";
  const activeOutfitIdRef = useRef<string>(currentUnityManifestId);
  if (activeOutfitIdRef.current !== currentUnityManifestId) {
    activeOutfitIdRef.current = currentUnityManifestId;
    mutationEpochRef.current += 1;
  }

  const [outfitTuning, setOutfitTuning] = useState<OutfitOverrideTuning>(() =>
    resolveOutfitTuning(currentUnityManifest),
  );

  useEffect(() => {
    cancelPendingOutfitPatch();
    setOutfitTuning(resolveOutfitTuning(currentUnityManifest));
  }, [currentUnityManifest?.id]);

  useEffect(() => {
    setOutfitTuning(resolveOutfitTuning(currentUnityManifest));
  }, [currentUnityManifest?.tuning, currentUnityManifest?.default_tuning, currentUnityManifest?.has_override]);


  const portraitThemes = themes?.portrait_themes || [];
  const currentUrl = selectedWallpaper(ts.bg_image_url, activePack, themes, config.active_character_id);
  const mode = currentScene(ts);
  const visible = mode === "studio" || mode === "cutout";
  function visibilityPatch(show: boolean): Partial<ThemeSettings> {
    const wallpaper = mode === "studio" || mode === "wallpaper";
    return {bg_mode: wallpaper ? (show ? "studio" : "wallpaper") : (show ? "cutout" : "clean"), show_studio_cutout: show};
  }
  const isUnityActive = activeAdapterId === UNITY_STAGE_ADAPTER && unityReady;
  const isLive2DActive = activeAdapterId === "live2d_web" &&
    localManifests.some(m => m.adapter_id === "live2d_web" && m.available);
  const is2DActive = !isUnityActive && !isLive2DActive;

  const applyOutfitResponse = (outfit: StageOutfitItem, requestEpoch: number) => {
    if (!currentPack()) return;
    if (deletedOutfitIdsRef.current.has(outfit.id)) return;
    if (requestEpoch !== mutationEpochRef.current) return;
    setLocalManifests((prev) => mergeStageOutfitIntoManifests(prev, outfit));
    syncStageOutfitInStore(outfit);
    if (outfit.id === activeOutfitIdRef.current) {
      const resolved = resolveOutfitTuning(outfit);
      setOutfitTuning(resolved);
      syncUnityCanvasOffsetVars(resolved.offset_x_pct, resolved.offset_y_pct);
    }
  };

  const commitOutfitPatch = async (
    targetId: string,
    patch: Partial<OutfitOverrideTuning>,
    requestEpoch: number,
  ) => {
    if (!currentPack()) return;
    const res = await api.patchOutfitOverrides(targetId, patch, config.active_character_id);
    applyOutfitResponse(res.outfit, requestEpoch);
    return res.outfit;
  };

  const previewOutfit = (targetId: string, patch: Partial<OutfitOverrideTuning>, next: OutfitOverrideTuning) => {
    if (stageStatus.previewOutfit) stageStatus.previewOutfit(targetId, patch);
    else if ("offset_x_pct" in patch || "offset_y_pct" in patch) {
      syncUnityCanvasOffsetVars(next.offset_x_pct, next.offset_y_pct);
    }
  };

  const patchOutfitImmediate = async (patch: Partial<OutfitOverrideTuning>) => {
    if (!currentUnityManifest) return;
    const targetManifest = currentUnityManifest;
    const targetId = targetManifest.id;
    const pending = pendingOutfitPatchRef.current;
    if (pending?.outfitId === targetId) patch = { ...pending.patch, ...patch };
    cancelPendingOutfitPatch();
    const requestEpoch = ++mutationEpochRef.current;
    const next = { ...outfitTuning, ...patch };
    setOutfitTuning(next);
    previewOutfit(targetId, patch, next);
    try {
      await commitOutfitPatch(targetId, patch, requestEpoch);
    } catch (err) {
      if (currentPack() && requestEpoch === mutationEpochRef.current && targetId === activeOutfitIdRef.current) {
        const fallback = resolveOutfitTuning(targetManifest);
        setOutfitTuning(fallback);
        previewOutfit(targetId, fallback, fallback);
        flashStatus(uiError("保存服装参数失败，请重试。", err));
      }
    }
  };

  const patchOutfitDebounced = (patch: Partial<OutfitOverrideTuning>) => {
    if (!currentUnityManifest) return;
    const targetManifest = currentUnityManifest;
    const targetId = targetManifest.id;
    const prevPending = pendingOutfitPatchRef.current;
    if (prevPending) {
      window.clearTimeout(prevPending.timer);
    }
    const mergedPatch =
      prevPending && prevPending.outfitId === targetId
        ? { ...prevPending.patch, ...patch }
        : { ...patch };
    const next = { ...outfitTuning, ...mergedPatch };
    setOutfitTuning(next);
    previewOutfit(targetId, mergedPatch, next);
    const requestEpoch = ++mutationEpochRef.current;
    const submit = () => {
      if (requestEpoch !== mutationEpochRef.current || targetId !== activeOutfitIdRef.current) return;
      void commitOutfitPatch(targetId, mergedPatch, requestEpoch).catch((err) => {
        if (currentPack() && requestEpoch === mutationEpochRef.current && targetId === activeOutfitIdRef.current) {
          const fallback = resolveOutfitTuning(targetManifest);
          setOutfitTuning(fallback);
          previewOutfit(targetId, fallback, fallback);
          flashStatus(uiError("保存服装参数失败，已恢复原设置，请重试。", err));
        }
      });
    };
    const timer = window.setTimeout(() => {
      pendingOutfitPatchRef.current = null;
      submit();
    }, 220);
    pendingOutfitPatchRef.current = { outfitId: targetId, patch: mergedPatch, timer, submit };
  };

  const resetOutfitDefaults = async (targetManifest = currentUnityManifest) => {
    if (!targetManifest || resettingOutfit) return;
    cancelPendingOutfitPatch();
    const requestEpoch = ++mutationEpochRef.current;
    setResettingOutfit(true);
    try {
      const res = await api.resetOutfitOverrides(targetManifest.id, config.active_character_id);
      applyOutfitResponse(res.outfit, requestEpoch);
      flashStatus(`已重置「${targetManifest.name}」默认参数`);
    } catch (err) {
      flashStatus(uiError("重置失败，请重试。", err));
    } finally {
      setResettingOutfit(false);
    }
  };

  const handleVrmUpload = async (file: File | null | undefined) => {
    if (!file || uploadingVrm) return;
    const validationError = validateVrmFile(file);
    if (validationError) {
      setVrmError(validationError);
      flashStatus(validationError);
      return;
    }
    setVrmError("");
    setUploadingVrm(true);
    try {
      const res = await api.uploadStageVrm(file);
      if (!currentPack()) return;
      deletedOutfitIdsRef.current.delete(res.outfit.id);
      cancelPendingOutfitPatch();
      mutationEpochRef.current += 1;
      activeOutfitIdRef.current = res.outfit.id;
      setLocalManifests((prev) => mergeStageOutfitIntoManifests(prev, res.outfit));
      syncStageOutfitInStore(res.outfit);
      await onRefreshAvatars?.();
      if (!currentPack()) return;
      setSeriesFilter("all");
      setOptimisticManifestId(res.outfit.id);
      mergeLatestTs({
        avatar_adapter_id: UNITY_STAGE_ADAPTER,
        avatar_manifest_id: res.outfit.id,
        show_studio_cutout: true,
      });
      flashStatus(`已导入并穿戴「${res.outfit.name}」`);
    } catch (err) {
      const msg = uiError("导入失败，请检查 VRM 文件后重试。", err);
      setVrmError(msg);
      flashStatus(msg);
    } finally {
      setUploadingVrm(false);
    }
  };

  const handleDeleteUserOutfit = async (item: AvatarManifestItem) => {
    const characterId = config.active_character_id || activeCharacterSignal.peek()?.id;
    if (item.source !== "user" || deletingOutfitId || !currentPack()
      || (activeCharacterSignal.peek()?.id && activeCharacterSignal.peek()?.id !== characterId)) return;
    cancelPendingOutfitPatch();
    mutationEpochRef.current += 1;
    deletedOutfitIdsRef.current.add(item.id);
    setDeletingOutfitId(item.id);
    setVrmError("");
    try {
      // Compatible with the single-argument client while scoped deletes roll out.
      const remove: (id: string, packId?: string) => ReturnType<typeof api.deleteStageOutfit> = api.deleteStageOutfit;
      const res = await remove(item.id, characterId);
      if (!currentPack()) return;
      setLocalManifests((prev) =>
        prev.filter((m) => !(m.adapter_id === UNITY_STAGE_ADAPTER && m.id === item.id)),
      );
      removeStageOutfitInStore(item.id);
      if (currentUnityManifest?.id === item.id && res.active_outfit_id) {
        activeOutfitIdRef.current = res.active_outfit_id;
        setOptimisticManifestId(res.active_outfit_id);
        mergeLatestTs(isUnityActive ? {
          avatar_adapter_id: UNITY_STAGE_ADAPTER,
          avatar_manifest_id: res.active_outfit_id,
          show_studio_cutout: true,
        } : { unity_manifest_id: res.active_outfit_id });
      }
      await onRefreshAvatars?.();
      if (!currentPack()) return;
      flashStatus(`已删除自定义服装「${item.name}」`);
    } catch (err) {
      if (!currentPack()) return;
      deletedOutfitIdsRef.current.delete(item.id);
      const msg = uiError("删除失败，请重试。", err);
      setVrmError(msg);
      flashStatus(msg);
    } finally {
      setDeletingOutfitId("");
    }
  };

  const defaultPortrait = activeCharacterSignal.value?.cutout_image_url || themes?.shared?.cutout_url || "";
  const builtIn2D = portraitOptions(themes, defaultPortrait);
  const cur2DUrl = ts.portrait_2d_url || defaultPortrait;

  const resetAllAvatarSettings = () => {
    const reset3d = { ...DEFAULT_AVATAR_TUNING };
    setAv(reset3d);
    onResetPose();
    setOptimisticManifestId(null);
    mergeLatestTs({
      avatar_adapter_id: defaultUnityManifest ? UNITY_STAGE_ADAPTER : "portrait_2d",
      avatar_manifest_id: defaultUnityManifest?.id || "built_in_portrait_2d",
      unity_manifest_id: defaultUnityManifest?.id || "",
      unity_cutout_scale: 70,
      unity_cutout_opacity: 1,
      live2d_manifest_id: "",
      live2d_models: {},
      ...visibilityPatch(true),
      cutout_scale: 70,
      cutout_opacity: 1.0,
      portrait_2d_url: "",
      portrait_2d_x_pct: 0,
      portrait_2d_y_pct: 0,
      portrait_2d_flip: false,
      avatar_settings: reset3d,
    });
    if (defaultUnityManifest) {
      setSeriesFilter("all");
      activeOutfitIdRef.current = defaultUnityManifest.id;
      void resetOutfitDefaults(defaultUnityManifest);
    } else {
      flashStatus("已恢复默认形象");
    }
  };

  const resetAvatarButton = (
    <button type="button" onClick={resetAllAvatarSettings} disabled={resettingOutfit}
      title={defaultUnityManifest
        ? `恢复默认 3D 形象「${defaultUnityManifest.name}」及其参数，保留其他服装的设置`
        : "恢复默认 2D 立绘"}>
      重置全部形象设置
    </button>
  );

  const filteredUnityManifests = unityManifests.filter((m) => matchesSeriesFilter(m, seriesFilter));

  return (
    <>
      {page === "stage" && <section class="settings-group">
        <div class="setting-row-between">
          <h3 class="section-heading">3D 形象</h3>
          {resetAvatarButton}
        </div>
        <div class="bgm-row-actions">
          <button
            type="button"
            class={isUnityActive && visible ? "soft-btn" : "primary-btn"}
            aria-pressed={isUnityActive && visible}
            disabled={!unityReady}
            onClick={() => {
              const id = currentUnityManifest?.id;
              if (!id) return;
              mergeLatestTs({ avatar_adapter_id: UNITY_STAGE_ADAPTER, avatar_manifest_id: id, ...visibilityPatch(true) });
              flashStatus("已切换到 3D 舞台");
            }}
          >
            {isUnityActive && visible ? "正在使用 Unity 3D 舞台" : "使用 Unity 3D 舞台"}
          </button>
        </div>
        {!unityReady && (
          <p class="avatar-tab-hint">
            请先安装 3D 舞台和服装，也可以先用立绘聊天。
          </p>
        )}
      </section>}

      {page === "avatar" ? (
        <section class="settings-group">
          <div class="setting-row-between">
            <h3 class="section-heading">单张立绘</h3>
            <label class="file-btn">
              {uploading2D ? "上传中…" : "上传立绘"}
              <input
                type="file"
                accept="image/png,image/webp,image/jpeg"
                class="visually-hidden"
                disabled={uploading2D}
                onChange={async (e) => {
                  const file = e.currentTarget.files?.[0];
                  e.currentTarget.value = "";
                  if (!file) return;
                  setUploading2D(true);
                  const revision = ++portraitSelection.current;
                  try {
                    const res = await api.uploadPortrait(file, config.active_character_id);
                    if (!currentPack()) return;
                    onThemesUpdated(await api.getThemes());
                    if (portraitSelection.current === revision) mergeLatestTs({ ...(!is2DActive && {avatar_adapter_id: "portrait_2d"}), portrait_2d_url: res.url, show_studio_cutout: true });
                    flashStatus("自定义 2D 立绘已上传");
                  } catch (err) {
                    flashStatus(uiError("上传失败，请重试。", err));
                  } finally {
                    setUploading2D(false);
                  }
                }}
              />
            </label>
          </div>
          <label class="field-label">
            <span>单独选择立绘</span>
            <select value={cur2DUrl} disabled={!builtIn2D.length} onChange={e => {
              const url = e.currentTarget.value;
              mergeLatestTs({ ...(!is2DActive && {avatar_adapter_id: "portrait_2d"}), portrait_2d_url: url === defaultPortrait ? "" : url, show_studio_cutout: true });
            }}>
              {!builtIn2D.some(item => item.url === cur2DUrl) && <option value={cur2DUrl}>{cur2DUrl ? "当前立绘" : "请选择立绘"}</option>}
              {builtIn2D.map(item => <option key={item.id} value={item.url}>{item.label}</option>)}
            </select>
          </label>
          <div class="form-grid" style="margin-top:8px;">
            <label class="field-label">
              <span>立绘大小缩放 ({ts.cutout_scale ?? 70}%)</span>
              <input type="range" min="40" max="96" step="1" value={ts.cutout_scale ?? 70} onInput={(e) => preview2D({ cutout_scale: Number(e.currentTarget.value) })} />
            </label>
            <label class="field-label">
              <span>立绘不透明度 ({Math.round((ts.cutout_opacity ?? 1) * 100)}%)</span>
              <input type="range" min="0.2" max="1" step="0.05" value={ts.cutout_opacity ?? 1} onInput={(e) => preview2D({ cutout_opacity: Number(e.currentTarget.value) })} />
            </label>
            <label class="field-label">
              <span>水平位置偏移 ({ts.portrait_2d_x_pct ?? 0}%)</span>
              <input type="range" min="-35" max="35" step="1" value={ts.portrait_2d_x_pct ?? 0} onInput={(e) => preview2D({ portrait_2d_x_pct: Number(e.currentTarget.value) })} />
            </label>
            <label class="field-label">
              <span>垂直位置偏移 ({ts.portrait_2d_y_pct ?? 0}%)</span>
              <input type="range" min="-25" max="25" step="1" value={ts.portrait_2d_y_pct ?? 0} onInput={(e) => preview2D({ portrait_2d_y_pct: Number(e.currentTarget.value) })} />
            </label>
          </div>
          <div class="device-controls">
            <label class="live-switch">
              <span>显示立绘</span>
              <input
                type="checkbox"
                checked={is2DActive && visible}
                onChange={(e) => {
                  const next = e.currentTarget.checked;
                  mergeLatestTs({
                    ...(next && { avatar_adapter_id: "portrait_2d" }),
                    ...visibilityPatch(next),
                  });
                  flashStatus(next ? "已显示 2D 立绘" : "已隐藏立绘");
                }}
              />
            </label>
            {!is2DActive && visible && (
              <p class="avatar-tab-hint">开启后会切换为静态 2D 立绘。</p>
            )}
            <label class="live-switch">
              <span>左右翻转</span>
              <input
                type="checkbox"
                checked={Boolean(ts.portrait_2d_flip)}
                onChange={(e) => mergeLatestTs({ portrait_2d_flip: e.currentTarget.checked })}
              />
            </label>
          </div>
        </section>
      ) : (
        <>
          <section class="settings-group">
            <div class="setting-row-between">
              <h3 class="section-heading">3D 衣橱</h3>
              <span class="avatar-tab-hint">共 {unityManifests.length} 套服装</span>
            </div>

            <div class="avatar-series-pills" role="group" aria-label="服装系列筛选">
              {SERIES_FILTERS.map((f) => (
                <button
                  key={f.id}
                  type="button"
                  class={`avatar-series-pill ${seriesFilter === f.id ? "is-active" : ""}`}
                  aria-pressed={seriesFilter === f.id}
                  onClick={() => setSeriesFilter(f.id)}
                >
                  {f.label}
                </button>
              ))}
            </div>

            <div class="avatar-wardrobe-grid">
              {filteredUnityManifests.map((m) => {
                const isSelected = currentUnityManifest?.id === m.id;
                return (
                  <div
                    key={m.id}
                    data-outfit-id={m.id}
                    class={`avatar-wardrobe-card ${isSelected ? "is-active" : ""}`}
                  >
                    <button
                      type="button"
                      class="avatar-wardrobe-card-main"
                      aria-pressed={isSelected}
                      onClick={() => {
                        cancelPendingOutfitPatch();
                        mutationEpochRef.current += 1;
                        activeOutfitIdRef.current = m.id;
                        setOptimisticManifestId(m.id);
                        mergeLatestTs({
                          avatar_adapter_id: UNITY_STAGE_ADAPTER,
                          avatar_manifest_id: m.id,
                          show_studio_cutout: true,
                        });
                        flashStatus(`正在切换造型「${m.name}」…`);
                      }}
                    >
                      <OutfitThumb name={m.name} thumbUrl={m.thumb_url} />
                      <div class="avatar-wardrobe-card-meta">
                        <span class="avatar-wardrobe-card-title" title={m.name}>{m.name}</span>
                        <span class="avatar-wardrobe-card-tags">
                          {m.is_reference && m.recommended ? (
                            <span class="pill-badge is-blue">默认</span>
                          ) : m.is_reference ? (
                            <span class="pill-badge">参考服装</span>
                          ) : m.recommended ? (
                            <span class="pill-badge is-blue">推荐</span>
                          ) : m.source === "user" ? (
                            <span class="pill-badge">自传</span>
                          ) : null}
                          {m.has_override && <span class="avatar-wardrobe-edited-tag">已调</span>}
                        </span>
                      </div>
                    </button>
                    {m.source === "user" && (
                      <div class="avatar-wardrobe-card-actions">
                        <ConfirmDeleteButton
                          label="删除"
                          disabled={deletingOutfitId === m.id}
                          onConfirm={() => handleDeleteUserOutfit(m)}
                        />
                      </div>
                    )}
                  </div>
                );
              })}
              {filteredUnityManifests.length === 0 && (
                <p class="avatar-tab-hint">这组还没有服装。可选“全部”或导入模型。</p>
              )}
            </div>

            <div
              class={`avatar-vrm-dropzone ${dragActive ? "is-dragover" : ""} ${uploadingVrm ? "is-disabled" : ""}`}
              onDragOver={(e) => {
                e.preventDefault();
                if (!uploadingVrm) setDragActive(true);
              }}
              onDragLeave={() => setDragActive(false)}
              onDrop={(e) => {
                e.preventDefault();
                setDragActive(false);
                if (!uploadingVrm) void handleVrmUpload(e.dataTransfer?.files?.[0]);
              }}
            >
              <div class="avatar-vrm-drop-info">
                <strong>导入 <TermTip id="vrm_format" /> 服装</strong>
                <span>将 VRM 0.x 或 1.0 文件拖到这里，最大 120 MiB。</span>
              </div>
              <label class="avatar-vrm-upload-btn">
                <span>{uploadingVrm ? "正在导入…" : "选择文件"}</span>
                <input
                  type="file"
                  accept=".vrm"
                  disabled={uploadingVrm}
                  class="visually-hidden"
                  onChange={(e) => {
                    const file = e.currentTarget.files?.[0];
                    e.currentTarget.value = "";
                    void handleVrmUpload(file);
                  }}
                />
              </label>
            </div>
            {vrmError && <div class="badge-warn" role="alert">{vrmError}</div>}
          </section>

          <section class="settings-group">
            <div class="setting-row-between">
              <div class="avatar-outfit-heading">
                <h3 class="section-heading">
                  服装设置{currentUnityManifest ? ` · ${currentUnityManifest.name}` : ""}
                </h3>
                {currentUnityManifest?.has_override && <span class="pill-badge is-blue">已自定义</span>}
              </div>
              <button
                type="button"
                class="soft-btn"
                disabled={!currentUnityManifest || resettingOutfit}
                onClick={() => void resetOutfitDefaults()}
              >
                恢复服装默认
              </button>
            </div>

            <div class="form-grid">
              <label class="field-label">
                <span>镜头</span>
                <AppleSelect
                  ariaLabel="镜头"
                  value={outfitTuning.camera_preset}
                  options={[
                    { value: "stream_bust", label: "直播近景" },
                    { value: "bust", label: "半身" },
                    { value: "full", label: "全身" },
                  ]}
                  onChange={(v) => void patchOutfitImmediate({ camera_preset: v as OutfitOverrideTuning["camera_preset"] })}
                />
              </label>
              <div class="field-label">
                <span>衣摆和头发</span>
                <div class="avatar-physics-segmented" role="group" aria-label="衣摆和头发">
                  {UNITY_PHYSICS_OPTIONS.map((opt) => (
                    <button
                      key={opt.id}
                      type="button"
                      class={outfitTuning.physics_mode === opt.id ? "primary-btn" : ""}
                      aria-pressed={outfitTuning.physics_mode === opt.id}
                      onClick={() => void patchOutfitImmediate({ physics_mode: opt.id })}
                    >
                      {opt.label}
                    </button>
                  ))}
                </div>
              </div>
            </div>

            <div class="form-grid">
              {UNITY_OUTFIT_SLIDERS.map((s) => (
                <label key={s.key} class="field-label">
                  <span>
                    {s.key === "physics_stiffness" ? <TermTip id="physics_stiffness" /> : s.label} ({s.fmt(outfitTuning[s.key])})
                  </span>
                  <input
                    type="range"
                    min={s.min}
                    max={s.max}
                    step={s.step}
                    value={outfitTuning[s.key]}
                    onInput={(e) => patchOutfitDebounced({ [s.key]: Number(e.currentTarget.value) })}
                  />
                </label>
              ))}
            </div>
          </section>

          {avatars.length > 0 && (
            <section class="settings-group">
              <h3 class="section-heading">形象服务状态</h3>
              {avatars.map((adapter) => (
                <div key={adapter.id} class="model-row">
                  <div>
                    <strong>{adapter.name}</strong>
                    {adapter.notes && <p class="panel-note">{adapter.notes}</p>}
                  </div>
                  <span class={`pill-badge ${adapter.ready ? "is-ok" : ""}`}>{adapter.ready ? "已就绪" : "未启用"}</span>
                </div>
              ))}
            </section>
          )}
          <section class="settings-group">
            <div class="setting-row-between">
              <h3 class="section-heading">舞台与互动</h3>
              <a href="?stage=character" target="_blank" rel="noopener">只看透明角色</a>
            </div>
            <p class="avatar-tab-hint">
              {stageStatus.outfitFailed ? stageStatus.error : stageStatus.error ? "舞台连接失败，请查看日志。" : (stageStatus.loading ? "正在连接 Unity 舞台。" :
                stageStatus.fps ? `每秒 ${stageStatus.fps} 帧。` : isUnityActive ? "舞台已就绪。" : "启用 3D 形象后可连接舞台。")}
            </p>
            <div class="form-grid">
              <label class="field-label">
                <span>舞台画质</span>
                <AppleSelect
                  ariaLabel="舞台画质"
                  value={ts.stage_quality_auto ? "auto" : ts.stage_quality_preset || "hd60"}
                  options={[{value: "auto", label: "按设备自动选择"}, {value: "hd60", label: "智能高清 60 帧"},
                    {value: "eco30", label: "省电模式 30 帧"}, {value: "uhd2k", label: "超清 2K"}]}
                  onChange={v => mergeLatestTs(v === "auto" ? {stage_quality_auto: true}
                    : {stage_quality_auto: false, stage_quality_preset: v as ThemeSettings["stage_quality_preset"]})}
                />
                {ts.stage_quality_auto && <span class="avatar-tab-hint">
                  根据启动时的显存选择，当前上限为 {ts.stage_quality_preset === "eco30" ? "720p · 30 帧"
                    : ts.stage_quality_preset === "uhd2k" ? "1440p · 60 帧" : "1080p · 60 帧"}。
                </span>}
              </label>
            </div>
            <div class="avatar-engine-checks">
              <label>
                <input type="checkbox" checked={av.pause_on_hidden} onChange={(e) => patchAvImmediate({ pause_on_hidden: e.currentTarget.checked })} />
                隐藏时暂停
              </label>
              <label>
                <input type="checkbox" checked={av.look_at_cursor} onChange={(e) => patchAvImmediate({ look_at_cursor: e.currentTarget.checked })} />
                看向鼠标
              </label>
              <label>
                <input
                  type="checkbox"
                  aria-label="互动轻音效"
                  checked={warudoTouchSfxEnabled.value}
                  onChange={(e) => setWarudoTouchSfxEnabled(e.currentTarget.checked)}
                />
                互动轻音效
              </label>
            </div>
          </section>
        </>
      )}
      {page === "avatar" && portraitThemes.length > 0 && <details class="settings-group portrait-sets">
        <summary>
          <span class="section-heading">立绘套装</span>
          <span class="avatar-tab-hint">同时更换立绘、壁纸和界面配色</span>
        </summary>
        <div class="portrait-set-actions">
          <button type="button" onClick={() => mergeLatestTs(portraitThemePatch(null, activePack))}>恢复默认套装</button>
        </div>
        <div class="wallpaper-gallery portrait-theme-gallery" role="group" aria-label="选择立绘套装">
          {portraitThemes.map(item => {
            const selected = mode === "studio" && ts.avatar_adapter_id === "portrait_2d" && ts.portrait_2d_url === item.portrait_url
              && currentUrl === item.wallpaper_url && ts.appearance === item.themeMode && ts.accent_color_id === item.accent_color_id;
            return <button key={item.id} type="button" class="wallpaper-choice portrait-theme-choice" aria-pressed={selected}
              onClick={() => mergeLatestTs(portraitThemePatch(item), themes?.packs.find(p => p.themeMode === item.themeMode)?.id)}>
              <span class="wallpaper-preview"><img src={item.thumbnail_url} alt="" loading="lazy" decoding="async" /></span>
              <span class="wallpaper-caption"><span>{item.name}</span>{selected && <UiIcon name="check" />}</span>
              {item.outfit_name && item.outfit_name !== item.name && <span class="portrait-theme-outfit">{item.outfit_name}</span>}
            </button>;
          })}
        </div>
      </details>}
      {page === "avatar" && <div class="bgm-row-actions">
          {resetAvatarButton}
      </div>}
    </>
  );
}
