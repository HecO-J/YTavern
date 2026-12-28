import { useEffect, useMemo, useRef, useState } from "preact/hooks";
import { remoteStageView } from "../hooks/useMobileRemoteMode";
import { stageListeningState } from "../hooks/useAvatarStage";
import { lastActivity } from "../utils/sessionTime";
import { getDesktopApi, minimizeToTray, setAlwaysOnTop, subscribeDesktopState, toggleMiniMode, type DesktopState } from "../utils/desktopBridge";
import type { ChatLayoutMode, HealthInfo, RemoteSessionInfo, SessionInfo, TavernMobileConnectionInfo, UserConfig } from "../types";
import { UiIcon } from "./UiIcon";
import { AppleSelect } from "./AppleSelect";
import { BgmPopover } from "./BgmPopover";
import { LiveCompanionPopover, LivePrivacyPills, type CompanionPanel, type LiveCompanionProps } from "./LiveCompanionPopover";
import { activeCharacterSignal, appTitle, FRAMEWORK_TITLE, openingSessionSignal, switchingCharacterSignal } from "../state/appStore";
import { handleStarlightSheenLeave, handleStarlightSheenMove } from "../utils/glassSheen";
import type { ViewTransitionOrigin } from "../utils/viewTransition";

interface TopBarProps {
  liveCompanion?: LiveCompanionProps;
  onOpenCompanionSettings: (panel: CompanionPanel) => void;
  avatarThumb: string;
  health: HealthInfo | null;
  sessions: SessionInfo[];
  activeSession: SessionInfo | null;
  config: UserConfig | null;
  resolvedMode: "light" | "dark";
  chatLayoutMode: ChatLayoutMode;
  onSelectSession: (sid: string) => void;
  onCreateSession: () => void;
  onToggleThemeMode: (origin?: ViewTransitionOrigin) => void;
  onToggleLayoutMode: () => void;
  onOpenSettings: () => void;
  onOpenVoiceSettings: () => void;
  onOpenBgmSettings: () => void;
  onOpenSongbook: () => void;
  remoteSession?: RemoteSessionInfo;
  isRemoteOrMobile?: boolean;
  mobileStageEnabled?: boolean;
  onToggleMobileStage?: () => void;
  remoteStageHd?: boolean;
  onToggleRemoteStageHd?: () => void;
  connectionInfo?: TavernMobileConnectionInfo | null;
  has3dModels?: boolean;
  onOpenRemoteSettings?: () => void;
}

