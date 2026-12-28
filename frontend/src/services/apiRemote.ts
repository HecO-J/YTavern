import type {
  PairingResponse,
  RemoteDevice,
  RemoteDevicePermission,
  RemoteServiceStatus,
  RemoteSessionInfo,
  RemoteSettings,
  RemoteStatusResponse,
} from "../types/remote";
import { requestJson } from "./apiHttp";

export const DEFAULT_REMOTE_SETTINGS: RemoteSettings = {
  enabled: false,
  port: 18791,
  prevent_sleep: false,
  easytier_enabled: false,
  easytier_peers: ["tcp://public.easytier.top:11010"],
  easytier_virtual_ip: "10.144.144.1/24",
  stage_remote_fps: 18,
  stage_remote_max_width: 540,
  stage_remote_quality: 72,
};

export const LOCAL_REMOTE_SESSION: RemoteSessionInfo = {
  remote: false,
  authenticated: true,
  permission: "local",
  device: null,
};

function normalizeServiceStatus(raw: Partial<RemoteServiceStatus> | undefined): RemoteServiceStatus {
  const et = raw?.easytier;
  return {
    enabled: Boolean(raw?.enabled),
    listener_running: Boolean(raw?.listener_running),
    listener_port: typeof raw?.listener_port === "number" ? raw.listener_port : null,
    listener_error: String(raw?.listener_error || ""),
    easytier: {
      state: String(et?.state || "stopped"),
      running: Boolean(et?.running),
      pid: typeof et?.pid === "number" ? et.pid : null,
      binary_available: Boolean(et?.binary_available),
      virtual_ip: String(et?.virtual_ip || ""),
      peers: Array.isArray(et?.peers) ? et.peers.map(String) : [],
      error: String(et?.error || ""),
      stderr_tail: Array.isArray(et?.stderr_tail) ? et.stderr_tail.map(String) : [],
    },
    power_keep_awake: Boolean(raw?.power_keep_awake),
    lan_ips: Array.isArray(raw?.lan_ips) ? raw.lan_ips.map(String) : [],
    device_count: Number(raw?.device_count || 0),
    connected_notification_devices: typeof raw?.connected_notification_devices === "number"
      ? raw.connected_notification_devices
      : undefined,
    proactive_backend_managed: typeof raw?.proactive_backend_managed === "boolean"
      ? raw.proactive_backend_managed
      : undefined,
  };
}

function normalizeRemoteStatusResponse(raw: Record<string, unknown>): RemoteStatusResponse {
  const settingsRaw = (raw.remote_settings as Partial<RemoteSettings> | undefined) || {};
  const remote_settings: RemoteSettings = {
    ...DEFAULT_REMOTE_SETTINGS,
    ...settingsRaw,
    easytier_peers: Array.isArray(settingsRaw.easytier_peers)
      ? settingsRaw.easytier_peers.map(String)
      : [...DEFAULT_REMOTE_SETTINGS.easytier_peers],
  };
  const nestedStatus = (raw.status && typeof raw.status === "object")
    ? (raw.status as Partial<RemoteServiceStatus>)
    : (raw as unknown as Partial<RemoteServiceStatus>);
  return {
    remote_settings,
    status: normalizeServiceStatus(nestedStatus),
  };
}

export const apiRemote = {
  async getSession(signal?: AbortSignal): Promise<RemoteSessionInfo> {
    const resp = await fetch("/api/remote/session", { signal, headers: {"X-Tavern-Check-Pairing": "1"} });
    if (resp.status === 401) {
      return {
        remote: true,
        authenticated: false,
        permission: "chat_only",
        device: null,
      };
    }
    if (!resp.ok) {
      let detail = `HTTP ${resp.status}`;
      try {
        const data = await resp.json();
        detail = data?.detail || detail;
      } catch {
        // ignore non-json errors
      }
      throw Object.assign(new Error(detail), { status: resp.status });
    }
    const raw = (await resp.json()) as Partial<RemoteSessionInfo> | null;
    const device = raw?.device;
    if (!raw || typeof raw.remote !== "boolean" || typeof raw.authenticated !== "boolean" || !raw.permission ||
        (raw.remote ? (raw.permission !== "full_control" && raw.permission !== "chat_only") ||
          (!raw.authenticated && (raw.permission !== "chat_only" || device != null))
          : !raw.authenticated || raw.permission !== "local" || device != null) ||
        (device != null && (typeof device.id !== "string" || !device.id.trim() ||
          typeof device.name !== "string" || (device.platform !== undefined && typeof device.platform !== "string") ||
          (device.permission !== undefined && device.permission !== raw.permission) ||
          (device.created_at !== undefined && !Number.isFinite(device.created_at)) ||
          (device.last_seen_at !== undefined && !Number.isFinite(device.last_seen_at))))) {
      throw new Error("无法确认设备权限，请重新连接。");
    }
    return { remote: raw.remote, authenticated: raw.authenticated, permission: raw.permission, device: device ?? null };
  },

  async getStatus(signal?: AbortSignal): Promise<RemoteStatusResponse> {
    const raw = await requestJson<Record<string, unknown>>("/api/remote/status", { signal });
    return normalizeRemoteStatusResponse(raw);
  },

  async updateSettings(patch: Partial<RemoteSettings>): Promise<RemoteStatusResponse> {
    const raw = await requestJson<Record<string, unknown>>("/api/remote/settings", {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(patch),
    });
    return normalizeRemoteStatusResponse(raw);
  },

  createPairTicket(): Promise<PairingResponse> {
    return requestJson<PairingResponse>("/api/remote/pair", { method: "POST" });
  },

  claimPair(payload: {
    pair_code: string;
    pair_secret?: string;
    device_name?: string;
    platform?: string;
  }): Promise<{ device: RemoteDevice; token: string }> {
    return requestJson<{ device: RemoteDevice; token: string }>("/api/remote/pair/claim", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        pair_code: payload.pair_code,
        pair_secret: payload.pair_secret || "",
        device_name: payload.device_name || "手机设备",
        platform: payload.platform || "mobile_web",
      }),
    });
  },

  logout(): Promise<{ ok: boolean }> {
    return requestJson<{ ok: boolean }>("/api/remote/logout", { method: "POST" });
  },

  listDevices(signal?: AbortSignal): Promise<{ devices: RemoteDevice[] }> {
    return requestJson<{ devices: RemoteDevice[] }>("/api/remote/devices", { signal });
  },

  setDevicePermission(deviceId: string, permission: RemoteDevicePermission): Promise<{ device: RemoteDevice }> {
    return requestJson<{ device: RemoteDevice }>(`/api/remote/devices/${encodeURIComponent(deviceId)}`, {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ permission }),
    });
  },

  revokeDevice(deviceId: string): Promise<{ ok: boolean }> {
    return requestJson<{ ok: boolean }>(`/api/remote/devices/${encodeURIComponent(deviceId)}`, {
      method: "DELETE",
    });
  },

  sendLocalPresence(state?: {window: string; occupied: boolean}): Promise<{ ok: boolean }> {
    return requestJson<{ ok: boolean }>("/api/remote/local_presence", {
      method: "POST", ...(state ? {headers: {"Content-Type":"application/json"}, body: JSON.stringify(state)} : {}),
    });
  },
};
