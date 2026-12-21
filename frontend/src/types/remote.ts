export type RemotePermission = "local" | "chat_only" | "full_control";
export type RemoteDevicePermission = "chat_only" | "full_control";

export interface RemoteSettings {
  enabled: boolean;
  port: number;
  prevent_sleep: boolean;
  easytier_enabled: boolean;
  easytier_peers: string[];
  easytier_virtual_ip: string;
  stage_remote_fps: number;
  stage_remote_max_width: number;
  stage_remote_quality: number;
}

export interface RemoteDevice {
  id: string;
  name: string;
  platform: string;
  permission: RemoteDevicePermission;
  created_at: number;
  last_seen_at: number;
}

export interface RemoteSessionInfo {
  remote: boolean;
  authenticated: boolean;
  permission: RemotePermission;
  device: RemoteDevice | null;
}

export interface EasyTierStatus {
  state: "stopped" | "running" | "missing_binary" | "error" | string;
  running: boolean;
  pid?: number | null;
  binary_available: boolean;
  virtual_ip: string;
  peers: string[];
  error: string;
  stderr_tail?: string[];
}

export interface RemoteServiceStatus {
  enabled: boolean;
  listener_running: boolean;
  listener_port: number | null;
  listener_error: string;
  easytier: EasyTierStatus;
  power_keep_awake: boolean;
  lan_ips: string[];
  device_count: number;
  connected_notification_devices?: number;
  proactive_backend_managed?: boolean;
}

export interface RemoteStatusResponse {
  remote_settings: RemoteSettings;
  status: RemoteServiceStatus;
}

export interface PairingTicket {
  pair_code: string;
  expires_at: number;
  ttl_seconds: number;
}

export interface PairingQrPayload {
  v: number;
  instance_id: string;
  host_name: string;
  lan_ips: string[];
  remote_port: number;
  pair_code: string;
  pair_secret: string;
  easytier: {
    enabled: boolean;
    network_name: string;
    network_secret: string;
    virtual_ip: string;
    peers: string[];
  };
}

export interface PairingResponse {
  ticket: PairingTicket;
  qr_payload: PairingQrPayload;
}

export interface RemoteNotificationEvent {
  event_id?: string;
  kind?: "proactive" | "reply";
  type?: string;
  device_id?: string;
  character_id?: string;
  character_name?: string;
  session_id?: string;
  message_id?: string;
  preview?: string;
  created_at?: string;
}

export interface TavernMobileConnectionInfo {
  mode: "wifi" | "easytier" | "custom" | "offline";
  label: string;
  lanDirect: boolean;
}

export interface TavernMobileBridge {
  getConnectionInfo?: () => string;
  openPairingScanner?: () => void;
  openAppSettings?: () => void;
  consumePendingSessionId?: () => string;
  reportBackendOffline?: (reason?: string) => void;
}

declare global {
  interface Window {
    __TAVERN_MOBILE_BRIDGE__?: TavernMobileBridge;
    __TAVERN_OPEN_SESSION__?: (sessionId: string) => void;
  }
}
