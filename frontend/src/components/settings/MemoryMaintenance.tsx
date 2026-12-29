import { useId, useState } from "preact/hooks";
import {budgetPresets, changedSettings, fieldsForStrategy, longContextWarning, readSettings, strategyLabel, type ChatBudget} from "../context/contextFlow";
import {BudgetPresets} from "../context/ContextPanels";
import { livingMemoryApi as memory, type SnapshotInfo } from "../../services/apiLivingMemory";
import type { LivingStatus, MemoryPromise, SessionInfo, UserConfig } from "../../types";
import type { MemoryActions } from "./MemoryEditors";
import type { SettingsTabContextProps } from "./SettingsShared";

type ReminderProps = MemoryActions & Pick<SettingsTabContextProps,"config" | "updateCfg"> &
  { promises: MemoryPromise[]; status: LivingStatus; hostNow?: string };
type MaintenanceProps = MemoryActions & {
  local: boolean;
  status: LivingStatus;
  backups: string[];
  snapshots?: Record<string, SnapshotInfo>;
  config: UserConfig;
  sessions: SessionInfo[];
  updateCfg: SettingsTabContextProps["updateCfg"];
  reloadSession: () => void;
};

const promiseTypes = { scheduled_event: "约定事项", care_followup: "关怀回访" };
const promiseStates = { pending: "尚未通知", notified: "已通知", resolved: "已完成", expired: "已过期" };

export function displayTime(value: string) {
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? value : date.toLocaleString("zh-CN", {
    year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false,
  });
}

export function withLocalOffset(value: string) {
  const date = new Date(value);
  const minutesEast = -date.getTimezoneOffset();
  const wallClock = new Date(date.getTime() + minutesEast * 60_000).toISOString().slice(0, 19);
  const hours = String(Math.floor(Math.abs(minutesEast) / 60)).padStart(2, "0");
  const minutes = String(Math.abs(minutesEast) % 60).padStart(2, "0");
  return wallClock + (minutesEast < 0 ? "-" : "+") + hours + ":" + minutes;
}

export function ConfirmAction(props: {
  label: string; confirmLabel: string; cancelLabel: string; detail: string;
  disabled: boolean; onConfirm: () => Promise<void>;
}) {
  const [armed, setArmed] = useState(false);
  const id = useId();
  return <div>
    {armed && <p id={id} class="field-hint" role="status">{props.detail}</p>}
    <div class="memory-actions">
      <button type="button" disabled={props.disabled} aria-describedby={armed ? id : undefined}
        onClick={() => {
          if (armed) {
            setArmed(false);
            void props.onConfirm();
          } else {
            setArmed(true);
          }
        }}>{armed ? props.confirmLabel : props.label}</button>
      {armed && <button type="button" disabled={props.disabled} onClick={() => setArmed(false)}>{props.cancelLabel}</button>}
    </div>
  </div>;
}

