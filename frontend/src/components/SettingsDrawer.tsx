import { useEffect, useLayoutEffect, useMemo, useRef, useState } from "preact/hooks";
import { useSettingsLoad } from "./settings/useSettingsLoad";
import { useSettingsLeaveGuard } from "./settings/useSettingsLeaveGuard";
import type {
  AvatarMotionClip,
  BranchItem,
  CharacterCard,
  EmotionRecipeItem,
  HealthInfo,
  RemoteSessionInfo,
  SessionInfo,
  ThemePack,
  ThemesManifest,
  UserConfig,
} from "../types";
import { LOCAL_REMOTE_SESSION } from "../services/apiRemote";
import { soundboardUrl } from "../services/apiAssets";
import { activeCharacterSignal, captureCharacterContext, characterEmotionsSignal, characterSoundsSignal, configAccessRevision, patchCurrentConfig, switchingCharacterSignal } from "../state/appStore";
import type { AvatarStageStatus } from "../avatar/AvatarAdapter";
import { RecoveryBoundary, SettingsView, type SettingsPatch } from "./settings/SettingsShared";
import type { LiveCompanionProps } from "./LiveCompanionPopover";
import { CallSettingsTab, VisionSettingsTab } from "./settings/CompanionSettingsTabs";
import { AvatarTab } from "./settings/AvatarTab";
import { BgmSettingsSection } from "./settings/BgmSettingsSection";
import { SongbookSection } from "./settings/SongbookSection";
import { CardTab } from "./settings/CardTab";
import { DiagnosticsTab } from "./settings/DiagnosticsTab";
import { AboutTab } from "./settings/AboutTab";
import { InterfaceTab } from "./settings/InterfaceTab";
import { MemoryTab } from "./settings/MemoryTab";
import { ContextWorkbench } from "./context/ContextWorkbench";
import { ModelTab } from "./settings/ModelTab";
import { UnsavedChanges } from "./settings/UnsavedChanges";
import { PersonaTab } from "./settings/PersonaTab";
import { PresetTab } from "./settings/PresetTab";
import { QuickRepliesTab } from "./settings/QuickRepliesTab";
import { SessionsTab } from "./settings/SessionsTab";
import { type SoundboardClipItem, VoiceTab } from "./settings/VoiceTab";
import { WorldInfoTab } from "./settings/WorldInfoTab";
import { RemoteTab } from "./settings/RemoteTab";
import { PluginsTab } from "./settings/PluginsTab";
import { SettingsPageHeader } from "./settings/SettingsPageHeader";
import { getSettingsLeafGuide } from "./settings/settingsGuides";
import { NavIcon, SettingsFinder } from "./settings/SettingsFinder";
import {
  categoryFor, LEAF_LABELS, navigationDirection, settingsAccess, settingsGroups,
  type NavigationDirection, type SettingsCategoryId, type SettingsTabId,
} from "./settings/settingsNavigation";

export type { SettingsCategoryId, SettingsTab, SettingsTabId } from "./settings/settingsNavigation";

interface SettingsDrawerProps {
  onPluginsChanged: () => Promise<void>;
  open: boolean;
  initialTab: SettingsTabId;
  config: UserConfig | null;
  themes: ThemesManifest | null;
  themePack?: ThemePack;
  session: SessionInfo | null;
  sessions: SessionInfo[];
  branches: BranchItem[];
  health: HealthInfo | null;
  liveCompanion?: LiveCompanionProps;
  registerSessionLeaveGuard?: (guard: ((proceed: () => void) => void) | null) => void;
  onClose: () => void;
  onSwitchCharacter: (characterId: string, draftCard: CharacterCard | null) => Promise<void>;
  switchNotice?: string;
  switchTarget?: string;
  initialCard?: CharacterCard | null;
  onThemesUpdated: (th: ThemesManifest) => void;
  onSessionReload: () => void;
  onSelectSession: (id: string) => Promise<boolean | undefined>;
  onSessionsChanged: () => void;
  onPlayAuditionUrl: (url: string) => void;
  onPrepareAudition: () => void;
  onStopAudition: () => void;
  onPlayAuditionSequence?: (items: Array<{ url: string; emotion?: string; pause_after_ms?: number }>) => void;
  avatarStageStatus?: AvatarStageStatus;
  onPlayAvatarMotion?: (m: AvatarMotionClip) => void;
  onStopAvatarMotion?: () => void;
  onResetAvatarPose?: () => void;
  onTriggerAvatarCue?: (cueKey: string) => void;
  remoteSession?: RemoteSessionInfo;
  onRemoteStatusChanged?: () => void;
  onRemoteLogout?: () => Promise<void> | void;
}

