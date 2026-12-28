import {useEffect,useLayoutEffect,useRef,useState} from "preact/hooks";
import {useViewState} from "./SettingsShared";
import {useMemoryAccess} from "../../hooks/useMemoryAccess";
import {livingMemoryApi as memory} from "../../services/apiLivingMemory";
import {memoryLibrary as api,memoryRequestId} from "../../services/apiMemoryLibrary";
import {captureCharacterContext,characterDisplayName} from "../../state/appStore";
import {takeMemoryLink} from "../../state/memoryLink";
import type {LivingStatus} from "../../types/livingMemory";
import type {MemoryAction,MemoryDetail as Details,MemoryEdit,MemoryEntry,MemoryKey,MemoryQuery,MemoryReceipt} from "../../types/memoryLibrary";
import type {MemoryTabProps} from "./LivingMemoryTab";
import {MaintenancePanel,RemindersPanel} from "./MemoryMaintenance";
import {LibraryEditor,type Editing,type EditorError} from "./LibraryEditor";
import {MemoryCatalog} from "./MemoryCatalog";
import {MemoryDetail} from "./MemoryDetail";
import {useMemoryList,useMemoryRecord} from "./useMemoryLibrary";
import {editable,entryKey,errorText,keyOf} from "./memoryPresentation";

const tabs={all:"全部记忆",promises:"约定与提醒",manage:"管理与备份"};
type Page=keyof typeof tabs;
const pages=Object.keys(tabs) as Page[];
type Props=MemoryTabProps&{status:LivingStatus};
type Access=ReturnType<typeof useMemoryAccess>;
type Backups=Awaited<ReturnType<typeof memory.backups>>;
const empty:MemoryQuery={view:"list",state:"current"};

export function MemoryLibrary(props:Props){
  const permission=useMemoryAccess(props.character);
  if(!permission.checked)return <p role="status">正在确认访问权限…</p>;
  return <Book key={permission.access} {...props} {...permission}/>;
}

