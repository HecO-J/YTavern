import { useCallback, useEffect, useLayoutEffect, useRef, useState } from "preact/hooks";
import type { LiveCompanionProps } from "../components/LiveCompanionPopover";
import type { SettingsTab } from "../components/SettingsDrawer";
import { modelCanSee, type VisionFrame } from "../services/apiVision";
import { prepareAsr } from "../services/asrPreparation";
import { pendingSong, songSettling, stopSinging } from "../services/singingControls";
import { activeSongGame, cancelSongGame } from "../services/songGames";
import {
  activeSessionSignal, configSignal, healthSignal, isBusySignal, isSingingSignal,
  isSpeakingSignal, messagesSignal, patchCurrentConfig, pendingSpeechSignal,
  statusNoticeSignal, switchingCharacterSignal,
} from "../state/appStore";
import {
  getDesktopApi, getWindowState, isDesktopApp, setAlwaysOnTop, subscribeDesktopState, toggleMiniMode,
} from "../utils/desktopBridge";
import { resetStarlightSheen } from "../utils/glassSheen";
import { conversationTarget } from "../utils/modelSetup";
import type { useAsrRecorder } from "./useAsrRecorder";
import type { useAvatarStage } from "./useAvatarStage";
import type { useLiveVoiceCall } from "./useLiveVoiceCall";
import { handlePopoverEscape, hasOpenPopover } from "./usePopoverMenu";
import { useProactiveLoop } from "./useProactiveLoop";
import type { createSessionActions } from "./useSessionActions";
import { usePlaybackPresence } from "./useTavernAudio";
import { useVisionCompanion } from "./useVisionCompanion";

export function useDesktopMode() {
  const [isMiniMode, setIsMiniMode] = useState(false);
  useEffect(() => subscribeDesktopState((state) => {
    setIsMiniMode(Boolean(getDesktopApi()) && state.mode === "mini");
  }), []);
  return isMiniMode;
}

type Actions = ReturnType<typeof createSessionActions>;
interface DesktopOptions {
  actions: Actions;
  settingsOpen: boolean;
  setSettingsOpen: (open: boolean) => void;
  setInspectorOpen: (open: boolean) => void;
  setSettingsTab: (tab: SettingsTab) => void;
  toggleLayoutMode: () => void;
}

export function useDesktopBindings({
  actions, settingsOpen, setSettingsOpen, setInspectorOpen, setSettingsTab, toggleLayoutMode,
}: DesktopOptions) {
  useEffect(() => {
    if (settingsOpen) return; // The drawer guards navigation while a connection is being edited.
    const show = () => { setInspectorOpen(false); setSettingsTab("diagnostics"); setSettingsOpen(true); };
    window.addEventListener("tavern:diagnostics", show);
    return () => window.removeEventListener("tavern:diagnostics", show);
  }, [settingsOpen, setInspectorOpen, setSettingsOpen, setSettingsTab]);
  useEffect(() => {
    window.addEventListener("keydown", handlePopoverEscape, true);
    return () => {
      window.removeEventListener("keydown", handlePopoverEscape, true);
      resetStarlightSheen();
    };
  }, []);

  const toggleLayoutModeRef = useRef(toggleLayoutMode);
  toggleLayoutModeRef.current = toggleLayoutMode;

  useEffect(() => {
    const shortcut = (event: KeyboardEvent) => {
      if (event.defaultPrevented || event.repeat || event.isComposing || event.keyCode === 229) return;
      const key = event.key.toLowerCase();
      if (key === "escape") {
        // Preserve native dialog cancel/close guards and their focus restoration.
        if (document.querySelector("dialog[open], .bgm-card, .avatar-gear-popover, .apple-select-menu") || hasOpenPopover()) return;
        if (activeSongGame.peek()) { event.preventDefault(); cancelSongGame(); return; }
        if (isSingingSignal.peek() || pendingSong.peek() || songSettling.peek()) { event.preventDefault(); stopSinging(); return; }
        if (isBusySignal.value || isSpeakingSignal.value || pendingSpeechSignal.value) {
          event.preventDefault();
          void actions.handleAbort();
        }
        return;
      }
      const focus = document.activeElement;
      if (focus instanceof HTMLElement && (focus.isContentEditable || focus.matches("input, textarea, select"))) return;
      if (event.altKey && !event.ctrlKey && !event.metaKey && !event.shiftKey && key === "g" && !document.querySelector("dialog[open]")) {
        event.preventDefault();
        toggleLayoutModeRef.current();
      } else if (event.altKey && !event.ctrlKey && !event.metaKey && !event.shiftKey && getDesktopApi()) {
        if (key === "m") { event.preventDefault(); void toggleMiniMode(); }
        if (key === "t") {
          event.preventDefault();
          void getWindowState().then(state => setAlwaysOnTop(!state.always_on_top));
        }
      } else if (event.ctrlKey && !event.altKey && !event.metaKey && !event.shiftKey && key === ",") {
        event.preventDefault();
        setSettingsOpen(true);
      } else if (key === "/" && !event.altKey && !event.ctrlKey && !event.metaKey && !document.querySelector("dialog[open]")) {
        event.preventDefault();
        document.getElementById("chat-composer-input")?.focus();
      }
    };
    window.addEventListener("keydown", shortcut);
    return () => window.removeEventListener("keydown", shortcut);
  }, [actions, setSettingsOpen]);
}