export function RemindersPanel({character, canEdit, busy, run, promises, status, config, updateCfg, hostNow, feedback, settingsOnly}: ReminderProps & {settingsOnly?:boolean}) {
  const [content, setContent] = useState("");
  const [type, setType] = useState<MemoryPromise["promise_type"]>("scheduled_event");
  const [trigger, setTrigger] = useState("");
  const [expires, setExpires] = useState("");
  const [filter, setFilter] = useState("");
  const settings = config.live_voice_settings;
  const enabled = !!settings?.proactive_enabled;
  const canNotify = enabled && status.primary_memory_enabled !== false;
  const quietStart = settings?.proactive_quiet_start || "23:00";
  const quietEnd = settings?.proactive_quiet_end || "08:00";
  const hostClock = hostNow?.slice(11,16);
  const quietEnabled = settings?.proactive_quiet_enabled !== false && quietStart !== quietEnd;
  const quiet = quietEnabled && hostClock && (quietStart < quietEnd ?
    hostClock >= quietStart && hostClock < quietEnd : hostClock >= quietStart || hostClock < quietEnd);
  const now = hostNow ? Date.parse(hostNow) : Date.now();
  const wrongExpiry = Boolean(trigger && expires && Date.parse(expires) <= Date.parse(trigger));
  const past = !!trigger && Date.parse(trigger) <= now;
  const canAdd = Boolean(status.primary_session_id && content.trim() && trigger && !wrongExpiry && !past);
  function state(row: MemoryPromise) {
    return row.expires_at && Date.parse(row.expires_at) <= now && row.status !== "resolved" ? "expired" : row.status;
  }
  function description(row: MemoryPromise) {
    const current = state(row);
    if (current !== "pending") return promiseStates[current];
    if (row.on_primary === 0 || (row.session_id && row.session_id !== status.primary_session_id)) return "不在当前主线";
    const due = Date.parse(row.trigger_at) <= now;
    if (!canNotify) return (due ? "提醒时间已过，" : "") + "仅记下";
    if (due && quiet) return "静默中，顺延至静默结束后";
    return due ? "已到时间，等待可提醒时机" : "可主动提醒";
  }
  const visible = filter ? promises.filter(row => state(row) === filter) : promises;
  return <>
    <section class="settings-group">
      <label class="live-switch"><span>挂念到期时主动提醒</span>
        <input type="checkbox" checked={enabled} disabled={busy || !canEdit} onChange={e => {
          const next = e.currentTarget.checked;
          e.currentTarget.checked = enabled;
          void run(() => updateCfg({live_voice_settings:{proactive_enabled:next}}),
            next ? "已开启主动提醒" : "已关闭主动提醒");
        }}/>
      </label>
      <p class="field-hint">{enabled ? "已开启。" : "已关闭，挂念仅记下。"}
        开启后，程序运行时会使用对话模型发送提醒，可能产生费用。已到时间且未过期的挂念也会参与。
        每天最多 {settings?.proactive_daily_limit ?? 2} 次。
        {quietEnabled && <>电脑时间 {quietStart}–{quietEnd} 为静默时段，提醒顺延，过期不再发送。</>}
      </p>
    </section>
    {!settingsOnly && <>{canEdit && (status.primary_session_id ? <form class="settings-group" onSubmit={e => {
      e.preventDefault();
      if (!canAdd || busy) return;
      const body = {
        content: content.trim(), promise_type: type, trigger_at: withLocalOffset(trigger),
        ...(expires ? {expires_at: withLocalOffset(expires)} : {}),
      };
      void run(() => memory.addPromise({character}, body), canNotify ? "已添加挂念" : "挂念已记下，当前不会主动提醒。", () => {
        setContent(""); setTrigger(""); setExpires(""); setType("scheduled_event"); setFilter("");
      });
    }}>
      <label class="field-label"><span>挂念内容</span>
        <textarea required maxLength={2000} rows={2} value={content} onInput={e => setContent(e.currentTarget.value)}/>
      </label>
      <div class="form-grid">
        <label class="field-label"><span>挂念类型</span>
          <select value={type} onChange={e => setType(e.currentTarget.value as MemoryPromise["promise_type"])}>
            {Object.entries(promiseTypes).map(([value, label]) => <option key={value} value={value}>{label}</option>)}
          </select>
        </label>
        <label class="field-label"><span>提醒时间（本地时间）</span>
          <input required type="datetime-local" value={trigger} onInput={e => setTrigger(e.currentTarget.value)}/>
        </label>
        <label class="field-label"><span>到期时间（选填）</span>
          <input type="datetime-local" value={expires} min={trigger || undefined} aria-invalid={wrongExpiry}
            onInput={e => setExpires(e.currentTarget.value)}/>
        </label>
      </div>
      {wrongExpiry && <p class="field-hint" role="alert">到期时间需晚于提醒时间。</p>}
      {past && <p class="field-hint" role="alert">提醒时间已过，请选择将来的时间。</p>}
      <div class="memory-actions"><button class="primary-btn" disabled={busy || !canAdd}>添加挂念</button></div>
    </form> : <p class="field-hint">先在「备份与迁移」选择主陪伴对话，即可为它添加挂念。</p>)}
    {feedback}
    <section class="settings-group">
      <div class="setting-row-between"><h3 class="section-heading">已有挂念</h3>
        <label class="field-label">筛选挂念状态
          <select value={filter} onChange={e => setFilter(e.currentTarget.value)}>
            <option value="">全部状态</option>
            {Object.entries(promiseStates).map(([value, label]) => <option key={value} value={value}>{label}</option>)}
          </select>
        </label>
      </div>
      {!visible.length && <p class="field-hint">{filter ? "此状态下暂无挂念。" : "还没有挂念。"}</p>}
      {visible.map(row => <article key={row.id} class="memory-record">
        <small>{description(row)}　{promiseTypes[row.promise_type]}</small>
        <p>{row.content}</p>
        <small>提醒于 <time dateTime={row.trigger_at}>{displayTime(row.trigger_at)}</time>
          {row.expires_at && <>，到期于 <time dateTime={row.expires_at}>{displayTime(row.expires_at)}</time></>}
        </small>
        {canEdit && (state(row) === "pending" || state(row) === "notified") &&
          <ConfirmAction label="取消挂念" confirmLabel="确认取消挂念" cancelLabel="保留挂念"
            detail="取消后会移除这条挂念。" disabled={busy}
            onConfirm={() => run(() => memory.cancelPromise({character}, row.id), "挂念已取消")}/>}
      </article>)}
    </section></>}
  </>;
}

