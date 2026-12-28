import { useCallback, useEffect, useRef, useState } from "preact/hooks";
import { apiRemote } from "../services/apiRemote";
import { captureCharacterContext, configSignal, patchVisualConfigOptimistic, refreshConfigAccess, statusNoticeSignal } from "../state/appStore";
import type { ChatLayoutMode, RemoteSessionInfo } from "../types";
import { readProfileItem, writeProfileItem } from "../utils/profileStorage";
import { useMobileRemoteMode } from "./useMobileRemoteMode";
import { useThemeEffect } from "./useThemeEffect";

const unverified: RemoteSessionInfo = { remote: true, authenticated: false, permission: "chat_only", device: null };

export function useRemoteLock() {
  const [remoteSession, setRemoteSession] = useState<RemoteSessionInfo>(unverified);
  const [remoteLocked, setRemoteLocked] = useState(false);
  const revision = useRef(0);
  const needsConfigRefresh = useRef(false);
  const lockRemote = useCallback(() => {
    ++revision.current;
    setRemoteSession(unverified);
    setRemoteLocked(true);
  }, []);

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
    setRemoteSession(session);
    needsConfigRefresh.current = false;
    setRemoteLocked(false);
    return true;
  }, [lockRemote]);

  useEffect(() => {
    let checking = false;
    let disposed = false;
    let repeat = false;
    const refresh = () => {
      if (remoteLocked || !remoteSession.authenticated || !remoteSession.remote || disposed) return;
      if (checking) { repeat = true; return; }
      checking = true;
      const attempt = revision.current;
      void apiRemote.getSession().then((sess) => {
        if (disposed || attempt !== revision.current) return;
        if (!sess.remote || !sess.authenticated || (remoteSession.device && sess.device?.id !== remoteSession.device.id)) {
          lockRemote();
        } else if (needsConfigRefresh.current || sess.permission !== remoteSession.permission || sess.device?.name !== remoteSession.device?.name) {
          setRemoteSession(sess);
          if (needsConfigRefresh.current || sess.permission !== remoteSession.permission) {
            needsConfigRefresh.current = false;
            refreshConfigAccess(sess.permission === "chat_only");
          }
        }
      }).catch(() => {
        if (!disposed && attempt === revision.current && remoteSession.permission === "full_control") {
          setRemoteSession({...remoteSession, permission: "chat_only"});
          needsConfigRefresh.current = true;
          refreshConfigAccess(true, false);
          statusNoticeSignal.value = "暂时无法核实权限，已暂停管理操作。";
        }
      }).finally(() => {
        checking = false;
        if (repeat && attempt === revision.current) { repeat = false; refresh(); }
      });
    };
    const resume = () => { if (!document.hidden) refresh(); };
    window.addEventListener("focus", resume);
    document.addEventListener("visibilitychange", resume);
    window.addEventListener("tavern:remote-unauthorized", refresh);
    return () => {
      disposed = true;
      window.removeEventListener("focus", resume);
      document.removeEventListener("visibilitychange", resume);
      window.removeEventListener("tavern:remote-unauthorized", refresh);
    };
  }, [remoteLocked, lockRemote, remoteSession]);

  const isRemote = remoteSession.remote;
  const canManageHistory = !remoteLocked && (!isRemote || remoteSession.permission === "full_control");
  const mobileRemote = useMobileRemoteMode(remoteSession);
  return { remoteSession, remoteLocked, lockRemote, checkRemoteAccess, isRemote, canManageHistory, mobileRemote };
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
