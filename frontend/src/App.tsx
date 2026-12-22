import { batch } from "@preact/signals";
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "preact/hooks";
import { AvatarStageControls } from "./components/AvatarStageControls";
import { DesktopCloseDialog } from "./components/DesktopCloseDialog";
import { ComposerBar } from "./components/ComposerBar";
import { CornerPetWidget } from "./components/CornerPetWidget";
import { GalgameStageView } from "./components/GalgameStageView";
import { MessageList } from "./components/MessageList";
import { ChatMemoryDialog } from "./components/ChatMemoryDialog";
import { discardMemoryLink, placeMemoryLink, type MemoryAction, type MemoryLink } from "./state/memoryLink";
import { ModelSetupPrompt } from "./components/ModelSetupPrompt";
import { prepareCharacterExtras, type ExtraFailure } from "./services/characterExtras";
import { PromptInspectorModal } from "./components/PromptInspectorModal";
import { RemoteLockOverlay } from "./components/RemoteLockOverlay";
import { SettingsDrawer, type SettingsTab } from "./components/SettingsDrawer";
import { UpdateNotice } from "./components/settings/AboutTab";
import { TopBar } from "./components/TopBar";
import type {LiveCompanionProps} from "./components/LiveCompanionPopover";
import { useAsrRecorder } from "./hooks/useAsrRecorder";
import { useAudioExport } from "./hooks/useAudioExport";
import { useLiveVoiceCall } from "./hooks/useLiveVoiceCall";
import { prepareAsr } from "./services/asrPreparation";
import { useMobileRemoteMode } from "./hooks/useMobileRemoteMode";
import { useVisionCompanion } from "./hooks/useVisionCompanion";
import { useProactiveLoop } from "./hooks/useProactiveLoop";
import { modelCanSee, type VisionFrame } from "./services/apiVision";
import { useAvatarStage, useNarrowViewport } from "./hooks/useAvatarStage";
import { usePlaybackPresence, useTavernAudio } from "./hooks/useTavernAudio";
import { createSessionActions } from "./hooks/useSessionActions";
import { DEFAULT_APPEARANCE, currentScene, selectedWallpaper } from "./utils/appearance";
import { conversationTarget, needsModelKey } from "./utils/modelSetup";
import { useThemeEffect } from "./hooks/useThemeEffect";
import { useVisibleViewport } from "./hooks/useVisibleViewport";
import { api } from "./services/api";
import { apiRemote, LOCAL_REMOTE_SESSION } from "./services/apiRemote";
import { connectBgmPlayer } from "./services/bgmControls";
import { connectSinging, pendingSong, songSettling, stopSinging } from "./services/singingControls";
import { activeSongGame, cancelSongGame, connectSongGames } from "./services/songGames";
import { SingingSubtitleBar } from "./components/SingingSubtitleBar";
import { packAssetUrl, previewImageUrl, soundboardUrl } from "./services/apiAssets";
import type { CharacterCard, ChatLayoutMode, RemoteSessionInfo } from "./types";
import { closeConversationDraft, composerDraft, draftStorageWarning, lastConversation, syncDraftFromStorage, updateComposerDraft } from "./state/conversationDraft";
import {
  activeCharacterSignal,
  activeSegmentSignal,
  activeSessionSignal,
  appTitle,
  FRAMEWORK_TITLE,
  applySessionDetailToStore,
  avatarAdaptersSignal,
  avatarManifestsSignal,
  avatarStateSignal,
  beginCharacterSwitch,
  branchesSignal,
  captureCharacterContext,
  characterDisplayName,
  characterEmotionsSignal,
  recipeErrorSignal,
  characterGeneration,
  characterSoundsSignal,
  clearReplyFailure,
  charactersSignal,
  configSignal,
  endStreaming,
  healthSignal,
  isBusySignal,
  isSpeakingSignal,
  pendingSpeechSignal,
  isSingingSignal,
  mascotStateHintSignal,
  messagesSignal,
  normalizeQuickReplies,
  patchCurrentConfig,
  patchVisualConfigOptimistic,
  sessionsSignal,
  statusNoticeSignal,
  streamingMsgIdSignal,
  switchingCharacterSignal,
  themesSignal,
  timelineGeneration,
} from "./state/appStore";
import { subscribeSessionEvents } from "./state/sseClient";

import { getDesktopApi, getWindowState, isDesktopApp, setAlwaysOnTop, subscribeDesktopState, toggleMiniMode } from "./utils/desktopBridge";
import { openDiagnostics, uiError } from "./utils/uiError";
import { reportClientError } from "./utils/clientLogReporter";
import { runSafeViewTransition } from "./utils/viewTransition";
import { characterKey, isCharacterKey, readProfileItem, writeProfileItem } from "./utils/profileStorage";

function announceCharacter(value: string) {
  try { window.localStorage.setItem(characterKey, value); } catch { /* Storage can be disabled. */ }
}