function SummaryModel({config, canEdit, busy, run, updateCfg}: Pick<MaintenanceProps, "config" | "canEdit" | "busy" | "run" | "updateCfg">) {
  const providerId = config.summarizer_provider_id || config.active_provider_id;
  const modelId = config.summarizer_model_id || config.active_model_id;
  const configured = Boolean(config.summarizer_provider_id || config.summarizer_model_id);
  const selected = configured ? JSON.stringify([providerId, modelId]) : "";
  const groups = (config.providers || []).filter(provider => provider.enabled !== false)
    .map(provider => ({provider, models: (provider.models || []).filter(model => model.enabled !== false)}))
    .filter(group => group.models.length);
  const available = groups.some(({provider, models}) => provider.id === providerId && models.some(model => model.id === modelId));
  if (!canEdit) return <p class="field-hint">后台睡眠整理模型使用{configured ? modelId : "当前对话模型"}。</p>;
  return <label class="field-label"><span>后台睡眠整理模型</span>
    <select value={selected} disabled={busy || (!selected && !groups.length)} onChange={e => {
      const value = e.currentTarget.value;
      const [provider, model] = value ? JSON.parse(value) as [string, string] : ["", ""];
      void run(() => updateCfg({summarizer_provider_id: provider, summarizer_model_id: model}), "整理模型已更新");
    }}>
      <option value="">跟随对话模型</option>
      {selected && !available && <option value={selected} disabled>{modelId}（当前不可用）</option>}
      {groups.map(({provider, models}) => <optgroup key={provider.id} label={provider.name || provider.id}>
        {models.map(model => <option key={model.id} value={JSON.stringify([provider.id, model.id])}>{model.name || model.id}</option>)}
      </optgroup>)}
    </select>
  </label>;
}

function SummaryBudget({config, updateCfg, busy, canEdit, run}: MaintenanceProps) {
  const saved = config.memory_settings?.summarizer_max_context_tokens ?? 32000;
  const [edit, setEdit] = useState<string>();
  const value = Number(edit ?? saved);
  const valid = Number.isInteger(value) && value>=2048 && value<=131072;
  return <form aria-label="后台整理预算" onSubmit={event=>{
    event.preventDefault();
    if (!canEdit || busy || !valid || value===saved) return;
    void run(()=>updateCfg({memory_settings:{summarizer_max_context_tokens:value}}),
      "后台记忆整理预算已保存",()=>setEdit(undefined));
  }}>
    <label class="field-label"><span>后台记忆整理预算（2048–131072 token）</span>
      <input type="number" inputMode="numeric" required step="1" min={2048} max={131072}
        disabled={busy || !canEdit} value={edit ?? saved} onInput={e=>setEdit(e.currentTarget.value)}/>
    </label>
    <p class="field-hint">独立于主聊天大窗口，避免主对话开 1M 时后台整理同步涨费。</p>
    {canEdit && <div class="memory-actions"><button type="submit" disabled={busy || value===saved}>保存整理预算</button></div>}
  </form>;
}

