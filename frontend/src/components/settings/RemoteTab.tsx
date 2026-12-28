import { useCallback, useEffect, useMemo, useRef, useState } from "preact/hooks";
import { apiRemote, DEFAULT_REMOTE_SETTINGS } from "../../services/apiRemote";
import type {
  LiveVoiceSettings,
  PairingResponse,
  RemoteDevice,
  RemoteDevicePermission,
  RemoteServiceStatus,
  RemoteSessionInfo,
  RemoteSettings,
} from "../../types";
import { encodeQrMatrix, qrMatrixToPath } from "../../utils/qrSvg";
import { uiError } from "../../utils/uiError";
import { TermTip } from "../TermTip";
import type { SettingsTabContextProps } from "./SettingsShared";

interface RemoteTabProps extends SettingsTabContextProps {
  remoteSession: RemoteSessionInfo;
  onRemoteStatusChanged?: () => void;
  onRemoteLogout?: () => Promise<void> | void;
  onOpenCallSettings?: () => void;
}

function formatCountdown(secondsLeft: number): string {
  const s = Math.max(0, Math.floor(secondsLeft));
  const mm = String(Math.floor(s / 60)).padStart(2, "0");
  const ss = String(s % 60).padStart(2, "0");
  return `${mm}:${ss}`;
}

function formatTimestamp(ts: number): string {
  if (!Number.isFinite(ts) || ts <= 0) return "未知";
  return new Date(ts * 1000).toLocaleString();
}

