import { useEffect, useRef } from "preact/hooks";
import type { LiveVoiceSettings } from "../types";
import { apiRemote } from "../services/apiRemote";
import { ProactiveClock } from "../utils/localVad";

const LOCAL_PRESENCE_INTERVAL_MS = 45000;

interface Options {
  enabled: boolean;
  settings?: LiveVoiceSettings;
  contextKey: string;
  lastUserInteractionAt: string;
  unanswered: number;
  isBlocked: () => boolean;
  occupiedForReminder: () => boolean;
  onProactive: () => Promise<void>;
  isRemote?: boolean;
  remoteEnabled?: boolean;
  proactiveBackendManaged?: boolean;
  engineVersion?: "v2" | "legacy";
}

export function useProactiveLoop(options: Options) {
  const latest = useRef(options);
  latest.current = options;
  const settings = options.settings;

  useEffect(() => {
    if (options.isRemote || (!options.remoteEnabled && options.engineVersion !== "v2")) return;
    const track = options.engineVersion === "v2" && !!settings?.proactive_enabled;
    const id = Array.from(crypto.getRandomValues(new Uint8Array(8)), x => x.toString(16).padStart(2,"0")).join("");
    let previous: boolean | undefined;
    let sentAt = 0;
    const ping = (force = false) => {
      const occupied = track && latest.current.occupiedForReminder();
      if (document.hidden && !occupied && !previous) return;
      if (!force && occupied === previous && Date.now() - sentAt < LOCAL_PRESENCE_INTERVAL_MS) return;
      sentAt = Date.now();
      previous = occupied;
      // No text, audio or conversation identifiers leave this window.
      void apiRemote.sendLocalPresence(track ? {window:id, occupied} : undefined).catch(() => {
        sentAt = Date.now() - LOCAL_PRESENCE_INTERVAL_MS + 5000;
      });
    };
    const syncHeartbeat = () => ping(true);
    const activity = () => ping();
    ping();
    const timer = window.setInterval(() => ping(), track ? 1000 : LOCAL_PRESENCE_INTERVAL_MS);
    if (track) document.addEventListener("input", activity);
    document.addEventListener("visibilitychange", syncHeartbeat);
    return () => {
      document.removeEventListener("visibilitychange", syncHeartbeat);
      document.removeEventListener("input", activity);
      window.clearInterval(timer);
      if (previous) void apiRemote.sendLocalPresence({window:id, occupied:false}).catch(() => {});
    };
  }, [options.isRemote, options.remoteEnabled, options.engineVersion, settings?.proactive_enabled]);

  useEffect(() => {
    if (options.engineVersion !== "legacy" || options.isRemote || !options.enabled || !settings?.proactive_enabled) return;
    const clock = new ProactiveClock();
    const interval = Math.max(1, Math.min(30, settings.proactive_interval_min ?? 5)) * 60000;
    let pending = false;
    const tick = () => {
      const now = latest.current;
      const hiddenWhileBackendManaged = Boolean(now.proactiveBackendManaged && document.hidden);
      if (!clock.due(Date.now(), Date.parse(now.lastUserInteractionAt) || 0, interval,
        settings.proactive_max_unanswered ?? 2, now.unanswered, pending || hiddenWhileBackendManaged || now.isBlocked())) return;
      pending = true;
      void now.onProactive().catch(() => { /* Sending reports its own error. */ }).finally(() => { pending = false; });
    };
    tick();
    const timer = window.setInterval(tick, 1000);
    return () => window.clearInterval(timer);
  }, [
    options.contextKey,
    options.enabled,
    options.engineVersion,
    options.isRemote,
    options.proactiveBackendManaged,
    settings?.proactive_enabled,
    settings?.proactive_interval_min,
    settings?.proactive_max_unanswered,
  ]);
}