function SongDraftNotice({cancel, proceed}: {cancel: () => void; proceed: () => void}) {
  const ref = useRef<HTMLDialogElement>(null);
  useLayoutEffect(() => {
    const dlg = ref.current!;
    dlg.showModal();
    return () => dlg.close();
  }, []);
  return <dialog class="modal-dialog unsaved-changes" ref={ref} aria-label="曲库还有未保存的修改"
    onCancel={event => { event.preventDefault(); cancel(); }}>
    <h2 class="dialog-title">曲库还有未保存的修改</h2>
    <p>歌词、时间偏移或歌曲信息尚未保存。关闭后草稿仅保留在当前页面，刷新后会丢失。</p>
    <div><button type="button" autofocus onClick={cancel}>返回设置</button>
      <button type="button" onClick={() => { cancel(); proceed(); }}>保留草稿并继续</button></div>
  </dialog>;
}

function jumpToField(pane: HTMLElement, anchor: string) {
  const normalize = (s: string) => s.toLowerCase().replace(/\s+/g, "");
  const needle = normalize(anchor);
  const labels = pane.querySelectorAll<HTMLElement>(".settings-tab-stage :is(label,summary,h3,button,[aria-label],.appearance-row > span,.field-label > span)");
  const matches = Array.from(labels).filter(el =>
    [el.getAttribute("aria-label"), el.textContent].some(text => text && normalize(text).includes(needle)));
  const target = matches.find(el => el.matches("label,input,textarea,select,button") && !el.closest("[hidden]")) ?? matches[0];
  if (!target) return false;
  for (let parent = target.parentElement; parent && parent !== pane; parent = parent.parentElement) {
    if (parent instanceof HTMLDetailsElement) parent.open = true;
  }
  target.scrollIntoView({block: "center", inline: "nearest"});
  const control = target.matches("input,textarea,select,button,summary") ? target :
    target.querySelector<HTMLElement>("input,textarea,select,button");
  control?.focus({preventScroll: true});
  target.animate([{boxShadow: "0 0 0 3px var(--accent-primary)"}, {boxShadow: "0 0 0 3px transparent"}], {duration: 1400});
  return true;
}