export function RemoteTab({
  config,
  updateCfg,
  flashStatus,
  remoteSession,
  onRemoteStatusChanged,
  onRemoteLogout,
  onOpenCallSettings,
}: RemoteTabProps) {
  const isRemote = Boolean(remoteSession.remote);
  const mountedRef = useRef(true);

  const [settings, setSettings] = useState<RemoteSettings>(() => ({
    ...DEFAULT_REMOTE_SETTINGS,
    ...(config.remote_settings || {}),
  }));
  const [status, setStatus] = useState<RemoteServiceStatus | null>(null);
  const [devices, setDevices] = useState<RemoteDevice[]>([]);
  const [loading, setLoading] = useState(!isRemote);
  const [loadError, setLoadError] = useState("");
  const [savingRemote, setSavingRemote] = useState(false);

  const [portDraft, setPortDraft] = useState(() => String(config.remote_settings?.port ?? DEFAULT_REMOTE_SETTINGS.port));
  const [peersDraft, setPeersDraft] = useState(() =>
    (config.remote_settings?.easytier_peers ?? DEFAULT_REMOTE_SETTINGS.easytier_peers).join("\n"),
  );

  const portEdit = useRef({dirty: false, revision: 0});
  const peersEdit = useRef({dirty: false, revision: 0});
  const statusRevision = useRef(0);
  const deviceRevision = useRef(0);
  const writing = useRef(false);
  const changingDevice = useRef(false);
  const pairRevision = useRef(0);
  const confirmed = useRef(settings);
  const [pairing, setPairing] = useState<PairingResponse | null>(null);
  const [pairingBusy, setPairingBusy] = useState(false);
  const [nowSec, setNowSec] = useState(() => Math.floor(Date.now() / 1000));
  const [deviceBusyId, setDeviceBusyId] = useState("");
  const [loggingOut, setLoggingOut] = useState(false);

  const lvs = config.live_voice_settings;
  const [quietEnabled, setQuietEnabled] = useState<boolean>(lvs?.proactive_quiet_enabled ?? true);
  const [quietStart, setQuietStart] = useState<string>(lvs?.proactive_quiet_start || "23:00");
  const [quietEnd, setQuietEnd] = useState<string>(lvs?.proactive_quiet_end || "08:00");

  useEffect(() => {
    setQuietEnabled(lvs?.proactive_quiet_enabled ?? true);
    setQuietStart(lvs?.proactive_quiet_start || "23:00");
    setQuietEnd(lvs?.proactive_quiet_end || "08:00");
  }, [lvs?.proactive_quiet_enabled, lvs?.proactive_quiet_start, lvs?.proactive_quiet_end]);

  function clearPairing() {
    pairRevision.current++;
    setPairing(null);
  }
  const acceptSettings = useCallback((next: RemoteSettings, service: RemoteServiceStatus) => {
    const old = confirmed.current;
    if (old.port !== next.port || old.enabled !== next.enabled || old.easytier_enabled !== next.easytier_enabled
        || old.easytier_virtual_ip !== next.easytier_virtual_ip || old.easytier_peers.join("\n") !== next.easytier_peers.join("\n")
        || !service.listener_running || service.listener_error) clearPairing();
    confirmed.current = next;
    setSettings(next);
    setStatus(service);
    if (!portEdit.current.dirty) setPortDraft(String(next.port));
    if (!peersEdit.current.dirty) setPeersDraft(next.easytier_peers.join("\n"));
  }, []);

  const loadLocalRemoteState = useCallback(async (signal?: AbortSignal) => {
    if (isRemote || writing.current) return;
    const request = ++statusRevision.current;
    const devicesAtRead = ++deviceRevision.current;
    const current = () => mountedRef.current && !signal?.aborted && request === statusRevision.current;
    setLoading(true);
    setLoadError("");
    try {
      const [statusRes, devRes] = await Promise.all([
        apiRemote.getStatus(signal),
        apiRemote.listDevices(signal),
      ]);
      if (!current()) return;
      acceptSettings(statusRes.remote_settings, statusRes.status);
      if (devicesAtRead === deviceRevision.current && !changingDevice.current) setDevices(devRes.devices || []);
    } catch (err) {
      if (current()) setLoadError(uiError("读取远程访问状态失败，请重试。", err));
    } finally {
      if (current()) setLoading(false);
    }
  }, [isRemote, acceptSettings]);

  useEffect(() => {
    mountedRef.current = true;
    const ctrl = new AbortController();
    void loadLocalRemoteState(ctrl.signal);
    return () => {
      mountedRef.current = false;
      ctrl.abort();
    };
  }, [loadLocalRemoteState]);

  useEffect(() => {
    if (!pairing || isRemote) return;
    const controller = new AbortController();
    const {signal} = controller;
    let timer: number | undefined;
    let polling = false;
    let nextPoll = 0;
    const tick = () => {
      if (signal.aborted) return;
      const now = Date.now() / 1000;
      setNowSec(Math.floor(now));
      if (now >= pairing.ticket.expires_at) {
        window.clearInterval(timer);
        controller.abort();
        return;
      }
      if (document.hidden || polling || changingDevice.current || now < nextPoll) return;
      nextPoll = now + 3;
      polling = true;
      const request = ++deviceRevision.current;
      void apiRemote.listDevices(signal).then(result => {
        if (!signal.aborted && request === deviceRevision.current && !document.hidden) setDevices(result.devices || []);
      }).catch(() => { /* Transient errors retry until the ticket expires. */ })
        .finally(() => { polling = false; });
    };
    timer = window.setInterval(tick, 1000);
    document.addEventListener("visibilitychange", tick);
    return () => {
      window.clearInterval(timer);
      controller.abort();
      document.removeEventListener("visibilitychange", tick);
    };
  }, [pairing, isRemote]);

  const qrRenderData = useMemo(() => {
    if (!pairing) return null;
    try {
      const text = JSON.stringify(pairing.qr_payload);
      const matrix = encodeQrMatrix(text);
      const quiet = 4;
      return {
        viewSize: matrix.length + quiet * 2,
        path: qrMatrixToPath(matrix, quiet),
      };
    } catch {
      return null;
    }
  }, [pairing]);

  async function patchRemote(patch: Partial<RemoteSettings>, notice?: string) {
    if (writing.current || isRemote) return;
    writing.current = true;
    statusRevision.current++;
    setLoading(false);
    setLoadError("");
    const portRevision = portEdit.current.revision;
    const peersRevision = peersEdit.current.revision;
    if ("port" in patch || "enabled" in patch || "easytier_enabled" in patch || "easytier_peers" in patch) clearPairing();
    setSettings(prev => ({...prev, ...patch}));
    setSavingRemote(true);
    try {
      const res = await apiRemote.updateSettings(patch);
      if (!mountedRef.current) return;
      // While the write was pending the user may even have typed the old
      // confirmed value again. That is now an edit against the new value.
      if ("port" in patch) portEdit.current.dirty = portRevision !== portEdit.current.revision;
      if ("easytier_peers" in patch) peersEdit.current.dirty = peersRevision !== peersEdit.current.revision;
      acceptSettings(res.remote_settings, res.status);
      onRemoteStatusChanged?.();
      if (res.remote_settings.enabled && (res.status.listener_error || !res.status.listener_running)) {
        flashStatus("设置已保存，但远程访问未能启动，请检查监听端口。");
      } else if (res.remote_settings.easytier_enabled && res.status.easytier.error) {
        flashStatus("设置已保存，但外网连接失败，请检查中继节点。");
      } else if (notice) flashStatus(notice);
    } catch (err) {
      if (!mountedRef.current) return;
      setSettings(confirmed.current);
      flashStatus(uiError("更新远程设置失败，请重试。", err));
    } finally {
      writing.current = false;
      if (mountedRef.current) setSavingRemote(false);
    }
  }

  async function savePort() {
    const parsed = Number(portDraft.trim());
    if (!Number.isInteger(parsed) || parsed < 1024 || parsed > 65535) {
      flashStatus("远程端口必须是 1024–65535 之间的整数");
      return;
    }
    await patchRemote({ port: parsed }, `已保存远程端口 ${parsed}`);
  }

  async function savePeers(nextPeers?: string[]) {
    const cleaned = (nextPeers ?? peersDraft.split(/\r?\n/))
      .map((s: string) => s.trim())
      .filter(Boolean);
    await patchRemote({ easytier_peers: cleaned }, "已更新 EasyTier 中继节点");
  }

  async function saveQuiet(patch: Partial<LiveVoiceSettings>) {
    if ("proactive_quiet_enabled" in patch) setQuietEnabled(Boolean(patch.proactive_quiet_enabled));
    if (typeof patch.proactive_quiet_start === "string") setQuietStart(patch.proactive_quiet_start);
    if (typeof patch.proactive_quiet_end === "string") setQuietEnd(patch.proactive_quiet_end);
    try {
      await updateCfg({ live_voice_settings: patch });
      flashStatus("静默时段设置已保存");
    } catch (err) {
      setQuietEnabled(lvs?.proactive_quiet_enabled ?? true);
      setQuietStart(lvs?.proactive_quiet_start || "23:00");
      setQuietEnd(lvs?.proactive_quiet_end || "08:00");
      flashStatus(uiError("保存静默时段失败，请重试。", err));
    }
  }

  async function copyText(text: string, okMsg: string) {
    try {
      if (navigator.clipboard?.writeText) {
        await navigator.clipboard.writeText(text);
        flashStatus(okMsg);
        return;
      }
    } catch {
      // Fallback below for non-secure contexts
    }
    const ta = document.createElement("textarea");
    const previous = document.activeElement;
    try {
      ta.value = text;
      ta.style.position = "fixed";
      ta.style.opacity = "0";
      const dialog = previous?.closest("dialog[open]") ?? document.querySelector("dialog.apple-settings-dialog[open]");
      if (!dialog || !mountedRef.current) throw new Error();
      dialog.appendChild(ta);
      ta.focus({preventScroll: true});
      ta.select();
      if (!document.execCommand("copy")) throw new Error();
      flashStatus(okMsg);
    } catch {
      flashStatus("复制失败，请手动选中复制");
    } finally {
      ta.remove();
      if (previous instanceof HTMLElement && previous.isConnected) previous.focus({preventScroll: true});
    }
  }

  async function handleCreatePair() {
    const request = ++pairRevision.current;
    setPairingBusy(true);
    try {
      const res = await apiRemote.createPairTicket();
      if (!mountedRef.current || request !== pairRevision.current) return;
      setPairing(res);
      setNowSec(Math.floor(Date.now() / 1000));
    } catch (err) {
      if (mountedRef.current && request === pairRevision.current) flashStatus(uiError("生成配对码失败，请重试。", err));
    } finally {
      if (mountedRef.current) setPairingBusy(false);
    }
  }

  async function handleDevicePermission(deviceId: string, permission: RemoteDevicePermission) {
    if (changingDevice.current) return;
    changingDevice.current = true;
    deviceRevision.current++;
    setDeviceBusyId(deviceId);
    try {
      const res = await apiRemote.setDevicePermission(deviceId, permission);
      if (!mountedRef.current) return;
      setDevices((prev) => prev.map((d) => (d.id === deviceId ? res.device : d)));
      flashStatus(permission === "full_control" ? "已切换为「允许完整管理」" : "已切换为「畅聊安全」");
    } catch (err) {
      flashStatus(uiError("修改设备权限失败，请重试。", err));
    } finally {
      changingDevice.current = false;
      deviceRevision.current++;
      if (mountedRef.current) setDeviceBusyId("");
    }
  }

  async function handleRevokeDevice(deviceId: string) {
    if (changingDevice.current) return;
    changingDevice.current = true;
    deviceRevision.current++;
    setDeviceBusyId(deviceId);
    try {
      await apiRemote.revokeDevice(deviceId);
      if (!mountedRef.current) return;
      setDevices((prev) => prev.filter((d) => d.id !== deviceId));
      setStatus((prev) => (prev ? { ...prev, device_count: Math.max(0, prev.device_count - 1) } : prev));
      onRemoteStatusChanged?.();
      flashStatus("已将该设备踢下线");
    } catch (err) {
      flashStatus(uiError("撤销设备失败，请重试。", err));
    } finally {
      changingDevice.current = false;
      deviceRevision.current++;
      if (mountedRef.current) setDeviceBusyId("");
    }
  }

  async function handleRemoteLogout() {
    setLoggingOut(true);
    try {
      await apiRemote.logout();
      await onRemoteLogout?.();
    } catch (err) {
      flashStatus(uiError("退出设备失败，请重试。", err));
    } finally {
      if (mountedRef.current) setLoggingOut(false);
    }
  }

  if (isRemote) {
    const dev = remoteSession.device;
    const permLabel = remoteSession.permission === "full_control" ? "允许完整管理" : "畅聊安全";
    return (
      <>
        <section class="settings-group" aria-label="远程连接状态">
          <div class="setting-row-between">
            <h3 class="section-heading">当前远程设备</h3>
            <span class="pill-badge is-blue">{permLabel}</span>
          </div>
          {dev && (
            <p class="panel-note">
              设备名称：<strong>{dev.name}</strong>（{dev.platform}）
            </p>
          )}
          <div class="remote-locked-notice" role="status">
            当前正通过远程设备访问。远程访问开关、端口设置、配对二维码与设备权限管理仅限在电脑本机酒馆页面操作。
          </div>
          <div>
            <button type="button" class="danger-btn" disabled={loggingOut} onClick={() => void handleRemoteLogout()}>
              {loggingOut ? "正在退出…" : "退出此设备登录"}
            </button>
          </div>
        </section>

        <section class="settings-group" aria-label="静默时段">
          <h3 class="section-heading">主动问候静默时段</h3>
          <p class="panel-note">
            {quietEnabled
              ? `当前已设置静默时段：${quietStart} – ${quietEnd}，期间不会发送主动问候推送。`
              : "当前未开启静默时段限制。"}
          </p>
        </section>
      </>
    );
  }

  const remainingSec = pairing ? Math.max(0, Math.floor(pairing.ticket.expires_at - nowSec)) : 0;
  const activePort = status?.listener_port || settings.port;
  const et = status?.easytier;
  const etBadgeText = !settings.easytier_enabled
    ? "已关闭"
    : et?.running
    ? "专线已连接"
    : et?.state === "missing_binary"
    ? "缺少 EasyTier 组件"
    : et?.state === "error"
    ? "连接异常"
    : "未启动";

  return (
    <>
      {loadError && (
        <div class="bgm-error" role="alert">
          {loadError}
          <button type="button" onClick={() => void loadLocalRemoteState()}>重试</button>
        </div>
      )}

      <section class="settings-group" aria-label="远程访问服务">
        <div class="setting-row-between">
          <h3 class="section-heading">远程连接总控</h3>
          <div class="remote-status-badges">
            <span class={`pill-badge ${status?.listener_error ? "is-danger" : status?.listener_running ? "is-ok" : ""}`}>
              {loading ? "读取中…" : status?.listener_error ? "启动异常" : status?.listener_running ? `运行中 · 端口 ${activePort}` : settings.enabled ? "未监听" : "未开启"}
            </span>
            {settings.enabled && (
              <span class={`pill-badge ${et?.running ? "is-ok" : et?.state === "error" || et?.state === "missing_binary" ? "is-danger" : ""}`}>
                {etBadgeText}
              </span>
            )}
          </div>
        </div>

        <p class="panel-note">仅在信任的网络中开启。服务会监听本机网络接口，局域网地址使用未加密的 HTTP，勿在公共网络使用或将端口转发到公网。</p>
        <p class="panel-note">{settings.easytier_enabled ? "已选外网连接，开启时还会启动 EasyTier 并连接中继。" : "外网连接已关闭，使用局域网地址配对。"}
          {settings.prevent_sleep ? "已选保持唤醒，会增加耗电。" : "电脑休眠会中断连接。"}关闭远程访问即可停止服务。</p>
        <label class="live-switch">
          <span>开启远程访问</span>
          <input
            type="checkbox"
            checked={settings.enabled}
            disabled={savingRemote}
            onChange={(e) => void patchRemote({ enabled: e.currentTarget.checked }, e.currentTarget.checked ? "已开启远程访问" : "已关闭远程访问")}
          />
        </label>

        {status?.listener_error && (
          <p class="badge-warn" role="alert">{status.listener_error}</p>
        )}

        <label class="live-switch">
          <span>允许外网连接</span>
          <input
            type="checkbox"
            checked={settings.easytier_enabled}
            disabled={savingRemote}
            onChange={(e) => void patchRemote({ easytier_enabled: e.currentTarget.checked }, e.currentTarget.checked ? "已开启外网连接" : "已关闭外网连接")}
          />
        </label>
        {et?.error && <p class="bgm-error" role="status">{et.error}</p>}

        <div class="remote-lan-block">
          <span class="remote-sub-label">本机局域网地址（点击可复制）</span>
          {status?.lan_ips.length ? (
            <div class="remote-ip-list">
              {status.lan_ips.map((ip) => {
                const lanUrl = `http://${ip}:${activePort}`;
                return (
                  <button
                    key={ip}
                    type="button"
                    class="remote-ip-pill mono"
                    title="点击复制局域网地址"
                    onClick={() => void copyText(lanUrl, `已复制局域网地址 ${lanUrl}`)}
                  >
                    {lanUrl}
                  </button>
                );
              })}
            </div>
          ) : (
            <p class="panel-note">暂未检测到可用的局域网 IPv4 地址。</p>
          )}
        </div>
      </section>

      <section class="settings-group" aria-label="添加手机配对">
        <div class="setting-row-between">
          <h3 class="section-heading">连接新手机</h3>
          <button type="button" class="primary-btn" disabled={pairingBusy || savingRemote || !status?.listener_running || !!status.listener_error || portEdit.current.dirty || peersEdit.current.dirty} onClick={() => void handleCreatePair()}>
            {pairingBusy ? "生成中…" : pairing ? "刷新配对码" : "添加手机"}
          </button>
        </div>

        {(portEdit.current.dirty || peersEdit.current.dirty) &&
          <p role="status" class="panel-note">端口或中继节点尚未保存。请先保存或还原修改，再生成配对码。</p>}
        {!settings.enabled && (
          <p class="badge-warn" role="status">请先打开上方「开启远程访问」，手机才能连上本机。</p>
        )}

        {pairing && (
          <div class="remote-pair-card">
            {remainingSec > 0 && qrRenderData && (
              <div class="remote-qr-frame">
                <svg
                  class="remote-qr-svg"
                  xmlns="http://www.w3.org/2000/svg"
                  viewBox={`0 0 ${qrRenderData.viewSize} ${qrRenderData.viewSize}`}
                  width="200"
                  height="200"
                  role="img"
                  aria-label="手机扫码配对二维码"
                  shapeRendering="crispEdges"
                >
                  <rect width="100%" height="100%" fill="#fbfaf5" />
                  <path d={qrRenderData.path} fill="#17282e" />
                </svg>
              </div>
            )}
            <div class="remote-pair-meta">
              <span class="remote-sub-label">6 位数字配对码</span>
              <strong class="remote-pair-code mono">{pairing.ticket.pair_code}</strong>
              <span class="panel-note mono">
                {remainingSec > 0 ? `有效倒计时 ${formatCountdown(remainingSec)}` : "配对码已过期，请点击刷新"}
              </span>
              <div class="remote-inline-actions">
                <button
                  type="button"
                  disabled={!remainingSec} onClick={() => void copyText(JSON.stringify(pairing.qr_payload), "已复制配对信息（可在手机 App 中粘贴）")}
                >
                  复制配对信息
                </button>
                <button
                  type="button"
                  disabled={!remainingSec} onClick={() => void copyText(pairing.ticket.pair_code, "已复制 6 位配对码")}
                >
                  复制 6 位码
                </button>
              </div>
            </div>
          </div>
        )}
      </section>

      <section class="settings-group" aria-label="已配对设备">
        <div class="setting-row-between">
          <h3 class="section-heading">已配对设备（{devices.length}）</h3>
          <div class="remote-inline-actions">
            <span class="panel-note"><TermTip id="remote_permission">权限说明</TermTip></span>
            <p class="panel-note">畅聊安全可读取会话和记忆、切换角色并发送消息。改写或删除历史、导出资料、管理插件与查看日志需要完整管理。配对、撤销和数据库快照仅限本机。</p>
            <button type="button" onClick={() => void loadLocalRemoteState()}>刷新列表</button>
          </div>
        </div>

        {devices.length === 0 ? (
          <p class="panel-note">暂无已配对设备，点击上方「添加手机」生成配对码或二维码。</p>
        ) : (
          <div class="remote-device-list">
            {devices.map((dev) => {
              const busy = deviceBusyId === dev.id;
              return (
                <div key={dev.id} class="remote-device-row" data-device-id={dev.id}>
                  <div class="remote-device-info">
                    <div class="remote-device-title">
                      <strong>{dev.name}</strong>
                      <span class="pill-badge">{dev.platform}</span>
                    </div>
                    <span class="panel-note">最近活跃：{formatTimestamp(dev.last_seen_at)}</span>
                  </div>
                  <div class="remote-device-actions">
                    <div class="choice-strip" role="group" aria-label={`${dev.name} 权限`}>
                      <button
                        type="button"
                        disabled={busy}
                        aria-pressed={dev.permission === "chat_only"}
                        onClick={() => void handleDevicePermission(dev.id, "chat_only")}
                      >
                        畅聊安全
                      </button>
                      <button
                        type="button"
                        disabled={busy}
                        aria-pressed={dev.permission === "full_control"}
                        onClick={() => void handleDevicePermission(dev.id, "full_control")}
                      >
                        允许完整管理
                      </button>
                    </div>
                    <button
                      type="button"
                      class="danger-btn"
                      disabled={busy}
                      onClick={() => void handleRevokeDevice(dev.id)}
                    >
                      踢下线
                    </button>
                  </div>
                </div>
              );
            })}
          </div>
        )}
      </section>

      <section class="settings-group" aria-label="主动问候静默时段">
        <h3 class="section-heading">后台主动问候静默时段</h3>
        <label class="live-switch">
          <span>开启夜间静默时段</span>
          <input
            type="checkbox"
            checked={quietEnabled}
            onChange={(e) => void saveQuiet({ proactive_quiet_enabled: e.currentTarget.checked })}
          />
        </label>
        <div class="form-grid">
          <label class="field-label" for="remote-quiet-start">
            <span>静默开始时间</span>
            <input
              id="remote-quiet-start"
              type="time"
              value={quietStart}
              disabled={!quietEnabled}
              onChange={(e) => void saveQuiet({ proactive_quiet_start: e.currentTarget.value || "23:00" })}
            />
          </label>
          <label class="field-label" for="remote-quiet-end">
            <span>静默结束时间</span>
            <input
              id="remote-quiet-end"
              type="time"
              value={quietEnd}
              disabled={!quietEnabled}
              onChange={(e) => void saveQuiet({ proactive_quiet_end: e.currentTarget.value || "08:00" })}
            />
          </label>
        </div>
        {!lvs?.proactive_enabled && (
          <p class="panel-note">
            可在通话设置中开启主动问候。
            {onOpenCallSettings && (
              <button type="button" class="remote-inline-link" onClick={onOpenCallSettings}>
                前往通话设置
              </button>
            )}
          </p>
        )}
      </section>

      <details class="settings-group remote-advanced-details">
        <summary class="remote-advanced-summary">
          <span>高级设置（端口、防休眠与中继节点）</span>
          <span class="panel-note">平时无需修改</span>
        </summary>

        <div class="remote-advanced-body">
          <div class="remote-port-row">
            <label class="field-label" for="remote-listen-port">
              <span>远程访问端口（1024–65535）</span>
              <input
                id="remote-listen-port"
                type="number"
                min={1024}
                max={65535}
                value={portDraft}
                onInput={e => {
                  portEdit.current = {dirty: e.currentTarget.value !== String(confirmed.current.port), revision: portEdit.current.revision + 1};
                  clearPairing();
                  setPortDraft(e.currentTarget.value);
                }}
              />
            </label>
            <button type="button" disabled={savingRemote} onClick={() => void savePort()}>
              保存端口
            </button>
          </div>

          <label class="live-switch">
            <span>仅息屏不休眠</span>
            <input
              type="checkbox"
              checked={settings.prevent_sleep}
              disabled={savingRemote}
              onChange={(e) => void patchRemote({ prevent_sleep: e.currentTarget.checked })}
            />
          </label>
          <p class="panel-note">
            {status?.power_keep_awake ? "当前已阻止系统自动睡眠（允许关闭显示器）。" : "当前未锁定防休眠。"}
            注：笔记本电脑合盖后的行为仍取决于 Windows 电源选项设置。
          </p>

          {et?.virtual_ip && (
            <p class="panel-note">
              专线虚拟内网 IP：<code class="mono">{et.virtual_ip}</code>
            </p>
          )}

          <label class="field-label" for="remote-easytier-peers">
            <span><TermTip id="easytier_peers" />列表（每行一个地址）</span>
            <textarea
              id="remote-easytier-peers"
              rows={3}
              value={peersDraft}
              onInput={e => {
                  peersEdit.current = {dirty: e.currentTarget.value !== confirmed.current.easytier_peers.join("\n"), revision: peersEdit.current.revision + 1};
                  clearPairing();
                  setPeersDraft(e.currentTarget.value);
                }}
              placeholder="tcp://et1.fuis.top:11010"
            />
          </label>
          <div class="remote-inline-actions">
            <button type="button" disabled={savingRemote} onClick={() => void savePeers()}>
              保存专线节点
            </button>
            <button
              type="button"
              disabled={savingRemote}
              onClick={() => void savePeers([...DEFAULT_REMOTE_SETTINGS.easytier_peers])}
            >
              恢复默认节点
            </button>
          </div>
        </div>
      </details>
    </>
  );
}