export function TopBar(props: TopBarProps) {
  const { avatarThumb, health, sessions, activeSession, config, resolvedMode, chatLayoutMode, onSelectSession, onCreateSession, onToggleThemeMode, onToggleLayoutMode, onOpenSettings } = props;
  const isGalgame = chatLayoutMode === "galgame";

  const stage = remoteStageView(!!props.mobileStageEnabled, props.has3dModels);
  const listening = props.liveCompanion?.voice.listeningStage ?? "idle";
  useEffect(() => { stageListeningState.value = listening; }, [listening]);
  useEffect(() => () => { stageListeningState.value = "idle"; }, []);

  const [desktop, setDesktop] = useState<DesktopState | null>(null);
  const headerRef = useRef<HTMLElement>(null);
  const conversations = useMemo(() => sessions.map(s => {
    const stamp = s.last_interaction_at || s.updated_at;
    const kind = s.is_primary_companion ? "主陪伴" : s.library_state === "archived" ? "已归档"
      : s.is_test_session ? "临时" : "";
    return {
      value: s.id, label: kind ? kind + " · " + s.title : s.title,
      hint: `${s.message_count ?? 0} 条消息` + (stamp ? " · " + lastActivity(stamp) : ""),
    };
  }), [sessions]);
  useEffect(() => subscribeDesktopState(state => setDesktop(getDesktopApi() ? state : null)), []);
  useEffect(() => {
    const el = headerRef.current;
    if (!el) return;
    const sync = () => {
      const rect = el.getBoundingClientRect();
      const h = Math.ceil(el.offsetTop + rect.height);
      if (h > 0) document.documentElement.style.setProperty("--top-bar-height", `${h}px`);
    };
    sync();
    const ro = new ResizeObserver(sync);
    ro.observe(el);
    window.addEventListener("resize", sync);
    return () => {
      ro.disconnect();
      window.removeEventListener("resize", sync);
    };
  }, [config?.theme_settings?.top_bar_style]);

  const shortName = activeCharacterSignal.value?.character_nickname || activeCharacterSignal.value?.display_name || "Y";
  // Keep the framework name intact on small screens, even when the character has a nickname.
  const shortTitle = appTitle.value === FRAMEWORK_TITLE
    ? FRAMEWORK_TITLE
    : appTitle.value.match(/^(.{1,4}) · YTavern$/u)?.[1] || shortName;
  const sealChar = useMemo(() => {
    const chars = Array.from(shortName.trim());
    return chars.length >= 2 && chars[0] === "阿" ? chars[1] : chars[0] || "馆";
  }, [shortName]);

  return (
    <header
      class="top-bar"
      ref={headerRef}
      onPointerMove={handleStarlightSheenMove}
      onPointerLeave={handleStarlightSheenLeave}
    >
      <div
        class="brand-cluster"
        onPointerMove={handleStarlightSheenMove}
        onPointerLeave={handleStarlightSheenLeave}
      >
        <span class="brand-chop-seal is-leading" aria-hidden="true">{sealChar}</span>
        {avatarThumb && (
          <span class="brand-avatar-wrap">
            <img key={activeCharacterSignal.value?.id} class="brand-avatar" src={avatarThumb} alt="" />
            <span class="brand-online-dot" aria-hidden="true" />
          </span>
        )}
        <div class="brand-type">
          <div class="brand-title-row">
            <h1 class="brand-title" title={activeCharacterSignal.value?.subtitle}>
              <span class="brand-long">{appTitle.value}</span>
              <span class="brand-short">{shortTitle}</span>
            </h1>
            <span class="brand-chop-seal is-inline" aria-hidden="true">{sealChar}</span>
          </div>
          {health && !health.tts_ready && (health.tts_error && !health.tts_loading && !(props.remoteSession?.remote && props.remoteSession.permission === "chat_only")
            ? <button type="button" class="brand-subtitle voice-retry" onClick={props.onOpenVoiceSettings}
                aria-label="语音启动失败，查看语音设置" title="语音启动失败，查看语音设置">语音异常<span>，查看设置</span></button>
            : <div class="brand-subtitle" role="status">{health.tts_loading ? "语音准备中，可以先聊"
              : health.tts_error ? "语音启动失败" : config?.voice_settings?.tts_engine === "none" ? "语音已关闭" : "纯文本模式"}</div>)}
        </div>
      </div>

      <div
        class="top-actions"
        onPointerMove={handleStarlightSheenMove}
        onPointerLeave={handleStarlightSheenLeave}
      >
        {sessions.length > 0 && activeSession && (
          <AppleSelect
            compact
            ariaLabel="切换对话"
            searchLabel="搜索对话"
            busy={!!openingSessionSignal.value}
            value={activeSession.id}
            options={conversations}
            onChange={onSelectSession}
          />
        )}

        <button type="button" class="top-tool new-session" aria-label="新对话"
          title={sessions.some(s => s.is_primary_companion) ? "新建临时对话，不影响主陪伴记忆" : "新建主陪伴对话"}
          onClick={onCreateSession} disabled={!config || !!openingSessionSignal.value || switchingCharacterSignal.value}>
          <UiIcon name="plus" /><span>新对话</span>
        </button>

        {config && (
          <button
            type="button"
            class="top-tool theme-toggle"
            title={config.theme_settings.appearance === "day_night" ? "手动切换明暗并关闭昼夜氛围" : "切换浅色 / 深色外观"}
            aria-label={resolvedMode === "dark" ? "浅色" : "深色"}
            onClick={(ev) => {
              const rect = ev.currentTarget.getBoundingClientRect();
              const x = ev.clientX > 0 ? ev.clientX : Math.round(rect.left + rect.width / 2);
              const y = ev.clientY > 0 ? ev.clientY : Math.round(rect.top + rect.height / 2);
              onToggleThemeMode({ x, y });
            }}
          >
            <UiIcon name={resolvedMode === "dark" ? "sun" : "moon"} /><span>{resolvedMode === "dark" ? "浅色" : "深色"}</span>
          </button>
        )}

        {config && (
          <button
            type="button"
            class={`top-tool layout-toggle${isGalgame ? " is-active" : ""}`}
            aria-pressed={isGalgame}
            aria-label={isGalgame ? "切回常规气泡" : "切换剧场字幕"}
            title={isGalgame ? "当前为剧场字幕模式，点击切回常规气泡 (Alt+G)" : "切换剧场字幕模式 (Alt+G)"}
            onClick={onToggleLayoutMode}
          >
            <UiIcon name="theater" /><span>剧场</span>
          </button>
        )}

        {props.liveCompanion && <LiveCompanionPopover companion={props.liveCompanion}
          onOpenSettings={props.onOpenCompanionSettings} />}
        {config && <BgmPopover settings={config.bgm_settings} onOpenSettings={props.onOpenBgmSettings} onOpenSongbook={props.onOpenSongbook} />}
        {!props.remoteSession?.remote && health?.remote_enabled && health?.remote_listener_running && (
          <button
            type="button"
            class="top-remote-badge"
            title="远程访问正在待命中，点击管理"
            onClick={props.onOpenRemoteSettings ?? onOpenSettings}
          >
            远程待命中
          </button>
        )}
        {props.isRemoteOrMobile && (
          <div class="top-remote-cluster" aria-label="远程视图控制">
            {props.connectionInfo && (
              <span class="top-conn-pill" data-mode={props.connectionInfo.mode}>
                {props.connectionInfo.label}
              </span>
            )}
            {props.onToggleMobileStage && (
              <button
                type="button"
                class={`top-stage-saver-toggle ${stage.active ? "is-3d-active" : ""}`}
                aria-pressed={stage.active}
                disabled={!props.mobileStageEnabled && props.has3dModels === false}
                title={stage.title}
                onClick={props.onToggleMobileStage}
              >
                {stage.label}
              </button>
            )}
            {stage.active && props.onToggleRemoteStageHd && (
              <button
                type="button"
                class={`top-stage-hd-pill ${props.remoteStageHd ? "is-hd" : ""}`}
                aria-pressed={Boolean(props.remoteStageHd)}
                title={props.remoteStageHd ? "高清 QOI 推流中，点击切回省流 WebP" : "省流 WebP 推流中，点击切换高清"}
                onClick={props.onToggleRemoteStageHd}
              >
                {props.remoteStageHd ? "高清" : "省流"}
              </button>
            )}
          </div>
        )}
        {desktop && <div class="desktop-window-controls" aria-label="窗口">
          <button type="button" aria-pressed={desktop.always_on_top} aria-label="置顶" title="窗口置顶 (Alt+T)"
            onClick={() => void setAlwaysOnTop(!desktop.always_on_top)}><UiIcon name="pin" /><span>置顶</span></button>
          <button type="button" aria-label={desktop.mode === "mini" ? "还原大窗" : "迷你窗"}
            title="切换窗口大小 (Alt+M)" onClick={() => void toggleMiniMode()}>
            <UiIcon name="window" /><span>{desktop.mode === "mini" ? "还原大窗" : "迷你窗"}</span>
          </button>
          {desktop.mode === "mini" && <button type="button" onClick={() => void minimizeToTray()}>缩到托盘</button>}
        </div>}
        <button type="button" class="top-tool top-settings" onClick={onOpenSettings} title="设置 (Ctrl+,)" aria-label="设置" disabled={!config}>
          <UiIcon name="settings" /><span>设置</span>
        </button>
      </div>
      {props.liveCompanion && <LivePrivacyPills {...props.liveCompanion} />}
    </header>
  );
}