function ContextBudget({config, updateCfg, busy, canEdit, run}: MaintenanceProps) {
  const memory = config.memory_settings;
  const [edits, setEdits] = useState<Partial<ChatBudget>>({});
  const base = readSettings(memory), draft = {...base,...edits};
  const changes = changedSettings(base,draft);
  const fields = fieldsForStrategy(draft.window_strategy);
  return <form class="settings-group" aria-label="对话上下文" onSubmit={event => {
    event.preventDefault();
    if (!canEdit || busy || !Object.keys(changes).length) return;
    void run(() => updateCfg({memory_settings: changes}), "上下文预算已保存", () => setEdits({}));
  }}>
    <h3 class="section-heading">对话上下文</h3>
    <p class="field-hint">所有角色共用。长度按 token 估算，整轮包含角色、记忆、原话与附件。模型窗口较小时会自动收紧。</p>
    <p class="field-hint">选择 256K 或 1M 前请注意，{longContextWarning}</p>
    <BudgetPresets draft={draft} choose={setEdits} disabled={busy || !canEdit}/>
    <p class="field-hint" role="status">封窗策略 · {strategyLabel(draft.window_strategy)}。切换档位后需保存预算才会生效。</p>
    {fields.map(field => <label key={field.name} class="field-label">
      <span>{field.name==="max_context_tokens"?"聊天预算目标 · ":""}{field.label}（{field.min}–{field.max}）</span>
      <input type="number" inputMode="numeric" step="1" min={field.min} max={field.max} required
        disabled={busy || !canEdit} value={Number.isNaN(draft[field.name]) ? "" : draft[field.name]}
        onInput={event => setEdits({...edits, [field.name]:event.currentTarget.valueAsNumber})}/>
    </label>)}
    <p class="field-hint">{memory?.auto_summarize === false
      ? "自动整理已关闭，当前只控制整轮输入。"
      : "主陪伴对话根据原话长度和轮数分批整理旧问答，保留原记录。旧窗口为 40 轮、10000 token，输入较少，整理更频繁。"}</p>
    {canEdit && <div class="memory-actions">
      <button type="submit" class="primary-btn" disabled={busy || !Object.keys(changes).length}>保存预算</button>
      <button type="button" disabled={busy} onClick={() => setEdits({...edits,
        max_window_tokens:10000, max_window_turns:40})}>沿用旧窗口</button>
      <button type="button" disabled={busy} onClick={() => setEdits(budgetPresets[0].settings)}>填入默认值</button>
    </div>}
  </form>;
}

