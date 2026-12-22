import {useEffect, useLayoutEffect, useRef, useState} from "preact/hooks";
import {livingMemoryApi as memory, type SnapshotInfo} from "../../services/apiLivingMemory";
import {useMemoryAccess} from "../../hooks/useMemoryAccess";
import {captureCharacterContext} from "../../state/appStore";
import type {LivingStatus, MemoryItem, MemoryPromise, ProfileSlot, SessionInfo} from "../../types";
import {emptyFilters, ItemEditor, ItemFilterFields, ProfileEditor} from "./MemoryEditors";
import {MaintenancePanel, RemindersPanel} from "./MemoryMaintenance";
import type {SettingsTabContextProps} from "./SettingsShared";
import {MemoryLibrary} from "./MemoryLibrary";

const names = {profile:"核心档案",items:"活记忆与出厂记忆",promises:"挂念与提醒",backups:"备份与迁移"};
type Page = keyof typeof names;
const pages = Object.keys(names) as Page[];
interface PanelData {
  page: Page; status: LivingStatus; slots: ProfileSlot[]; items: MemoryItem[];
  promises: MemoryPromise[]; backups: string[];
  snapshots?: Record<string, SnapshotInfo>;
  host_now?: string;
}

export interface MemoryTabProps extends SettingsTabContextProps {
  character:string; sessionId:string|null; sessions:SessionInfo[]; reloadSession:()=>void;
  onSelectSession:(id:string)=>Promise<boolean|undefined>;
  onOpenSource:(target:"card"|"world_info"|"persona"|"chat")=>void;
}

export function LivingMemoryTab(props:MemoryTabProps) {
  const [status,setStatus] = useState<LivingStatus>();
  const [failed,setFailed] = useState(false);
  const [revision,retry] = useState(0);
  useEffect(()=>{
    const controller=new AbortController();
    const current=captureCharacterContext(props.sessionId);
    setFailed(false);
    void memory.status({character:props.character,signal:controller.signal}).then(data=>{
      if (controller.signal.aborted || !current()) return;
      if (!data || (data.character_id && data.character_id!==props.character)) {setFailed(true);return;}
      setStatus(data);
    }).catch(()=>{if(!controller.signal.aborted && current()) setFailed(true);});
    return ()=>controller.abort();
  },[props.character,props.sessionId,revision]);
  if (failed) return <p role="alert">读取记忆失败。 <button onClick={()=>retry(n=>n+1)}>重新读取</button></p>;
  if (!status) return <p role="status">正在读取记忆…</p>;
  // Older local servers use the original editors. Never silently downgrade on an API failure.
  return status.library_version ? <MemoryLibrary {...props} status={status}/> : <PreviousEditors {...props}/>;
}

