import { batch } from "@preact/signals";
import { useCallback, useEffect, useLayoutEffect, useRef, useState } from "preact/hooks";
import { api } from "../services/api";
import type { AudioQueuePlayer } from "../services/audioQueue";
import { prepareCharacterExtras, type ExtraFailure } from "../services/characterExtras";
import { stopSinging } from "../services/singingControls";
import {
  activeCharacterSignal, activeSegmentSignal, activeSessionSignal, appTitle, FRAMEWORK_TITLE,
  applySessionDetailToStore, avatarAdaptersSignal, avatarManifestsSignal, avatarStateSignal,
  branchesSignal, captureCharacterContext, characterEmotionsSignal, characterGeneration,
  characterSoundsSignal, charactersSignal, clearReplyFailure, configAccessRevision, configSignal, endStreaming,
  healthSignal, messagesSignal, recipeErrorSignal, sessionsSignal, statusNoticeSignal,
  resetPendingTurn, switchingCharacterSignal, themesSignal, timelineGeneration,
} from "../state/appStore";
import { closeConversationDraft, flushConversationDraft, lastConversation, syncDraftFromStorage } from "../state/conversationDraft";
import type { CharacterCard } from "../types";
import { characterKey, isCharacterKey, readProfileItem, writeProfileItem } from "../utils/profileStorage";
import { uiError } from "../utils/uiError";
import type { useRemoteLock } from "./useRemoteLock";
import type { createSessionActions } from "./useSessionActions";

interface WorkspaceOptions {
  beforeSessionOpen?: (proceed: () => void) => void;
  actions: ReturnType<typeof createSessionActions>;
  audioPlayer: AudioQueuePlayer;
  remote: ReturnType<typeof useRemoteLock>;
  setAuthorNoteDraft: (note: string) => void;
  setAuthorNoteOpen: (open: boolean) => void;
  setInspectorOpen: (open: boolean) => void;
  setSettingsOpen: (open: boolean) => void;
}

export interface SwitchRecovery {
  previousId?: string;
  requestedId: string;
  reason: string;
  sessionId?: string;
  note: string;
  noteOpen: boolean;
  card: CharacterCard | null;
}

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

interface SessionLink { id: string; character?: string }

export function parseSessionLink(value: unknown, character?: unknown): SessionLink | undefined {
  if (typeof value !== "string" || !value.trim()) return;
  const id = value.trim();
  if (id.startsWith("{") || id.startsWith("[")) {
    try {
      const parsed: unknown = JSON.parse(id);
      if (!parsed || typeof parsed !== "object" || !("session_id" in parsed) ||
          typeof parsed.session_id !== "string" || !parsed.session_id.trim()) return;
      const owner = "character_id" in parsed ? parsed.character_id : undefined;
      if (owner !== undefined && typeof owner !== "string") return;
      if (character !== undefined && character !== owner) return;
      return {id: parsed.session_id.trim(), character: owner?.trim() || undefined};
    } catch { return; }
  }
  if (character !== undefined && typeof character !== "string") return;
  return {id, character: character?.trim() || undefined};
}

function consumeSessionLink() {
  const bridge = window.__TAVERN_MOBILE_BRIDGE__ as (typeof window.__TAVERN_MOBILE_BRIDGE__ & {
    consumePendingSession?: () => string;
  });
  try {
    return parseSessionLink(bridge?.consumePendingSession?.() || bridge?.consumePendingSessionId?.());
  } catch { return; }
}

