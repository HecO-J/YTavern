import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "preact/hooks";
import { AvatarStageControls } from "./components/AvatarStageControls";
import { DesktopCloseDialog } from "./components/DesktopCloseDialog";
import { ComposerBar } from "./components/ComposerBar";
import { CornerPetWidget } from "./components/CornerPetWidget";
import { GalgameStageView } from "./components/GalgameStageView";
import { MessageList } from "./components/MessageList";
import { ChatMemoryDialog, rememberMemoryOrigin } from "./components/ChatMemoryDialog";
import { discardMemoryLink, placeMemoryLink, type MemoryAction, type MemoryLink } from "./state/memoryLink";
import { ModelSetupPrompt } from "./components/ModelSetupPrompt";
import { PromptInspectorModal } from "./components/PromptInspectorModal";
import { RemoteLockOverlay } from "./components/RemoteLockOverlay";
import { SettingsDrawer, type SettingsTab } from "./components/SettingsDrawer";
import { UpdateNotice } from "./components/settings/AboutTab";
import { TopBar } from "./components/TopBar";
import { useAsrRecorder } from "./hooks/useAsrRecorder";
import { useAudioExport } from "./hooks/useAudioExport";
import { useLiveVoiceCall } from "./hooks/useLiveVoiceCall";
import { useCharacterSwitch, useCornerPet } from "./hooks/useCharacterSwitch";
import { useCompanionBindings, useDesktopBindings, useDesktopMode } from "./hooks/useDesktopBindings";
import { useDeviceLayout, useRemoteLock } from "./hooks/useRemoteLock";
import { useWorkspaceBootstrap } from "./hooks/useWorkspaceBootstrap";
import type { VisionFrame } from "./services/apiVision";
import { stageListeningState, useAvatarStage, useNarrowViewport } from "./hooks/useAvatarStage";
import { useTavernAudio } from "./hooks/useTavernAudio";
import { createSessionActions, ModelActionsContext } from "./hooks/useSessionActions";
import { DEFAULT_APPEARANCE, currentScene, selectedWallpaper } from "./utils/appearance";
import { needsConversationSetup, needsModelKey } from "./utils/modelSetup";
import { useVisibleViewport } from "./hooks/useVisibleViewport";
import { api } from "./services/api";
import { connectBgmPlayer } from "./services/bgmControls";
import { connectSinging, pendingSong, stopSinging } from "./services/singingControls";
import { connectSongGames } from "./services/songGames";
import { SingingSubtitleBar } from "./components/SingingSubtitleBar";
import { packAssetUrl, previewImageUrl } from "./services/apiAssets";
import { composerDraft, draftStorageWarning, updateComposerDraft } from "./state/conversationDraft";
import {
  activeCharacterSignal, activeSegmentSignal, activeSessionSignal, avatarManifestsSignal,
  branchesSignal, captureCharacterContext, characterDisplayName, characterGeneration, openingSessionSignal,
  configAccessRevision, configAccessSignal, configAccessUnverified, configSignal, healthSignal, isBusySignal, isSpeakingSignal, pendingSpeechSignal, isSingingSignal,
  mascotStateHintSignal, messagesSignal, normalizeQuickReplies, patchCurrentConfig, patchVisualConfigOptimistic,
  sessionsSignal, statusNoticeSignal, streamingMsgIdSignal, switchingCharacterSignal, themesSignal, timelineGeneration,
} from "./state/appStore";
import { subscribeSessionEvents } from "./state/sseClient";
import { isDesktopApp } from "./utils/desktopBridge";
import { openDiagnostics, uiError } from "./utils/uiError";
import { reportClientError } from "./utils/clientLogReporter";
import { runSafeViewTransition } from "./utils/viewTransition";

function quoteToDraft(text: string) {
  const input = document.getElementById("chat-composer-input");
  if (!(input instanceof HTMLTextAreaElement) || input.disabled || input.readOnly) return;
  const previous = composerDraft.peek().text;
  const prefix = previous && !previous.endsWith("\n") ? "\n" : "";
  const value = previous + prefix + text.replace(/^/gm, "> ") + "\n";
  updateComposerDraft({text: value});
  input.focus();
  queueMicrotask(() => input.setSelectionRange(value.length, value.length));
}

