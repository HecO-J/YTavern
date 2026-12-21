import { useEffect, useRef, useState } from "preact/hooks";
import { plugins } from "../../services/apiPlugins";
import type { PluginField, PluginInfo, PluginList, PluginSlot, SettingValue } from "../../types/plugins";

type Run = (work: () => Promise<unknown>, notice?: string, refreshCharacter?: boolean) => Promise<void>;
type SaveSetting = (id: string, key: string, value: SettingValue) => void;

function Setting({field, value, save}: {field: PluginField; value?: SettingValue; save: (v: SettingValue) => void}) {
  const [current, setCurrent] = useState<SettingValue>(value ?? field.default ?? "");
  useEffect(() => setCurrent(value ?? field.default ?? ""), [field, value]);
  const change = (next: SettingValue) => { setCurrent(next); save(next); };
  if (field.type === "notice") return <p class="panel-note">{field.label}</p>;
  if (field.type === "toggle") return <label class="plugin-check"><input type="checkbox" checked={current === true}
    onChange={e => change(e.currentTarget.checked)} />{field.label}</label>;
  return <label class="plugin-field"><span>{field.label}</span>
    {field.type === "select" ? <select value={String(current)} onChange={e => change(e.currentTarget.value)}>
      {(field.options || []).map(v => <option key={v} value={v}>{v}</option>)}</select>
      : field.type === "textarea" ? <textarea value={String(current)} onChange={e => change(e.currentTarget.value)} />
      : field.type === "slider" || field.type === "number" ? <span class="plugin-range">
        <input type={field.type === "slider" ? "range" : "number"} min={field.min} max={field.max} step={field.step}
          aria-label={field.label} value={current as number} onChange={e => change(e.currentTarget.valueAsNumber)} />
        {field.type === "slider" && <output>{String(current)}</output>}</span>
      : <input type="text" value={String(current)} onChange={e => change(e.currentTarget.value)} />}
  </label>;
}

function AssetSlot({slot, id, run}: {slot: PluginSlot; id: string; run: Run}) {
  const [text, setText] = useState("");
  const needsText = slot.kind === "emotion_ref_wav";
  return <div class="plugin-slot">
    {needsText && <label class="plugin-field"><span>参考录音台词</span>
      <textarea value={text} onInput={e => setText(e.currentTarget.value)} /></label>}
    <label class="plugin-field"><span>{slot.label}</span><input type="file" accept={slot.accept.join(",")}
      disabled={needsText && !text.trim()} onChange={e => {
        const file = e.currentTarget.files?.[0];
        e.currentTarget.value = "";
        if (file) void run(() => plugins.asset(id, slot.id, file, text), "素材已替换", true);
      }} /></label>
  </div>;
}

function PluginPanel({row, safe, run, play, saveSetting}: {
  row: PluginInfo; safe: boolean; run: Run; play: (url: string) => void; saveSetting: SaveSetting;
}) {
  const [confirm, setConfirm] = useState<"permissions" | "remove" | null>(null);
  const [purge, setPurge] = useState(false);
  const enable = (approved: boolean) => run(() => plugins.enable(row.id, approved, row.permissions_fingerprint), "插件已启用", true);
  const capabilities: Record<string, string> = {"character_pack": "角色包", "voice:emotions": "语音情绪",
    "stage:expressions": "3D 表情", "runtime:subprocess": "后台进程"};
  return <section class="settings-group plugin-panel" aria-label={row.name}>
    <header class="plugin-heading"><div><h3 class="section-heading">{row.name}</h3>
      <span class="plugin-meta">{row.version}　{row.invalid ? "清单无效" : row.tripped ? "已自动熔断" : row.enabled ? "运行中" : "未启用"}</span></div>
      {row.enabled ? <button onClick={() => void run(() => plugins.disable(row.id), "插件已停用", true)}>停用</button>
        : <button disabled={safe || row.invalid} onClick={() => row.needs_consent ? setConfirm("permissions") : void enable(false)}>启用</button>}
    </header>
    {row.description && <p>{row.description}</p>}
    <p class="panel-note">声明作者　{row.author || "未提供"}　·　{row.id}　·　来源和作者身份未经验证</p>
    <div class="plugin-meta">{row.permissions.map(p => capabilities[p]).filter(Boolean).join("、")}</div>
    {confirm === "permissions" && <div class="plugin-confirm"><h4>此插件申请的权限</h4>
      {row.approved_fingerprint && <p role="alert">权限、版本或后台程序发生变化，请重新核对。</p>}
      {row.runtime?.entry && <p class="panel-note" style="overflow-wrap:anywhere">
        后台程序 {row.runtime.entry} 将在本机运行。请只启用来源可信的插件。入口 SHA256　{row.entry_sha256 || "不可用"}
      </p>}
      <ul>{row.permission_labels.map(p => <li key={p}>{p}</li>)}</ul>
      <div class="plugin-actions"><button onClick={() => { setConfirm(null); void enable(true); }}>确认权限并启用</button>
        <button onClick={() => setConfirm(null)}>取消</button></div></div>}
    {row.enabled && row.ui.sections.map(section => <div class="plugin-section" key={section.id}>
      <h4>{section.title}</h4>
      {section.fields.map(field => <Setting key={field.key} field={field} value={row.settings[field.key]}
        save={v => saveSetting(row.id, field.key, v)} />)}
      <div class="plugin-actions">{section.actions.map(action => <button key={action.id} onClick={() => void run(async () => {
        const result = await plugins.action(row.id, action.id);
        if (action.kind === "voice_emotion" && result.audio_url?.startsWith("/api/audio/")) play(result.audio_url);
      }, "操作已执行", action.kind === "switch_character" || action.kind === "simulate_fault")}>{action.label}</button>)}</div>
      {section.asset_slots.map(slot => <AssetSlot key={slot.id} id={row.id} slot={slot} run={run} />)}
    </div>)}
    {(row.last_error || !!row.stderr_tail?.length) && <details><summary>最近诊断</summary>
      <pre>{[row.last_error, ...(row.stderr_tail || [])].filter(Boolean).join("\n")}</pre></details>}
    <p class="panel-note">私有备份可能包含设置、对话、记忆和个人素材，请勿分享。纯净插件仅包含插件目录，分享前仍请检查原始文件。</p>
    <div class="plugin-actions plugin-footer">
      <button disabled={row.invalid} onClick={() => void run(() => plugins.export(row.id, true), "备份已导出")}>导出含数据备份</button>
      <button disabled={row.invalid} onClick={() => void run(() => plugins.export(row.id, false), "插件已导出")}>导出纯净插件</button>
      <button class="plugin-remove" onClick={() => { setConfirm("remove"); setPurge(false); }}>卸载插件</button>
    </div>
    {confirm === "remove" && <div class="plugin-confirm">
      <p>卸载「{row.name}」前，可先导出备份。默认保留个人数据，勾选删除后无法撤销。</p>
      <label class="plugin-check"><input type="checkbox" checked={purge} onChange={e => setPurge(e.currentTarget.checked)} />
        同时删除专属会话、记忆、设置和素材</label>
      <div class="plugin-actions"><button onClick={() => void run(() => plugins.uninstall(row.id, purge), "插件已卸载", true)}>确认卸载</button>
        <button onClick={() => setConfirm(null)}>取消</button></div>
    </div>}
  </section>;
}

