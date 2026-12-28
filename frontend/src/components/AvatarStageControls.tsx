import { useEffect, useLayoutEffect, useRef, useState } from "preact/hooks";
import { STAGE_ACTION_LABELS, type StageAction } from "../types/avatar";
import type { AvatarManifestItem, AvatarMotionClip, AvatarTuningSettings, Live2DRuntimeInfo, OutfitOverrideTuning } from "../types/avatar";
import type { ThemeSettings, ThemesManifest } from "../types/config";
import type { StageViewStatus } from "../hooks/useAvatarStage";
import { api } from "../services/api";
import { activeCharacterSignal, avatarAdaptersSignal, avatarManifestsSignal, captureCharacterContext } from "../state/appStore";
import { reportClientError } from "../utils/clientLogReporter";
import { AvatarGearPopover } from "./AvatarGearPopover";
import { LIVE2D_WEB_ADAPTER } from "../avatar/Live2DStageAdapter";
import { UNITY_STAGE_ADAPTER } from "../avatar/UnityStageAdapter";

interface AvatarStageControlsProps {
  visible: boolean;
  effectiveAdapterId: string;
  has3dModels: boolean;
  hasLive2dModels?: boolean;
  cameraPreset: AvatarTuningSettings["camera_preset"];
  physicsMode?: OutfitOverrideTuning["physics_mode"];
  selectedManifest: AvatarManifestItem | null;
  stageManifests: AvatarManifestItem[];
  live2dManifests?: AvatarManifestItem[];
  live2dInfo?: Live2DRuntimeInfo | null;
  motions: AvatarMotionClip[];
  status: StageViewStatus;
  themes: ThemesManifest | null;
  themeSettings?: ThemeSettings;
  studioCutoutUrl: string;
  onSelectCameraPreset: (p: AvatarTuningSettings["camera_preset"]) => void;
  onPatchOutfitOverrides?: (outfitId: string, patch: Partial<OutfitOverrideTuning>) => void | Promise<unknown>;
  onSwitchModel: (manifestId: string) => void;
  onPlayMotion: (m: AvatarMotionClip) => void;
  onStopMotion: () => void;
  onResetPose: () => void;
  onTriggerAction: (action: StageAction) => void;
  onTriggerCue: (cueKey: string) => void;
  onSetLive2DExpression?: (exprId: string | null) => void;
  onSetLive2DClip?: (clipId: string | null) => void;
  onSetLive2DPose?: (group: string, entry: string) => void;
  onSetLive2DView?: (name: string) => void;
  onSetLive2DAdvanced?: (enabled: boolean) => void;
  onSwitchTo3D: () => void;
  onSwitchToLive2D?: () => void;
  onSwitchTo2D: () => void;
  onPatchTheme: (patch: Partial<ThemeSettings>) => void;
  onThemesUpdated: (th: ThemesManifest) => void;
  onOpenAvatarSettings: () => void;
  hideModeSlider?: boolean;
  chatOnly?: boolean;
  onReconnectStream?: () => void;
}

