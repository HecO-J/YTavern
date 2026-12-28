import { useEffect, useLayoutEffect, useRef, useState } from "preact/hooks";
import type { useLiveVoiceCall } from "../hooks/useLiveVoiceCall";
import { prepareAsr, preparingAsr } from "../services/asrPreparation";
import { apiVision, type VisionTarget } from "../services/apiVision";
import type { ProviderItem, VisionSettings } from "../types";
import { uiError } from "../utils/uiError";
import { isDesktopApp } from "../utils/desktopBridge";
import { UiIcon } from "./UiIcon";

export type CompanionPanel = "call" | "vision";

export interface LiveCompanionProps {
  voice: ReturnType<typeof useLiveVoiceCall>;
  vision: {
    screenActive: boolean; cameraActive: boolean; cameraPending: boolean;
    setScreenEnabled: (on: boolean) => void;
    setCameraEnabled: (on: boolean) => Promise<void>;
  };
  settings?: VisionSettings;
  updateVision: (patch: Partial<VisionSettings>) => Promise<void>;
  voiceHint: string;
  asrMissing: boolean;
  visionModel: string;
  providers: ProviderItem[];
  hideVision?: boolean;
}

export function LivePrivacyPills({voice, vision, hideVision}: LiveCompanionProps) {
  const showScreen = !hideVision && vision.screenActive;
  const showCamera = !hideVision && (vision.cameraActive || vision.cameraPending);
  if (!voice.liveCallActive && !showScreen && !showCamera) return null;
  const micLabel = voice.micState === "starting" ? "连接中"
    : voice.checking ? "确认中" : voice.micState === "hearing" ? "收音中"
    : voice.transcribing ? (preparingAsr.value ? "准备识别" : "转写中")
    : voice.waitingForReply ? "等回复" : "通话中";
  return <div class="live-sensors" aria-label="正在使用的设备">
    {voice.liveCallActive && <button type="button" aria-label="关闭自由通话" title="关闭自由通话" onClick={voice.stopLiveCall}>
      <UiIcon name="mic" /><span aria-live="polite">{micLabel}
        {voice.queuedUtterances > 0 && ` · 排队 ${voice.queuedUtterances} 句`}</span>
    </button>}
    {showScreen && <button type="button" aria-label="停止看屏幕" title="停止看屏幕" onClick={() => vision.setScreenEnabled(false)}>
      <UiIcon name="screen" />看屏中</button>}
    {showCamera && <button type="button" aria-label="关闭摄像头" title="关闭摄像头" onClick={() => void vision.setCameraEnabled(false)}>
      <UiIcon name="camera" />{vision.cameraActive ? "摄像头" : "连接摄像头"}</button>}
  </div>;
}

export function CallDeviceControls({voice, voiceHint}: LiveCompanionProps) {
  useEffect(() => {
    if (!voiceHint) prepareAsr();
  }, [voiceHint]);
  const status = [
    voice.micState === "starting" && "正在连接麦克风。",
    voice.checking && "已暂停朗读，正在确认是否要打断。超时后会继续朗读，迟到的转写会保留在草稿。",
    voice.micState === "hearing" && "正在收音。",
    voice.transcribing && "正在转写语音。",
    voice.queuedUtterances > 0 && `还有 ${voice.queuedUtterances} 句排队等待转写。`,
    voice.waitingForReply && "正在等待回复。",
  ].filter(Boolean).join("");
  return <div class="device-controls">
    <label class="live-switch"><span>自由语音通话</span><input type="checkbox" checked={voice.liveCallActive}
      disabled={!!voiceHint && !voice.liveCallActive} onChange={() => void voice.toggleLiveCall()} /></label>
    <p class="bgm-caption" role="status">{voiceHint || status || (preparingAsr.value
      ? (voice.liveCallActive ? "正在准备本地语音识别，可以先说话。" : "正在准备本地语音识别，开启通话后才会收音。")
      : isDesktopApp()
      ? "说完后自动发送。收起到托盘时，可选择停止通话或保持后台通话。"
      : "说完后自动发送。关闭通话即可停止收音。")}</p>
  </div>;
}