function parseSessionHash(): string {
  if (typeof window === "undefined") return "";
  const rawHash = window.location.hash || "";
  if (!rawHash.startsWith("#")) return "";
  const match = rawHash.match(/^#session=([^&]+)/);
  if (!match?.[1]) return "";
  try {
    return decodeURIComponent(match[1]).trim();
  } catch {
    return match[1].trim();
  }
}

function clearWorkspace(next?: Awaited<ReturnType<typeof api.switchActiveCharacter>> | null) {
  batch(() => {
    activeCharacterSignal.value = next?.character ?? null;
    healthSignal.value = next?.health ?? null;
    configSignal.value = null;
    themesSignal.value = null;
    avatarAdaptersSignal.value = [];
    avatarManifestsSignal.value = [];
    characterEmotionsSignal.value = [];
    recipeErrorSignal.value = undefined;
    characterSoundsSignal.value = {};
    activeSessionSignal.value = null;
    sessionsSignal.value = [];
    messagesSignal.value = [];
    branchesSignal.value = [];
    closeConversationDraft();
    activeSegmentSignal.value = null;
    clearReplyFailure();
    endStreaming();
    avatarStateSignal.value = null;
    statusNoticeSignal.value = "";
  });
}

export function App() {
  useVisibleViewport();
  const [authorNoteOpen, setAuthorNoteOpen] = useState(false);
  const [authorNoteDraft, setAuthorNoteDraft] = useState("");
  const [inspectorOpen, setInspectorOpen] = useState(false);
  const [settingsOpen, setSettingsOpen] = useState(false);
  const [settingsTab, setSettingsTab] = useState<SettingsTab>("interface");
  useEffect(() => {
    if (settingsOpen) return; // The drawer guards navigation while a connection is being edited.
    const show = () => { setInspectorOpen(false); setSettingsTab("diagnostics"); setSettingsOpen(true); };
    window.addEventListener("tavern:diagnostics", show);
    return () => window.removeEventListener("tavern:diagnostics", show);
  }, [settingsOpen]);
  const [workspaceError, setWorkspaceError] = useState("");
  const [extrasFailed, setExtrasFailed] = useState<ExtraFailure[]>([]);
  const [remoteSession, setRemoteSession] = useState<RemoteSessionInfo>(LOCAL_REMOTE_SESSION);
  const [remoteLocked, setRemoteLocked] = useState(false);
  const [isMiniMode, setIsMiniMode] = useState(false);
  const [remoteLayoutOverride, setRemoteLayoutOverride] = useState<ChatLayoutMode | null>(() => {
    try {
      const saved = readProfileItem(window.localStorage, "ytavern_remote_layout_mode");
      if (saved === "bubble" || saved === "galgame") return saved;
    } catch {
      // ignore storage errors
    }
    return null;
  });
  useEffect(() => subscribeDesktopState((state) => {
    setIsMiniMode(Boolean(getDesktopApi()) && state.mode === "mini");
  }), []);
  const [portrait3dLayout, setPortrait3dLayoutState] = useState<"split" | "subtitle" | "full">(() => {
    try {
      const saved = readProfileItem(window.sessionStorage, "ytavern_portrait_3d_layout");
      if (saved === "split" || saved === "subtitle" || saved === "full") return saved;
    } catch {
      // ignore storage errors
    }
    return "split";
  });
  const setPortrait3dLayout = useCallback((next: "split" | "subtitle" | "full") => {
    setPortrait3dLayoutState(next);
    try {
      writeProfileItem(window.sessionStorage, "ytavern_portrait_3d_layout", next);
    } catch {
      // ignore storage errors
    }
  }, []);
  const pendingDeepLinkSessionRef = useRef("");
  const [switchNotice, setSwitchNotice] = useState("");
  const [switchTarget, setSwitchTarget] = useState("");
  const [restoredCard, setRestoredCard] = useState<{ packId: string; card: CharacterCard | null } | null>(null);
  const reconcile = useRef<{
    previousId?: string; requestedId: string; reason: string; sessionId?: string;
    note: string; noteOpen: boolean; card: CharacterCard | null;
  } | null>(null);
  const [pathWarnDismissed, setPathWarnDismissed] = useState(() => {
    try {
      return readProfileItem(window.localStorage, "ytavern_dismiss_ascii_warn") === "1";
    } catch {
      return false;
    }
  });

  const { audioPlayer, mascotImgRef, avatarAdapterHookRef } = useTavernAudio();

  const activeCharacter = activeCharacterSignal.value;
  const currentPack = captureCharacterContext();
  const refreshSequence = useRef(0);
  const mascotAudio = useRef<HTMLAudioElement | null>(null);
  const [mascotPlaying, setMascotPlaying] = useState(false);
  const config = configSignal.value;
  useLayoutEffect(() => config && !remoteLocked ? connectBgmPlayer() : undefined, [!!config, remoteLocked]);
  const themes = themesSignal.value;
  const health = healthSignal.value;
  useEffect(() => {
    if (!activeCharacter || !config || remoteLocked || switchingCharacterSignal.value || (health && !health.tts_loading)) return;
    const current = captureCharacterContext();
    let stopped = false;
    let pending: AbortController | undefined;
    let timer: number;
    let attempts = 0;
    const refresh = async () => {
      const previous = healthSignal.peek();
      if (stopped || !current() || (previous && !previous.tts_loading)) return;
      const controller = pending = new AbortController();
      const timeout = window.setTimeout(() => controller.abort(), 8000);
      try {
        const next = await api.health(controller.signal);
        if (current() && !controller.signal.aborted && healthSignal.peek() === previous &&
            (!next.active_character_id || next.active_character_id === activeCharacter.id)) healthSignal.value = next;
        attempts = 0;
      } catch {
        attempts++;
      } finally {
        pending = undefined;
        window.clearTimeout(timeout);
      }
      if (!stopped && current() && (!healthSignal.peek() || healthSignal.peek()?.tts_loading)) {
        timer = window.setTimeout(refresh, Math.min(30000, 1500 * 2 ** attempts));
      }
    };
    if (health) timer = window.setTimeout(refresh, 1000);
    else void refresh();
    return () => { stopped = true; pending?.abort(); window.clearTimeout(timer); };
  }, [Boolean(config), Boolean(health), health?.tts_loading, activeCharacter?.id, switchingCharacterSignal.value, remoteLocked]);
  const sessions = sessionsSignal.value;
  const activeSession = activeSessionSignal.value;
  const messageExport = useAudioExport(activeSession?.id, activeSession?.active_branch_id);
  const exportFeedback = !statusNoticeSignal.value || statusNoticeSignal.value === messageExport.previousNotice
    ? messageExport.feedback : null;
  const currentSession = captureCharacterContext(activeSession?.id ?? null);
  const branches = branchesSignal.value;
  const messages = messagesSignal.value;

  const mobileRemote = useMobileRemoteMode(remoteSession);
  const narrowHeader = useNarrowViewport(368);
  const ts = config?.theme_settings;
  const effectiveLayoutMode: ChatLayoutMode = isMiniMode
    ? "bubble"
    : mobileRemote.isRemoteOrMobile
      ? (remoteLayoutOverride || ts?.chat_layout_mode || "bubble")
      : (ts?.chat_layout_mode || "bubble");
  const resolvedMode = useThemeEffect(config, effectiveLayoutMode);
  const toggleLayoutMode = useCallback(() => {
    const cur = configSignal.peek();
    if (!cur || isMiniMode) return;
    const next: ChatLayoutMode = effectiveLayoutMode === "galgame" ? "bubble" : "galgame";
    if (mobileRemote.isRemoteOrMobile) {
      document.documentElement.dataset.layout = next;
      setRemoteLayoutOverride(next);
      try { writeProfileItem(window.localStorage, "ytavern_remote_layout_mode", next); } catch { /* ignore */ }
      return;
    }
    document.documentElement.dataset.layout = next;
    void patchVisualConfigOptimistic({ theme_settings: { chat_layout_mode: next } }, currentPack).catch(() => {});
  }, [effectiveLayoutMode, isMiniMode, mobileRemote.isRemoteOrMobile, currentPack]);
  const toggleLayoutModeRef = useRef(toggleLayoutMode);
  toggleLayoutModeRef.current = toggleLayoutMode;
  const bgMode = currentScene(ts);
  const themePack = themes?.packs?.find((pack) => pack.id === config?.active_theme_id && pack.themeMode === resolvedMode)
    || themes?.packs?.find((pack) => pack.themeMode === resolvedMode) || themes?.packs?.[0];
  const wallpaperUrl = bgMode === "studio" || bgMode === "wallpaper"
    ? selectedWallpaper(ts?.bg_image_url, themePack, themes, activeCharacter?.id) : "";
  const studioCutoutUrl = activeCharacter?.cutout_image_url || themes?.shared?.cutout_url || "";
  const avatarAdapterId = mobileRemote.resolveAvatarAdapterId(ts?.avatar_adapter_id || "portrait_2d");
  const showCutoutLayer = Boolean(ts) && (
    bgMode === "studio" ||
    bgMode === "cutout" ||
    (mobileRemote.isRemoteOrMobile && mobileRemote.mobileStageEnabled)
  );
  const {
    stageContainerRef, avatarAdapterRef, effectiveAdapterId, selectedManifest, stageManifests, live2dManifests,
    has3dModels, hasLive2dModels, stageStatus, live2dInfo, tuning, outfitTuning,
    switchTo3D, switchToLive2D, switchTo2D, switchModel, patchOutfitOverrides, setCameraPreset, resetAvatarPose,
  } = useAvatarStage({
    characterId: activeCharacter?.id,
    characterName: characterDisplayName.value,
    showCutoutLayer,
    avatarAdapterId,
    avatarManifestId: ts?.avatar_manifest_id,
    avatarManifests: avatarManifestsSignal.value,
    studioCutoutUrl,
    themeSettings: ts,
    appearanceMode: resolvedMode,
    remoteCompressedStream: mobileRemote.isRemoteOrMobile,
    remoteStreamMode: mobileRemote.remoteStreamMode,
  });
  avatarAdapterHookRef.current = avatarAdapterRef;
  const recordingVoice = useRef(false);
  useEffect(()=>connectSinging(()=>avatarAdapterHookRef.current.current,()=>audioPlayer.abortAll(),()=>recordingVoice.current),[audioPlayer]);
  useEffect(connectSongGames, []);
  useEffect(() => {
    if (stageStatus.error) reportClientError("stage", "舞台连接出错", stageStatus.error);
  }, [stageStatus.error]);

  const liveCall = useRef(false);
  const captureVision = useRef<() => Promise<VisionFrame[]>>(async () => []);
  const actions = useMemo(() => createSessionActions({
    audioPlayer,
    captureVision: () => captureVision.current(),
    isLiveCall: () => liveCall.current,
    onAuthorNoteLoaded: setAuthorNoteDraft,
    onModelSetup: () => { setSettingsTab("model"); setSettingsOpen(true); },
    onVoiceSetup: () => { setSettingsTab("voice"); setSettingsOpen(true); },
    onAwaitingReply: waiting => avatarAdapterRef.current?.onAwaitingReply?.(waiting),
  }), [audioPlayer, avatarAdapterRef]);
  useEffect(() => actions.cancelSessionReads, [actions]);

  const typingNow = useRef(false);
  const handleTypingActivity = useCallback((typing: boolean) => {
    typingNow.current = typing;
    avatarAdapterRef.current?.setTyping?.(typing);
  }, [avatarAdapterRef]);

  useEffect(() => {
    const shortcut = (event: KeyboardEvent) => {
      if (event.defaultPrevented || event.repeat || event.isComposing || event.keyCode === 229) return;
      const key = event.key.toLowerCase();
      if (key === "escape") {
        if (document.querySelector("dialog[open], :popover-open, .bgm-card")) return;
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
  }, [actions]);

  const asr = useAsrRecorder({
    onInterrupt: () => {
      if (isSingingSignal.peek() || pendingSong.peek()) return;
      stopSinging("barge_in");
      if (isBusySignal.value || isSpeakingSignal.value || pendingSpeechSignal.value) void actions.handleAbort();
      else audioPlayer.abortAll();
    },
    onTranscribed: (text) => {
      if (!currentSession()) return;
      if (configSignal.value?.voice_settings?.asr_auto_send) {
        void actions.handleSend(text);
        return;
      }
      const prev = composerDraft.peek().text;
      updateComposerDraft({ text: prev ? `${prev} ${text}` : text });
    },
    onError: (msg) => {
      if (currentSession()) statusNoticeSignal.value = msg;
    },
  });

  const scope = [characterGeneration.value, activeSession?.id, activeSession?.active_branch_id].join("/");
  const liveVoice = useLiveVoiceCall({
    settings: config?.live_voice_settings, contextKey: scope,
    hasPendingSpeech: () => pendingSpeechSignal.peek() || !!audioPlayer.getPlaybackCutState(),
    onInterrupt: () => {stopSinging("barge_in"); return actions.handleAbort(true);},
    onTranscribed: (text, signal) => actions.handleSend(text, {live_voice_call: true}, signal),
    onError: msg => { statusNoticeSignal.value = msg; },
  });
  liveCall.current = liveVoice.liveCallActive;
  recordingVoice.current = !!asr.hint || liveVoice.micState === "hearing" || liveVoice.micState === "transcribing";
  useLayoutEffect(() => {
    if (liveVoice.liveCallActive || config?.voice_settings?.asr_enabled === false || switchingCharacterSignal.value) {
      asr.cancelRecording();
    }
  }, [liveVoice.liveCallActive, config?.voice_settings?.asr_enabled, switchingCharacterSignal.value, asr.cancelRecording]);
  useLayoutEffect(() => {
    asr.cancelRecording();
  }, [scope, timelineGeneration.value, asr.cancelRecording]);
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
  const isRemote = remoteSession.remote;
  const canManageHistory = !isRemote || remoteSession.permission === "full_control";
  const [memoryAction, setMemoryAction] = useState<MemoryAction | null>(null);
  const canOpenLibrary = !!activeSession?.is_primary_companion && !activeSession.is_test_session &&
    canManageHistory && !remoteLocked && !switchingCharacterSignal.value && !!config &&
    config.memory_settings?.engine_version !== "legacy";
  const sourceMatches = (action: MemoryAction) => canOpenLibrary && activeSession &&
    activeSession.id === action.message.session_id && activeSession.active_branch_id === action.message.branch_id &&
    messages.some(m=>m.id===action.message.id && !m.is_hidden && m.swipes.some(s=>
      s.swipe_index===m.active_swipe_index && s.id===action.swipe.id && s.display_text===action.swipe.display_text));
  const activeMemorySource = memoryAction && sourceMatches(memoryAction) ? memoryAction : null;
  useLayoutEffect(()=>{
    if (!activeMemorySource && memoryAction) setMemoryAction(null);
    if (!settingsOpen || !canOpenLibrary) discardMemoryLink();
  },[memoryAction,activeMemorySource,settingsOpen,canOpenLibrary]);
  const openLibrary = (link: MemoryLink) => {
    if (!canOpenLibrary || !activeSession || !currentSession()) return;
    placeMemoryLink(activeSession.character_id,activeSession.id,link);
    setMemoryAction(null);
    setSettingsTab("memory");
    setSettingsOpen(true);
  };
  const onMemoryAction = (action: MemoryAction) => {
    if (!sourceMatches(action)) return;
    const text = action.selected || action.swipe.display_text.trim();
    if (action.mode === "draft" && text.length <= 2000) {
      openLibrary({kind:"draft",id:"",text,message_id:action.message.id,swipe_id:action.swipe.id});
    } else {
      setMemoryAction(action);
    }
  };
  const preloadAsr = !!config && !isRemote && !voiceHint && !health?.safe_mode && health?.asr_ready === true &&
    config.voice_settings?.asr_preload !== false && isDesktopApp();
  useEffect(() => {
    if (!preloadAsr) return;
    // Let the chat, stage and typing controls come up first.
    const timer = window.setTimeout(() => {
      if (!document.hidden && !liveCall.current && !recordingVoice.current) prepareAsr(true);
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
    isRemote: remoteSession.remote,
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

  const loadCharacter = useCallback(async (preferredSession?: string) => {
    const sequence = ++refreshSequence.current;
    setExtrasFailed([]);
    const core = Promise.all([api.getActiveCharacter(), api.getConfig(), api.listSessions()]);
    const attachExtras = prepareCharacterExtras();
    const [meta, cfg, sl] = await core;
    if (sequence !== refreshSequence.current) return false;
    const sessions = sl.sessions || [];
    let initialSession = preferredSession;
    let deepLinked = false;
    if (initialSession === undefined) {
      const queuedDeepLink = pendingDeepLinkSessionRef.current;
      pendingDeepLinkSessionRef.current = "";
      const bridgePending = typeof window !== "undefined"
        ? window.__TAVERN_MOBILE_BRIDGE__?.consumePendingSessionId?.()?.trim() || ""
        : "";
      const hashSession = parseSessionHash();
      initialSession = queuedDeepLink || bridgePending || hashSession || undefined;
      deepLinked = Boolean(queuedDeepLink || bridgePending || hashSession);
    }
    const rememberedSession = initialSession ?? lastConversation(meta.id);
    const session = sessions.find((item) => item.id === rememberedSession) || sessions[0];
    if (sequence !== refreshSequence.current) return false;
    let detail = session ? await api.getSession(session.id) : null;
    if (sequence !== refreshSequence.current) return false;
    if (deepLinked && initialSession && detail?.session.id !== initialSession && !pendingDeepLinkSessionRef.current) {
      pendingDeepLinkSessionRef.current = initialSession;
    }
    while (pendingDeepLinkSessionRef.current) {
      const lateDeepLink = pendingDeepLinkSessionRef.current;
      pendingDeepLinkSessionRef.current = "";
      if (lateDeepLink === detail?.session.id) {
        deepLinked = true;
        continue;
      }
      try {
        const lateDetail = await api.getSession(lateDeepLink);
        if (sequence !== refreshSequence.current) return false;
        detail = lateDetail;
        deepLinked = true;
      } catch {
        if (sequence !== refreshSequence.current) return false;
      }
    }
    if (meta.id && ((cfg.active_character_id && cfg.active_character_id !== meta.id)
      || sessions.some(item => item.character_id && item.character_id !== meta.id)
      || (detail?.session.character_id && detail.session.character_id !== meta.id))) {
      throw new Error("读取期间角色包发生了切换，请重试。");
    }
    const nextSessions = detail && !sessions.some((item) => item.id === detail.session.id)
      ? [detail.session, ...sessions]
      : sessions;
    batch(() => {
      activeCharacterSignal.value = meta?.id ? meta : null;
      configSignal.value = cfg;
      if (healthSignal.peek()?.active_character_id !== meta.id) healthSignal.value = null;
      sessionsSignal.value = nextSessions;
      activeSessionSignal.value = null;
      messagesSignal.value = [];
      branchesSignal.value = [];
      if (detail) applySessionDetailToStore(detail);
      else closeConversationDraft();
    });
    attachExtras(meta.id, () => sequence === refreshSequence.current && activeCharacterSignal.peek()?.id === meta.id,
      issue => setExtrasFailed(prev => [...prev, issue]));
    if (deepLinked) {
      setSettingsOpen(false);
      setInspectorOpen(false);
    }
    setAuthorNoteDraft(detail?.session.author_note || "");
    document.title = appTitle.peek();
    return true;
  }, []);

  const retrySequence = useRef(0);
  const lockRemote = useCallback(() => {
    setRemoteSession({ remote: true, authenticated: false, permission: "chat_only", device: null });
    setRemoteLocked(true);
  }, []);

  useLayoutEffect(() => {
    if (!remoteLocked) return;
    // Invalidate late settings, history and media completions before unlocking
    // with a different device. Drafts remain stored for the original conversation.
    ++refreshSequence.current;
    ++retrySequence.current;
    reconcile.current = null;
    pendingDeepLinkSessionRef.current = "";
    actions.cancelSessionReads();
    window.dispatchEvent(new Event("tavern:companion-stop"));
    audioPlayer.abortAll();
    mascotAudio.current?.pause();
    stopSinging("switch");
    batch(() => {
      characterGeneration.value++;
      charactersSignal.value = [];
      clearWorkspace();
    });
    setSettingsOpen(false);
    setRestoredCard(null);
    setAuthorNoteOpen(false);
    setAuthorNoteDraft("");
    setInspectorOpen(false);
    setSwitchNotice("");
    setExtrasFailed([]);
    document.title = FRAMEWORK_TITLE;
  }, [remoteLocked, actions, audioPlayer]);

  const retryLoad = useCallback(async () => {
    const request = ++retrySequence.current;
    const pending = reconcile.current;
    setWorkspaceError("");
    const attempts = pending ? 2 : 1;
    for (let attempt = 0; attempt < attempts; attempt++) {
      try {
        try {
          const sess = await apiRemote.getSession();
          if (request !== retrySequence.current) return;
          setRemoteSession(sess);
          if (sess.remote && !sess.authenticated) {
            setRemoteLocked(true);
            return;
          }
          setRemoteLocked(false);
        } catch {
          // If session check transiently fails, proceed to standard character load error handling.
        }
        let previous = false;
        if (pending) {
          const observed = await api.getActiveCharacter();
          if (request !== retrySequence.current) return;
          if (!observed.id) throw new Error("服务尚未返回当前角色包");
          activeCharacterSignal.value = observed;
          document.title = appTitle.peek();
          announceCharacter(observed.id);
          previous = observed.id === pending.previousId;
          setRestoredCard(previous ? { packId: observed.id, card: pending.card } : null);
          setSwitchNotice(observed.id === pending.requestedId ? "" : `切换未完成，当前为${observed.display_name}。${pending.reason}`);
        }
        if (!await loadCharacter(previous ? pending?.sessionId : undefined) || request !== retrySequence.current) return;
        if (pending && previous && activeCharacterSignal.value?.id === pending.previousId && activeSessionSignal.value?.id === pending.sessionId) {
          setAuthorNoteDraft(pending.note);
          setAuthorNoteOpen(pending.noteOpen);
        }
        reconcile.current = null;
        return;
      } catch (error) {
        if (request !== retrySequence.current) return;
        if ((error as { status?: number })?.status === 401) {
          lockRemote();
          return;
        }
        if (attempt + 1 === attempts) {
          const errMsg = uiError("角色资料没能打开，请重试。", error);
          setWorkspaceError(errMsg);
          if (error instanceof TypeError && window.__TAVERN_MOBILE_BRIDGE__?.reportBackendOffline) {
            // A malformed response or a single HTTP error does not mean the PC went offline.
            void api.health(AbortSignal.timeout(5000)).catch(probe => {
              if (request === retrySequence.current && (probe instanceof TypeError || probe?.name === "TimeoutError")) {
                window.__TAVERN_MOBILE_BRIDGE__?.reportBackendOffline?.("电脑端未开启远程访问或暂未在线");
              }
            });
          }
        }
        else await new Promise((done) => window.setTimeout(done, 150));
      }
    }
  }, [loadCharacter, lockRemote]);

  useEffect(() => {
    void retryLoad();
    const onStorage = (event: StorageEvent) => {
      syncDraftFromStorage(event);
      if (isCharacterKey(event.key) && event.newValue !== activeCharacterSignal.value?.id) window.location.reload();
    };
    window.addEventListener("storage", onStorage);
    return () => {
      ++refreshSequence.current;
      ++retrySequence.current;
      window.removeEventListener("storage", onStorage);
    };
  }, [retryLoad]);

  useEffect(() => {
    let checking = false;
    const onUnauthorized = () => {
      if (remoteLocked || checking) return;
      checking = true;
      const attempt = retrySequence.current;
      void apiRemote.getSession().then((sess) => {
        if (attempt === retrySequence.current && sess.remote && !sess.authenticated) lockRemote();
      }).catch(() => {}).finally(() => { checking = false; });
    };
    window.addEventListener("tavern:remote-unauthorized", onUnauthorized);
    return () => window.removeEventListener("tavern:remote-unauthorized", onUnauthorized);
  }, [remoteLocked, lockRemote]);

  useEffect(() => {
    const jumpToSession = (sessionId: string) => {
      const clean = String(sessionId || "").trim();
      if (!clean) return;
      if (remoteLocked || !configSignal.peek()) {
        pendingDeepLinkSessionRef.current = clean;
        return;
      }
      setSettingsOpen(false);
      setInspectorOpen(false);
      audioPlayer.abortAll();
      void actions.selectSession(clean).then(() => actions.syncSessionsList(false));
    };
    window.__TAVERN_OPEN_SESSION__ = jumpToSession;
    const onHashChange = () => {
      const sid = parseSessionHash();
      if (sid) jumpToSession(sid);
    };
    window.addEventListener("hashchange", onHashChange);
    return () => {
      window.removeEventListener("hashchange", onHashChange);
      if (window.__TAVERN_OPEN_SESSION__ === jumpToSession) {
        delete window.__TAVERN_OPEN_SESSION__;
      }
    };
  }, [actions, audioPlayer, remoteLocked]);

  const switchCharacter = async (id: string, card: CharacterCard | null = null,
      observed?: Awaited<ReturnType<typeof api.getActiveCharacter>>) => {
    if (switchingCharacterSignal.value || id === activeCharacter?.id) return;
    setSwitchTarget(observed?.display_name || charactersSignal.peek().find(pack => pack.id === id)?.display_name || id);
    beginCharacterSwitch();
    const generation = characterGeneration.peek();
    actions.cancelSessionReads();
    ++refreshSequence.current;
    ++retrySequence.current;
    setSwitchNotice("");
    setRestoredCard(null);
    try {
      let switched: Awaited<ReturnType<typeof api.switchActiveCharacter>> | null = null;
      try {
        switched = observed ? {character: observed, health: await api.health(), ok: true} : await api.switchActiveCharacter(id);
      } catch (error) {
        // A lost HTTP response does not tell us whether the server applied the switch.
        if (generation !== characterGeneration.peek()) return;
        reconcile.current = {
          previousId: activeCharacter?.id, requestedId: id, reason: uiError("请重新选择角色。", error), sessionId: activeSession?.id,
          note: authorNoteDraft, noteOpen: authorNoteOpen, card,
        };
      }
      if (generation !== characterGeneration.peek()) return;
      audioPlayer.abortAll();
      mascotAudio.current?.pause();
      clearWorkspace(switched);
      setAuthorNoteOpen(false);
      setAuthorNoteDraft("");
      setInspectorOpen(false);
      setSettingsTab(observed ? "plugins" : "card");
      document.title = appTitle.peek();
      announceCharacter(switched?.character.id || `verifying-${Date.now()}`);
      await retryLoad();
    } finally {
      setSwitchTarget("");
      switchingCharacterSignal.value = false;
    }
  };

  const refreshAfterPluginChange = async () => {
    const observed = await api.getActiveCharacter();
    if (observed.id !== activeCharacterSignal.peek()?.id) await switchCharacter(observed.id, null, observed);
    else await loadCharacter(activeSessionSignal.peek()?.id);
  };

  useLayoutEffect(() => {
    if (remoteLocked || !activeSession?.id || switchingCharacterSignal.value) return;
    const unsubscribe = subscribeSessionEvents(activeSession.id, {
      audioPlayer,
      onAsrStopped: () => { liveVoice.stopLiveCall(); asr.cancelRecording(); },
      onAccessRevoked: lockRemote,
      onStreamClosed: () => {
        if (isRemote) window.dispatchEvent(new Event("tavern:remote-unauthorized"));
      },
      onRefreshSession: (sid) => void actions.refreshSession(sid),
      onSyncSessions: () => void actions.syncSessionsList(false),
      onAvatarEvent: (evt) => avatarAdapterRef.current?.onStateEvent(evt),
      onPluginsChanged: () => { void refreshAfterPluginChange().catch(error =>
        reportClientError("settings", "插件切换后刷新角色失败", error)); },
    });
    return () => {
      unsubscribe();
      audioPlayer.abortAll();
      avatarAdapterRef.current?.onAwaitingReply?.(false);
    };
  }, [activeSession?.id, activeSession?.active_branch_id, timelineGeneration.value, characterGeneration.value,
      switchingCharacterSignal.value, audioPlayer, actions, remoteLocked, isRemote, lockRemote,
      liveVoice.stopLiveCall, asr.cancelRecording]);

  if (remoteLocked) return <RemoteLockOverlay open onUnlocked={retryLoad} />;

  const mascotUrl =
    ts?.corner_mascot_type === "waist"
      ? themes?.shared?.pet_waist_url
      : ts?.corner_mascot_type === "cutout"
      ? studioCutoutUrl
      : themes?.shared?.chibi_url;
  const avatarThumb = activeCharacter?.cover_image_url || themes?.shared?.avatar_url || "";
  const showAsciiPathWarn =
    !isRemote && !pathWarnDismissed && health?.is_ascii_path === false &&
    !health.tts_ready && Boolean(health.tts_error) &&
    (health.tts_engine === "gsv" || health.tts_requested_engine === "gsv");

  const is3dStageActive = showCutoutLayer && effectiveAdapterId === "unity_stage";
  const isStaticPortrait = showCutoutLayer && effectiveAdapterId === "portrait_2d";

  return (
    <div
      class="app-shell"
      data-illustrated={Boolean(wallpaperUrl)}
      data-stage-mode={is3dStageActive ? "3d" : "2d"}
      data-portrait={isStaticPortrait ? "true" : undefined}
      data-portrait-backdrop={isStaticPortrait && !ts?.portrait_2d_url && studioCutoutUrl ? "true" : undefined}
      data-live2d={showCutoutLayer && effectiveAdapterId === "live2d_web" ? "true" : undefined}
      data-portrait-3d={portrait3dLayout}
    >
      {Boolean(wallpaperUrl) && (
        <div key="wallpaper" class={`bg-canvas-layer mode-${bgMode} fit-${ts?.bg_fit || "cover"}`} aria-hidden="true"
          style={{
            "--bg-opacity": String(ts?.bg_opacity ?? DEFAULT_APPEARANCE.bg_opacity),
            "--bg-blur": `${Number(ts?.bg_blur_px ?? DEFAULT_APPEARANCE.bg_blur_px)}px`,
            "--bg-focal": (!ts?.bg_image_url && themePack?.focalPoint) || ts?.bg_focal || "50% 45%",
          }}>
          <img src={wallpaperUrl} alt="" decoding="async" />
        </div>
      )}
      {showCutoutLayer && <div key="character-stage" ref={stageContainerRef} class="studio-cutout-layer"
        aria-hidden={effectiveAdapterId === "unity_stage" || effectiveAdapterId === "live2d_web" ? undefined : true} />}

      {isDesktopApp() && <DesktopCloseDialog mic={desktopMic} screen={vision.screenActive} camera={desktopCamera} />}
      <TopBar
        liveCompanion={liveCompanion}
        onOpenCompanionSettings={panel => { setSettingsTab(panel); setSettingsOpen(true); }}
        avatarThumb={isMiniMode || narrowHeader ? "" : previewImageUrl(packAssetUrl(avatarThumb, activeCharacter?.id), 128)}
        health={health}
        sessions={sessions}
        activeSession={activeSession}
        config={config}
        resolvedMode={resolvedMode}
        chatLayoutMode={effectiveLayoutMode}
        onSelectSession={(sid) => { audioPlayer.abortAll(); void actions.selectSession(sid); }}
        onCreateSession={() => void actions.createSession(activeCharacter?.default_session_title || "新对话")}
        onToggleThemeMode={async (origin) => {
          if (!config) return;
          const nextApp = resolvedMode === "dark" ? "light" : "dark";
          let pending: Promise<void> | undefined;
          runSafeViewTransition(() => {
            document.documentElement.dataset.theme = nextApp;
            pending = patchVisualConfigOptimistic({
              active_theme_id: nextApp,
              theme_settings: { appearance: nextApp },
            }, currentPack);
          }, origin);
          await pending?.catch(() => {});
        }}
        onToggleLayoutMode={toggleLayoutMode}
        onOpenSettings={() => { setSettingsTab("interface"); setSettingsOpen(true); }}
        onOpenVoiceSettings={() => { setSettingsTab("voice"); setSettingsOpen(true); }}
        onOpenBgmSettings={() => { setSettingsTab("bgm"); setSettingsOpen(true); }}
        onOpenSongbook={() => { setSettingsTab("songs"); setSettingsOpen(true); }}
        remoteSession={remoteSession}
        isRemoteOrMobile={mobileRemote.isRemoteOrMobile}
        mobileStageEnabled={mobileRemote.mobileStageEnabled}
        onToggleMobileStage={mobileRemote.toggleMobileStage}
        remoteStageHd={mobileRemote.remoteStageHd}
        onToggleRemoteStageHd={mobileRemote.toggleRemoteStageHd}
        connectionInfo={mobileRemote.connectionInfo}
        has3dModels={has3dModels}
        onOpenRemoteSettings={() => { setSettingsTab("remote"); setSettingsOpen(true); }}
      />

      <main class="chat-stage-full" aria-label="对话区">
        {is3dStageActive && effectiveLayoutMode !== "galgame" && (
          <div class="portrait-stage-layout-bar" role="group" aria-label="竖屏 3D 布局">
            <button
              type="button"
              aria-pressed={portrait3dLayout === "split"}
              onClick={() => setPortrait3dLayout("split")}
            >
              分屏
            </button>
            <button
              type="button"
              aria-pressed={portrait3dLayout === "subtitle"}
              onClick={() => setPortrait3dLayout("subtitle")}
            >
              字幕
            </button>
            <button
              type="button"
              aria-pressed={portrait3dLayout === "full"}
              onClick={() => setPortrait3dLayout("full")}
            >
              全屏对话
            </button>
          </div>
        )}
        {workspaceError && <div class="top-banner-warn" role="alert"><span>{workspaceError}</span>
          <button type="button" onClick={() => void retryLoad()}>重试</button><button type="button" onClick={openDiagnostics}>查看日志</button></div>}
        {!isRemote && !remoteLocked && !isMiniMode && !workspaceError && !showAsciiPathWarn && !switchTarget && !extrasFailed.length
          && (config?.update_settings?.auto_check_enabled || config?.update_settings?.auto_update_enabled) &&
          <UpdateNotice paused={settingsOpen} onOpen={() => { setSettingsTab("about"); setSettingsOpen(true); }} />}
        {extrasFailed.length > 0 && config && !workspaceError && !showAsciiPathWarn && !switchTarget &&
          <div class="top-banner-warn extra-warning" role="status">
            <span>{extrasFailed.map(f => f.label).join("、")}暂不可用，可以继续聊天。</span>
            <button type="button" onClick={() => {
              setExtrasFailed([]);
              for (const issue of extrasFailed) issue.retry();
            }}>{extrasFailed.length === 1 ? "重试" + extrasFailed[0].label : "重试加载"}</button>
            <button type="button" aria-label="关闭资源提示" class="top-banner-close" onClick={() => setExtrasFailed([])}>×</button>
          </div>}
        {showAsciiPathWarn && !workspaceError && !switchTarget && (
          <div class="top-banner-warn" role="status">
            <span>
              GPT-SoVITS 启动失败。请先检查语音设置，若日志提示路径错误，再尝试使用纯英文目录。
            </span>
            <button
              type="button"
              class="top-banner-close"
              aria-label="关闭路径提示"
              onClick={() => {
                setPathWarnDismissed(true);
                try {
                  writeProfileItem(window.localStorage, "ytavern_dismiss_ascii_warn", "1");
                } catch {
                  // ignore storage errors
                }
              }}
            >
              ×
            </button>
          </div>
        )}

        {switchTarget && (!settingsOpen || !config) &&
          <div class="top-banner-warn" role="status">正在切换到「{switchTarget}」…</div>}
        {config?.show_model_setup && !isRemote && !isMiniMode && !workspaceError && !showAsciiPathWarn
          && effectiveLayoutMode === "bubble" && !characterGeneration.value && sessions.length === 1 && activeSession
          && !config.providers?.some(p => p.has_api_key) && messages.length <= 1
          && messages.every(m => m.seq === 0 && m.role === "assistant") && (
          <ModelSetupPrompt sessionId={activeSession.id}
            onOpen={() => { setSettingsTab("model"); setSettingsOpen(true); }} />
        )}

        {effectiveLayoutMode === "galgame" ? (
          <GalgameStageView
            canManageHistory={canManageHistory}
            onMemoryAction={onMemoryAction}
            key={`galgame-${scope}`}
            messages={messages}
            streamingMsgId={streamingMsgIdSignal.value}
            activeSegment={activeSegmentSignal.value}
            showThoughtInline={Boolean(config?.theme_settings?.show_thought_inline)}
            onSwipe={async (msgId, delta) => {
              if (!activeSession || !currentSession()) return;
              audioPlayer.abortAll();
              try {
                await api.swipeMessage(msgId, { delta });
                if (currentSession()) await actions.refreshSession(activeSession.id);
              } catch (err) {
                if (currentSession()) statusNoticeSignal.value = uiError("切换回复版本失败，请重试。", err);
              }
            }}
            onRegenerate={(msgId) => void actions.handleRegenerate(msgId)}
            onSynthesize={(msgId, swipeId, segIdx) => void actions.handleSynthesize(msgId, swipeId, segIdx)}
            onReplayAudio={(msgId, swipeId, segIdx) => void actions.handleReplayAudio(msgId, swipeId, segIdx)}
            onEditSave={async (msgId, raw, thought) => {
              if (!activeSession || !currentSession()) return false;
              try {
                await api.editMessage(msgId, { raw_content: raw, thought_text: thought });
                if (currentSession()) await actions.refreshSession(activeSession.id);
                return true;
              } catch (err) {
                if (currentSession()) statusNoticeSignal.value = uiError("保存修改失败，请重试。", err);
                return false;
              }
            }}
            onToggleHide={async (msgId, hide) => {
              if (!activeSession || !currentSession()) return;
              try {
                await api.editMessage(msgId, { is_hidden: hide });
                if (currentSession()) await actions.refreshSession(activeSession.id);
              } catch (err) {
                if (currentSession()) statusNoticeSignal.value = uiError("更新消息可见性失败，请重试。", err);
              }
            }}
            onDelete={async (msgId, truncateAfter) => {
              if (!activeSession || !currentSession()) return;
              try {
                await api.deleteMessage(msgId, truncateAfter);
                if (currentSession()) await actions.refreshSession(activeSession.id);
              } catch (err) {
                if (currentSession()) statusNoticeSignal.value = uiError("删除消息失败，请重试。", err);
              }
            }}
            onBranchFrom={(msgId, cp) => void actions.handleBranchFrom(msgId, cp)}
            onExportMessageAudio={(msgId) => void messageExport.start(msgId)}
            onExitGalgame={toggleLayoutMode}
          />
        ) : (
        <MessageList
          onMemoryAction={onMemoryAction}
          canManageHistory={canManageHistory}
          key={scope}
          messages={messages}
          streamingMsgId={streamingMsgIdSignal.value}
          activeSegment={activeSegmentSignal.value}
          autoCollapseThought={config?.theme_settings?.auto_collapse_thought ?? true}
          showThoughtInline={Boolean(config?.theme_settings?.show_thought_inline)}
          onSwipe={async (msgId, delta) => {
            if (!activeSession || !currentSession()) return;
            audioPlayer.abortAll();
            try {
              await api.swipeMessage(msgId, { delta });
              if (currentSession()) await actions.refreshSession(activeSession.id);
            } catch (err) {
              if (currentSession()) statusNoticeSignal.value = uiError("切换回复版本失败，请重试。", err);
            }
          }}
          onRegenerate={(msgId) => void actions.handleRegenerate(msgId)}
          onSynthesize={(msgId, swipeId, segIdx) => void actions.handleSynthesize(msgId, swipeId, segIdx)}
          onReplayAudio={(msgId, swipeId, segIdx) => void actions.handleReplayAudio(msgId, swipeId, segIdx)}
          onEditSave={async (msgId, raw, thought) => {
            if (!activeSession || !currentSession()) return false;
            try {
              await api.editMessage(msgId, { raw_content: raw, thought_text: thought });
              if (currentSession()) await actions.refreshSession(activeSession.id);
              return true;
            } catch (err) {
              if (currentSession()) statusNoticeSignal.value = uiError("保存修改失败，请重试。", err);
              return false;
            }
          }}
          onToggleHide={async (msgId, hide) => {
            if (!activeSession || !currentSession()) return;
            try {
              await api.editMessage(msgId, { is_hidden: hide });
              if (currentSession()) await actions.refreshSession(activeSession.id);
            } catch (err) {
              if (currentSession()) statusNoticeSignal.value = uiError("更新消息可见性失败，请重试。", err);
            }
          }}
          onDelete={async (msgId, truncateAfter) => {
            if (!activeSession || !currentSession()) return;
            try {
              await api.deleteMessage(msgId, truncateAfter);
              if (currentSession()) await actions.refreshSession(activeSession.id);
            } catch (err) {
              if (currentSession()) statusNoticeSignal.value = uiError("删除消息失败，请重试。", err);
            }
          }}
          onBranchFrom={(msgId, cp) => void actions.handleBranchFrom(msgId, cp)}
          onExportMessageAudio={(msgId) => void messageExport.start(msgId)}
        />
        )}

        {activeCharacter?.corner_mascot_enabled && ts?.show_corner_mascot && mascotUrl && (
          <CornerPetWidget
            imgRef={mascotImgRef}
            mascotUrl={packAssetUrl(mascotUrl, activeCharacter.id)}
            side={ts?.corner_mascot_side || "right"}
            sizePx={Number(ts?.corner_mascot_size ?? 112)}
            strollEnabled={ts?.corner_mascot_stroll ?? true}
            hasRightCutout={showCutoutLayer}
            isBusy={isBusySignal.value}
            isSpeaking={isSpeakingSignal.value}
            stateHint={mascotStateHintSignal.value}
            onTapSfx={() => {
              const clip = Object.values(characterSoundsSignal.value).flat()[0];
              if (clip && !isSpeakingSignal.value && config?.voice_settings?.allow_soundboard !== false) {
                mascotAudio.current?.pause();
                const a = new Audio(soundboardUrl(clip, activeCharacter.id));
                mascotAudio.current = a;
                a.volume = 0.4;
                const finish = () => { if (mascotAudio.current === a) setMascotPlaying(false); };
                a.onpause = a.onended = a.onerror = finish;
                setMascotPlaying(true);
                void a.play().catch(finish);
              }
            }}
            onToggleStroll={async () => {
              if (!config) return;
              try {
                await patchCurrentConfig({
                  theme_settings: { corner_mascot_stroll: !(ts?.corner_mascot_stroll ?? true) },
                }, currentPack);
              } catch (err) {
                if (currentPack()) statusNoticeSignal.value = uiError("更新挂件设置失败，请重试。", err);
              }
            }}
            onHide={async () => {
              if (!config) return;
              try {
                await patchCurrentConfig({
                  theme_settings: { show_corner_mascot: false },
                }, currentPack);
              } catch (err) {
                if (currentPack()) statusNoticeSignal.value = uiError("隐藏挂件失败，请重试。", err);
              }
            }}
          />
        )}

        <SingingSubtitleBar
          anchor={ts?.singing_bar_anchor || "composer"}
          isMiniMode={isMiniMode}
          isGalgame={effectiveLayoutMode === "galgame"}
          onAnchorChange={(nextAnchor) => {
            if (!configSignal.peek()) return;
            void patchVisualConfigOptimistic({ theme_settings: { singing_bar_anchor: nextAnchor } }, currentPack).catch(() => {});
          }}
        />
        <ComposerBar
          canManageHistory={canManageHistory}
          draftText={composerDraft.value.text}
          attachments={composerDraft.value.attachments}
          quickReplies={normalizeQuickReplies(config?.quick_replies)}
          activeModelId={modelUnavailable ? "重新选择模型" : modelId || ""}
          needsModelKey={!modelUnavailable && needsModelKey(provider)}
          authorNoteOpen={authorNoteOpen}
          authorNoteDraft={authorNoteDraft}
          hasAuthorNote={Boolean(activeSession?.author_note)}
          autoPlayTts={config?.voice_settings?.auto_play ?? true}
          ttsUnavailable={health?.tts_ready === false}
          isBusy={isBusySignal.value}
          isSpeaking={isSpeakingSignal.value}
          pendingSpeech={pendingSpeechSignal.value}
          hasActiveSession={Boolean(activeSession) && !switchingCharacterSignal.value}
          statusNotice={exportFeedback?.notice || statusNoticeSignal.value || config?.storage_warning || draftStorageWarning.value}
          downloads={canManageHistory ? exportFeedback?.files : undefined}
          onRetryReply={id => void actions.handleRegenerate(id)}
          onDismissNotice={exportFeedback ? messageExport.clear : statusNoticeSignal.value ? () => {
            clearReplyFailure();
            statusNoticeSignal.value = "";
          } : undefined}
          asrEnabled={!liveVoice.liveCallActive && Boolean(health?.asr_ready) && config?.voice_settings?.asr_enabled !== false}
          isRecordingAsr={asr.isRecordingAsr}
          recordingHint={asr.hint}
          onAsrPointerDown={asr.startRecording}
          onAsrPointerUp={asr.stopRecording}
          onAsrCancel={asr.cancelPress}
          onDraftChange={(text) => { if (currentSession()) updateComposerDraft({ text }); }}
          onAttachmentsChange={(attachments) => { if (currentSession()) updateComposerDraft({ attachments }); }}
          onSend={(override) => {
            if (!messageExport.feedback?.pending) messageExport.clear();
            void actions.handleSend(override);
          }}
          onAbort={() => void actions.handleAbort()}
          onAuthorNoteDraftChange={setAuthorNoteDraft}
          onSaveAuthorNote={async () => {
            if (!activeSession || !currentSession()) return;
            try {
              await api.patchSession(activeSession.id, { author_note: authorNoteDraft });
              if (!currentSession()) return;
              await actions.refreshSession(activeSession.id);
              if (currentSession()) setAuthorNoteOpen(false);
            } catch (err) {
              if (currentSession()) statusNoticeSignal.value = uiError("保存便签失败，请重试。", err);
            }
          }}
          onToggleAuthorNote={() => setAuthorNoteOpen(!authorNoteOpen)}
          onOpenInspector={() => setInspectorOpen(true)}
          onToggleAutoPlayTts={async (nextVal) => {
            if (!config) return;
            try {
              await patchCurrentConfig({
                voice_settings: { auto_play: nextVal, auto_play_adaptive: false },
              }, currentPack);
            } catch (err) {
              if (currentPack()) statusNoticeSignal.value = uiError("更新语音设置失败，请重试。", err);
            }
          }}
          onQuickCreateBranch={(cp) => void actions.handleBranchFrom(undefined, cp)}
          onOpenSettingsTab={(t) => { setSettingsTab(t); setSettingsOpen(true); }}
          onUploadError={(msg) => { if (currentSession()) statusNoticeSignal.value = msg; }}
          onTypingActivity={handleTypingActivity}
        />
      </main>

      {activeSession && (
        <PromptInspectorModal open={inspectorOpen} sessionId={activeSession.id} draftText={composerDraft.value.text} attachments={composerDraft.value.attachments} onClose={() => setInspectorOpen(false)} />
      )}

      {activeSession && activeMemorySource &&
        <ChatMemoryDialog action={activeMemorySource} close={()=>setMemoryAction(null)}
          open={openLibrary} character={activeSession.character_id}/>}

      {(config || (settingsOpen && settingsTab === "diagnostics")) && (
        <SettingsDrawer
          key={activeCharacter?.id || "initial"}
          onSwitchCharacter={switchCharacter}
          onPluginsChanged={refreshAfterPluginChange}
          switchNotice={switchNotice}
            switchTarget={switchTarget}
          initialCard={restoredCard?.packId === activeCharacter?.id ? restoredCard?.card : null}
          open={settingsOpen} initialTab={settingsTab}
          liveCompanion={liveCompanion}
          themePack={themePack} config={config} themes={themes}
          session={activeSession} sessions={sessions} branches={branches} health={health}
          onClose={() => setSettingsOpen(false)}
          onConfigUpdated={(cfg) => { if (currentPack()) configSignal.value = cfg; }}
          onThemesUpdated={(th) => { if (currentPack()) themesSignal.value = th; }}
          onSessionReload={() => { if (activeSession && currentSession()) void actions.refreshSession(activeSession.id); }}
          onSelectSession={async (sid) => {
            if (!currentPack()) return;
            audioPlayer.abortAll();
            return actions.selectSession(sid);
          }}
          onSessionsChanged={() => { if (currentPack()) void actions.syncSessionsList(true); }}
          onPlayAuditionUrl={(url) => { if (currentPack()) { audioPlayer.unlock(); void audioPlayer.playSingleUrl(url); } }}
          onPrepareAudition={() => audioPlayer.unlock()}
          onStopAudition={() => audioPlayer.stopAudition()}
          onPlayAuditionSequence={(urls) => { if (currentPack()) { audioPlayer.unlock(); void audioPlayer.playSequence(urls); } }}
          avatarStageStatus={stageStatus}
          onPlayAvatarMotion={(m) => void avatarAdapterRef.current?.playMotion?.(m.url, m.name)}
          onStopAvatarMotion={() => avatarAdapterRef.current?.stopMotion?.()}
          onResetAvatarPose={resetAvatarPose}
          onTriggerAvatarCue={(k) => avatarAdapterRef.current?.triggerCue?.(k)}
          remoteSession={remoteSession}
          onRemoteStatusChanged={() => {
            void api.health().then((h) => {
              if (currentPack()) healthSignal.value = h;
            }).catch(() => {});
          }}
          onRemoteLogout={lockRemote}
        />
      )}
      {config && (
        <AvatarStageControls
          visible={showCutoutLayer}
          hideModeSlider={mobileRemote.isRemoteOrMobile}
          chatOnly={isRemote && remoteSession.permission === "chat_only"}
          onReconnectStream={() => avatarAdapterRef.current?.reconnectStream?.()}
          effectiveAdapterId={effectiveAdapterId}
          has3dModels={has3dModels}
          hasLive2dModels={hasLive2dModels}
          cameraPreset={effectiveAdapterId === "unity_stage" ? outfitTuning.camera_preset : tuning.camera_preset}
          physicsMode={outfitTuning.physics_mode}
          selectedManifest={selectedManifest}
          stageManifests={stageManifests}
          live2dManifests={live2dManifests}
          live2dInfo={live2dInfo}
          motions={selectedManifest?.motions || []}
          status={stageStatus}
          themes={themes}
          themeSettings={ts}
          studioCutoutUrl={studioCutoutUrl}
          onSelectCameraPreset={(p) => void setCameraPreset(p)}
          onPatchOutfitOverrides={(outfitId, patch) => patchOutfitOverrides(outfitId, patch)}
          onSwitchModel={(mid) => void switchModel(mid)}
          onPlayMotion={(m) => void avatarAdapterRef.current?.playMotion?.(m.url, m.name)}
          onStopMotion={() => avatarAdapterRef.current?.stopMotion?.()}
          onResetPose={resetAvatarPose}
          onTriggerAction={(action) => avatarAdapterRef.current?.triggerAction?.(action)}
          onTriggerCue={(k) => avatarAdapterRef.current?.triggerCue?.(k)}
          onSetLive2DExpression={(exprId) => avatarAdapterRef.current?.setLive2DExpression?.(exprId)}
          onSetLive2DClip={(clipId) => avatarAdapterRef.current?.setLive2DClip?.(clipId)}
          onSetLive2DPose={(group, entry) => avatarAdapterRef.current?.setLive2DPose?.(group, entry)}
          onSetLive2DView={(name) => avatarAdapterRef.current?.setLive2DView?.(name)}
          onSetLive2DAdvanced={(enabled) => avatarAdapterRef.current?.setLive2DAdvanced?.(enabled)}
          onSwitchTo3D={() => {
            if (mobileRemote.isRemoteOrMobile) {
              mobileRemote.setMobileStageEnabled(true);
              return;
            }
            void switchTo3D();
          }}
          onSwitchToLive2D={() => {
            void switchToLive2D();
          }}
          onSwitchTo2D={() => {
            if (mobileRemote.isRemoteOrMobile) {
              mobileRemote.setMobileStageEnabled(false);
              return;
            }
            void switchTo2D();
          }}
          onPatchTheme={(patch) => {
            const cur = configSignal.value;
            if (!cur) return;
            void patchCurrentConfig({ theme_settings: patch }, currentPack);
          }}
          onThemesUpdated={(th) => { if (currentPack()) themesSignal.value = th; }}
          onOpenAvatarSettings={() => { setSettingsTab(effectiveAdapterId === "unity_stage" ? "stage" : "avatar"); setSettingsOpen(true); }}
        />
      )}
    </div>
  );
}