function Book({status:initial,character,sessionId,sessions,config,access,accessError,canEdit,revoke,
  updateCfg,reloadSession,onSelectSession,onOpenSource,flashStatus}:Props&Access){
  const [initialLink,setLink]=useState(()=>takeMemoryLink(character));
  const viewKey=JSON.stringify([character,sessionId,access]);
  const [tab,setTab]=useViewState<Page>(viewKey+".page","all");
  const [query,setQuery]=useViewState<MemoryQuery>(viewKey+".filter",empty);
  const [detailRevision,refreshDetail]=useState(0);
  const patchedRevision=useRef<string>();
  const [cursors,pageTo]=useState<string[]>([]);
  const [revision,reload]=useState(0);
  const [stack,setStack]=useState<MemoryKey[]>(()=>initialLink&&initialLink.kind!=="draft"?[initialLink]:[]);
  const [editing,edit]=useState<Editing>();
  const [problem,setProblem]=useState<EditorError>();
  const [feedback,notify]=useState<{message:string;alert?:boolean}>();
  const [busy,setBusy]=useState(false);
  const [status,setStatus]=useState(initial);
  const [backups,setBackups]=useState<Backups>();
  const [failure,setFailure]=useState("");
  const [receipts,saveReceipts]=useState<Map<string,MemoryReceipt>>(()=>new Map());
  const [direct,setDirect]=useState("");
  const area=useRef<HTMLDivElement>(null);
  const detailEl=useRef<HTMLElement>(null);
  const feedbackEl=useRef<HTMLParagraphElement>(null);
  const last=useRef<{element:HTMLElement;top:number}>();
  const disposed=useRef(false);
  const writing=useRef(false);
  const attempt=useRef<{payload:string;token:string}>();
  const selected=stack.at(-1);
  const ctx={character,sessionId,revision,revoke,access};
  const list=useMemoryList(ctx,query,cursors,tab!=="manage");
  const record=useMemoryRecord({...ctx,revision:revision+detailRevision},selected);
  const detail=record?.data, page=list?.data;
  const primaryId=page?.primary_session_id??status.primary_session_id;
  const primary={
    character,id:primaryId,branch:page?.primary_branch_id??status.primary_branch_id,
    title:sessions.find(session=>session.character_id===character&&session.id===primaryId)?.title||"",
    enabled:(page?.primary_memory_enabled??status.primary_memory_enabled)!==false,
  };
  const outside=!!primaryId&&primaryId!==sessionId;
  const local=access==="local";
  const reminders=tab==="promises";
  const canNotify=!!config.live_voice_settings?.proactive_enabled&&primary.enabled;
  const receipt=selected?receipts.get(keyOf(selected)):undefined;
  const stale=!!(page&&detail&&page.revision!==detail.revision);
  useEffect(()=>{
    // A concurrent write can invalidate the receipt before the detail arrives.
    if(stale&&patchedRevision.current&&page?.revision===patchedRevision.current&&!list.loading){
      patchedRevision.current=undefined;
      reload(n=>n+1);
    }
  },[stale,page?.revision,list.loading]);
  useLayoutEffect(()=>{
    if(initialLink){setTab("all"); setQuery(empty);}
  },[]);
  const mounted=()=>{
    const current=captureCharacterContext(sessionId);
    return ()=>!disposed.current&&current();
  };
  useLayoutEffect(()=>()=>{disposed.current=true;},[]);

  useEffect(()=>{
    if(tab!=="manage")return;
    const controller=new AbortController();
    const scope={character,signal:controller.signal};
    const current=mounted();
    setFailure("");setBackups(undefined);
    void Promise.all([memory.status(scope),local?memory.backups(scope):{backups:[]}]).then(([info,snapshots])=>{
      if(current()&&!controller.signal.aborted){setStatus(info);setBackups(snapshots);}
    }).catch(reason=>{
      if(!current()||controller.signal.aborted)return;
      if([401,403].includes(reason?.status))revoke();
      setFailure(errorText(reason,"未能读取管理信息。"));
    });
    return ()=>controller.abort();
  },[tab,revision,local]);
  useEffect(()=>{
    if(!reminders||selected||editing)return;
    const timer=window.setInterval(()=>{if(!document.hidden&&!writing.current)reload(n=>n+1);},30000);
    return ()=>clearInterval(timer);
  },[reminders,selected,editing]);

  // Resolve the deep link only once a server-issued snapshot is available.
  useEffect(()=>{
    if(!page||list.loading||!initialLink)return;
    if(initialLink.kind==="draft"&&canEdit){
      if(outside||!primaryId)notify({alert:true,message:"主陪伴对话已经变化，请从原消息重新打开。"});
      else edit({action:"create",creating:"live",version:page.revision,text:initialLink.text,
        message_id:initialLink.message_id,swipe_id:initialLink.swipe_id});
    }
    setLink(null);
  },[page,initialLink,canEdit]);

  function action(item:MemoryEntry,op:MemoryAction,history?:Details["history"][number]){
    if(!canEdit||busy||stale||!item.actions.includes(op)||(["delete","reset"].includes(op)&&!local))return;
    notify(undefined);setProblem(undefined);
    const fields={item,action:op,version:item.version,history_id:history?.id,historyText:history?.text};
    if(["favorite","unfavorite","lock","enable","reject","confirm"].includes(op)){
      void save({...entryKey(item),action:op,version:item.version});
    } else edit(fields);
  }
  useEffect(()=>{
    if(!page||!detail||!direct||!canEdit||direct!==keyOf(detail.item))return;
    setDirect("");
    if(editable(detail.item))action(detail.item,detail.item.actions.includes("correct")?"correct":"edit");
  },[page,detail,direct,canEdit]);

  function refresh(){
    pageTo([]);reload(n=>n+1);
  }
  function choose(next:Page){
    if(busy||tab===next)return;
    setTab(next);setDirect("");notify(undefined);setStack([]);setLink(null);
    setQuery(next==="promises"?{...empty,kind:"promise"}:empty);refresh();
  }
  function filter(patch:MemoryQuery){
    if(busy)return;
    setQuery(old=>({...old,...patch}));pageTo([]);notify(undefined);
    setDirect("");setStack([]);setLink(null);
  }
  function turnPage(next:string[]){
    pageTo(next);setStack([]);setDirect("");notify(undefined);
    area.current?.scrollIntoView({block:"nearest"});
  }
  function select(row:MemoryEntry,modify=false,drill=false){
    if(busy||list.loading)return;
    if(!selected&&document.activeElement instanceof HTMLElement){
      last.current={element:document.activeElement,top:area.current?.closest("#settings-panel")?.scrollTop||0};
    }
    setStack(drill?[...stack,entryKey(row)]:[entryKey(row)]);notify(undefined);
    setDirect(modify?keyOf(row):"");
  }
  function showList(){
    setDirect("");setStack([]);notify(undefined);
    requestAnimationFrame(()=>{
      const pane=area.current?.closest("#settings-panel");
      if(pane&&last.current)pane.scrollTop=last.current.top;
      const button=last.current?.element;
      (button?.isConnected?button:area.current?.querySelector<HTMLInputElement>('[type="search"]'))?.focus({preventScroll:true});
      last.current=undefined;
    });
  }
  useLayoutEffect(()=>{
    if(!selected)return;
    const target=detailEl.current;
    target?.focus({preventScroll:true});
    if(target){
      target.scrollTop=0;
      target.scrollIntoView({block:"nearest"});
    }
  },[selected&&keyOf(selected),revision]);
  useLayoutEffect(()=>{if(feedback)feedbackEl.current?.scrollIntoView({block:"nearest"});},[feedback]);

  function add(){
    if(!page||busy||list.loading||!canEdit)return;
    notify(undefined);setProblem(undefined);
    if(document.activeElement instanceof HTMLElement)last.current={element:document.activeElement,top:area.current?.closest("#settings-panel")?.scrollTop||0};
    edit({action:"create",creating:reminders?"promise":"live",version:page.revision});
  }
  async function save(body:MemoryEdit) {
    const current=mounted();
    if(!canEdit||writing.current||!current())return;
    writing.current=true;setBusy(true);setProblem(undefined);notify(undefined);
    const payload=JSON.stringify(body);
    if(attempt.current?.payload!==payload)attempt.current={payload,token:memoryRequestId()};
    try{
      const result=await api.change(character,{...body,request_id:attempt.current.token});
      if(!current())return;
      attempt.current=undefined;edit(undefined);
      const row=result.item;
      if(row){
        const key=keyOf(row);
        saveReceipts(prev=>new Map([...prev,...[[key,result] as const]].slice(-12)));
        setStack(old=>[...old.slice(0,-1),entryKey(row)]);
      }else{
        setStack([]);saveReceipts(new Map());notify({message:result.message});
      }
      if (["edit","correct","restore","evolve"].includes(body.action) && list.patch(result)) {
        patchedRevision.current=result.revision;
        refreshDetail(n=>n+1);
      } else refresh();
    }catch(reason){
      if(!current())return;
      const code=(reason as {status?:number}).status;
      if(code===401||code===403){revoke();return;}
      const message=errorText(reason,"没有收到保存结果。请核对列表，可在这里原样重试。");
      if(!editing){notify({alert:true,message});return;}
      if(code===409){
        try{
          const fresh=await api.list(character,{limit:1});
          if(!current())return;
          if(fresh.primary_session_id!==primary.id||fresh.primary_branch_id!==primary.branch){
            setProblem({message:"主线已变化，请关闭草稿后重新打开记忆。",blocked:true});
            return;
          }
          if(body.id){
            const latest=await api.detail(character,body);
            if(current())setProblem({message,latest:latest.item.version!==body.version?latest.item:undefined});
          }else{
            setProblem({message,revision:fresh.revision!==body.version?fresh.revision:undefined});
          }
          return;
        }catch(e){
          if(current()&&[401,403].includes((e as {status:number}).status)){revoke();return;}
          // Keep the draft if the latest version cannot be loaded.
        }
      }
      if(current())setProblem({message});
    }finally{
      writing.current=false;
      if(current())setBusy(false);
    }
  }

  async function run(work:()=>Promise<unknown>,success:string,done?:()=>void){
    const current=mounted();
    if(writing.current||!canEdit||!current())return;
    writing.current=true;setBusy(true);notify(undefined);
    try{
      const result=await work() as {detail?:string}|undefined;
      if(!current())return;
      done?.();notify({message:result?.detail||success});refresh();
      saveReceipts(new Map());
    }catch(reason){
      if(!current())return;
      if([401,403].includes((reason as {status:number}).status))revoke();
      notify({message:errorText(reason,"未能确认保存结果，请核对设置。"),alert:true});
    }finally{
      writing.current=false;
      if(current())setBusy(false);
    }
  }
  const common={character,canEdit,busy,run,feedback:null,config,updateCfg,status};
  return <div class={"living-memory memory-library"+(selected?" ml-selected":"")} ref={area}>
    <div class="ml-scope ml-row">
      <b>{characterDisplayName.value}</b>
      {!primaryId?<button onClick={()=>choose("manage")}>选择主陪伴对话</button>:
        <span>管理主陪伴{primary.title?"「"+primary.title+"」":"对话"}</span>}
      {config.memory_settings?.seed_memory_enabled===false&&<small>自带记忆已关闭</small>}
      {!canEdit&&<small>{accessError?"未确认设备权限，当前只读":"只读"}</small>}
    </div>
    {outside&&<div class="ml-row ml-hint">
      <small>当前对话不使用主线个人记忆。这里的修改将影响主陪伴对话。</small>
      <button onClick={async()=>{if(await onSelectSession(primaryId)===false)flashStatus("未能打开主陪伴对话，请重试。");}}>回到主陪伴对话</button>
    </div>}
    {primaryId&&!primary.enabled&&<small>主线预设已关闭对话历史或长期记忆。档案暂不参与主线回复或主动提醒。</small>}
    {status.pending_retry_count>=3&&tab!=="manage"&&<div class="ml-row">
      <small>最近聊天尚未整理，原始记录已保留。</small><button onClick={()=>choose("manage")}>查看整理状态</button>
    </div>}
    <div class="ml-tabs ml-row" role="tablist" aria-label="记忆管理">
      {pages.map((id,index)=><button key={id} type="button" role="tab" id={"memory-tab-"+id}
        aria-controls="memory-detail" aria-selected={tab===id} tabIndex={tab===id?0:-1} disabled={busy}
        onClick={()=>choose(id)} onKeyDown={e=>{
          const next=e.key==="Home"?pages[0]:e.key==="End"?pages.at(-1):e.key==="ArrowRight"?pages[(index+1)%pages.length]:
            e.key==="ArrowLeft"?pages[(index+pages.length-1)%pages.length]:null;
          if(next){e.preventDefault();choose(next);document.getElementById("memory-tab-"+next)?.focus();}
        }}>{tabs[id]}</button>)}
    </div>
    <div role="tabpanel" id="memory-detail" aria-labelledby={"memory-tab-"+tab}>
      {feedback&&<p ref={feedbackEl} role={feedback.alert?"alert":"status"}>{feedback.message}
        {feedback.alert&&<button onClick={refresh}>重新读取</button>}</p>}
      {tab==="manage"?
        failure?<p role="alert">{failure} <button onClick={refresh}>重新读取</button></p>:
        backups?<MaintenancePanel {...common} local={local} {...backups} sessions={sessions} reloadSession={reloadSession}/>:
        <p role="status">正在读取管理信息…</p>:<>
          {reminders&&!selected&&<RemindersPanel {...common} promises={[]} settingsOnly/>}
          {list.loading&&page&&<small role="status">正在更新搜索结果…</small>}
          <div class="ml-content">
            <MemoryCatalog reminders={reminders} page={page} query={query} canEdit={canEdit} canNotify={canNotify} busy={busy}
              active={selected?keyOf(selected):""} showDetail={!!selected} change={filter} add={add} open={select}
              error={list?.error||""} first={refresh}
              back={!list.loading&&cursors.length?()=>turnPage(cursors.slice(0,-1)):undefined}
              next={!list.loading&&page?.next_cursor?()=>turnPage([...cursors,page.next_cursor]):undefined}/>
            {selected&&<section ref={detailEl} tabIndex={-1} class="ml-detail ml-stack" aria-label="记忆详情">
              <div class="ml-row ml-between">
                <button class="ghost-btn" onClick={showList} disabled={busy}>返回列表</button>
                {stack.length>1&&<button class="ghost-btn" disabled={busy} onClick={()=>{setStack(stack.slice(0,-1));notify(undefined);}}>返回上一条</button>}
              </div>
              {record?.error||stale?<p role="alert">{record?.error||"记忆库已变化，请刷新后再查看。"} <button onClick={refresh}>重新读取</button></p>:
                detail?<MemoryDetail key={keyOf(selected)} detail={detail} primary={primary} canEdit={canEdit} canDelete={local}
                  onOpenSource={onOpenSource} primaryOpen={!!primaryId&&!outside}
                  busy={busy} receipt={receipt} canNotify={canNotify} open={row=>select(row,false,true)} perform={action}
                  undo={()=>{if(receipt?.undo_id&&receipt.item)void save({...entryKey(receipt.item),action:"restore",
                    version:receipt.item.version,history_id:receipt.undo_id});}}/>:<p role="status">正在读取详情…</p>}
            </section>}
          </div>
        </>}
    </div>
    {editing&&canEdit&&<LibraryEditor editing={editing} busy={busy} error={problem} canNotify={canNotify}
      primary={!!primaryId} close={()=>{edit(undefined);setProblem(undefined);}} submit={body=>void save(body)}/>}
  </div>;
}
