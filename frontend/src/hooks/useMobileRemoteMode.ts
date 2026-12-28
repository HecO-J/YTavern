import { useCallback, useEffect, useState } from "preact/hooks";
import { signal } from "@preact/signals";
import type { AvatarStageStatus } from "../avatar/AvatarAdapter";
import type { RemoteSessionInfo, TavernMobileConnectionInfo } from "../types/remote";

import { readProfileItem, writeProfileItem } from "../utils/profileStorage";

// The session flag is the user's preference. Only the mounted chat stage can confirm a picture.
type StageView = Pick<AvatarStageStatus, "actualAdapterId" | "fallbackReason" | "loading">;
const stageView = signal<StageView>({ loading: false });

export function reportStageView({ actualAdapterId, fallbackReason, loading }: StageView) {
  const previous = stageView.peek();
  if (actualAdapterId !== previous.actualAdapterId || fallbackReason !== previous.fallbackReason
      || loading !== previous.loading) stageView.value = { actualAdapterId, fallbackReason, loading };
}

export function remoteStageView(enabled: boolean, hasModels = true) {
  const { actualAdapterId, fallbackReason, loading } = stageView.value;
  const active = enabled && hasModels && actualAdapterId === "unity_stage";
  const label = active ? "3D 舞台" : !enabled ? "省流立绘" : loading ? "连接中"
    : actualAdapterId === "portrait_2d" ? "2D 立绘" : "舞台未连接";
  const title = !enabled ? (hasModels ? "点击开启 3D 舞台" : "暂无可用的 3D 模型")
    : active ? "当前为 3D 舞台，点击切回省流 2D 立绘"
    : (fallbackReason || label) + "，点击关闭 3D 并切回省流模式";
  return { active, label, title };
}

const STAGE_ENABLED_KEY = "ytavern_mobile_stage_enabled";
const STAGE_HD_KEY = "ytavern_remote_stage_hd";

function readSessionFlag(key: string, fallback = false): boolean {
  try {
    const val = readProfileItem(window.sessionStorage, key);
    if (val === "1") return true;
    if (val === "0") return false;
  } catch {
    // sessionStorage may be unavailable in restricted frames
  }
  return fallback;
}

function writeSessionFlag(key: string, value: boolean): void {
  try {
    writeProfileItem(window.sessionStorage, key, value ? "1" : "0");
  } catch {
    // ignore storage errors
  }
}

function readBridgeConnectionInfo(): TavernMobileConnectionInfo | null {
  if (typeof window === "undefined") return null;
  const rawFn = window.__TAVERN_MOBILE_BRIDGE__?.getConnectionInfo;
  if (typeof rawFn !== "function") return null;
  try {
    const parsed = JSON.parse(rawFn() || "{}") as Partial<TavernMobileConnectionInfo>;
    if (!parsed || typeof parsed.mode !== "string") return null;
    const mode = parsed.mode === "wifi" || parsed.mode === "easytier" || parsed.mode === "custom" || parsed.mode === "offline"
      ? parsed.mode
      : "custom";
    const defaultLabel = mode === "wifi" ? "Wi-Fi 直连" : mode === "easytier" ? "专线直连" : mode === "offline" ? "离线" : "远程连接";
    return {
      mode,
      label: String(parsed.label || defaultLabel),
      lanDirect: Boolean(parsed.lanDirect),
    };
  } catch {
    return null;
  }
}

export function useMobileRemoteMode(remoteSession: RemoteSessionInfo) {
  const isRemoteSession = Boolean(remoteSession.remote);
  const hasNativeBridge = typeof window !== "undefined" && Boolean(window.__TAVERN_MOBILE_BRIDGE__);
  const isRemoteOrMobile = isRemoteSession || hasNativeBridge;

  // Local-only state (sessionStorage + React state) — NEVER calls PATCH /api/config.
  const [mobileStageEnabled, setMobileStageEnabledState] = useState<boolean>(() => readSessionFlag(STAGE_ENABLED_KEY, false));
  const [remoteStageHd, setRemoteStageHdState] = useState<boolean>(() => readSessionFlag(STAGE_HD_KEY, false));
  const [connectionInfo, setConnectionInfo] = useState<TavernMobileConnectionInfo | null>(() => readBridgeConnectionInfo());

  useEffect(() => {
    const refreshBridge = () => setConnectionInfo(readBridgeConnectionInfo());
    refreshBridge();
    window.addEventListener("focus", refreshBridge);
    document.addEventListener("visibilitychange", refreshBridge);
    window.addEventListener("tavern:bridge-connection", refreshBridge);
    return () => {
      window.removeEventListener("focus", refreshBridge);
      document.removeEventListener("visibilitychange", refreshBridge);
      window.removeEventListener("tavern:bridge-connection", refreshBridge);
    };
  }, [isRemoteOrMobile]);

  const setMobileStageEnabled = useCallback((next: boolean) => {
    const val = Boolean(next);
    setMobileStageEnabledState(val);
    writeSessionFlag(STAGE_ENABLED_KEY, val);
  }, []);

  const toggleMobileStage = useCallback(() => {
    setMobileStageEnabledState((prev) => {
      const next = !prev;
      writeSessionFlag(STAGE_ENABLED_KEY, next);
      return next;
    });
  }, []);

  const setRemoteStageHd = useCallback((next: boolean) => {
    const val = Boolean(next);
    setRemoteStageHdState(val);
    writeSessionFlag(STAGE_HD_KEY, val);
  }, []);

  const toggleRemoteStageHd = useCallback(() => {
    setRemoteStageHdState((prev) => {
      const next = !prev;
      writeSessionFlag(STAGE_HD_KEY, next);
      return next;
    });
  }, []);

  const resolveAvatarAdapterId = useCallback(
    (configAdapterId: string): string => {
      if (!isRemoteOrMobile) return configAdapterId || "portrait_2d";
      return mobileStageEnabled ? "unity_stage" : "portrait_2d";
    },
    [isRemoteOrMobile, mobileStageEnabled],
  );

  const remoteStreamMode: "webp" | "qoi" | undefined = isRemoteOrMobile
    ? (remoteStageHd ? "qoi" : "webp")
    : undefined;

  return {
    isRemoteSession,
    hasNativeBridge,
    isRemoteOrMobile,
    mobileStageEnabled,
    setMobileStageEnabled,
    toggleMobileStage,
    remoteStageHd,
    setRemoteStageHd,
    toggleRemoteStageHd,
    remoteStreamMode,
    connectionInfo,
    resolveAvatarAdapterId,
  };
}
