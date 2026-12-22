import { useEffect, useRef, useState } from "preact/hooks";
import { api, type AboutInfo, type UpdateStatus } from "../../services/api";
import type { UpdateSettings } from "../../types";
import { AppleSelect } from "../AppleSelect";
import type { SettingsTabContextProps } from "./SettingsShared";

const CHANNELS = [
  { value: "stable", label: "稳定版 (Stable)" },
  { value: "beta", label: "测试版 (Beta)" },
];

const SWITCHES = [
  {
    key: "auto_check_enabled", title: "启动时自动检查更新",
    hint: "默认关闭。开启后每 12 小时检查一次 GitHub 新版本；关闭时绝不主动联网检查。",
  },
  {
    key: "auto_update_enabled", title: "空闲时自动更新",
    hint: "默认关闭。开启后仅在无对话、无语音与无后台整理时自动下载并校验同大版本更新，就绪后提示重启生效，绝不改动聊天记录与个人设置。",
  },
] as const;

// Read only the local service's cached state. Only a user action can POST here.
export function UpdateNotice({paused, onOpen}: {paused: boolean; onOpen: () => void}) {
  const [notice, setNotice] = useState("");
  const [dismissed, setDismissed] = useState("");
  useEffect(() => {
    if (paused) return;
    const controller = new AbortController();
    async function refresh() {
      if (document.hidden) return;
      try {
        const {local, status} = await api.about(controller.signal);
        if (controller.signal.aborted || !local) return;
        setNotice(status.state === "ready" ? `新版本 ${status.version} 已就绪，可重启更新。`
          : ["available", "manual"].includes(status.state) ? `发现新版本 ${status.version}` : "");
      } catch { /* The About page reports failures on demand. */ }
    }
    void refresh();
    const timer = window.setInterval(refresh, 30000);
    return () => { controller.abort(); window.clearInterval(timer); };
  }, [paused]);
  if (!notice || notice === dismissed) return null;
  return <div class="top-banner-warn extra-warning update-notice" role="status">
    <span>{notice}</span>
    <button type="button" onClick={onOpen}>查看更新</button>
    <button type="button" class="top-banner-close" aria-label="关闭更新提示" onClick={() => setDismissed(notice)}>×</button>
  </div>;
}

function github(url: string) {
  return /^https:\/\/github\.com\/[\w.-]+\/[\w.-]+(?:\/releases(?:\/tag\/[^\s]+)?)?$/.test(url);
}

function ExternalIcon() {
  return <svg aria-hidden="true" width="16" height="16" viewBox="0 0 24 24" fill="none"
    stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round">
    <path d="M14 4h6v6m0-6L10 14M9 5H5a1 1 0 0 0-1 1v13a1 1 0 0 0 1 1h13a1 1 0 0 0 1-1v-4" />
  </svg>;
}

type Props = Pick<SettingsTabContextProps, "updateCfg"> & { remote: boolean };