export function MaintenancePanel(props: MaintenanceProps) {
  const {character, canEdit, busy, run, local, status, backups, snapshots, sessions, reloadSession} = props;
  const [choice, setChoice] = useState("");
  const [showPreview, setShowPreview] = useState(local);
  const revisitHint = useId();
  const revisitEnabled = props.config.memory_settings?.revisit_thought_enabled === true;
  const stamp = (info?: SnapshotInfo) => info ? displayTime(info.saved_at) : "";
  const kinds = {daily:"每日自动",manual:"手动创建",undo:"还原前保存"};
  function label(session: SessionInfo) {
    const time = session.last_interaction_at || session.updated_at || session.created_at;
    return [session.id === status.primary_session_id ? "当前主线" : session.library_state === "archived" ? "归档" :
      session.is_test_session ? "临时" : "正式",
      session.title || "未命名", "#" + session.id.slice(-8), time && displayTime(time),
      session.message_count != null ? session.message_count + " 条消息" : "",
      showPreview && session.last_message_preview?.replace(/\s+/g," ").trim()].filter(Boolean).join(" · ");
  }
  const candidates = sessions.filter(session => session.character_id === character);
  const primary = candidates.find(session => session.id === status.primary_session_id);
  const currentName = primary ? label(primary) : status.primary_session_id;
  const chosen = candidates.find(session => session.id === choice) || primary;
  return <>
    <section class="settings-group">
      <h3 class="section-heading">主陪伴对话</h3>
      <p class="field-hint">{currentName || "尚未选择主陪伴对话。"}</p>
      {canEdit && candidates.length > 0 && <>
        <label class="live-switch"><span>显示最后一条消息预览</span>
          <input type="checkbox" checked={showPreview} onChange={e => setShowPreview(e.currentTarget.checked)}/>
        </label>
        <label class="field-label"><span>选择主陪伴对话</span>
          <select value={chosen?.id || ""} disabled={busy} onChange={e => setChoice(e.currentTarget.value)}>
            {!chosen && <option value="" disabled>选择已有对话</option>}
            {candidates.map(session => <option key={session.id} value={session.id}>{label(session)}</option>)}
          </select>
        </label>
        <ConfirmAction key={JSON.stringify([chosen?.id, status.primary_session_id])} label="设为主陪伴对话"
          confirmLabel="确认切换" cancelLabel="取消切换" disabled={busy || !chosen || chosen.id === status.primary_session_id}
          detail={"「" + (chosen ? label(chosen) : "") + "」将作为主线积累记忆。" + (currentName ? "原主线将归档保留，可随时切回。" : "")}
          onConfirm={() => run(async () => {
            await memory.setPrimary({character}, chosen!.id);
            reloadSession();
          }, "主陪伴对话已切换")}/>
      </>}
    </section>
    <ContextBudget {...props}/>
    <section class="settings-group">
      <h3 class="section-heading">后台整理</h3>
      <SummaryModel {...props}/>
      <SummaryBudget {...props}/>
      {status.last_extracted_seq >= 0 && <small>已提取至消息 #{status.last_extracted_seq}</small>}
      {status.last_settled_seq >= 0 && <small>已结算至消息 #{status.last_settled_seq}</small>}
      {status.last_reflection_date && <small>最近反思于 {status.last_reflection_date}</small>}
      {status.recent_summary && <p>{status.recent_summary}</p>}
      {status.last_error && <p role="status">{status.last_error}</p>}
      {status.pending_retry_count >= 3 ? <p class="field-hint">
        聊天记录已保留。连续整理失败后，空闲时不会继续重试。
        {status.next_retry_after ? displayTime(status.next_retry_after) + " 后" : "稍后"}继续聊天时会再试一次。
        {canEdit && "也可以检查整理模型后，点「立即整理」手动重试。"}
      </p>
        : status.pending_retry_count > 0 && <p class="field-hint">已连续失败 {status.pending_retry_count} 次
          {status.next_retry_after ? "，下次重试于 " + displayTime(status.next_retry_after) : ""}。</p>}
      {canEdit && <div class="memory-actions"><button type="button" disabled={busy || !status.primary_session_id}
        onClick={() => void run(() => memory.sleep({character}), "整理请求已完成")}>立即整理</button></div>}
    </section>
    <section class="settings-group">
      <h3 class="section-heading">数据库快照</h3>
      {local ? <>
        <p class="field-hint">每次手动创建都会保存当前进度。自动、手动快照各保留最近 14 份，另保留最近 3 份还原前副本。
          快照仅含所有角色的数据库记录，不含附件、角色文件和设置。</p>
        {canEdit && <div class="memory-actions"><button type="button" disabled={busy}
          onClick={() => void run(async () => {
            const result = await memory.backup({character});
            const info = result.snapshots?.[result.created];
            return {detail: "已保存当前进度" + (info ? " · " + stamp(info) : "")};
          }, "已保存当前进度")}>创建今日快照</button></div>}
        {!backups.length && <p class="field-hint">暂无快照。</p>}
        {backups.length > 0 && <ul>{backups.map(name => <li key={name} class="settings-record-row">
          <div class="settings-record-copy memory-record">
            {snapshots?.[name] && <div>{kinds[snapshots[name].kind]} · {stamp(snapshots[name])}</div>}
            <small class="mono">{name}</small>
          </div>
          {canEdit && <ConfirmAction label="还原快照" confirmLabel="确认还原" cancelLabel="取消还原" disabled={busy}
            detail={"还原 " + stamp(snapshots?.[name]) + "（" + name + "）将覆盖整个数据库。所有角色的对话和记忆都将回到快照当时。已删除或停用的旧记录可能重新出现，请在恢复后核对。还原前将另存一份当前进度，可在此切回。"}
            onConfirm={() => run(async () => {
              await memory.restore({character}, name);
              window.location.reload();
            }, "快照已还原")}/>}
        </li>)}</ul>}
      </> : <p class="field-hint">请在电脑本机查看、创建或还原快照。</p>}
    </section>
    {canEdit && <section class="settings-group">
      <h3 class="section-heading">旧存档迁移</h3>
      <p class="field-hint">可将旧版共享印象导入当前角色的核心档案。</p>
      <div class="memory-actions">
        <button type="button" disabled={busy} onClick={() => void run(async () => {
          const result = await memory.migrate({character}, "import_impressions");
          return {detail: "已导入 " + result.count + " 条旧印象。"};
        }, "旧印象已导入")}>导入旧印象</button>
        {local && <ConfirmAction label="清空并重新开始" confirmLabel="确认清空" cancelLabel="先保留" disabled={busy}
          detail="将清空当前角色的核心档案、活记忆、挂念、整理进度及个人修改记录。角色自带的原版记忆可能重新生效。原有聊天记录会保留。"
          onConfirm={() => run(() => memory.migrate({character}, "fresh_start"), "已清空当前角色的活记忆")}/>}
      </div>
    </section>}
    <section class="settings-group">
      <h3 class="section-heading">实验性功能</h3>
      <label class="live-switch"><span>未完话题自动回看</span>
        <input type="checkbox" aria-describedby={revisitHint} checked={revisitEnabled} disabled={busy || !canEdit}
          onChange={e => {
            const next = e.currentTarget.checked;
            e.currentTarget.checked = revisitEnabled;
            void run(() => props.updateCfg({memory_settings: {revisit_thought_enabled: next}}),
              next ? "已开启未完话题自动回看" : "已关闭未完话题自动回看");
          }}/>
      </label>
      <p id={revisitHint} class="field-hint">在同一天内，若你在 2 小时内追问角色刚犹豫过的事，会轻轻提醒角色回看当时的回复。
        无需额外调用模型。角色偶尔会把还在想的事说成已经做完。</p>
    </section>
  </>;
}