export function AvatarStageControls(props: AvatarStageControlsProps) {
  const {
    visible, effectiveAdapterId, has3dModels, hasLive2dModels, cameraPreset, physicsMode, selectedManifest, stageManifests,
    live2dManifests, live2dInfo,
    motions, themes, themeSettings, studioCutoutUrl,
    onSelectCameraPreset, onPatchOutfitOverrides, onSwitchModel, onPlayMotion, onStopMotion, onResetPose, onTriggerCue,
    onSetLive2DExpression, onSetLive2DClip, onSetLive2DPose, onSetLive2DView, onSetLive2DAdvanced,
    onSwitchTo3D, onSwitchToLive2D, onSwitchTo2D, onPatchTheme, onThemesUpdated, onOpenAvatarSettings, hideModeSlider,
  } = props;
  const [menuOpen, setMenuOpen] = useState(false);
  const [refreshingModels, setRefreshingModels] = useState(false);
  const refreshModels = async () => {
    if (refreshingModels) return;
    const current = captureCharacterContext();
    setRefreshingModels(true);
    try {
      const catalog = await api.getAvatars();
      if (!current() || (catalog.pack_id && catalog.pack_id !== activeCharacterSignal.peek()?.id)) return;
      avatarAdaptersSignal.value = catalog.adapters || [];
      avatarManifestsSignal.value = catalog.manifests || [];
    } catch (err) {
      reportClientError("stage", "刷新形象列表失败", err);
    } finally {
      setRefreshingModels(false);
    }
  };
  // The stage hook can select a portrait before a Live2D adapter even
  // mounts. Remote portrait-only mode is intentional and needs no recovery.
  const desiredMode = props.status.desiredMode ?? themeSettings?.avatar_adapter_id ?? effectiveAdapterId;
  const preparingMode = props.status.preparingMode;
  const activeMode = props.status.activeMode ?? props.status.actualAdapterId ?? effectiveAdapterId;
  const missingModel = !hideModeSlider && !props.status.manifestLoading && desiredMode === LIVE2D_WEB_ADAPTER
    && effectiveAdapterId === "portrait_2d" && !hasLive2dModels;
  const wantsLive2d = effectiveAdapterId === LIVE2D_WEB_ADAPTER || missingModel;
  const portraitFallback = wantsLive2d && (missingModel || activeMode === "portrait_2d"
    || !!live2dInfo?.fallbackActive);
  const status = portraitFallback && !props.status.retryLoad ? {
    ...props.status, loading: refreshingModels || props.status.loading,
    fallbackReason: props.status.fallbackReason || "未找到可用模型", retryLoad: refreshModels,
  } : props.status;
  const [restarting, setRestarting] = useState(false);
  const [restartFailed, setRestartFailed] = useState(false);
  const [showRecovery, setShowRecovery] = useState(false);
  const [streamAttempt, setStreamAttempt] = useState(0);
  const waiting = visible && effectiveAdapterId === UNITY_STAGE_ADAPTER && Boolean(status.loading || status.error);
  useEffect(() => {
    setShowRecovery(false);
    if (!waiting) return;
    // A normal cold start and short network drops recover automatically.
    const timer = window.setTimeout(() => setShowRecovery(true), 4000);
    return () => window.clearTimeout(timer);
  }, [waiting, status.loadedName, streamAttempt]);
  useEffect(() => { if (!status.error) setRestartFailed(false); }, [status.error]);
  const restart = async () => {
    if (restarting || props.chatOnly) return;
    setRestarting(true);
    setRestartFailed(false);
    try { await api.restartStage(); }
    catch (err) { setRestartFailed(true); reportClientError("stage", "重启舞台失败", err); }
    finally { setRestarting(false); }
  };
  const dockRef = useRef<HTMLDivElement>(null);
  const gearRef = useRef<HTMLButtonElement>(null);

  useLayoutEffect(() => {
    if (!menuOpen || !visible) return;
    dockRef.current?.querySelector<HTMLElement>(".avatar-gear-popover")?.focus({preventScroll: true});
    const onOutside = (e: Event) => {
      if (dockRef.current && !dockRef.current.contains(e.target as Node)) {
        setMenuOpen(false);
      }
    };
    const onEsc = (e: KeyboardEvent) => {
      if (e.key !== "Escape" || e.isComposing || e.defaultPrevented) return;
      e.preventDefault();
      setMenuOpen(false);
      gearRef.current?.focus({preventScroll: true});
    };
    window.addEventListener("pointerdown", onOutside);
    window.addEventListener("focusin", onOutside);
    window.addEventListener("keydown", onEsc);
    return () => {
      window.removeEventListener("pointerdown", onOutside);
      window.removeEventListener("focusin", onOutside);
      window.removeEventListener("keydown", onEsc);
    };
  }, [menuOpen, visible, effectiveAdapterId, selectedManifest?.id]);

  if (!visible) return null;

  const isUnityStage = effectiveAdapterId === UNITY_STAGE_ADAPTER;
  const isLive2dStage = wantsLive2d && !portraitFallback;
  const is3d = isUnityStage;
  const requested = preparingMode ?? (portraitFallback ? "portrait_2d" : effectiveAdapterId);
  const sliderMode = requested === UNITY_STAGE_ADAPTER ? "3d" : requested === LIVE2D_WEB_ADAPTER ? "live2d" : "2d";
  const outfitFailed = status.outfitFailed;

  return (
    <>
      {status.manifestLoading && <div class="avatar-stage-status-chip mono" role="status">正在读取形象列表…</div>}
      {!status.manifestLoading && !hideModeSlider && desiredMode === UNITY_STAGE_ADAPTER
        && !isUnityStage && status.fallbackReason && (
        <div class="avatar-stage-status-chip mono" role="status">
          {status.fallbackReason}
          <button type="button" onClick={status.retryLoad}>重试加载</button>
          <button type="button" onClick={onSwitchTo2D}>保留立绘</button>
        </div>
      )}
      {waiting && (
        <div class="avatar-stage-status-chip mono" role="status">
          {restartFailed && !props.chatOnly ? "重启失败，可在设置里查看日志。"
            : outfitFailed ? status.error : status.error ? "正在重连舞台…" : `正在加载 ${status.loadedName || "舞台"}…`}
          {outfitFailed && <button type="button" onClick={status.retryLoad}>重试加载</button>}
          {showRecovery && !outfitFailed && <>
            {props.chatOnly || !status.error
              ? props.onReconnectStream && <button type="button" onClick={() => {
                  setStreamAttempt(previous => previous + 1);
                  props.onReconnectStream?.();
                }}>重新连接画面</button>
              : <button type="button" disabled={restarting} onClick={() => void restart()}>{restarting ? "重启中…" : "重启 3D 舞台"}</button>}
            <button type="button" onClick={onSwitchTo2D}>{hideModeSlider ? "省流立绘" : "切到 2D"}</button>
          </>}
        </div>
      )}
      {wantsLive2d && status.loading && (
        <div class="avatar-stage-status-chip mono" role="status">
          {refreshingModels ? "正在刷新 Live2D 模型…" : `正在加载 ${status.loadedName || "动态 2D"}…`}
        </div>
      )}
      {portraitFallback && !status.loading && (
        <div class="avatar-stage-status-chip mono" role="status">
          <span>Live2D 已切至立绘 · {status.fallbackReason || "加载失败"}</span>
          {status.retryLoad && <button type="button" onClick={status.retryLoad}>重试加载</button>}
          <button type="button" onClick={onSwitchTo2D}>保留立绘</button>
        </div>
      )}

      {!props.chatOnly && <div ref={dockRef} class="avatar-quick-dock" aria-label="形象切换与快捷设置">
        {menuOpen && (
          <AvatarGearPopover
            key={`${effectiveAdapterId}:${selectedManifest?.id || ""}`}
            is3d={is3d}
            isUnityStage={isUnityStage}
            isLive2dStage={isLive2dStage}
            portraitFallback={portraitFallback}
            onKeepPortrait={onSwitchTo2D}
            cameraPreset={cameraPreset}
            physicsMode={physicsMode}
            selectedManifest={selectedManifest}
            stageManifests={stageManifests}
            live2dManifests={live2dManifests}
            live2dInfo={live2dInfo}
            motions={motions}
            status={status}
            themes={themes}
            themeSettings={themeSettings}
            studioCutoutUrl={studioCutoutUrl}
            onSelectCameraPreset={onSelectCameraPreset}
            onPatchOutfitOverrides={onPatchOutfitOverrides}
            onSwitchModel={onSwitchModel}
            onPlayMotion={onPlayMotion}
            onStopMotion={onStopMotion}
            onResetPose={onResetPose}
            onTriggerCue={onTriggerCue}
            onSetLive2DExpression={onSetLive2DExpression}
            onSetLive2DClip={onSetLive2DClip}
            onSetLive2DPose={onSetLive2DPose}
            onSetLive2DView={onSetLive2DView}
            onSetLive2DAdvanced={onSetLive2DAdvanced}
            onPatchTheme={onPatchTheme}
            onThemesUpdated={onThemesUpdated}
            onOpenAvatarSettings={() => {gearRef.current?.focus(); onOpenAvatarSettings();}}
            onClose={() => setMenuOpen(false)}
          >
            {isUnityStage && (
              <div class="avatar-pop-block" role="group" aria-label="角色动作">
                <span class="avatar-pop-label">动作</span>
                <div class="avatar-pop-chips">
                  {(Object.keys(STAGE_ACTION_LABELS) as StageAction[]).map(action => (
                    <button type="button" key={action} disabled={status.loading || !!status.error}
                      onClick={() => props.onTriggerAction(action)}>{STAGE_ACTION_LABELS[action]}</button>
                  ))}
                </div>
              </div>
            )}
          </AvatarGearPopover>
        )}

        <div class="avatar-dock-row">
          {!hideModeSlider && (
            <div
              class={`avatar-mode-slider ${hasLive2dModels ? "has-live2d" : ""}`}
              data-mode={sliderMode}
              data-active-mode={activeMode}
              aria-busy={!!preparingMode}
              role="group"
              aria-label="形象模式切换滑块"
            >
              <span class="avatar-mode-thumb" aria-hidden="true" />
              <button
                type="button"
                class={`avatar-mode-opt ${sliderMode === "2d" ? "is-active" : ""}`}
                aria-pressed={sliderMode === "2d"}
                title="使用静态 2D 立绘"
                onClick={onSwitchTo2D}
              >
                2D
              </button>
              {hasLive2dModels && (
                <button
                  type="button"
                  class={`avatar-mode-opt ${sliderMode === "live2d" ? "is-active" : ""}`}
                  aria-pressed={sliderMode === "live2d"}
                  title="显示动态 2D（Live2D）"
                  onClick={() => {
                    if (portraitFallback && status.retryLoad) status.retryLoad();
                    else onSwitchToLive2D?.();
                  }}
                >
                  Live2D
                </button>
              )}
              <button
                type="button"
                class={`avatar-mode-opt ${sliderMode === "3d" ? "is-active" : ""}`}
                aria-pressed={sliderMode === "3d"}
                disabled={!has3dModels}
                title={has3dModels ? "显示 3D 角色" : "尚未导入 3D 模型"}
                onClick={onSwitchTo3D}
              >
                3D
              </button>
            </div>
          )}

          <button
            type="button"
            ref={gearRef}
            aria-haspopup="dialog"
            class={`avatar-gear-btn ${menuOpen ? "is-open" : ""}`}
            aria-label={portraitFallback ? "立绘与 Live2D 恢复设置" : isUnityStage ? "3D 形象与彩蛋设置" : isLive2dStage ? "动态 2D 快捷设置" : "2D 立绘自定义设置"}
            aria-expanded={menuOpen}
            title={isUnityStage ? "衣橱和镜头" : isLive2dStage ? "动态 2D 设置" : "2D 立绘自定义设置"}
            onClick={() => setMenuOpen(!menuOpen)}
          >
            {is3d && status.motionName && <span class="avatar-gear-dot" aria-hidden="true" />}
            <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.9" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
              <circle cx="12" cy="12" r="3.2" />
              <path d="M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 1 1-2.83 2.83l-.06-.06a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 1 1-4 0v-.09A1.65 1.65 0 0 0 9 19.4a1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 1 1-2.83-2.83l.06-.06a1.65 1.65 0 0 0 .33-1.82 1.65 1.65 0 0 0-1.51-1H3a2 2 0 1 1 0-4h.09A1.65 1.65 0 0 0 4.6 9a1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 1 1 2.83-2.83l.06.06a1.65 1.65 0 0 0 1.82.33H9a1.65 1.65 0 0 0 1-1.51V3a2 2 0 1 1 4 0v.09a1.65 1.65 0 0 0 1 1.51 1.65 1.65 0 0 0 1.82-.33l.06-.06a2 2 0 1 1 2.83 2.83l-.06.06a1.65 1.65 0 0 0-.33 1.82V9a1.65 1.65 0 0 0 1.51 1H21a2 2 0 1 1 0 4h-.09a1.65 1.65 0 0 0-1.51 1z" />
            </svg>
          </button>
        </div>
      </div>}
    </>
  );
}