export function AboutTab({remote, updateCfg}: Props) {
  const [info, setInfo] = useState<AboutInfo>();
  const [operation, setOperation] = useState<"save" | "check" | "apply" | "">("");
  const [error, setError] = useState("");
  const [revision, setRevision] = useState(0);
  const refreshNow = useRef(true);
  const feedback = useRef<HTMLDivElement>(null);
  const restarting = info?.status.state === "applying";
  const version = info?.version;

  useEffect(() => {
    if (operation) return;
    const controller = new AbortController();
    let timer: number;
    const deadline = Date.now() + 120000;
    async function refresh() {
      try {
        const result = await api.about(controller.signal);
        if (controller.signal.aborted) return;
        if (!result.status || !result.update_settings) throw new Error();
        if (restarting && result.version !== version) {
          window.location.reload();
          return;
        }
        setInfo(result);
      } catch {
        if (controller.signal.aborted) return;
        if (!restarting) {
          setError("暂时无法读取版本信息，请确认酒馆正在运行。");
          return;
        }
      }
      if (restarting && Date.now() > deadline) {
        setError("重启时间较长，请确认酒馆已启动后再刷新。");
        return;
      }
      timer = window.setTimeout(refresh, restarting ? 1500 : 4000);
    }
    if (refreshNow.current || restarting) {
      refreshNow.current = false;
      void refresh();
    }
    else timer = window.setTimeout(refresh, 4000);
    return () => { controller.abort(); window.clearTimeout(timer); };
  }, [operation, revision, restarting, version]);

  const retry = () => { setError(""); refreshNow.current = true; setRevision(value => value + 1); };
  if (!info) return error
    ? <div role="alert">{error} <button type="button" onClick={retry}>重试</button></div>
    : <p role="status">正在读取版本信息…</p>;

  const {character, status, update_settings: settings} = info;
  const readOnly = remote || !info.local;
  const packs = readOnly ? [] : info.pack_updates ?? [];
  const disabled = readOnly || !!operation || restarting;
  const checking = operation === "check" || status.state === "checking";
  const hasRepo = github(info.repository);

  async function save(patch: Partial<UpdateSettings>) {
    if (disabled || !info) return;
    setOperation("save");
    setError("");
    setInfo({...info, update_settings: {...settings, ...patch}});
    try {
      await updateCfg({update_settings: patch});
      refreshNow.current = true;
    } catch {
      setInfo(info);
      setError("更新设置保存失败，请重试。");
    } finally { setOperation(""); }
  }

  async function run(action: "check" | "apply") {
    if (disabled || !info) return;
    setOperation(action);
    setError("");
    try {
      const next: UpdateStatus = await (action === "check" ? api.checkUpdate() : api.applyUpdate());
      setInfo({...info, status: next});
    } catch (err) {
      const detail = (err as {detail?: unknown}).detail;
      setError(typeof detail === "string" ? detail : "操作未完成，请确认酒馆正在运行后重试。");
    } finally {
      setOperation("");
      requestAnimationFrame(() => feedback.current?.scrollIntoView({block: "nearest"}));
    }
  }

  return <>
    <section class="settings-group about-project" aria-label={`关于 ${info.name}`}>
      <div class="setting-row-between">
        <div class="about-title">
          <h3 class="section-heading">关于 {info.name}</h3>
          <span>
            <span class="pill-badge mono">{version}</span>
            {hasRepo && <a class="btn-like" href={info.repository} aria-label="打开 GitHub 仓库"
              title="打开 GitHub 仓库" target="_blank" rel="noopener noreferrer"><ExternalIcon /></a>}
          </span>
        </div>
        <button type="button" class="soft-btn" disabled={disabled || checking || status.state === "downloading"}
          onClick={() => void run("check")}>{checking ? "正在检查…" : "检查更新"}</button>
      </div>
      <p>本机运行的 AI 角色陪伴框架，支持对话、记忆、语音、音乐和 2D、Live2D、3D 舞台。</p>
      <dl class="about-facts">
        <dt>代码许可</dt>
        <dd>
          {hasRepo
            ? <a href="https://polyformproject.org/licenses/noncommercial/1.0.0.txt" target="_blank" rel="noopener noreferrer">{info.license}</a>
            : info.license}
          {" · 仅限非商业使用"}{!hasRepo && " · 尚未绑定公开仓库"}
        </dd>
        <dt>运行环境</dt>
        <dd class="mono">API {info.api_version} · 前端 {info.frontend_version} · Python {info.python_version}</dd>
        <dt>当前角色包</dt><dd>{character.name} <span class="mono">({character.id})</span> · {character.source}</dd>
        {packs.length > 0 && <>
          <dt>角色包来源</dt>
          <dd>
            <ul class="about-packs" aria-label="已安装角色包">
              {packs.map(pack => <li key={pack.id}>
                {pack.id} · {pack.version || "未标注版本"} · <span class="mono">{pack.update_repo}</span>
              </li>)}
            </ul>
            <span class="panel-note">仅供查看，角色包需单独更新。</span>
          </dd>
        </>}
      </dl>
      <details class="advanced-details">
        <summary class="advanced-summary"><span>开源组件与授权说明</span></summary>
        <ul>{info.credits.map(credit => <li key={credit}>{credit}</li>)}</ul>
        <p class="panel-note">第三方角色包素材遵循各自角色包授权。</p>
      </details>
    </section>
    <section class="settings-group about-updates" aria-label="更新设置">
      <h3 class="section-heading">更新设置</h3>
      {readOnly && <div class="remote-locked-notice">远程设备仅可查看。请在电脑本机检查更新、修改设置或重启应用。</div>}
      <div>
        <div class="setting-row-between">
          <span>更新渠道</span>
          <AppleSelect compact ariaLabel="更新渠道" value={settings.channel} options={CHANNELS}
            disabled={disabled} onChange={value => void save({channel: value === "beta" ? "beta" : "stable"})} />
        </div>
        <p class="panel-note">稳定版仅推送正式发布版本；测试版 (Beta) 可提前体验预发布版本，切回稳定版不会强制降级。</p>
      </div>
      {SWITCHES.map(({key, title, hint}) => <div key={key}>
        <label class="live-switch">{title}
          <input type="checkbox" checked={settings[key] === true} disabled={disabled}
            aria-describedby={key} onChange={e => void save({[key]: e.currentTarget.checked})} />
        </label>
        <p class="panel-note" id={key}>{hint}</p>
      </div>)}
      <div class="about-feedback" ref={feedback}>
        <div role="status">
          <strong>{checking ? "正在检查更新…" : operation === "apply" ? "正在备份，准备重启…" : status.message}</strong>
          {status.version && !status.message.includes(status.version) && !checking && <span class="mono"> {status.version}</span>}
          <p class="panel-note">上次检查　{status.last_checked_at
            ? new Date(status.last_checked_at).toLocaleString("zh-CN", {hour12: false}) : "—"}</p>
        </div>
        {error && <div role="alert">{error} <button type="button" onClick={retry}>刷新</button></div>}
        {!checking && status.notes && <p class="about-notes">{status.notes}</p>}
        {!readOnly && !checking && status.state === "available" && !settings.auto_update_enabled &&
          <p class="panel-note">开启「空闲时自动更新」即可在空闲时下载并校验，也可以前往发布页手动更新。</p>}
        {!checking && <div class="about-actions">
          {!readOnly && status.state === "ready" && <button type="button" class="primary-btn"
            disabled={disabled} onClick={() => void run("apply")}>立即重启应用更新</button>}
          {hasRepo && github(status.url) && status.url.startsWith(info.repository + "/releases") &&
            <a class="btn-like" href={status.url} target="_blank" rel="noopener noreferrer">前往发布页<ExternalIcon /></a>}
        </div>}
      </div>
    </section>
  </>;
}
