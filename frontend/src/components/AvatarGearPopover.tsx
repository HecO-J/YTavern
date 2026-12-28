import { useEffect, useRef, useState } from "preact/hooks";
import {
  resolveOutfitTuning,
  sortUnityManifests,
  syncUnityCanvasOffsetVars,
  type AvatarManifestItem,
  type AvatarMotionClip,
  type AvatarTuningSettings,
  type Live2DRuntimeInfo,
  type OutfitOverrideTuning,
} from "../types/avatar";
import type { Live2DModelSettings, ThemeSettings, ThemesManifest } from "../types/config";
import type { StageViewStatus } from "../hooks/useAvatarStage";
import { UNITY_STAGE_ADAPTER } from "../avatar/UnityStageAdapter";
import { setWarudoTouchSfxEnabled, warudoTouchSfxEnabled } from "../avatar/warudoTouchSfx";
import { api } from "../services/api";
import { activeCharacterSignal, captureCharacterContext, statusNoticeSignal, syncStageOutfitInStore } from "../state/appStore";
import { OutfitThumb } from "./OutfitThumb";
import { portraitOptions } from "../utils/appearance";
import { uiError } from "../utils/uiError";
import { useDebouncedCallback } from "../hooks/useDebouncedSave";
import { useImageSelection } from "../hooks/useImageSelection";

interface AvatarGearPopoverProps {
  children?: import("preact").ComponentChildren;
  is3d: boolean;
  isUnityStage?: boolean;
  isLive2dStage?: boolean;
  portraitFallback?: boolean;
  onKeepPortrait?: () => void;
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
  onTriggerCue: (cueKey: string) => void;
  onSetLive2DExpression?: (exprId: string | null) => void;
  onSetLive2DClip?: (clipId: string | null) => void;
  onSetLive2DPose?: (group: string, entry: string) => void;
  onSetLive2DView?: (name: string) => void;
  onSetLive2DAdvanced?: (enabled: boolean) => void;
  onPatchTheme: (patch: Partial<ThemeSettings>) => void | Promise<void>;
  onThemesUpdated: (th: ThemesManifest) => void;
  onOpenAvatarSettings: () => void;
  onClose: () => void;
}

const CAM_MODES: Array<{ id: AvatarTuningSettings["camera_preset"]; label: string }> = [
  { id: "stream_bust", label: "直播近景" },
  { id: "bust", label: "半身" },
  { id: "full", label: "全身" },
];

const PHYSICS_MODES: Array<{ id: OutfitOverrideTuning["physics_mode"]; label: string }> = [
  { id: "full", label: "完整" },
  { id: "lite", label: "轻量" },
  { id: "off", label: "关闭" },
];

type PortraitPatch = Live2DModelSettings & Pick<ThemeSettings, "portrait_2d_url">;

function withoutEditedFields(patch: PortraitPatch, edits: PortraitPatch): PortraitPatch {
  const remaining = { ...patch };
  for (const key of Object.keys(edits) as (keyof PortraitPatch)[]) delete remaining[key];
  return remaining;
}