function PreviousEditors({character, sessionId, sessions, config, updateCfg, reloadSession, onSelectSession, flashStatus}:MemoryTabProps) {
  const [tab,setTab] = useState<Page>("profile");
  const [data,setData] = useState<PanelData | null>(null);
  const [filters,setFilters] = useState(emptyFilters);
  const [revision,reload] = useState(0);
  const [error,setError] = useState("");
  const [notice,setNotice] = useState("");
  const [failed,setFailed] = useState(false);
  const feedback = useRef<HTMLParagraphElement>(null);
  useLayoutEffect(() => {
    if (failed && notice) feedback.current?.scrollIntoView({block:"nearest"});
  }, [failed, notice]);
  const [busy,setBusy] = useState(false);
  const {access,accessError,canEdit,revoke} = useMemoryAccess(character);
  const writing = useRef(false);
  const mounted = useRef(false);
  const context = captureCharacterContext(sessionId);
  useLayoutEffect(() => {
    mounted.current = true;
    return () => {mounted.current = false;};
  }, []);

  useEffect(() => {
    const controller = new AbortController();
    const scope = {character,signal:controller.signal};
    setError("");
    async function load() {
      const [status, records] = await Promise.all([memory.status(scope),
        tab === "profile" ? memory.slots(scope) : tab === "items" ? memory.items(scope,filters) :
        tab === "promises" ? memory.promises(scope) : access === "local" ? memory.backups(scope) : {}]);
      if (!controller.signal.aborted && context()) setData({page:tab,status,slots:[],items:[],promises:[],backups:[],...records});
    }
    void load().catch(() => {if (!controller.signal.aborted && context()) setError("读取记忆失败。");});
    return () => controller.abort();
  }, [character,sessionId,tab,filters,revision,access]);

  function choose(page: Page) {setTab(page);setNotice("");setError("");}
  useEffect(() => {
    if (tab !== "promises") return;
    const refresh = () => { if (!document.hidden && !writing.current) reload(n => n+1); };
    const timer = window.setInterval(refresh, 30000);
    document.addEventListener("visibilitychange", refresh);
    return () => { window.clearInterval(timer);document.removeEventListener("visibilitychange", refresh); };
  }, [tab]);
  async function run(work: () => Promise<unknown>,success: string,done?: () => void) {
    if (writing.current || !canEdit || !context()) return;
    writing.current = true;setBusy(true);setNotice("");setFailed(false);
    try {
      const outcome = await work();
      if (!mounted.current || !context()) return;
      const detail = (outcome as {detail?: unknown} | null)?.detail;
      setNotice(typeof detail === "string" ? detail : success);
      done?.();reload(n => n+1);
    } catch (reason) {
      if (!mounted.current || !context()) return;
      const e = reason as {status?: number; detail?: unknown};
      if (e.status === 401 || e.status === 403) revoke();
      setFailed(true);
      setNotice(typeof e.detail === "string" ? e.detail : e.status ? "未能保存，请检查内容后重试。" :
        "未收到保存结果，请检查列表。添加档案、活记忆或挂念时，可在本页原样重试。");
      if (!e.status || e.status === 409) reload(n => n+1);
    } finally {
      writing.current = false;
      if (mounted.current) setBusy(false);
    }
  }
  const message = notice && <p ref={feedback} role={failed ? "alert" : "status"}>{notice}</p>;
  const actions = {character,busy,canEdit,run,feedback:message};
  const view = data?.page === tab ? data : null;
  const primaryId = view?.status.primary_session_id;
  const outsidePrimary = !!primaryId && !!sessionId && primaryId !== sessionId;
  return <div class="living-memory">
    <div class="memory-tabs" role="tablist" aria-label="记忆管理">
      {pages.map((id,index) => <button key={id} type="button" role="tab" id={"memory-tab-"+id}
        aria-controls="memory-detail" aria-selected={tab === id} tabIndex={tab === id ? 0 : -1}
        onClick={() => choose(id)} onKeyDown={e => {
          const next = e.key === "Home" ? pages[0] : e.key === "End" ? pages[pages.length-1] :
            e.key === "ArrowRight" ? pages[(index+1)%pages.length] : e.key === "ArrowLeft" ? pages[(index+pages.length-1)%pages.length] : null;
          if (next) {e.preventDefault();choose(next);document.getElementById("memory-tab-"+next)?.focus();}
        }}>{names[id]}</button>)}
    </div>
    <div role="tabpanel" id="memory-detail" aria-labelledby={"memory-tab-"+tab}>
      {outsidePrimary && <div class="memory-actions">
        <span class="field-hint">这里管理主陪伴的记忆。当前对话与主线隔离，不会使用这里的核心档案，也不会写入主线。</span>
        <button type="button" disabled={busy} onClick={async () => {
          if (await onSelectSession(primaryId) === false) flashStatus("未能打开主陪伴对话，请重试。");
        }}>回到主陪伴对话</button>
      </div>}
      {primaryId && view?.status.primary_memory_enabled === false && <p class="field-hint">
        主线预设已关闭对话历史或长期记忆。档案仍保存在本机，当前不会参与主线回复或主动提醒。
      </p>}
      {!canEdit && <p class="field-hint">{accessError ? "未能确认设备权限，当前只读。" : "当前设备可查看记忆。"}</p>}
      {tab === "items" && <ItemFilterFields value={filters} change={setFilters}/>}
      {error && <div role="alert">{error} <button onClick={() => reload(n => n+1)}>重新读取</button></div>}
      {!view && !error && <p role="status">正在读取记忆…</p>}
      {view && tab === "profile" && view.status.pending_retry_count >= 3 && <div class="memory-actions">
        <span>最近的聊天尚未整理成记忆，原始记录已保留。</span>
        <button type="button" onClick={() => {
          choose("backups");
          document.getElementById("memory-tab-backups")?.focus();
        }}>查看整理状态</button>
      </div>}
      {view && tab === "profile" && <ProfileEditor {...actions} slots={view.slots} outsidePrimary={outsidePrimary}/>}
      {view && tab === "items" && <ItemEditor {...actions} items={view.items}/>}
      {view && tab === "promises" && <RemindersPanel {...actions} promises={view.promises} status={view.status}
        config={config} updateCfg={updateCfg} hostNow={view.host_now}/>}
      {view && tab === "backups" && <MaintenancePanel {...actions} local={access === "local"} backups={view.backups}
        snapshots={view.snapshots} status={view.status} config={config} sessions={sessions} updateCfg={updateCfg} reloadSession={reloadSession}/>}
      {tab === "backups" && message}
    </div>
  </div>;
}