function clearWorkspace() {
  batch(() => {
    resetPendingTurn();
    activeCharacterSignal.value = null;
    healthSignal.value = null;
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

function useHealthRefresh(remoteLocked: boolean) {
  const activeCharacter = activeCharacterSignal.value;
  const config = configSignal.value;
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
}

export function useWorkspaceBootstrap({
  actions, audioPlayer, beforeSessionOpen, remote: { remoteLocked, lockRemote, checkRemoteAccess, isRemote },
  setAuthorNoteDraft, setAuthorNoteOpen, setSettingsOpen, setInspectorOpen,
}: WorkspaceOptions) {
  useHealthRefresh(remoteLocked);
  const [workspaceError, setWorkspaceError] = useState("");
  const [extrasFailed, setExtrasFailed] = useState<ExtraFailure[]>([]);
  const pendingDeepLinkSessionRef = useRef<SessionLink>();
  const switchResult = useRef<Awaited<ReturnType<typeof api.switchActiveCharacter>> | null>(null);
  const [loading, setLoading] = useState(true);
  const [switchNotice, setSwitchNotice] = useState("");
  const [restoredCard, setRestoredCard] = useState<{ packId: string; card: CharacterCard | null } | null>(null);
  const reconcile = useRef<SwitchRecovery | null>(null);
  const refreshSequence = useRef(0);
  const retrySequence = useRef(0);
  const [pathWarnDismissed, setPathWarnDismissed] = useState(() => {
    try {
      return readProfileItem(window.localStorage, "ytavern_dismiss_ascii_warn") === "1";
    } catch {
      return false;
    }
  });
  const health = healthSignal.value;
  const showAsciiPathWarn =
    !isRemote && !pathWarnDismissed && health?.is_ascii_path === false &&
    !health.tts_ready && Boolean(health.tts_error) &&
    (health.tts_engine === "gsv" || health.tts_requested_engine === "gsv");
  const dismissPathWarning = () => {
    setPathWarnDismissed(true);
    try { writeProfileItem(window.localStorage, "ytavern_dismiss_ascii_warn", "1"); } catch { /* Optional. */ }
  };

  const loadCharacter = useCallback(async (preferredSession?: string) => {
    const sequence = ++refreshSequence.current;
    const character = characterGeneration.peek();
    const timeline = timelineGeneration.peek();
    const initialSessionId = activeSessionSignal.peek()?.id;
    // A switch away and back can leave the same IDs with a newer author note.
    const current = () => sequence === refreshSequence.current && character === characterGeneration.peek()
      && timeline === timelineGeneration.peek() && initialSessionId === activeSessionSignal.peek()?.id;
    setExtrasFailed([]);
    const queued = pendingDeepLinkSessionRef.current;
    pendingDeepLinkSessionRef.current = undefined;
    const link = queued ?? (preferredSession === undefined ? consumeSessionLink() ?? parseSessionLink(parseSessionHash()) : undefined);
    const active = api.getActiveCharacter();
    let access = configAccessRevision;
    const config = api.getConfig();
    const listed = api.listSessions();
    const attachExtras = prepareCharacterExtras();
    // Start history as soon as its owner and target are known. Slow config and
    // asset requests must not add another round trip to the critical path.
    const history = (async () => {
      const meta = await active;
      if (!current()) return null;
      const linkedId = !link?.character || link.character === meta.id ? link?.id : undefined;
      const preferred = preferredSession ?? lastConversation(meta.id);
      const read = async (id: string) => {
        const response = await api.getSession(id);
        return response.session.id === id && response.session.character_id === meta.id ? response : null;
      };
      if (linkedId) {
        const response = await read(linkedId).catch(() => null);
        if (response || !current()) return response;
      }
      // A remembered session can start in parallel with the list. Only
      // install that speculative response if it still belongs to the list.
      const remembered = preferred && preferred !== linkedId ? read(preferred).catch(() => null) : null;
      const sessions = (await listed).sessions || [];
      if (!current()) return null;
      const selected = sessions.find(item => item.id === preferred) ?? sessions[0];
      if (!selected) return null;
      const cached = selected.id === preferred ? await remembered : null;
      if (!current()) return null;
      const response = cached ?? await read(selected.id);
      if (current() && !response) throw new Error("对话与当前角色不匹配。");
      return response;
    })();
    const [meta, initialConfig, sl, initial] = await Promise.all([active, config, listed, history]);
    if (!current()) return false;
    const sessions = sl.sessions || [];
    let detail = initial;
    let deepLinked = !!link && detail?.session.id === link.id && (!link.character || link.character === meta.id);
    while (pendingDeepLinkSessionRef.current) {
      const late: SessionLink = pendingDeepLinkSessionRef.current;
      pendingDeepLinkSessionRef.current = undefined;
      if (late.character && late.character !== meta.id) continue;
      const response = await api.getSession(late.id).catch(() => null);
      if (!current()) return false;
      if (response?.session.id === late.id && response.session.character_id === meta.id) {
        detail = response;
        deepLinked = true;
      }
    }
    // The role can change while history or a deep link is still loading.
    let cfg = initialConfig;
    while (access !== configAccessRevision) {
      access = configAccessRevision;
      cfg = await api.getConfig();
      if (!current()) return false;
    }
    if (!meta.id || (cfg.active_character_id && cfg.active_character_id !== meta.id)
      || sessions.some(item => item.character_id && item.character_id !== meta.id)
      || (detail && detail.session.character_id !== meta.id)) {
      throw new Error("读取期间角色包发生了切换，请重试。");
    }
    const nextSessions = detail && !sessions.some((item) => item.id === detail.session.id)
      ? [detail.session, ...sessions]
      : sessions;
    const installed = batch(() => {
      const replacing = activeCharacterSignal.peek()?.id !== meta.id || switchingCharacterSignal.peek();
      if (replacing) clearWorkspace();
      activeCharacterSignal.value = meta;
      if (switchResult.current?.character.id === meta.id) healthSignal.value = switchResult.current.health;
      switchResult.current = null;
      configSignal.value = cfg;
      if (healthSignal.peek()?.active_character_id !== meta.id) healthSignal.value = null;
      sessionsSignal.value = nextSessions;
      if (detail) return applySessionDetailToStore(detail);
      activeSessionSignal.value = null;
      messagesSignal.value = [];
      branchesSignal.value = [];
      closeConversationDraft();
      return true;
    });
    if (!installed) return false;
    attachExtras(meta.id, () => sequence === refreshSequence.current && activeCharacterSignal.peek()?.id === meta.id,
      issue => setExtrasFailed(prev => [...prev, issue]));
    if (deepLinked) {
      setSettingsOpen(false);
      setInspectorOpen(false);
    }
    setAuthorNoteDraft(detail?.session.author_note || "");
    document.title = appTitle.peek();
    return true;
  }, [setAuthorNoteDraft, setInspectorOpen, setSettingsOpen]);

  const invalidateWorkspace = useCallback(() => {
    ++refreshSequence.current;
    ++retrySequence.current;
    reconcile.current = null;
    actions.cancelSessionReads();
    setSwitchNotice("");
    setRestoredCard(null);
    setExtrasFailed([]);
  }, [actions]);

  const resetWorkspace = useCallback((next: Awaited<ReturnType<typeof api.switchActiveCharacter>> | null, recovery: SwitchRecovery | null) => {
    reconcile.current = recovery;
    switchResult.current = next;
    setAuthorNoteOpen(false);
    setAuthorNoteDraft("");
    setInspectorOpen(false);
    announceCharacter(next?.character.id || `verifying-${Date.now()}`);
  }, [setAuthorNoteOpen, setAuthorNoteDraft, setInspectorOpen]);

  useLayoutEffect(() => {
    if (!remoteLocked) return;
    // Invalidate late settings, history and media completions before unlocking
    // with a different device. Drafts remain stored for the original conversation.
    invalidateWorkspace();
    pendingDeepLinkSessionRef.current = undefined;
    switchResult.current = null;
    window.dispatchEvent(new Event("tavern:companion-stop"));
    audioPlayer.abortAll();
    stopSinging("switch");
    batch(() => {
      characterGeneration.value++;
      switchingCharacterSignal.value = false;
      charactersSignal.value = [];
      clearWorkspace();
    });
    setSettingsOpen(false);
    setAuthorNoteOpen(false);
    setAuthorNoteDraft("");
    setInspectorOpen(false);
    document.title = FRAMEWORK_TITLE;
  }, [remoteLocked, invalidateWorkspace, audioPlayer, setSettingsOpen, setAuthorNoteOpen, setAuthorNoteDraft, setInspectorOpen]);

  const retryLoad = useCallback(async () => {
    const request = ++retrySequence.current;
    const pending = reconcile.current;
    setLoading(true);
    setWorkspaceError("");
    try {
      const attempts = pending ? 2 : 1;
      for (let attempt = 0; attempt < attempts; attempt++) {
        try {
          const current = () => request === retrySequence.current;
          if (!await checkRemoteAccess(current) || !current()) return;
          let previous = false;
          if (pending) {
            const observed = await api.getActiveCharacter();
            if (request !== retrySequence.current) return;
            if (!observed.id) throw new Error("服务尚未返回当前角色包");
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
            if (switchingCharacterSignal.peek()) {
              clearWorkspace();
              document.title = FRAMEWORK_TITLE;
            }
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
    } finally {
      if (request === retrySequence.current) setLoading(false);
    }
  }, [loadCharacter, lockRemote, checkRemoteAccess, setAuthorNoteDraft, setAuthorNoteOpen]);

  useEffect(() => {
    void retryLoad();
    const onStorage = (event: StorageEvent) => {
      syncDraftFromStorage(event);
      if (isCharacterKey(event.key) && event.newValue !== activeCharacterSignal.value?.id) window.location.reload();
    };
    const onVisibility = () => { if (document.hidden) flushConversationDraft(); };
    window.addEventListener("pagehide", flushConversationDraft);
    document.addEventListener("visibilitychange", onVisibility);
    window.addEventListener("storage", onStorage);
    return () => {
      ++refreshSequence.current;
      ++retrySequence.current;
      flushConversationDraft();
      window.removeEventListener("pagehide", flushConversationDraft);
      document.removeEventListener("visibilitychange", onVisibility);
      window.removeEventListener("storage", onStorage);
    };
  }, [retryLoad]);

  useEffect(() => {
    const jumpToSession = (sessionId: string, characterId?: string) => {
      const link = parseSessionLink(sessionId, characterId);
      if (!link) return;
      if (remoteLocked || !configSignal.peek() || switchingCharacterSignal.peek()) {
        pendingDeepLinkSessionRef.current = link;
        return;
      }
      if (link.character && link.character !== activeCharacterSignal.peek()?.id) return;
      const current = captureCharacterContext();
      const proceed = () => {
        if (!current()) return;
        setSettingsOpen(false);
        setInspectorOpen(false);
        void actions.selectSession(link.id, link.character).then(accepted => {
          if (accepted && current()) void actions.syncSessionsList(false);
        });
      };
      if (beforeSessionOpen) beforeSessionOpen(proceed);
      else proceed();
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
  }, [actions, beforeSessionOpen, remoteLocked, setSettingsOpen, setInspectorOpen]);

  return {
    loading, workspaceError, extrasFailed, setExtrasFailed, showAsciiPathWarn, dismissPathWarning,
    loadCharacter, retryLoad, invalidateWorkspace, resetWorkspace, restoredCard, switchNotice,
  };
}
