import { useCallback, useEffect, useRef, useState } from "preact/hooks";
import { effect, signal } from "@preact/signals";
import { apiRemote } from "../services/apiRemote";
import { captureCharacterContext, configSignal, patchVisualConfigOptimistic, refreshConfigAccess, statusNoticeSignal } from "../state/appStore";
import type { ChatLayoutMode, RemoteSessionInfo } from "../types";
import { readProfileItem, writeProfileItem } from "../utils/profileStorage";
import { useMobileRemoteMode } from "./useMobileRemoteMode";
import { useThemeEffect } from "./useThemeEffect";

const unverified: RemoteSessionInfo = { remote: true, authenticated: false, permission: "chat_only", device: null };
const probeUnavailable = "暂时无法核实权限，已暂停管理操作。";
const chatOnlyNotice = "当前设备仅可聊天，无法更改模型。";

// Only visible sensitive views need periodic checks while focus stays put.
const accessWatchers = signal(0);
export function watchRemoteAccess() {
  accessWatchers.value++;
  return () => { accessWatchers.value--; };
}

export function useRemoteLock() {
  const [remoteSession, setRemoteSession] = useState<RemoteSessionInfo>(unverified);
  const latest = useRef(unverified);
  const install = useCallback((session: RemoteSessionInfo) => {
    latest.current = session;
    setRemoteSession(session);
  }, []);
  const [remoteLocked, setRemoteLocked] = useState(false);
  const revision = useRef(0);
  const needsConfigRefresh = useRef(false);
  const lockRemote = useCallback(() => {
    ++revision.current;
    refreshConfigAccess(true, false);
    install(unverified);
    setRemoteLocked(true);
  }, [install]);

  const checkRemoteAccess = useCallback(async (current: () => boolean) => {
    const request = ++revision.current;
    let session: RemoteSessionInfo;
    try {
      session = await apiRemote.getSession();
    } catch (error) {
      if (!current() || request !== revision.current) return false;
      if ((error as { status?: number })?.status === 401) {
        lockRemote();
        return false;
      }
      // Let bootstrap offer retry without treating an unavailable probe as local access.
      throw error;
    }
    if (!current() || request !== revision.current) return false;
    if (session.remote && !session.authenticated) {
      lockRemote();
      return false;
    }
    // Bootstrap loads the configuration itself after the permission probe.
    refreshConfigAccess(session.permission === "chat_only", false);
    install(session);
    needsConfigRefresh.current = false;
    setRemoteLocked(false);
    return true;
  }, [install, lockRemote]);

  // Focus changes and explicit writes share the same revocation path. A new
  // probe invalidates older replies, even when the tab stayed in front.
  const recheck = useCallback(async () => {
    const previous = latest.current;
    if (!previous.authenticated || !previous.remote) return previous.authenticated && !previous.remote;
    const attempt = ++revision.current;
    let session: RemoteSessionInfo;
    try {
      session = await apiRemote.getSession();
    } catch {
      if (attempt === revision.current && previous.permission === "full_control") {
        install({...previous, permission: "chat_only",
          device: previous.device && {...previous.device, permission: "chat_only"}});
        needsConfigRefresh.current = true;
        refreshConfigAccess(true, "unverified");
        statusNoticeSignal.value = probeUnavailable;
      }
      return false;
    }
    if (attempt !== revision.current) return false;
    if (!session.remote || !session.authenticated || (previous.device && session.device?.id !== previous.device.id)) {
      lockRemote();
      return false;
    }
    const changed = needsConfigRefresh.current || session.permission !== previous.permission;
    if (changed || session.device?.name !== previous.device?.name) install(session);
    if (changed) {
      needsConfigRefresh.current = false;
      refreshConfigAccess(session.permission === "chat_only");
      if (session.permission === "chat_only") statusNoticeSignal.value = chatOnlyNotice;
      else if ([probeUnavailable, chatOnlyNotice].includes(statusNoticeSignal.peek())) statusNoticeSignal.value = "";
    }
    return session.permission === "full_control";
  }, [install, lockRemote]);

  useEffect(() => {
    let checking = false;
    let disposed = false;
    let repeat = false;
    const refresh = () => {
      if (!latest.current.authenticated || !latest.current.remote || disposed) return;
      if (checking) { repeat = true; return; }
      checking = true;
      void recheck().finally(() => {
        checking = false;
        if (repeat) { repeat = false; refresh(); }
      });
    };
    const resume = () => { if (!document.hidden) refresh(); };
    const stopPolling = effect(() => {
      if (!accessWatchers.value || !latest.current.remote || !latest.current.authenticated) return;
      // Do not queue another poll behind a slow probe that may outlive the view.
      const timer = window.setInterval(() => { if (!checking) resume(); }, 3000);
      return () => window.clearInterval(timer);
    });
    window.addEventListener("focus", resume);
    document.addEventListener("visibilitychange", resume);
    window.addEventListener("tavern:remote-unauthorized", refresh);
    return () => {
      disposed = true;
      stopPolling();
      ++revision.current;
      window.removeEventListener("focus", resume);
      document.removeEventListener("visibilitychange", resume);
      window.removeEventListener("tavern:remote-unauthorized", refresh);
    };
  }, [recheck]);

  const isRemote = remoteSession.remote;
  const canManageHistory = !remoteLocked && remoteSession.authenticated && (!isRemote || remoteSession.permission === "full_control");
  const mobileRemote = useMobileRemoteMode(remoteSession);
  return { remoteSession, remoteLocked, lockRemote, checkRemoteAccess, verifyModelAccess: recheck,
    isRemote, canManageHistory, mobileRemote };
}

// Remote and mobile layout preferences belong to this device, never the host config.
export function useDeviceLayout(isMiniMode: boolean, isRemoteOrMobile: boolean) {
  const config = configSignal.value;
  const currentPack = captureCharacterContext();
  const [remoteLayoutOverride, setRemoteLayoutOverride] = useState<ChatLayoutMode | null>(() => {
    try {
      const saved = readProfileItem(window.localStorage, "ytavern_remote_layout_mode");
      if (saved === "bubble" || saved === "galgame") return saved;
    } catch {
      // ignore storage errors
    }
    return null;
  });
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
  const ts = config?.theme_settings;
  const effectiveLayoutMode: ChatLayoutMode = isMiniMode
    ? "bubble"
    : isRemoteOrMobile
      ? (remoteLayoutOverride || ts?.chat_layout_mode || "bubble")
      : (ts?.chat_layout_mode || "bubble");
  const resolvedMode = useThemeEffect(config, effectiveLayoutMode);
  const toggleLayoutMode = useCallback(() => {
    const cur = configSignal.peek();
    if (!cur || isMiniMode) return;
    const next: ChatLayoutMode = effectiveLayoutMode === "galgame" ? "bubble" : "galgame";
    if (isRemoteOrMobile) {
      document.documentElement.dataset.layout = next;
      setRemoteLayoutOverride(next);
      try { writeProfileItem(window.localStorage, "ytavern_remote_layout_mode", next); } catch { /* ignore */ }
      return;
    }
    document.documentElement.dataset.layout = next;
    void patchVisualConfigOptimistic({ theme_settings: { chat_layout_mode: next } }, currentPack).catch(() => {
      if (currentPack()) statusNoticeSignal.value = "对话布局保存失败，请重试。";
    });
  }, [effectiveLayoutMode, isMiniMode, isRemoteOrMobile, currentPack]);
  return { portrait3dLayout, setPortrait3dLayout, effectiveLayoutMode, resolvedMode, toggleLayoutMode };
}