export function AvatarGearPopover(props: AvatarGearPopoverProps) {
  const currentPack = captureCharacterContext();
  const {
    is3d, isUnityStage, isLive2dStage, cameraPreset, physicsMode, selectedManifest, stageManifests,
    live2dManifests, live2dInfo,
    themes, themeSettings, studioCutoutUrl,
    onPatchOutfitOverrides, onSwitchModel, onResetPose,
    onSetLive2DExpression, onSetLive2DClip, onSetLive2DPose, onSetLive2DView, onSetLive2DAdvanced,
    onPatchTheme, onThemesUpdated, onOpenAvatarSettings, onClose,
  } = props;
  const [uploading, setUploading] = useState(false);
  const [liveSection, setLiveSection] = useState("服饰");
  const portraitSelection = useImageSelection();
  const [overridePatch, setOverridePatch] = useState<Partial<OutfitOverrideTuning> | null>(null);
  const quickOverrideEpochRef = useRef(0);
  const liveId = isLive2dStage ? selectedManifest?.id : undefined;
  const placement = liveId ? themeSettings?.live2d_models?.[liveId] : themeSettings;
  const savedPlacement = {
    cutout_scale: Number(placement?.cutout_scale ?? 70),
    cutout_opacity: Number(placement?.cutout_opacity ?? 1),
    portrait_2d_x_pct: Number(placement?.portrait_2d_x_pct ?? 0),
    portrait_2d_y_pct: Number(placement?.portrait_2d_y_pct ?? 0),
    portrait_2d_flip: Boolean(placement?.portrait_2d_flip),
  };
  const [portraitDraft, setPortraitDraft] = useState(savedPlacement);
  const confirmed = useRef(savedPlacement);
  const saving = useRef(new Set<PortraitPatch>());
  const pendingPortraitPatchRef = useRef<PortraitPatch>({});
  const [failedPatch, setFailedPatch] = useState<PortraitPatch>({});
  const saveNotice = useRef("");
  // Config writes are serialized. Keep every unconfirmed edit over the latest
  // successful placement, including edits still waiting for the debounce timer.
  const refreshDraft = () => {
    let draft = confirmed.current;
    for (const patch of saving.current) draft = { ...draft, ...patch };
    const next = { ...draft, ...pendingPortraitPatchRef.current };
    setPortraitDraft(next);
    props.status.previewPlacement?.(next);
  };
  const savePortrait = async (patch: PortraitPatch) => {
    if (!currentPack()) return;
    saving.current.add(patch);
    setFailedPatch(previous => withoutEditedFields(previous, patch));
    refreshDraft();
    try {
      const save = props.status.savePlacement ?? onPatchTheme;
      await save(liveId ? {live2d_models: {[liveId]: patch}} : patch);
      if (currentPack()) confirmed.current = { ...confirmed.current, ...patch };
    } catch (error) {
      if (!currentPack()) return;
      let failed = withoutEditedFields(patch, pendingPortraitPatchRef.current);
      for (const edit of saving.current) {
        if (edit !== patch) failed = withoutEditedFields(failed, edit);
      }
      if (!Object.keys(failed).length) return;
      setFailedPatch(previous => ({ ...previous, ...failed }));
      saveNotice.current = uiError("形象设置未能保存，请重试。", error);
      statusNoticeSignal.value = saveNotice.current;
    } finally {
      saving.current.delete(patch);
      if (currentPack()) refreshDraft();
    }
  };
  const hasFailed = Object.keys(failedPatch).length > 0;
  useEffect(() => {
    if (!hasFailed && saveNotice.current && statusNoticeSignal.peek() === saveNotice.current) statusNoticeSignal.value = "";
  }, [hasFailed]);
  const saveError = hasFailed && <div role="alert">
    形象设置未能保存。<button type="button" onClick={() => void savePortrait(failedPatch)}>重试保存</button>
  </div>;
  const debouncedPatchPortrait = useDebouncedCallback(() => {
    const patch = pendingPortraitPatchRef.current;
    pendingPortraitPatchRef.current = {};
    if (Object.keys(patch).length > 0) {
      savePortrait(patch);
    }
  }, 180);

  useEffect(() => {
    confirmed.current = savedPlacement;
    if (saving.current.size || Object.keys(pendingPortraitPatchRef.current).length) refreshDraft();
    else setPortraitDraft(savedPlacement);
  }, [
    placement?.cutout_scale,
    placement?.cutout_opacity,
    placement?.portrait_2d_x_pct,
    placement?.portrait_2d_y_pct,
    placement?.portrait_2d_flip,
  ]);

  useEffect(() => {
    quickOverrideEpochRef.current += 1;
    setOverridePatch(null);
  }, [selectedManifest?.id, selectedManifest?.tuning]);

  if (is3d && isUnityStage) {
    const unityManifests = sortUnityManifests(
      stageManifests.filter((m) => m.adapter_id === UNITY_STAGE_ADAPTER),
    );
    const resolved = resolveOutfitTuning(selectedManifest);
    const activeCam = overridePatch?.camera_preset ?? (selectedManifest?.tuning ? resolved.camera_preset : cameraPreset);
    const activePhysics =
      overridePatch?.physics_mode ?? (selectedManifest?.tuning ? resolved.physics_mode : (physicsMode ?? resolved.physics_mode));

    const applyQuickOverride = async (patch: Partial<OutfitOverrideTuning>) => {
      if (!selectedManifest) return;
      const epoch = ++quickOverrideEpochRef.current;
      setOverridePatch((prev) => ({ ...(prev || {}), ...patch }));
      try {
        if (onPatchOutfitOverrides) {
          await onPatchOutfitOverrides(selectedManifest.id, patch);
          return;
        }
        const res = await api.patchOutfitOverrides(selectedManifest.id, patch, activeCharacterSignal.peek()?.id);
        if (!currentPack()) return;
        syncStageOutfitInStore(res.outfit);
        const next = resolveOutfitTuning(res.outfit);
        syncUnityCanvasOffsetVars(next.offset_x_pct, next.offset_y_pct);
      } catch (error) {
        if (currentPack() && quickOverrideEpochRef.current === epoch) {
          setOverridePatch(null);
          statusNoticeSignal.value = uiError("服装参数未能保存，请重试。", error);
        }
      }
    };

    return (
      <div class="avatar-gear-popover is-wardrobe" role="dialog" tabIndex={-1} aria-label="3D 衣橱快捷设置">
        <div class="avatar-pop-head">
          <span>3D 衣橱</span>
          <a
            class="avatar-pop-link"
            href="?stage=character"
            target="_blank"
            rel="noopener"
          >
            只看透明角色
          </a>
        </div>

        {props.children}
        {unityManifests.length > 0 && (
          <div class="avatar-pop-block">
            <span class="avatar-pop-label">切换服装 ({unityManifests.length})</span>
            <div class="avatar-wardrobe-pop-grid scroller">
              {unityManifests.map((m) => {
                const isActive = selectedManifest?.id === m.id;
                const shortName = m.name.split(" · ")[0];
                return (
                  <button
                    key={m.id}
                    type="button"
                    data-outfit-id={m.id}
                    class={`avatar-wardrobe-pop-item ${isActive ? "is-active" : ""}`}
                    aria-pressed={isActive}
                    title={m.name}
                    onClick={() => onSwitchModel(m.id)}
                  >
                    <OutfitThumb name={shortName} thumbUrl={m.thumb_url} className="is-compact" />
                    <span class="avatar-wardrobe-pop-name">{shortName}</span>
                    {m.is_reference && <span class="avatar-wardrobe-pop-tag">{m.recommended ? "默认" : "参考服装"}</span>}
                  </button>
                );
              })}
            </div>
          </div>
        )}

        <div class="avatar-pop-block">
          <span class="avatar-pop-label">镜头</span>
          <div class="avatar-pop-chips">
            {CAM_MODES.map((c) => (
              <button
                key={c.id}
                type="button"
                class={activeCam === c.id ? "is-active" : ""}
                aria-pressed={activeCam === c.id}
                onClick={() => void applyQuickOverride({ camera_preset: c.id })}
              >
                {c.label}
              </button>
            ))}
          </div>
        </div>

        <div class="avatar-pop-block">
          <span class="avatar-pop-label">衣摆和头发</span>
          <div class="avatar-pop-chips">
            {PHYSICS_MODES.map((p) => (
              <button
                key={p.id}
                type="button"
                class={activePhysics === p.id ? "is-active" : ""}
                aria-pressed={activePhysics === p.id}
                onClick={() => void applyQuickOverride({ physics_mode: p.id })}
              >
                {p.label}
              </button>
            ))}
          </div>
        </div>

        <label class="avatar-pop-toggle">
          <span>互动轻音效</span>
          <input
            type="checkbox"
            aria-label="互动轻音效"
            checked={warudoTouchSfxEnabled.value}
            onChange={(e) => setWarudoTouchSfxEnabled(e.currentTarget.checked)}
          />
        </label>

        <button type="button" class="avatar-pop-footer" onClick={() => { onClose(); onOpenAvatarSettings(); }}>
          管理衣橱 →
        </button>
      </div>
    );
  }

  const ts = themeSettings;
  const curUrl = ts?.portrait_2d_url || studioCutoutUrl;
  const scale = portraitDraft.cutout_scale;
  const opacity = portraitDraft.cutout_opacity;
  const posX = portraitDraft.portrait_2d_x_pct;
  const posY = portraitDraft.portrait_2d_y_pct;
  const flip = portraitDraft.portrait_2d_flip;

  const builtIns = portraitOptions(themes, studioCutoutUrl);
  const choosePortrait = (patch: PortraitPatch) => {
    debouncedPatchPortrait.cancel();
    const edits = {...pendingPortraitPatchRef.current, ...patch};
    pendingPortraitPatchRef.current = {};
    portraitSelection.current++;
    void savePortrait(edits);
  };
  const updatePortraitSlider = (patch: Partial<typeof portraitDraft>) => {
    if (hasFailed) setFailedPatch(previous => withoutEditedFields(previous, patch));
    pendingPortraitPatchRef.current = { ...pendingPortraitPatchRef.current, ...patch };
    refreshDraft();
    debouncedPatchPortrait();
  };
  const commitPortraitSlider = () => {
    debouncedPatchPortrait.cancel();
    const patch = pendingPortraitPatchRef.current;
    pendingPortraitPatchRef.current = {};
    if (Object.keys(patch).length > 0) {
      savePortrait(patch);
    }
  };

  if (props.portraitFallback) {
    const { loading, fallbackReason, retryLoad } = props.status;
    return (
      <div class="avatar-gear-popover" role="dialog" tabIndex={-1} aria-label="立绘与 Live2D 恢复设置">
        <div class="avatar-pop-head">当前显示 2D 立绘</div>
        <div class="avatar-pop-block">
          <span>{loading ? "正在重试加载 Live2D…" : fallbackReason || "Live2D 加载失败"}</span>
          <div class="avatar-pop-chips">
            {retryLoad && <button type="button" disabled={loading} onClick={retryLoad}>重试加载</button>}
            <button type="button" onClick={() => { onClose(); props.onKeepPortrait?.(); }}>保留立绘</button>
          </div>
        </div>
        <div class="avatar-pop-chips">
          {live2dManifests?.filter(m => m.id !== selectedManifest?.id).map(m =>
            <button type="button" key={m.id} onClick={() => onSwitchModel(m.id)}>{m.name}</button>)}
        </div>
        <button type="button" class="avatar-pop-footer" onClick={() => { onClose(); onOpenAvatarSettings(); }}>
          更多形象设置
        </button>
      </div>
    );
  }

  if (isLive2dStage) {
    const models = live2dManifests || [];
    const meta = selectedManifest?.live2d_meta;
    const views = meta?.views ?? [];
    const presets = Object.entries(meta?.pose_presets ?? {}).filter(([, pose]) =>
      Object.entries(pose).every(([name, value]) =>
        live2dInfo?.poseGroups.some((g) => g.name === name && g.entries.includes(value))));
    const scale = portraitDraft.cutout_scale;
    const opacity = portraitDraft.cutout_opacity;
    const posX = portraitDraft.portrait_2d_x_pct;
    const posY = portraitDraft.portrait_2d_y_pct;
    const sections = [
      ...(live2dInfo?.poseGroups.length ? ["服饰"] : []),
      ...(live2dInfo?.clips.length ? ["动作"] : []),
      ...(live2dInfo?.expressions.length ? ["表情"] : []),
      "位置",
    ];
    const section = sections.includes(liveSection) ? liveSection : sections[0];
    const nudge = choosePortrait;

    return (
      <div class="avatar-gear-popover is-live2d" role="dialog" tabIndex={-1} aria-label="动态 2D 快捷设置">
        <div class="avatar-pop-head">
          <span>Live2D 快捷调节</span>
          {saveError}
          <button
            type="button"
            class="avatar-pop-link"
            onClick={() => {
              onResetPose();
              choosePortrait({ cutout_scale: 70, cutout_opacity: 1, portrait_2d_x_pct: 0,
                portrait_2d_y_pct: 0, portrait_2d_flip: false, view: "", poses: {} });
            }}
          >
            复位姿态
          </button>
        </div>

        {models.length > 0 && (
          <div class="avatar-pop-block">
            <span class="avatar-pop-label">模型 ({models.length})</span>
            <div class="avatar-pop-chips">
              {models.map((m) => (
                <button
                  key={m.id}
                  type="button"
                  class={selectedManifest?.id === m.id ? "is-active" : ""}
                  aria-pressed={selectedManifest?.id === m.id}
                  onClick={() => onSwitchModel(m.id)}
                >
                  {m.name}
                </button>
              ))}
            </div>
          </div>
        )}

        {live2dInfo && !live2dInfo.fallbackActive && views.length > 0 && (
          <div class="avatar-pop-block">
            <span class="avatar-pop-label">镜头</span>
            <div class="avatar-pop-chips">
              {views.map(({ name }) => (
                <button type="button" key={name}
                  class={live2dInfo.activeView === name ? "is-active" : ""}
                  aria-pressed={live2dInfo.activeView === name}
                  onClick={() => {
                    onSetLive2DView?.(name);
                    choosePortrait({ view: name });
                  }}>{name}</button>
              ))}
            </div>
          </div>
        )}
        <div class="avatar-pop-chips live2d-sections" role="toolbar" aria-label="调节项目">
          {sections.map((item) => (
            <button type="button" key={item} aria-pressed={section === item}
              class={section === item ? "is-active" : ""} onClick={() => setLiveSection(item)}>
              {item}
            </button>
          ))}
        </div>
        {section === "服饰" && live2dInfo && presets.length > 0 && (
          <div class="avatar-pop-block">
            <span class="avatar-pop-label">造型</span>
            <div class="avatar-pop-chips">
              {presets.map(([name, pose]) => {
                const active = Object.entries(pose).every(([key, val]) => live2dInfo.activePoses[key] === val);
                return <button type="button" key={name} class={active ? "is-active" : ""} aria-pressed={active}
                  onClick={() => {
                    for (const [key, value] of Object.entries(pose)) onSetLive2DPose?.(key, value);
                    choosePortrait({ poses: pose });
                  }}>{name}</button>;
              })}
            </div>
          </div>
        )}
        {section === "服饰" && live2dInfo && live2dInfo.poseGroups.map((group) => (
          <div key={group.name} class="avatar-pop-block" role="group" aria-label={group.name}>
            <span class="avatar-pop-label">{group.name}</span>
            <div class="avatar-pop-chips">
              {group.entries.map((entry) => (
                <button type="button" key={entry}
                  class={live2dInfo.activePoses[group.name] === entry ? "is-active" : ""}
                  aria-pressed={live2dInfo.activePoses[group.name] === entry}
                  onClick={() => {
                    onSetLive2DPose?.(group.name, entry);
                    choosePortrait({ poses: { [group.name]: entry } });
                  }}>{entry}</button>
              ))}
            </div>
          </div>
        ))}

        {section === "表情" && live2dInfo && live2dInfo.expressions.length > 0 && (
          <div class="avatar-pop-block">
            <span class="avatar-pop-label">表情</span>
            <div class="avatar-pop-chips">
              <button
                type="button"
                class={live2dInfo.activeExpression === null ? "is-active" : ""}
                aria-pressed={live2dInfo.activeExpression === null}
                onClick={() => onSetLive2DExpression?.(null)}
              >
                默认
              </button>
              {live2dInfo.expressions.map((expr) => (
                <button
                  key={expr}
                  type="button"
                  class={live2dInfo.activeExpression === expr ? "is-active" : ""}
                  aria-pressed={live2dInfo.activeExpression === expr}
                  onClick={() => onSetLive2DExpression?.(expr)}
                >
                  {meta?.labels?.[expr] || expr}
                </button>
              ))}
            </div>
          </div>
        )}

        {section === "动作" && live2dInfo && live2dInfo.clips.length > 0 && (
          <div class="avatar-pop-block">
            <span class="avatar-pop-label">动作</span>
            <div class="avatar-pop-chips">
              <button
                type="button"
                class={live2dInfo.activeClip === null ? "is-active" : ""}
                aria-pressed={live2dInfo.activeClip === null}
                onClick={() => onSetLive2DClip?.(null)}
              >
                停止
              </button>
              {live2dInfo.clips.map((clip) => (
                <button
                  key={clip}
                  type="button"
                  class={live2dInfo.activeClip === clip ? "is-active" : ""}
                  aria-pressed={live2dInfo.activeClip === clip}
                  onClick={() => onSetLive2DClip?.(clip)}
                >
                  {meta?.labels?.[clip] || clip}
                </button>
              ))}
            </div>
          </div>
        )}

        {section === "动作" && live2dInfo && live2dInfo.advancedFeatures > 0 && (
          <label style="display:flex;align-items:center;gap:6px;font-size:12px;">
            <input
              type="checkbox"
              checked={live2dInfo.advancedEnabled}
              onChange={(e) => onSetLive2DAdvanced?.(e.currentTarget.checked)}
            />
            启用实时布料/发丝物理
          </label>
        )}

        {section === "位置" && (
        <div class="avatar-pop-sliders">
          <div class="avatar-pop-chips live2d-nudge">
            <button type="button" disabled={posX <= -35} onClick={() => nudge({ portrait_2d_x_pct: Math.max(-35, posX - 1) })}>左移</button>
            <button type="button" disabled={posX >= 35} onClick={() => nudge({ portrait_2d_x_pct: Math.min(35, posX + 1) })}>右移</button>
            <button type="button" disabled={posY >= 25} onClick={() => nudge({ portrait_2d_y_pct: Math.min(25, posY + 1) })}>上移</button>
            <button type="button" disabled={posY <= -25} onClick={() => nudge({ portrait_2d_y_pct: Math.max(-25, posY - 1) })}>下移</button>
            <button type="button" disabled={scale <= 40} onClick={() => nudge({ cutout_scale: Math.max(40, scale - 2) })}>缩小</button>
            <button type="button" disabled={scale >= 96} onClick={() => nudge({ cutout_scale: Math.min(96, scale + 2) })}>放大</button>
            <button type="button" class="live2d-origin" onClick={() => nudge({ portrait_2d_x_pct: 0, portrait_2d_y_pct: 0 })}>位置归零</button>
          </div>
          <label>
            <span>大小 {scale}%</span>
            <input type="range" min="40" max="96" step="1" value={scale} onInput={(e) => updatePortraitSlider({ cutout_scale: Number(e.currentTarget.value) })} onChange={commitPortraitSlider} />
          </label>
          <label>
            <span>左右 {posX > 0 ? `+${posX}%` : `${posX}%`}</span>
            <input type="range" min="-35" max="35" step="1" value={posX} onInput={(e) => updatePortraitSlider({ portrait_2d_x_pct: Number(e.currentTarget.value) })} onChange={commitPortraitSlider} />
          </label>
          <label>
            <span>上下 {posY > 0 ? `+${posY}%` : `${posY}%`}</span>
            <input type="range" min="-25" max="25" step="1" value={posY} onInput={(e) => updatePortraitSlider({ portrait_2d_y_pct: Number(e.currentTarget.value) })} onChange={commitPortraitSlider} />
          </label>
          <label>
            <span>透明度 {Math.round(opacity * 100)}%</span>
            <input type="range" min="0.25" max="1" step="0.05" value={opacity} onInput={(e) => updatePortraitSlider({ cutout_opacity: Number(e.currentTarget.value) })} onChange={commitPortraitSlider} />
          </label>
          <label class="avatar-pop-toggle">
            <input type="checkbox" checked={flip} onChange={(e) => choosePortrait({ portrait_2d_flip: e.currentTarget.checked })} />
            左右翻转
          </label>
        </div>
        )}

        <button type="button" class="avatar-pop-footer" onClick={() => { onClose(); onOpenAvatarSettings(); }}>
          更多形象设置
        </button>
      </div>
    );
  }

  return (
    <div class="avatar-gear-popover" role="dialog" tabIndex={-1} aria-label="2D 立绘快捷设置">
      <div class="avatar-pop-head">
        <span>2D 立绘设置</span>
        {saveError}
        <button
          type="button"
          class="avatar-pop-link"
          onClick={() => choosePortrait({ portrait_2d_url: "", cutout_scale: 70, cutout_opacity: 1, portrait_2d_x_pct: 0, portrait_2d_y_pct: 0, portrait_2d_flip: false })}
        >
          重置 2D
        </button>
      </div>

      <div class="avatar-pop-block">
        <span class="avatar-pop-label">选择立绘</span>
        <div class="avatar-pop-chips">
          {builtIns.map((it) => (
            <button
              key={it.id}
              type="button"
              class={curUrl === it.url ? "is-active" : ""}
              aria-pressed={curUrl === it.url}
              onClick={() => choosePortrait({ portrait_2d_url: it.url === studioCutoutUrl ? "" : it.url })}
            >
              {it.label}
            </button>
          ))}
          <label class="avatar-pop-upload" style="cursor:pointer;">
            {uploading ? "上传中…" : "+ 上传立绘"}
            <input
              type="file"
              accept="image/png,image/webp,image/jpeg"
              style="display:none;"
              disabled={uploading}
              onChange={async (e) => {
                const file = e.currentTarget.files?.[0];
                e.currentTarget.value = "";
                if (!file) return;
                setUploading(true);
                const revision = ++portraitSelection.current;
                try {
                  const packId = activeCharacterSignal.peek()?.id;
                  if (!packId) return;
                  const res = await api.uploadPortrait(file, packId);
                  if (!currentPack()) return;
                  onThemesUpdated(await api.getThemes());
                  if (portraitSelection.current === revision) choosePortrait({ portrait_2d_url: res.url });
                } catch (err) {
                  if (currentPack()) statusNoticeSignal.value = uiError("上传立绘失败，请重试。", err);
                } finally {
                  setUploading(false);
                }
              }}
            />
          </label>
        </div>
      </div>

      <div class="avatar-pop-sliders">
        <label>
          <span>大小 {scale}%</span>
          <input type="range" min="45" max="95" step="1" value={scale} onInput={(e) => updatePortraitSlider({ cutout_scale: Number(e.currentTarget.value) })} onChange={commitPortraitSlider} />
        </label>
        <label>
          <span>左右 {posX > 0 ? `+${posX}%` : `${posX}%`}</span>
          <input type="range" min="-30" max="30" step="1" value={posX} onInput={(e) => updatePortraitSlider({ portrait_2d_x_pct: Number(e.currentTarget.value) })} onChange={commitPortraitSlider} />
        </label>
        <label>
          <span>上下 {posY > 0 ? `+${posY}%` : `${posY}%`}</span>
          <input type="range" min="-20" max="20" step="1" value={posY} onInput={(e) => updatePortraitSlider({ portrait_2d_y_pct: Number(e.currentTarget.value) })} onChange={commitPortraitSlider} />
        </label>
        <label>
          <span>透明度 {Math.round(opacity * 100)}%</span>
          <input type="range" min="0.25" max="1" step="0.05" value={opacity} onInput={(e) => updatePortraitSlider({ cutout_opacity: Number(e.currentTarget.value) })} onChange={commitPortraitSlider} />
        </label>
      </div>

      <label style="display:flex;align-items:center;gap:6px;font-size:12px;">
        <input type="checkbox" checked={flip} onChange={(e) => choosePortrait({ portrait_2d_flip: e.currentTarget.checked })} />
        左右翻转
      </label>

      <button type="button" class="avatar-pop-footer" onClick={() => { onClose(); onOpenAvatarSettings(); }}>
        更多形象设置
      </button>
    </div>
  );
}