export function App() {
  useVisibleViewport();
  const [authorNoteOpen, setAuthorNoteOpen] = useState(false);
  const [authorNoteDraft, setAuthorNoteDraft] = useState("");
  const [inspectorAccess, setInspectorAccess] = useState<number | null>(null);
  const setInspectorOpen = useCallback((open: boolean) => setInspectorAccess(open ? configAccessRevision : null), []);
  const [settingsOpen, setSettingsOpen] = useState(false);
  const [settingsTab, setSettingsTab] = useState<SettingsTab>("interface");
  const leaveGuard = useRef<((proceed: () => void) => void) | null>(null);
  const registerSessionLeaveGuard = useCallback((guard: typeof leaveGuard.current) => { leaveGuard.current = guard; }, []);
  const beforeSessionOpen = useCallback((proceed: () => void) => {
    if (leaveGuard.current) leaveGuard.current(proceed);
    else proceed();
  }, []);
  const openSettings = useCallback((tab: SettingsTab) => { setSettingsTab(tab); setSettingsOpen(true); }, []);
  const settingsShortcuts = useMemo(() => ({
    onOpenSettings: () => openSettings("interface"),
    onOpenVoiceSettings: () => openSettings("voice"),
    onOpenBgmSettings: () => openSettings("bgm"),
    onOpenSongbook: () => openSettings("songs"),
    onOpenRemoteSettings: () => openSettings("remote"),
  }), [openSettings]);
  const closeSettings = useCallback(() => setSettingsOpen(false), []);
  const remote = useRemoteLock();
  const { remoteSession, remoteLocked, lockRemote, isRemote, canManageHistory, mobileRemote } = remote;
  const accessRevision = configAccessSignal.value;
  useLayoutEffect(() => {
    if (inspectorAccess !== accessRevision) setInspectorOpen(false);
  }, [inspectorAccess, accessRevision]);
  const isMiniMode = useDesktopMode();
  const { portrait3dLayout, setPortrait3dLayout, effectiveLayoutMode, resolvedMode, toggleLayoutMode } =
    useDeviceLayout(isMiniMode, mobileRemote.isRemoteOrMobile);
  const { mascotPlaying, ...petActions } = useCornerPet();
  const tavernAudio = useTavernAudio();
  const { audioPlayer, mascotImgRef, avatarAdapterHookRef, stopAllMedia, stopSpeechOnly } = tavernAudio;

  const activeCharacter = activeCharacterSignal.value;
  const currentPack = useMemo(() => captureCharacterContext(), [characterGeneration.value, switchingCharacterSignal.value]);
  const saveFailed = useCallback((error: unknown) => {
    if (currentPack()) statusNoticeSignal.value = uiError("外观设置保存失败，请重试。", error);
  }, [currentPack]);
  const config = configSignal.value;
  useLayoutEffect(() => config && !remoteLocked ? connectBgmPlayer() : undefined, [!!config, remoteLocked]);
  const themes = themesSignal.value;
  const health = healthSignal.value;
  const sessions = sessionsSignal.value;
  const activeSession = activeSessionSignal.value;
  const messageExport = useAudioExport(activeSession?.id, activeSession?.active_branch_id);
  const exportFeedback = !statusNoticeSignal.value || statusNoticeSignal.value === messageExport.previousNotice
    ? messageExport.feedback : null;
  const currentSession = useMemo(() => captureCharacterContext(activeSession?.id ?? null),
    [currentPack, timelineGeneration.value, activeSession?.id, activeSession?.active_branch_id]);
  const branches = branchesSignal.value;
  const messages = messagesSignal.value;

  const narrowHeader = useNarrowViewport(368);
  const ts = config?.theme_settings;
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
  useEffect(() => connectSinging(
    () => avatarAdapterRef.current, stopSpeechOnly ?? (() => audioPlayer.abortAll()), () => recordingVoice.current,
  ), [audioPlayer, avatarAdapterRef, stopSpeechOnly]);
  useEffect(connectSongGames, []);
  useEffect(() => {
    if (stageStatus.error) reportClientError("stage", "舞台连接出错", stageStatus.error);
  }, [stageStatus.error]);

  const liveCall = useRef(false);
  const captureVision = useRef<() => Promise<VisionFrame[]>>(async () => []);
  const actions = useMemo(() => createSessionActions({
    audioPlayer, stopAllMedia,
    verifyModelAccess: remote.verifyModelAccess,
    captureVision: () => captureVision.current(),
    isLiveCall: () => liveCall.current,
    onAuthorNoteLoaded: setAuthorNoteDraft,
    onModelSetup: () => { setSettingsTab("model"); setSettingsOpen(true); },
    onVoiceSetup: () => { setSettingsTab("voice"); setSettingsOpen(true); },
    onAwaitingReply: waiting => avatarAdapterRef.current?.onAwaitingReply?.(waiting),
  }), [audioPlayer, avatarAdapterRef, stopAllMedia, remote.verifyModelAccess]);
  useEffect(() => actions.cancelSessionReads, [actions]);

  const workspace = useWorkspaceBootstrap({
    actions, audioPlayer, remote, beforeSessionOpen, setAuthorNoteDraft, setAuthorNoteOpen, setInspectorOpen, setSettingsOpen,
  });
  const { workspaceError, retryLoad, extrasFailed, setExtrasFailed, showAsciiPathWarn, dismissPathWarning,
    restoredCard, switchNotice } = workspace;
  const { switchTarget, switchCharacter, refreshAfterPluginChange } = useCharacterSwitch({
    workspace, audioPlayer, authorNoteDraft, authorNoteOpen, setSettingsTab, remoteLocked,
  });
  useDesktopBindings({ actions, settingsOpen, setSettingsOpen, setInspectorOpen, setSettingsTab, toggleLayoutMode });

  const onSendDraft = useCallback(() => void actions.handleSend(), [actions]);
  const composerSend = {
    onSendDraft,
    onSend(override?: string) {
      if (!messageExport.feedback?.pending) messageExport.clear();
      if (override === undefined) onSendDraft();
      else void actions.handleSend(override);
    },
  };
  const asr = useAsrRecorder({
    onInterrupt: () => {
      if (isSingingSignal.peek() || pendingSong.peek()) return;
      stopSinging("barge_in");
      if (isBusySignal.value || isSpeakingSignal.value || pendingSpeechSignal.value) void actions.handleAbort();
      else audioPlayer.abortAll();
    },
    onSendDraft,
    onTranscribed: (text) => {
      if (!currentSession() || !text) return;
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
    hasPendingSpeech: () => audioPlayer.hasActivePlaybackForCall?.() ?? (isSpeakingSignal.peek() || pendingSpeechSignal.peek() || audioPlayer.pendingSpeech),
    onInterrupt: () => {stopSinging("barge_in"); return actions.handleAbort(true);},
    onTranscribed: (text, signal) => actions.handleSend(text, {live_voice_call: true}, signal),
    onError: msg => { statusNoticeSignal.value = msg; },
  });
  liveCall.current = liveVoice.liveCallActive;
  recordingVoice.current = !!asr.hint || liveVoice.micState === "hearing" || liveVoice.micState === "transcribing";
  useLayoutEffect(() => {
    if (config?.voice_settings?.asr_enabled === false || switchingCharacterSignal.value) {
      asr.cancelRecording();
    } else if (liveVoice.liveCallActive) {
      (asr.releaseMicrophoneOnly ?? asr.cancelRecording)();
    }
  }, [liveVoice.liveCallActive, config?.voice_settings?.asr_enabled, switchingCharacterSignal.value,
    asr.cancelRecording, asr.releaseMicrophoneOnly]);
  useLayoutEffect(() => {
    asr.cancelRecording();
  }, [scope, timelineGeneration.value, asr.cancelRecording]);
  // The stage hook replays this signal whenever it mounts a new adapter.
  const listening = remoteLocked || switchingCharacterSignal.value ? "idle"
    : liveVoice.liveCallActive ? liveVoice.listeningStage
    : asr.isRecordingAsr ? "listening" : asr.isTranscribingAsr ? "transcribing" : "idle";
  useLayoutEffect(() => { stageListeningState.value = listening; }, [listening]);
  useLayoutEffect(() => () => { stageListeningState.value = "idle"; }, []);
  const { liveCompanion, vision, desktopMic, desktopCamera, provider, modelId, modelUnavailable, handleTypingActivity } =
    useCompanionBindings({
      actions, avatarAdapterRef, liveVoice, asr, captureVision, scope, isRemote, remoteLocked, mascotPlaying,
    });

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
    if (!activeSession || !currentSession() || !sourceMatches(action)) return;
    const text = action.selected || action.swipe.display_text.trim();
    if (action.mode === "draft" && text.length <= 2000) {
      rememberMemoryOrigin(action, activeSession.character_id);
      openLibrary({kind:"draft",id:"",text,message_id:action.message.id,swipe_id:action.swipe.id});
    } else {
      setMemoryAction(action);
    }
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
      liveVoice.stopLiveCall, asr.cancelRecording, avatarAdapterRef, refreshAfterPluginChange]);

  const timelineActions = useMemo(() => actions.messageActions(activeSession?.id ?? null), [actions, currentSession]);
  const quickReplies = useMemo(() => normalizeQuickReplies(config?.quick_replies), [config?.quick_replies]);
  const newSession = useCallback(() => void actions.createSession(activeCharacter?.default_session_title || "新对话"),
    [actions, activeCharacter?.default_session_title]);
  const retryHistory = useCallback(() => void retryLoad(), [retryLoad]);
  const onPlayMotion = useCallback((motion: {url: string; name: string}) => {
    void avatarAdapterRef.current?.playMotion?.(motion.url, motion.name);
  }, [avatarAdapterRef]);
  const onStopMotion = useCallback(() => avatarAdapterRef.current?.stopMotion?.(), [avatarAdapterRef]);
  const onTriggerCue = useCallback((key: string) => avatarAdapterRef.current?.triggerCue?.(key), [avatarAdapterRef]);

  if (remoteLocked) return <RemoteLockOverlay open onUnlocked={retryLoad} verificationError={workspaceError} />;

  const mascotUrl =
    ts?.corner_mascot_type === "waist"
      ? themes?.shared?.pet_waist_url
      : ts?.corner_mascot_type === "cutout"
      ? studioCutoutUrl
      : themes?.shared?.chibi_url;
  const avatarThumb = activeCharacter?.cover_image_url || themes?.shared?.avatar_url || "";
  const messageProps = {
    ...timelineActions,
    loading: workspace.loading || switchingCharacterSignal.value || !!openingSessionSignal.value,
    error: workspaceError, onRetry: retryHistory, onQuote: quoteToDraft,
    canManageHistory, onMemoryAction, messages,
    streamingMsgId: streamingMsgIdSignal.value,
    activeSegment: activeSegmentSignal.value,
    showThoughtInline: Boolean(ts?.show_thought_inline),
    onExportMessageAudio: (id: string) => void messageExport.start(id),
  };
  const is3dStageActive = showCutoutLayer && effectiveAdapterId === "unity_stage";
  const isStaticPortrait = showCutoutLayer && effectiveAdapterId === "portrait_2d";

  return (
    <ModelActionsContext.Provider value={canManageHistory ? actions : null}>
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
        onOpenCompanionSettings={openSettings}
        avatarThumb={isMiniMode || narrowHeader ? "" : previewImageUrl(packAssetUrl(avatarThumb, activeCharacter?.id), 128)}
        health={health}
        sessions={sessions}
        activeSession={activeSession}
        config={config}
        resolvedMode={resolvedMode}
        chatLayoutMode={effectiveLayoutMode}
        onSelectSession={actions.selectSession}
        onCreateSession={newSession}
        onToggleThemeMode={(origin) => {
          if (!config) return;
          const nextApp = resolvedMode === "dark" ? "light" : "dark";
          runSafeViewTransition(() => {
            if (!currentPack()) return;
            document.documentElement.dataset.theme = nextApp;
            return patchVisualConfigOptimistic({
              active_theme_id: nextApp,
              theme_settings: { appearance: nextApp },
            }, currentPack).catch(saveFailed);
          }, origin);
        }}
        onToggleLayoutMode={toggleLayoutMode}
        {...settingsShortcuts}
        remoteSession={remoteSession}
        isRemoteOrMobile={mobileRemote.isRemoteOrMobile}
        mobileStageEnabled={mobileRemote.mobileStageEnabled}
        onToggleMobileStage={mobileRemote.toggleMobileStage}
        remoteStageHd={mobileRemote.remoteStageHd}
        onToggleRemoteStageHd={mobileRemote.toggleRemoteStageHd}
        connectionInfo={mobileRemote.connectionInfo}
        has3dModels={has3dModels}
      />

      <main class="chat-stage-full" aria-label="对话区">
        {is3dStageActive && effectiveLayoutMode !== "galgame" && (
          <div class="portrait-stage-layout-bar" role="group" aria-label="竖屏 3D 布局">
            {([["split", "分屏"], ["subtitle", "字幕"], ["full", "全屏对话"]] as const).map(([mode, label]) => (
              <button key={mode} type="button" aria-pressed={portrait3dLayout === mode}
                onClick={() => setPortrait3dLayout(mode)}>{label}</button>
            ))}
          </div>
        )}
        {workspaceError && <div class="top-banner-warn" role="alert">
          <span>{workspaceError}</span>
          <button type="button" onClick={retryHistory}>重试</button>
          <button type="button" onClick={openDiagnostics}>查看日志</button>
        </div>}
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
              onClick={dismissPathWarning}
            >
              ×
            </button>
          </div>
        )}

        {switchTarget && (!settingsOpen || !config) &&
          <div class="top-banner-warn" role="status">正在切换到「{switchTarget}」…</div>}
        {config && config.show_model_setup !== false && !config.storage_warning && !isRemote && !isMiniMode && !workspaceError && !showAsciiPathWarn
          && effectiveLayoutMode === "bubble" && !characterGeneration.value && sessions.length === 1 && activeSession
          && needsConversationSetup(config, activeSession) && messages.length <= 1
          && messages.every(m => m.seq === 0 && m.role === "assistant") && (
          <ModelSetupPrompt sessionId={activeSession.id}
            onOpen={() => { setSettingsTab("model"); setSettingsOpen(true); }} />
        )}

        {/* The banner owns recovery while there is no history to display. */}
        {workspaceError && !messages.length ? <div class="chat-scroll" aria-hidden="true" /> : effectiveLayoutMode === "galgame" ? (
          <GalgameStageView key={`galgame-${scope}`} {...messageProps} onExitGalgame={toggleLayoutMode} />
        ) : (
          <MessageList key={scope} {...messageProps} autoCollapseThought={ts?.auto_collapse_thought ?? true} />
        )}

        {activeCharacter?.corner_mascot_enabled && ts?.show_corner_mascot && mascotUrl && (
          <CornerPetWidget key={activeCharacter.id}
            imgRef={mascotImgRef}
            mascotUrl={packAssetUrl(mascotUrl, activeCharacter.id)}
            side={ts?.corner_mascot_side || "right"}
            sizePx={Number(ts?.corner_mascot_size ?? 112)}
            strollEnabled={ts?.corner_mascot_stroll ?? true}
            hasRightCutout={showCutoutLayer}
            isBusy={isBusySignal.value}
            isSpeaking={isSpeakingSignal.value}
            stateHint={mascotStateHintSignal.value}
            {...petActions}
          />
        )}

        <SingingSubtitleBar
          anchor={ts?.singing_bar_anchor || "composer"}
          isMiniMode={isMiniMode}
          isGalgame={effectiveLayoutMode === "galgame"}
          onAnchorChange={(nextAnchor) => {
            if (!configSignal.peek()) return;
            void patchVisualConfigOptimistic({ theme_settings: { singing_bar_anchor: nextAnchor } }, currentPack).catch(saveFailed);
          }}
        />
        <ComposerBar
          canManageHistory={canManageHistory}
          quickReplies={quickReplies}
          onRetrySend={actions.retrySend}
          onRestoreSend={actions.restoreFailedSend}
          activeModelId={canManageHistory && modelUnavailable ? "重新选择模型" : modelId || ""}
          needsModelKey={canManageHistory && needsModelKey(provider)}
          onSetSessionModel={canManageHistory && remoteSession.authenticated ? actions.setSessionModel : undefined}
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
            statusNoticeSignal.value = "";
          } : undefined}
          asrEnabled={!liveVoice.liveCallActive && Boolean(health?.asr_ready) && config?.voice_settings?.asr_enabled !== false}
          isRecordingAsr={asr.isRecordingAsr}
          asrQueueFull={asr.asrQueueFull}
          recordingHint={asr.hint}
          onAsrPointerDown={asr.startRecording}
          onAsrPointerUp={asr.stopRecording}
          onAsrCancel={asr.cancelPress}
          onDraftChange={(text) => { if (currentSession()) updateComposerDraft({ text }); }}
          onAttachmentsChange={(attachments) => { if (currentSession()) updateComposerDraft({ attachments }); }}
          {...composerSend}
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
          onOpenInspector={() => { if (accessRevision === configAccessRevision) setInspectorOpen(true); }}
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
          onOpenSettingsTab={openSettings}
          onUploadError={(msg) => { if (currentSession()) statusNoticeSignal.value = msg; }}
          onTypingActivity={handleTypingActivity}
        />
      </main>

      {inspectorAccess === accessRevision && remoteSession.authenticated && !configAccessUnverified.value && activeSession && (
        <PromptInspectorModal open sessionId={activeSession.id} includeMessages={canManageHistory} onClose={() => setInspectorOpen(false)} />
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
          onClose={closeSettings}
          registerSessionLeaveGuard={registerSessionLeaveGuard}
          onThemesUpdated={(th) => { if (currentPack()) themesSignal.value = th; }}
          onSessionReload={() => { if (activeSession && currentSession()) void actions.refreshSession(activeSession.id); }}
          onSelectSession={async (sid) => {
            if (!currentPack()) return;
            return actions.selectSession(sid);
          }}
          onSessionsChanged={() => { if (currentPack()) void actions.syncSessionsList(true); }}
          onPlayAuditionUrl={(url) => { if (currentPack()) { audioPlayer.unlock(); void audioPlayer.playSingleUrl(url); } }}
          onPrepareAudition={() => audioPlayer.unlock()}
          onStopAudition={() => audioPlayer.stopAudition()}
          onPlayAuditionSequence={(urls) => { if (currentPack()) { audioPlayer.unlock(); void audioPlayer.playSequence(urls); } }}
          avatarStageStatus={stageStatus}
          onPlayAvatarMotion={onPlayMotion}
          onStopAvatarMotion={onStopMotion}
          onResetAvatarPose={resetAvatarPose}
          onTriggerAvatarCue={onTriggerCue}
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
          onSelectCameraPreset={(p) => void setCameraPreset(p).catch(saveFailed)}
          onPatchOutfitOverrides={patchOutfitOverrides}
          onSwitchModel={(mid) => void switchModel(mid).catch(saveFailed)}
          onPlayMotion={onPlayMotion}
          onStopMotion={onStopMotion}
          onResetPose={resetAvatarPose}
          onTriggerAction={(action) => avatarAdapterRef.current?.triggerAction?.(action)}
          onTriggerCue={onTriggerCue}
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
            void switchTo3D().catch(saveFailed);
          }}
          onSwitchToLive2D={() => {
            void switchToLive2D().catch(saveFailed);
          }}
          onSwitchTo2D={() => {
            if (mobileRemote.isRemoteOrMobile) {
              mobileRemote.setMobileStageEnabled(false);
              return;
            }
            void switchTo2D().catch(saveFailed);
          }}
          onPatchTheme={(patch) => {
            const cur = configSignal.value;
            if (!cur) return;
            void patchCurrentConfig({ theme_settings: patch }, currentPack).catch(saveFailed);
          }}
          onThemesUpdated={(th) => { if (currentPack()) themesSignal.value = th; }}
          onOpenAvatarSettings={() => { setSettingsTab(effectiveAdapterId === "unity_stage" ? "stage" : "avatar"); setSettingsOpen(true); }}
        />
      )}
    </div>
    </ModelActionsContext.Provider>
  );
}