export function VisionDeviceControls({vision, settings, updateVision}: LiveCompanionProps) {
  const [targets, setTargets] = useState<VisionTarget[]>([]);
  const [targetError, setTargetError] = useState("");
  const [error, setError] = useState("");
  useEffect(() => {
    if (!vision.screenActive) return;
    const controller = new AbortController();
    setTargets([]);
    setTargetError("");
    void apiVision.listVisionTargets(controller.signal).then(rows => {
      if (controller.signal.aborted) return;
      if (!Array.isArray(rows)) throw new Error("Invalid vision target list");
      setTargets(rows.filter(row => typeof row?.id === "string" && typeof row.title === "string"));
    }).catch(err => {
      if (!controller.signal.aborted) setTargetError(uiError("无法读取窗口列表，请重新打开视觉面板。", err));
    });
    return () => controller.abort();
  }, [vision.screenActive]);
  function save(patch: Partial<VisionSettings>) {
    setError("");
    void updateVision(patch).catch(err => setError(uiError("视觉设置未能保存，请重试。", err)));
  }
  const target = settings?.screen_target || "primary";
  const choices = targets.length ? targets : [{id: "primary", title: "主屏幕"}, {id: "foreground", title: "当前活动窗口"}];
  return <div class="device-controls">
    <label class="live-switch"><span>看屏幕</span><input type="checkbox" checked={vision.screenActive}
      onChange={e => vision.setScreenEnabled(e.currentTarget.checked)} /></label>
    {vision.screenActive && <label class="field-label">屏幕或窗口
      <select value={target} onChange={e => save({screen_target: e.currentTarget.value})}>
        {!choices.some(x => x.id === target) && <option value={target}>上次选择的窗口</option>}
        {choices.map(t => <option key={t.id} value={t.id}>{t.title}</option>)}
      </select></label>}
    <label class="live-switch"><span>看摄像头</span><input type="checkbox" checked={vision.cameraActive || vision.cameraPending}
      onChange={e => void vision.setCameraEnabled(e.currentTarget.checked)} /></label>
    <div class="live-source-options">
      <label class="live-switch"><span>对话时附上当前画面</span><input type="checkbox" checked={settings?.on_demand_capture ?? true}
        onChange={e => save({on_demand_capture: e.currentTarget.checked})} /></label>
      <label class="live-switch"><span>屏幕变化时主动聊</span><input type="checkbox" checked={settings?.timed_screen_watch ?? false}
        onChange={e => save({timed_screen_watch: e.currentTarget.checked})} /></label>
      <label class="live-switch"><span>摄像头画面变化时主动聊</span><input type="checkbox" checked={settings?.timed_camera_watch ?? false}
        onChange={e => save({timed_camera_watch: e.currentTarget.checked})} /></label>
      {(settings?.timed_screen_watch || settings?.timed_camera_watch) &&
        <label class="field-label">观察间隔（秒）
          <input key={settings.watch_interval_s} type="number" min={15} max={120} step={1} defaultValue={settings.watch_interval_s ?? 30}
            onChange={e => {
              const input = e.currentTarget;
              if (input.value && input.reportValidity()) save({watch_interval_s: input.valueAsNumber});
              else input.value = String(settings.watch_interval_s ?? 30);
            }} />
        </label>}
    </div>
    {((vision.screenActive && targetError) || error) && <p class="bgm-error" role="alert">{error || targetError}</p>}
  </div>;
}

const panels = {
  call: {title: "通话", icon: "mic"},
  vision: {title: "视觉", icon: "screen"},
} as const;

export function LiveCompanionPopover({companion, onOpenSettings}: {
  companion: LiveCompanionProps; onOpenSettings: (panel: CompanionPanel) => void;
}) {
  const [open, setOpen] = useState<CompanionPanel | null>(null);
  const widget = useRef<HTMLDivElement>(null);
  const trigger = useRef<HTMLButtonElement | null>(null);
  const card = useRef<HTMLDivElement>(null);
  const availablePanels: readonly CompanionPanel[] = companion.hideVision ? ["call"] : ["call", "vision"];
  const activePanel = companion.hideVision && open === "vision" ? null : open;
  useEffect(() => {
    if (companion.hideVision && open === "vision") setOpen(null);
  }, [companion.hideVision, open]);
  useLayoutEffect(() => { if (activePanel) card.current?.focus(); }, [activePanel]);
  useEffect(() => {
    if (!activePanel) return;
    const outside = (ev: PointerEvent) => { if (!widget.current?.contains(ev.target as Node)) setOpen(null); };
    document.addEventListener("pointerdown", outside);
    return () => document.removeEventListener("pointerdown", outside);
  }, [activePanel]);
  const close = () => { trigger.current?.focus(); setOpen(null); };
  return <div class="live-widget" ref={widget}
    onFocusOut={e => { if (e.relatedTarget && !widget.current?.contains(e.relatedTarget as Node)) setOpen(null); }}
    onKeyDown={e => {
      if (!activePanel || e.key !== "Escape" || e.isComposing) return;
      try { if (widget.current?.querySelector("select:open")) return; } catch { /* ignore */ }
      e.preventDefault(); e.stopPropagation(); close();
    }}>
    {availablePanels.map(panel => <button key={panel} class="top-tool device-trigger" type="button"
      aria-label={panels[panel].title} title={panels[panel].title}
      aria-haspopup="dialog" aria-expanded={activePanel === panel} aria-controls={activePanel === panel ? "device-panel-" + panel : undefined}
      onClick={e => { trigger.current = e.currentTarget; setOpen(activePanel === panel ? null : panel); }}>
      <UiIcon name={panels[panel].icon} /><span>{panels[panel].title}</span>
    </button>)}
    {activePanel && <div key={activePanel} ref={card} class="bgm-card live-card" id={"device-panel-" + activePanel}
      role="dialog" aria-labelledby={"device-title-" + activePanel} tabIndex={-1}>
      <header class="bgm-heading"><h2 id={"device-title-" + activePanel}>{panels[activePanel].title}</h2></header>
      {activePanel === "call" ? <CallDeviceControls {...companion} /> : <VisionDeviceControls {...companion} />}
      {activePanel === "vision" && !companion.visionModel && <p class="bgm-caption">当前对话模型无法看图。可在视觉设置中选择视觉辅助模型。</p>}
      <button type="button" class="device-settings-link" onClick={() => { close(); onOpenSettings(activePanel); }}>
        <UiIcon name="settings" />{panels[activePanel].title}设置
      </button>
    </div>}
  </div>;
}