export function PluginsTab({onChanged, onPlay}: {onChanged: () => Promise<void>; onPlay: (url: string) => void}) {
  const [data, setData] = useState<PluginList | null>(null);
  const [activity, setActivity] = useState<"idle" | "working" | "switching">("idle");
  const [status, setStatus] = useState("");
  const [error, setError] = useState("");
  const fileInput = useRef<HTMLInputElement>(null);
  const mounted = useRef(false);
  const edits = useRef(0);
  const operations = useRef(Promise.resolve());
  const fetchList = async () => {
    const revision = edits.current;
    const next = await plugins.list();
    if (mounted.current && revision === edits.current) setData(next);
  };
  const saveSetting: SaveSetting = async (id, key, value) => {
    const revision = ++edits.current;
    setError(""); setStatus("");
    try {
      await plugins.settings(id, {[key]: value});
      if (mounted.current && revision === edits.current) setStatus("设置已保存");
    } catch (e) {
      if (mounted.current) setError(e instanceof Error ? e.message : String(e));
    }
    if (mounted.current && revision === edits.current) {
      try { await fetchList(); }
      catch (e) { if (mounted.current) setError(e instanceof Error ? e.message : String(e)); }
    }
  };
  useEffect(() => {
    mounted.current = true;
    void fetchList().catch(e => { if (mounted.current) setError(String(e.message || e)); });
    return () => { mounted.current = false; };
  }, []);
  const run: Run = (work, notice = "", refreshCharacter = false) => {
    operations.current = operations.current.then(async () => {
      if (mounted.current) {
        setActivity(refreshCharacter ? "switching" : "working");
        setError(""); setStatus("");
      }
      try {
        await plugins.settingsSettled();
        await work();
        if (mounted.current) setStatus(notice);
      } catch (e) {
        if (mounted.current) setError(e instanceof Error ? e.message : String(e));
      } finally {
        try {
          await fetchList();
          if (refreshCharacter) await onChanged();
        } catch (e) {
          if (mounted.current) setError(e instanceof Error ? e.message : String(e));
        }
        if (mounted.current) setActivity("idle");
      }
    });
    return operations.current;
  };
  return <fieldset class="plugin-manager" disabled={activity === "switching"} aria-label="插件管理">
    <div class="plugin-actions"><button onClick={() => fileInput.current?.click()}>导入插件或备份</button>
      <input ref={fileInput} hidden type="file" accept=".zip,.ytplugin.zip" aria-label="选择插件压缩包" onChange={e => {
        const file = e.currentTarget.files?.[0]; e.currentTarget.value = "";
        if (file) void run(() => plugins.import(file), "已导入，启用前请确认权限", true);
      }} />
      <button onClick={() => void run(async () => {}, "已刷新", true)}>刷新</button>
      <button disabled={!data?.plugins.some(p => p.enabled || data.safe_mode)} onClick={() => void run(plugins.disableAll, "已全部停用", true)}>一键全部停用</button>
    </div>
    {data?.safe_mode && <p class="plugin-confirm">安全模式已开启。请以正常模式重新启动 YTavern，再启用插件。</p>}
    {activity !== "idle" && <p role="status">正在处理…</p>}
    {error && <p role="alert">{error}</p>}
    {activity === "idle" && status && <p role="status">{status}</p>}
    {!data && !error && <p role="status">正在读取插件…</p>}
    {data?.plugins.length === 0 && <p>尚未安装 YTavern 插件。</p>}
    {data?.plugins.map(row => <PluginPanel key={row.id} row={row} safe={data.safe_mode} run={run}
      play={onPlay} saveSetting={saveSetting} />)}
  </fieldset>;
}