export function SettingsDrawer(props: SettingsDrawerProps) {
  const pack = captureCharacterContext();
  const accessRevision = configAccessRevision;
  const currentPack = () => pack() && accessRevision === configAccessRevision;
  const {
    open, initialTab, config, themes, session, sessions, branches, health,
    onClose, onThemesUpdated, onSessionReload, onSelectSession, onSessionsChanged,
    onPlayAuditionUrl, onPlayAuditionSequence,
    avatarStageStatus, onPlayAvatarMotion, onStopAvatarMotion, onResetAvatarPose, onTriggerAvatarCue,
    remoteSession, onRemoteStatusChanged, onRemoteLogout,
  } = props;
  const effectiveRemoteSession = remoteSession ?? LOCAL_REMOTE_SESSION;
  const characterId = activeCharacterSignal.value?.id || config?.active_character_id;

  const dialogRef = useRef<HTMLDialogElement>(null);
  const backdropPressRef = useRef(false);
  const contentRef = useRef<HTMLDivElement>(null);
  const [selectedTab, setTab] = useState<SettingsTabId>(initialTab);
  const lastOpen = useRef(false);
  const [mounted, setMounted] = useState(false);
  const [ready, setReady] = useState(false);
  // showModal performs a synchronous focus/layout pass. Open the bare dialog
  // first, then mount its first screen in the same pre-paint microtask.
  const view = useMemo(() => new Map<string, unknown>(), [characterId, effectiveRemoteSession.permission, effectiveRemoteSession.device?.id]);
  const scroll = useRef(new Map<SettingsTabId, number>());
  const expanded = useRef(new Map<SettingsTabId, boolean[]>());
  const [jump, setJump] = useState<{id: SettingsTabId; anchor: string}>();
  const requested = open && !lastOpen.current && initialTab !== "interface" ? initialTab : selectedTab;
  const tab = (isUnavailable(requested) ? "interface" : requested);
  function isUnavailable(id: SettingsTabId) {
    return (effectiveRemoteSession.remote && id === "vision")
      || (id === "context" && config?.memory_settings?.engine_version === "legacy")
      || (!props.liveCompanion && (id === "vision" || id === "call"));
  }
  const { isRemote, isChatOnlyRemote, readOnlyAsset } = settingsAccess(effectiveRemoteSession, tab);
  const [finding, setFinding] = useState(false);
  const [navDir, setNavDir] = useState<NavigationDirection>("none");
  const [isCoarseTouch] = useState<boolean>(() =>
    typeof window !== "undefined" && typeof window.matchMedia === "function"
      ? window.matchMedia("(hover: none) and (pointer: coarse)").matches
      : false,
  );
  const mobileStripRef = useRef<HTMLDivElement>(null);
  const statusTimer = useRef<number>();
  const focusFrame = useRef<number>();
  const lastSelection = useRef<HTMLElement[]>([]);
  const [statusMsg, setStatusMsg] = useState("");
  const updateCfg = (patch: SettingsPatch) => patchCurrentConfig(patch, currentPack);

  const {
    tabLoad, reloadTab, effectiveAvatars, effectiveManifests, onRefreshAvatars,
    providers, setProviders, templates, protocols,
    presets, setPresets, activePreset, editPreset, beginPresetChoice, capturePresetChoice, activatePreset,
    card, setCard, writeCard, cardBusy, replacingCard, dirtyCard, saveCardDraft, discardDraft, conflict, resolveConflict,
    personas, setPersonas, editingPersona, setEditingPersona, selectPersona, clearPersonaDraft, worldInfo, setWorldInfo, writeBook, bookBusy,
    capsules, setCapsules, memStatus, setMemStatus,
  } = useSettingsLoad({
    open, tab, config, session, characterId, initialCard: props.initialCard, isRemote, isChatOnlyRemote,
    onSessionReload, updateCfg, flashStatus,
  });
  const {
    quickEditor, songClose, dismissSongClose,
    modelEditor, modelEdit, setModelEdit, workbenchLeave, beforeModelChange, beforeNavigate,
    requestClose, finishSettings, pendingChange, dismissChange,
  } = useSettingsLeaveGuard({ open, tab, characterId: characterId || "", cardBusy, dirtyCard, saveCardDraft, discardDraft, closeSettings });

  const guard = useRef(requestClose);
  useLayoutEffect(() => { guard.current = requestClose; });
  useLayoutEffect(() => {
    const register = props.registerSessionLeaveGuard;
    register?.(open ? proceed => guard.current(proceed) : null);
    return () => register?.(null);
  }, [open, props.registerSessionLeaveGuard]);

  const [editedEmotions, setEmotions] = useState<EmotionRecipeItem[] | null>(null);
  const voiceVisible = mounted && ready && tab === "voice";
  const emotions = editedEmotions ?? (voiceVisible ? characterEmotionsSignal.value : []);
  const sounds = voiceVisible ? characterSoundsSignal.value : null;
  const soundPack = voiceVisible ? activeCharacterSignal.value : null;
  const [savingRecipe, setSavingRecipe] = useState(false);
  const soundboard = useMemo<SoundboardClipItem[]>(() => !sounds ? [] : Object.entries(sounds).flatMap(([id, urls]) => {
    const name = soundPack?.soundboard_labels?.[id];
    const label = typeof name === "string" && name.trim() ? name.trim() : id;
    return urls.map((raw, idx) => ({
      id: `${id}#${idx + 1}`,
      cue: id,
      label: urls.length > 1 ? `${label} #${idx + 1}` : label,
      audio_url: soundboardUrl(raw, soundPack?.id),
      duration_ms: 0,
    }));
  }), [sounds, soundPack]);
  const resetAllTextareaSizes = () => {
    contentRef.current?.querySelectorAll("textarea").forEach((el) => {
      el.style.height = "";
      el.style.width = "";
    });
  };

  useLayoutEffect(() => {
    setFinding(false);
    setNavDir("none");
    if (open) setTab(lastOpen.current && !isUnavailable(initialTab) ? initialTab : tab);
    lastOpen.current = open;
    return () => {
      window.clearTimeout(statusTimer.current);
      if (focusFrame.current !== undefined) cancelAnimationFrame(focusFrame.current);
    };
  }, [initialTab, open, isRemote]);

  function focusNavigation(id: SettingsTabId | SettingsCategoryId) {
    const dialog = dialogRef.current;
    if (!dialog?.open) return;
    const catId = categoryFor(id);
    const desktopTab = dialog.querySelector<HTMLElement>(`#settings-cat-${catId}`);
    const control = desktopTab?.offsetWidth ? desktopTab :
      dialog.querySelector<HTMLElement>(`#settings-touch-${catId}, .settings-mobile-nav select`);
    control?.focus({preventScroll: true});
    if (control === desktopTab) control?.scrollIntoView({block: "nearest"});
  }

  useEffect(() => {
    const dialog = dialogRef.current;
    const chooser = dialog?.querySelector<HTMLElement>(".settings-mobile-nav");
    if (!open || !dialog || !chooser) return;
    const inNavigation = (target: EventTarget | null) =>
      target instanceof Element && !!target.closest(".settings-nav-rail, .settings-mobile-nav");
    let navFocused = inNavigation(document.activeElement);
    let compact = !!chooser.offsetWidth;
    const rememberFocus = (event: FocusEvent) => { navFocused = inNavigation(event.target); };
    const observer = new ResizeObserver(() => {
      const nowCompact = !!chooser.offsetWidth;
      if (compact === nowCompact) return;
      compact = nowCompact;
      const selected = dialog.querySelector<HTMLElement>('.settings-nav-item[aria-selected="true"]')?.id;
      if (navFocused && selected) focusNavigation(selected.replace("settings-cat-", "") as SettingsCategoryId);
    });
    dialog.addEventListener("focusin", rememberFocus);
    observer.observe(chooser);
    return () => {
      observer.disconnect();
      dialog.removeEventListener("focusin", rememberFocus);
    };
  }, [open, mounted]);

  function closeSettings() {
    onClose();
  }

  function rememberPosition() {
    const pane = contentRef.current;
    if (!pane) return;
    scroll.current.set(tab, pane.scrollTop);
    expanded.current.set(tab, Array.from(pane.querySelectorAll("details"), detail => detail.open));
  }

  function navigate(id: SettingsTabId, focus = false, confirmed = false, anchor?: string) {
    if (switchingCharacterSignal.peek()) return;
    if (!confirmed && id !== tab) return beforeNavigate(() => navigate(id, focus, true, anchor));
    rememberPosition();
    setJump(anchor === undefined ? undefined : {id, anchor});
    if (id !== tab) setNavDir(navigationDirection(tab, id));
    setTab(id);
    if (focus && !anchor) {
      if (focusFrame.current !== undefined) cancelAnimationFrame(focusFrame.current);
      focusFrame.current = requestAnimationFrame(() => focusNavigation(id));
    }
  }

  useEffect(() => {
    const show = () => navigate("diagnostics", true);
    window.addEventListener("tavern:diagnostics", show);
    return () => window.removeEventListener("tavern:diagnostics", show);
  }, [tab, modelEdit, dirtyCard, cardBusy, open]);

  useLayoutEffect(() => {
    const dlg = dialogRef.current;
    if (!dlg) return;
    if (open) {
      // Reopening during the exit transition must also release the previous
      // editor, just as reopening after the transition has finished does.
      if (mounted) { setReady(false); setJump(undefined); }
      setMounted(true);
      if (!dlg.open) dlg.showModal();
      // Give the browser a paint opportunity before adding lower sections.
      let frame = requestAnimationFrame(() => {
        if (document.activeElement === dlg) focusNavigation(tab);
        frame = requestAnimationFrame(() => setReady(true));
      });
      return () => cancelAnimationFrame(frame);
    }
    if (!dlg.open) return;
    rememberPosition();
    dlg.close();
    let cancelled = false;
    const release = () => {
      if (cancelled || dlg.open) return;
      setReady(false);
      setMounted(false);
      setJump(undefined);
    };
    // Wait for the native discrete display/overlay exit transition, including
    // reduced motion and engines with no transition at all.
    const transitions = dlg.getAnimations().filter(animation => "transitionProperty" in animation);
    void Promise.allSettled(transitions.map(animation => animation.finished)).then(release);
    return () => { cancelled = true; };
  }, [open]);

  useLayoutEffect(() => {
    const pane = contentRef.current;
    if (!open || !pane || !ready) return;
    resetAllTextareaSizes();
    const states = expanded.current.get(tab);
    const restore = () => {
      pane.querySelectorAll("details").forEach((detail, index) => {
        if (states?.[index] !== undefined) detail.open = states[index];
      });
      pane.scrollTop = scroll.current.get(tab) ?? 0;
    };
    restore();
    const target = jump?.id === tab ? jump : null;
    if (target) pane.scrollTop = 0;
    if (!target && !states && !scroll.current.get(tab)) return;
    let observer: MutationObserver | undefined;
    const apply = () => {
      if (target) {
        if (!target.anchor) pane.scrollTop = 0;
        else if (!jumpToField(pane, target.anchor)) return;
      } else {
        restore();
        if (pane.scrollTop + 1 < (scroll.current.get(tab) ?? 0)
            || (states?.some(Boolean) && pane.querySelectorAll("details").length < states.length)) return;
      }
      observer?.disconnect();
    };
    observer = new MutationObserver(apply);
    observer.observe(pane, {childList: true, subtree: true});
    apply();
    const stop = () => observer?.disconnect();
    const timer = window.setTimeout(stop, 3500);
    pane.addEventListener("wheel", stop, {once: true});
    pane.addEventListener("pointerdown", stop, {once: true});
    return () => {
      stop(); window.clearTimeout(timer);
      pane.removeEventListener("wheel", stop);
      pane.removeEventListener("pointerdown", stop);
    };
  }, [open, tab, ready, jump]);

  function flashStatus(msg: string) {
    if (!currentPack()) return;
    setStatusMsg(msg);
    window.clearTimeout(statusTimer.current);
    if (/失败|没能|未能|无法|请|冲突|拒绝|有误|尚未|未保存|未更改/.test(msg)) return;
    statusTimer.current = window.setTimeout(() => setStatusMsg((cur) => (cur === msg ? "" : cur)), 3200);
  }

  const availableGroups = useMemo(() => settingsGroups({
    configured: !!config, isRemote, hasCompanion: !!props.liveCompanion, memoryEngine: config?.memory_settings?.engine_version,
  }), [!!config, isRemote, !!props.liveCompanion, config?.memory_settings?.engine_version]);
  const flatCategories = useMemo(() => availableGroups.flatMap(g => g.items), [availableGroups]);
  const activeCategory =
    flatCategories.find((cat) => cat.leaves.some((l) => l.id === tab)) || flatCategories[0];
  const activeGroupLabel =
    availableGroups.find((g) => g.items.some((cat) => cat.id === activeCategory?.id))?.group;

  function selectCategory(catId: SettingsCategoryId) {
    const target = flatCategories.find((c) => c.id === catId);
    if (!target) return;
    if (target.leaves.some((l) => l.id === tab)) return;
    navigate(target.leaves[0].id);
  }

  useLayoutEffect(() => {
    const dlg = dialogRef.current;
    if (!open || !dlg || typeof KeyframeEffect === "undefined" || !("pseudoElement" in KeyframeEffect.prototype)
        || !CSS.supports("position-anchor", "--settings-nav-active") || matchMedia("(prefers-reduced-motion: reduce)").matches) {
      lastSelection.current = [];
      return;
    }
    // The anchor jumps to the correct final geometry. Animate the highlight
    // from its previous position without moving/reflowing the actual buttons.
    const selected = Array.from(dlg.querySelectorAll<HTMLElement>(".settings-nav-item.is-active, .settings-subtab-btn.is-active"));
    const animations: Animation[] = [];
    for (const next of selected) {
      const parent = next.parentElement?.closest<HTMLElement>('[role="tablist"]');
      const old = lastSelection.current.find(item => parent?.contains(item));
      if (!parent || !old || old === next || !next.offsetWidth) continue;
      const dx = old.offsetLeft - next.offsetLeft;
      const dy = old.offsetTop - next.offsetTop;
      animations.push(parent.animate([
        { transform: `translate(${dx}px, ${dy}px)`, opacity: .72 },
        { transform: "translate(0, 0)", opacity: 1 },
      ], { duration: 180, easing: "cubic-bezier(.22, 1, .36, 1)", pseudoElement: "::before" }));
    }
    lastSelection.current = selected;
    return () => animations.forEach(animation => animation.cancel());
  }, [open, mounted, tab]);

  useLayoutEffect(() => {
    if (!open || !isCoarseTouch) return;
    const strip = mobileStripRef.current;
    const activeBtn = strip?.querySelector<HTMLButtonElement>('button[aria-selected="true"]');
    if (!strip || !activeBtn) return;
    const motion = window.matchMedia("(prefers-reduced-motion: no-preference)").matches;
    const reveal = (behavior: ScrollBehavior) => {
      activeBtn.scrollIntoView({behavior, inline: "center", block: "nearest"});
    };
    reveal(motion ? "smooth" : "instant");
    // A different number of whole tabs fits after rotation. Native re-snapping
    // keeps the old first tab, which can hide the selected one off the right edge.
    let width = strip.clientWidth;
    const observer = new ResizeObserver(() => {
      if (width === strip.clientWidth) return;
      width = strip.clientWidth;
      reveal("instant");
    });
    observer.observe(strip);
    return () => observer.disconnect();
  }, [open, mounted, activeCategory?.id, isCoarseTouch]);

  function moveFocus(el: HTMLElement, key: string, activate: boolean) {
    const items = Array.from(el.querySelectorAll<HTMLButtonElement>("button"));
    const i = items.indexOf(document.activeElement as HTMLButtonElement);
    if (i < 0) return;
    const next = key === "Home" ? 0 : key === "End" ? items.length - 1 :
      (i + (key === "ArrowRight" || key === "ArrowDown" ? 1 : -1) + items.length) % items.length;
    items[next].focus();
    if (activate) items[next].click();
  }

  const panelAriaLabel = LEAF_LABELS[tab] || activeCategory?.label || "设置";

  return (
    <dialog
      ref={dialogRef}
      class="apple-settings-dialog"
      inert={!open && mounted}
      aria-hidden={!open && mounted ? "true" : undefined}
      style={!open && mounted ? {gridTemplateColumns: "minmax(0, 1fr)", gridTemplateRows: "auto minmax(0, 1fr)"} : undefined}
      aria-label="设置"
      onKeyDown={e => {
        if ((e.ctrlKey || e.metaKey) && !e.altKey && !e.shiftKey && !e.isComposing && e.key.toLowerCase() === "k"
          && (e.target as Element).closest("dialog") === dialogRef.current && config && !switchingCharacterSignal.value) {
          e.preventDefault();
          setFinding(true);
        }
      }}
      onCancel={(e) => {
        // Ignore bubbling `cancel` events from nested <input type="file"> pickers when the user clicks X/Cancel.
        if (e.target !== dialogRef.current) return;
        e.preventDefault();
        requestClose();
      }}
      onPointerDown={(e) => {
        backdropPressRef.current = e.target === dialogRef.current;
      }}
      onClick={(e) => {
        const startedOnBackdrop = backdropPressRef.current;
        backdropPressRef.current = false;
        if (startedOnBackdrop && e.target === dialogRef.current) {
          requestClose();
        }
      }}
    >
      {mounted && <>
      <div class="dialog-head">
        <h2 class="dialog-title">设置</h2>
        {config && <button type="button" class="settings-find-button" aria-label="搜索设置" aria-haspopup="dialog"
          aria-keyshortcuts="Control+k Meta+k" disabled={switchingCharacterSignal.value} onClick={() => setFinding(true)}>
          <NavIcon name="search" /><span>搜索设置</span><kbd>Ctrl K</kbd>
        </button>}
        <div class="settings-status-actions">
          {props.switchTarget ? <span role="status">正在切换到「{props.switchTarget}」…</span>
            : statusMsg && <span role="status">{statusMsg}</span>}
          {statusMsg && <button type="button" aria-label="关闭提示" onClick={() => setStatusMsg("")}>×</button>}
          {statusMsg && /失败|没能|无法|请检查|请稍后/.test(statusMsg) && tab !== "diagnostics" && <button onClick={() => navigate("diagnostics", true)}>查看日志</button>}
          {(modelEdit === "dirty" || dirtyCard) && <button type="button" onClick={() => requestClose()}>取消</button>}
          <button type="button" disabled={cardBusy || switchingCharacterSignal.value || modelEdit === "saving"} onClick={() => void finishSettings()}>
            {modelEdit === "saving" || cardBusy ? "正在保存…" : modelEdit === "dirty" || dirtyCard ? "保存并完成" : "完成"}
          </button>
        </div>
      </div>

      <div class="settings-split-shell">
        {isCoarseTouch ? (
          <div class="settings-mobile-nav is-touch-strip is-v2-grouped">
            <div
              ref={mobileStripRef}
              class="settings-mobile-v2-groups"
              role="tablist"
              aria-label="设置分区"
              onKeyDown={e => {
                if (!["ArrowLeft", "ArrowRight", "ArrowUp", "ArrowDown", "Home", "End"].includes(e.key)) return;
                e.preventDefault();
                moveFocus(e.currentTarget, e.key, true);
              }}
            >
              {availableGroups.map((g) => (
                <div key={g.group} class="settings-mobile-v2-row">
                  <span class="settings-mobile-v2-group-label">{g.group}</span>
                  <div class="settings-mobile-v2-tabs">
                    {g.items.map((cat) => (
                      <button
                        key={cat.id}
                        id={`settings-touch-${cat.id}`}
                        type="button"
                        role="tab"
                        tabIndex={activeCategory?.id === cat.id ? 0 : -1}
                        aria-controls="settings-panel"
                        aria-selected={activeCategory?.id === cat.id}
                        class={`settings-mobile-v2-tab ${activeCategory?.id === cat.id ? "is-active" : ""}`}
                        onClick={() => selectCategory(cat.id)}
                      >
                        {cat.label}
                      </button>
                    ))}
                  </div>
                </div>
              ))}
            </div>
          </div>
        ) : (
          <label class="settings-mobile-nav"><span>设置分区</span><select value={activeCategory?.id || ""}
            onChange={e => {
              const next = e.currentTarget.value as SettingsCategoryId;
              if (activeCategory) e.currentTarget.value = activeCategory.id;
              selectCategory(next);
            }}>
            {availableGroups.map(g => <optgroup key={g.group} label={g.group}>
              {g.items.map(cat => <option key={cat.id} value={cat.id}>{cat.label}</option>)}
            </optgroup>)}
          </select></label>
        )}
        <nav class="settings-nav-rail" aria-label="设置分区" role="tablist" aria-orientation="vertical"
          onKeyDown={e => {
            if (!["ArrowDown", "ArrowUp", "Home", "End"].includes(e.key)) return;
            e.preventDefault();
            moveFocus(e.currentTarget, e.key, true);
          }}>
          {availableGroups.map((g) => (
            <div class="settings-nav-group" key={g.group}>
              <div class="settings-nav-group-label">{g.group}</div>
              {g.items.map((cat) => (
                <button
                  key={cat.id}
                  id={`settings-cat-${cat.id}`}
                  type="button"
                  role="tab"
                  tabIndex={activeCategory?.id === cat.id ? 0 : -1}
                  aria-controls="settings-panel"
                  aria-selected={activeCategory?.id === cat.id}
                  class={`settings-nav-item ${activeCategory?.id === cat.id ? "is-active" : ""}`}
                  onClick={() => selectCategory(cat.id)}
                >
                  <NavIcon name={cat.id} />
                  {cat.label}
                </button>
              ))}
            </div>
          ))}
        </nav>

        <div ref={contentRef} class="settings-content-pane scroller" id="settings-panel" role="tabpanel" tabIndex={0} aria-label={panelAriaLabel} inert={switchingCharacterSignal.value}>
          {activeCategory && (
            <SettingsPageHeader
              categoryId={activeCategory.id}
              groupLabel={activeGroupLabel}
              title={activeCategory.label}
              guide={getSettingsLeafGuide(tab, isRemote, config?.memory_settings?.engine_version)}
              guideLabel={activeCategory.leaves.find((l) => l.id === tab)?.label || activeCategory.label}
              subTabs={activeCategory.leaves}
              activeSubTab={tab}
              onSelectSubTab={(leafId) => navigate(leafId)}
            />
          )}
          <div key={tab} class="settings-tab-stage" data-nav-dir={navDir}>
          {tabLoad?.tab === tab && tabLoad.state === "slow" && (
            <p class="panel-note" role="status">正在读取{tabLoad.label}…</p>
          )}
          {tabLoad?.tab === tab && tabLoad.state === "error" && (
            <div class="bgm-error" role="alert">
              未能读取{tabLoad.label}。
              <button type="button" onClick={reloadTab}>重新读取{tabLoad.label}</button>
            </div>
          )}
          <RecoveryBoundary key={tab + "/" + effectiveRemoteSession.permission}><SettingsView.Provider value={view}>
          {config && (tab === "interface" || tab === "background") && (
            <InterfaceTab ready={ready} key={tab} page={tab} config={config} themes={themes} activePack={props.themePack} updateCfg={updateCfg} flashStatus={flashStatus} onThemesUpdated={onThemesUpdated} />
          )}
          {ready && <>
          {config && (tab === "avatar" || tab === "stage") && (
            <AvatarTab key={tab} page={tab} activePack={props.themePack}
              config={config}
              themes={themes}
              avatars={effectiveAvatars}
              avatarManifests={effectiveManifests}
              stageStatus={avatarStageStatus || { loading: false, loadedName: "", fps: 0, motionName: null, error: "" }}
              updateCfg={updateCfg}
              flashStatus={flashStatus}
              onThemesUpdated={onThemesUpdated}
              onRefreshAvatars={onRefreshAvatars}
              onPlayMotion={(m) => onPlayAvatarMotion?.(m)}
              onStopMotion={() => onStopAvatarMotion?.()}
              onResetPose={() => onResetAvatarPose?.()}
              onTriggerCue={(k) => onTriggerAvatarCue?.(k)}
            />
          )}
          {tab === "sessions" && (
            <SessionsTab key={characterId} character={characterId || ""} canManage={!isChatOnlyRemote}
              session={session} sessions={sessions} branches={branches} onSelectSession={onSelectSession} onSessionReload={onSessionReload} onSessionsChanged={onSessionsChanged} flashStatus={flashStatus} />
          )}
          {config && tab === "model" && (
            isChatOnlyRemote ? (
              <section class="settings-group" aria-label="对话模型">
                <div class="setting-row-between">
                  <h3 class="section-heading">对话模型</h3>
                  <span class="pill-badge">畅聊安全模式</span>
                </div>
                <p class="panel-note">
                  当前使用默认模型：<code class="mono">{config.active_provider_id} / {config.active_model_id}</code>
                </p>
                <div class="remote-locked-notice" role="status">
                  当前处于「畅聊安全」模式，模型服务商列表、接口地址与 API 密钥配置已锁定。请在电脑端「设置 → 远程访问」为该设备开启「允许完整管理」后操作。
                </div>
              </section>
            ) : (
              <ModelTab key={accessRevision} config={config} session={session} providers={providers} templates={templates} protocols={protocols} setProviders={setProviders} updateCfg={updateCfg} onSessionReload={onSessionReload} flashStatus={flashStatus}
                editor={modelEditor} setEditState={setModelEdit} beforeChange={beforeModelChange} />
            )
          )}
          {readOnlyAsset && (
            <section class="settings-group" aria-label={panelAriaLabel}>
              <h3 class="section-heading">{panelAriaLabel}</h3>
              {tab === "preset" && activePreset && <p>当前预设 · {activePreset.name}</p>}
              {tab === "persona" && editingPersona && <p>{editingPersona.name}　{editingPersona.description}</p>}
              {tab === "world_info" && worldInfo && <p>{worldInfo.name} · 共 {worldInfo.entries.length} 条设定</p>}
              <div class="remote-locked-notice" role="status">
                当前设备仅可查看{panelAriaLabel}摘要。如需更改，请在电脑端操作。
              </div>
            </section>
          )}
          {config && tab === "preset" && !readOnlyAsset && (
            <PresetTab config={config} updateCfg={updateCfg} session={session} presets={presets} activePreset={activePreset} setPresets={setPresets} setActivePreset={editPreset}
              beginPresetChoice={beginPresetChoice} capturePresetChoice={capturePresetChoice} activatePreset={activatePreset} flashStatus={flashStatus} />
          )}
          {tab === "card" && <CardTab readOnly={isChatOnlyRemote} card={card} dirtyCard={dirtyCard} saveCardDraft={saveCardDraft} conflict={conflict} resolveConflict={resolveConflict} setCard={setCard} writeCard={writeCard} cardBusy={cardBusy} replacing={replacingCard}
            discardDraft={discardDraft}
            voiceLoading={health?.tts_loading}
            flashStatus={flashStatus} switchNotice={props.switchNotice}
            onSwitchCharacter={(id) => props.onSwitchCharacter(id, null)}
            onStartChat={onClose} />}
          {tab === "persona" && !readOnlyAsset && (
            <PersonaTab key={session?.id} selectPersona={selectPersona} clearPersonaDraft={clearPersonaDraft} session={session} personas={personas} editingPersona={editingPersona} setPersonas={setPersonas}
              setEditingPersona={setEditingPersona} onSessionReload={onSessionReload} flashStatus={flashStatus}
              onSessionsChanged={onSessionsChanged} onSelectSession={onSelectSession} onClose={() => requestClose()} />
          )}
          {tab === "world_info" && !readOnlyAsset && <WorldInfoTab worldInfo={worldInfo} setWorldInfo={setWorldInfo} writeBook={writeBook} busy={bookBusy} />}
          {config && tab === "quick" && <QuickRepliesTab editor={quickEditor} key={characterId} config={config} updateCfg={updateCfg} flashStatus={flashStatus} />}
          {config && tab === "memory" && (
            <MemoryTab config={config} health={health} session={session} memStatus={memStatus} capsules={capsules} setMemStatus={setMemStatus} setCapsules={setCapsules} updateCfg={updateCfg} flashStatus={flashStatus}
              onSelectSession={onSelectSession}
              onOpenSource={target=>target==="chat"?requestClose():navigate(target,true)}
              character={characterId || ""} sessions={sessions} legacyReadOnly={isChatOnlyRemote} reloadSession={() => {onSessionReload();onSessionsChanged();}} />
          )}
          {config && tab === "context" && (characterId ?
            <ContextWorkbench key={JSON.stringify([characterId,session?.id,session?.active_branch_id])}
              character={characterId} sessionId={session?.id ?? null} config={config} updateCfg={updateCfg}
              leaveGuard={workbenchLeave} /> : <p>正在读取角色…</p>)}
          {config && tab === "remote" && (
            <RemoteTab
              config={config}
              updateCfg={updateCfg}
              flashStatus={flashStatus}
              remoteSession={effectiveRemoteSession}
              onRemoteStatusChanged={onRemoteStatusChanged}
              onRemoteLogout={onRemoteLogout}
              onOpenCallSettings={() => navigate("call", true)}
            />
          )}
          {tab === "plugins" && (
            isChatOnlyRemote ? (
              <section class="settings-group" aria-label="插件管理">
                <div class="setting-row-between">
                  <h3 class="section-heading">插件管理</h3>
                  <span class="pill-badge">畅聊安全模式</span>
                </div>
                <div class="remote-locked-notice" role="status">
                  当前处于「畅聊安全」模式，插件导入、启停与卸载已锁定。请在电脑端「设置 → 远程访问」为该设备开启「允许完整管理」后使用。
                </div>
              </section>
            ) : (
              <PluginsTab onChanged={props.onPluginsChanged} onPlay={onPlayAuditionUrl} />
            )
          )}
          {tab === "diagnostics" && (
            isChatOnlyRemote ? (
              <section class="settings-group" aria-label="日志与诊断">
                <div class="setting-row-between">
                  <h3 class="section-heading">日志与诊断</h3>
                  <span class="pill-badge">畅聊安全模式</span>
                </div>
                <div class="remote-locked-notice" role="status">
                  当前处于「畅聊安全」模式，运行日志与系统性能诊断已锁定。请在电脑端「设置 → 远程访问」为该设备开启「允许完整管理」后查看。
                </div>
              </section>
            ) : (
              <DiagnosticsTab />
            )
          )}
          {config && tab === "about" &&
            <AboutTab key={characterId} remote={isRemote} updateCfg={updateCfg} />}
          {config && activeCharacterSignal.value && tab === "songs" &&
            <SongbookSection key={activeCharacterSignal.value.id} character={activeCharacterSignal.value.id} settings={config.singing_settings} />}
          {config && props.liveCompanion && tab === "call" && (
            <CallSettingsTab companion={props.liveCompanion} config={config} updateCfg={updateCfg} flashStatus={flashStatus} />
          )}
          {config && props.liveCompanion && tab === "vision" && (
            <VisionSettingsTab companion={props.liveCompanion} onOpenModel={() => navigate("model", true)} />
          )}
          {config && tab === "bgm" && <BgmSettingsSection settings={config.bgm_settings} />}
          {config && tab === "voice" && (
            <VoiceTab open={open} config={config} emotions={emotions} soundboard={soundboard} health={health} setEmotions={setEmotions}
              saving={savingRecipe} setSaving={setSavingRecipe}
              updateCfg={updateCfg} flashStatus={flashStatus} onPlayAuditionUrl={onPlayAuditionUrl}
              onPlayAuditionSequence={onPlayAuditionSequence} onStopAudition={props.onStopAudition}
              onPrepareAudition={props.onPrepareAudition} />
          )}
          </>}
          </SettingsView.Provider></RecoveryBoundary>
          </div>
        </div>
      </div>
      </>}
      {open && songClose && <SongDraftNotice cancel={dismissSongClose} proceed={songClose.proceed} />}
      {open && finding && <SettingsFinder categories={flatCategories} remote={isRemote}
        memoryEngine={config?.memory_settings?.engine_version} close={() => setFinding(false)}
        choose={(id, anchor) => {
          setFinding(false);
          navigate(id, true, false, anchor);
        }} />}
      {open && pendingChange && <UnsavedChanges key={pendingChange.kind} change={pendingChange} close={dismissChange} />}
    </dialog>
  );
}