interface CompanionOptions {
  actions: Actions;
  avatarAdapterRef: ReturnType<typeof useAvatarStage>["avatarAdapterRef"];
  liveVoice: ReturnType<typeof useLiveVoiceCall>;
  asr: ReturnType<typeof useAsrRecorder>;
  captureVision: { current: () => Promise<VisionFrame[]> };
  scope: string;
  isRemote: boolean;
  remoteLocked: boolean;
  mascotPlaying: boolean;
}

export function useCompanionBindings({
  actions, avatarAdapterRef, liveVoice, asr, captureVision, scope, isRemote, remoteLocked, mascotPlaying,
}: CompanionOptions) {
  const config = configSignal.value;
  const health = healthSignal.value;
  const activeSession = activeSessionSignal.value;
  const messages = messagesSignal.value;
  const typingNow = useRef(false);
  const handleTypingActivity = useCallback((typing: boolean) => {
    typingNow.current = typing;
    avatarAdapterRef.current?.setTyping?.(typing);
  }, [avatarAdapterRef]);
  useLayoutEffect(() => {
    typingNow.current = false;
    avatarAdapterRef.current?.setTyping?.(false);
  }, [scope, avatarAdapterRef]);

  const occupiedForReminder = () => typingNow.current || isSpeakingSignal.peek() || pendingSpeechSignal.peek() ||
    isSingingSignal.peek() || !!pendingSong.peek() || songSettling.peek() || !!activeSongGame.peek() ||
    !!asr.hint || liveVoice.micState === "hearing" || liveVoice.micState === "transcribing";
  const busyForCompanion = () => !activeSessionSignal.peek() || switchingCharacterSignal.peek() ||
    isBusySignal.peek() || occupiedForReminder();
  const {provider, modelId, unavailable: modelUnavailable} = conversationTarget(config, activeSession);
  const eye = config?.providers?.find(p => p.id === config.vision_settings?.vision_provider_id && p.enabled !== false);
  const eyeModel = eye?.models?.find(m => m.id === config?.vision_settings?.vision_model_id && m.enabled !== false);
  const primaryCanSee = !modelUnavailable && modelCanSee(provider, modelId);
  const needsVisionModel = !primaryCanSee && !(eyeModel && modelCanSee(eye, eyeModel.id));
  const voiceHint = config?.voice_settings?.asr_enabled === false ? "语音识别已关闭，可在通话设置中开启。"
    : health?.asr_ready === false ? "本地语音识别组件尚未就绪，可在通话设置中查看安装方法。"
    : !activeSession ? "先新建对话即可开始通话。" : "";
  useLayoutEffect(() => {
    if (voiceHint && liveVoice.liveCallActive) liveVoice.stopLiveCall();
  }, [voiceHint, liveVoice.liveCallActive, liveVoice.stopLiveCall]);
  let unanswered = 0;
  for (let i = messages.length - 1; i >= 0 && messages[i].role !== "user"; --i) {
    if (["proactive", "screen_watch"].includes(messages[i].source || "")) unanswered++;
  }
  const micOccupied = useRef(false);
  micOccupied.current = liveVoice.liveCallActive || !!asr.hint;
  const preloadAsr = !!config && !isRemote && !voiceHint && !health?.safe_mode && health?.asr_ready === true &&
    config.voice_settings?.asr_preload !== false && isDesktopApp();
  useEffect(() => {
    if (!preloadAsr) return;
    // Let the chat, stage and typing controls come up first.
    const timer = window.setTimeout(() => {
      if (!document.hidden && !micOccupied.current) prepareAsr(true);
    }, 2500);
    return () => window.clearTimeout(timer);
  }, [preloadAsr]);
  const vision = useVisionCompanion({
    settings: isRemote ? undefined : config?.vision_settings, scope,
    canWatch: () => !isRemote && !needsVisionModel && !busyForCompanion() && unanswered < (config?.live_voice_settings?.proactive_max_unanswered ?? 2),
    onWatch: (frames, signal) => actions.handleSend("", {turn_source: "screen_watch", vision_frames: frames}, signal),
    onError: msg => { statusNoticeSignal.value = msg; },
  });
  captureVision.current = async () => isRemote || needsVisionModel ? [] : (await vision.captureActiveFrames()).visionFrames;
  const liveCompanion: LiveCompanionProps | undefined = config ? {
    voice: liveVoice, vision, settings: config.vision_settings, voiceHint, asrMissing: health?.asr_ready === false,
    providers: config.providers || [],
    updateVision: patch => patchCurrentConfig({vision_settings: patch}),
    hideVision: isRemote,
    visionModel: primaryCanSee ? "对话模型 " + (provider?.models?.find(m => m.id === modelId)?.name || modelId)
      : !needsVisionModel && eyeModel ? "辅助模型 " + (eyeModel.name || eyeModel.id) : "",
  } : undefined;
  useProactiveLoop({
    enabled: !!activeSession && !!config && !!health && !remoteLocked, settings: config?.live_voice_settings, contextKey: scope,
    lastUserInteractionAt: activeSession?.last_user_interaction_at || activeSession?.last_interaction_at || "",
    unanswered, isBlocked: busyForCompanion, occupiedForReminder,
    onProactive: () => actions.handleSend("", {turn_source: "proactive"}),
    isRemote,
    remoteEnabled: Boolean(health?.remote_enabled),
    engineVersion: config ? config.memory_settings?.engine_version ?? "v2" : undefined,
    proactiveBackendManaged: Boolean(health?.proactive_backend_managed),
  });
  useEffect(() => {
    if (isRemote && (vision.screenActive || vision.cameraActive || vision.cameraPending)) vision.stopVision();
  }, [isRemote, vision.screenActive, vision.cameraActive, vision.cameraPending, vision.stopVision]);
  useLayoutEffect(() => {
    function stop() { liveVoice.stopLiveCall(); vision.stopVision(); asr.cancelRecording(); }
    window.addEventListener("tavern:companion-stop", stop);
    return () => window.removeEventListener("tavern:companion-stop", stop);
  }, [liveVoice.stopLiveCall, vision.stopVision, asr.cancelRecording]);
  const desktopMic = liveVoice.liveCallActive || asr.micInUse;
  usePlaybackPresence(desktopMic || mascotPlaying || isSpeakingSignal.value ||
    pendingSpeechSignal.value || isSingingSignal.value || !!pendingSong.value);
  const desktopCamera = vision.cameraActive || vision.cameraPending;
  useLayoutEffect(() => {
    const report = () => { void getDesktopApi()?.report_companion_status?.(
      desktopMic, vision.screenActive || desktopCamera,
    ).catch(() => {}); };
    report();
    window.addEventListener("pywebviewready", report);
    return () => window.removeEventListener("pywebviewready", report);
  }, [desktopMic, vision.screenActive, desktopCamera]);
  useLayoutEffect(() => () => {
    void getDesktopApi()?.report_companion_status?.(false, false).catch(() => {});
  }, []);

  return { liveCompanion, vision, desktopMic, desktopCamera, provider, modelId, modelUnavailable, handleTypingActivity };
}
