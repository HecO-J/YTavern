import {useEffect,useRef,useState} from "preact/hooks";
import {requestJson} from "../../services/apiHttp";
import type {ContextPreview} from "../../types/context";
import type {MemoryAction,MemoryEntry,MemoryDetail as Details,MemoryReceipt} from "../../types/memoryLibrary";
import {retrievalReasons} from "../PromptMemoryDiagnostics";
import {memoryOrigin} from "../ChatMemoryDialog";
import {UiIcon} from "../UiIcon";
import {displayTime} from "./MemoryMaintenance";
import type {MemoryTabProps} from "./LivingMemoryTab";
import {changes,editable,editLabel,errorText,entryName,keyOf,labelOf,labels,scopes,sources,usage} from "./memoryPresentation";

export interface MemoryPrimary {character:string;id:string;branch:string;title:string;enabled:boolean;}
interface Props {
  detail:Details;
  onOpenSource:MemoryTabProps["onOpenSource"];
  primaryOpen:boolean;
  primary:MemoryPrimary;
  canEdit:boolean;
  canDelete:boolean;
  busy:boolean;
  canNotify:boolean;
  receipt?:MemoryReceipt;
  open:(item:MemoryEntry)=>void;
  perform:(item:MemoryEntry,action:MemoryAction,history?:Details["history"][number])=>void;
  undo:()=>void;
}
function Preview({item,primary,question}:{item:MemoryEntry;primary:MemoryPrimary;question?:string}) {
  const [shown,setShown]=useState(false);
  const [text,setText]=useState("");
  const [result,setResult]=useState<ContextPreview>();
  const [error,setError]=useState("");
  const [busy,setBusy]=useState(false);
  const job=useRef<AbortController>();
  const report=useRef<HTMLDivElement>(null);
  useEffect(()=>()=>job.current?.abort(),[]);
  useEffect(()=>{if(result||error)report.current?.scrollIntoView({block:"nearest"});},[result,error]);
  if (!primary.enabled || !primary.branch || !primary.id || !primary.title)
    return <small>{primary.id && !primary.enabled?"主陪伴对话已关闭记忆。":"请先打开主陪伴对话，再试算这条记忆。"}</small>;
  async function inspect(prompt=text){
    if(busy||!prompt.trim())return;
    setBusy(true);setError("");setResult(undefined);
    const controller=new AbortController();
    job.current=controller;
    try {
      // Deliberately never read the current composer's prompt, persona or attachments.
      const data=await requestJson<ContextPreview>("/api/chat/inspect",{
        method:"POST",signal:controller.signal,cache:"no-store",headers:{"Content-Type":"application/json"},
        body:JSON.stringify({character_id:primary.character,session_id:primary.id,branch_id:primary.branch,
          draft_text:prompt.trim(),attachments:[],context_draft:{}}),
      });
      if(controller.signal.aborted)return;
      if(data.workbench?.redacted){
        setError("当前设备只能查看试算统计，无法核对单条记忆。");
        return;
      }
      if(data.workbench?.character_id!==primary.character||data.workbench.branch_id!==primary.branch)
        { setError("无法确认主陪伴对话，请切回主线再试。"); return; }
      setResult(data);
    } catch (reason) {
      if (controller.signal.aborted) return;
      const status = (reason as {status?:number})?.status;
      setError(errorText(reason, status === 429 ? "试算过于频繁，请稍后再试。" :
        status && status >= 500 ? "试算服务暂时不可用，请稍后再试。" : "试算失败，请检查连接后再试。"));
    } finally {if(!controller.signal.aborted)setBusy(false);}
  }
  const match=(row:{source_type:string;id:string})=>row.source_type===item.kind&&item.id===row.id;
  const selected=result?.retrieval?.selected||[];
  const reason=result?.retrieval?.blocked?.find(match)?.reason||result?.retrieval?.skip_reason;
  const other=selected.filter(m=>!match(m));
  const found=result?.messages?.some(m=>m.role!=="user"&&m.content?.includes(item.text));
  const note=item.kind==="live"||item.kind==="seed" ?
    selected.some(match)?"本次试算已选中这条记忆。":"本次试算未选中这条记忆。"+(reason&&retrievalReasons[reason]||""):
    found?"试算内容中有相同文字，也可能来自其他记录。":"试算中没有匹配到完整原文，可能被缩短或未带入。";
  return <div class="ml-verify">
    {question&&<button type="button" disabled={busy} onClick={()=>{
      setShown(true);setText(question);void inspect(question);
    }}>用这次问题再试算</button>}
    <button aria-expanded={shown} onClick={()=>setShown(v=>!v)}><UiIcon name="play"/>在「{primary.title}」中试算</button>
    {shown&&<form class="ml-stack" onSubmit={e=>{e.preventDefault();void inspect();}}>
      <small>只试算下面这句话。跳过插件，不会发送消息，也不会读取聊天输入框。</small>
      <label class="field-label">试算提问<textarea value={text} rows={2} maxLength={2000} disabled={busy}
        onInput={e=>{setResult(undefined);setText(e.currentTarget.value);}}/></label>
      <button disabled={busy||!text.trim()}>{busy?"正在试算…":"离线试算"}</button>
      {result&&<div role="status" ref={report}>
        <p>{note}</p>
        {other.length>0&&<small>其他入选记忆</small>}
        {other.map(m=><p key={m.source_type+m.id}>{m.text_full}</p>)}
        <small>试算只能核对这次组装的内容，回复是否采用由模型决定。</small>
      </div>}
      {error&&<div role="alert" ref={report}>{error}</div>}
    </form>}
  </div>;
}

export function MemoryDetail({detail,primary,canEdit,canDelete,busy,canNotify,receipt,open,perform,undo,onOpenSource,primaryOpen}:Props) {
  const m=detail.item;
  const actions=canEdit?m.actions:[];
  const can=(a:MemoryAction)=>actions.includes(a);
  const actionButton=(action:MemoryAction)=>can(action)&&<button key={action} type="button"
    disabled={busy} class={action==="delete"?"danger-btn":action==="accept"?"primary-btn":""}
    onClick={()=>perform(m,action)}>
    {action==="favorite"&&<UiIcon name="bookmark"/>}{labelOf(m,action)}
  </button>;
  const same=receipt?.item?.version===m.version;
  const origin=memoryOrigin(primary.character);
  const matching=origin?.available && primaryOpen && origin.session===primary.id && origin.branch===primary.branch;
  const related=new Map([...(same?receipt.related:[]),...detail.related].map(row=>[keyOf(row),row]));
  related.delete(keyOf(m));
  const isDraft=m.kind==="suggestion";
  const isWorking=m.kind==="summary"&&m.id!=="recent_summary";
  return <div class="ml-stack ml-body">
    {same&&<div class="ml-result" role="status">
      <p>{receipt.message}</p>
      {receipt.undo_id&&canEdit&&<button disabled={busy} onClick={undo}>撤销本条修改</button>}
    </div>}
    {origin && (matching ? <div class="ml-row">
      <button disabled={busy} onClick={()=>origin.back(()=>onOpenSource("chat"))}>返回原对话</button>
      <small>{origin.question?"可用这条回复前的提问试算，不会重新发送。":"无法核对当时的提问，可手动输入试算。"}</small>
    </div> : <small>原消息或分支已变化，无法准确返回。已归档、删除或切换的分支不能在这里定位。</small>)}
    {matching && canEdit && !isDraft && !isWorking &&
      <Preview key={m.version} item={m} primary={primary} question={origin.question}/>}
    <div class="ml-row ml-between">
      <span class="ml-tag">{entryName(m)}</span>
      {canEdit&&actionButton(m.favorite?"unfavorite":"favorite")}
    </div>
    <p class="ml-quote">{m.text}</p>
    <small>{usage(m,canNotify)}{m.locked?"，已保护":""}</small>
    {(m.event_date||m.event_year)&&<small>事件日期　{m.event_date||m.event_year+" 年"}</small>}
    {m.kind==="promise"&&<>
      <small>提醒时间　{displayTime(m.trigger_at)}</small>
      {m.expires_at&&<small>到期时间　{displayTime(m.expires_at)}</small>}
      {!canNotify&&m.state==="current"&&<small>可在「约定与提醒」中检查主动提醒设置。</small>}
    </>}
    {m.kind==="glow"&&m.expires_at&&<small>到期时间　{displayTime(m.expires_at)}</small>}
    {isWorking&&<small>后台整理使用的阶段性底稿，与「最近小结」可能覆盖不同的对话进度。{m.state==="disabled"&&"请核对后修改，或点「恢复使用」继续整理。"}</small>}
    {m.original&&<details open={!!m.conflict}>
      <summary>{m.conflict?"原版有变化，查看我的旧版本":"查看原版"}</summary><p>{m.original}</p>
      {m.conflict&&<small>请对照新版重新修改。旧修改不会直接套用到不同的原文。</small>}
    </details>}
    {isDraft&&<small>确认前，系统不会把这条建议当作新的事实。请对照以下相关记录。</small>}
    {canEdit&&<div class="ml-row">
      {editable(m)&&<button type="button" class="primary-btn" disabled={busy} onClick={()=>perform(m,can("correct")?"correct":"edit")}><UiIcon name="edit"/>{editLabel(m)}</button>}
      {actionButton("confirm")}{actionButton("complete")}
      {actionButton("accept")}{actionButton("reject")}{isDraft&&actionButton("evolve")}
      {actionButton("enable")}{actionButton("disable")}
    </div>}
    {canEdit&&(can("lock")||can("unlock")||can("promote")||can("reset")||canDelete&&can("delete"))&&
      <div class="ml-row ml-secondary">
        {actionButton(m.locked?"unlock":"lock")}{actionButton("promote")}{actionButton("reset")}{canDelete&&actionButton("delete")}
      </div>}
    {canEdit&&related.size>0&&<section class="ml-related">
      <h4>逐条检查（{related.size}）</h4>
      <small>这些记录可能有关，请分别核对。不会连带修改原话或其他记录。</small>
      {Array.from(related.values(),r=><button key={keyOf(r)} disabled={busy} onClick={()=>open(r)}>
        <small>{entryName(r)}{r.state==="disabled"?"　已停用":""}</small><span>{r.text}</span>
      </button>)}
    </section>}
    {canEdit&&same&&!related.size&&<small>本次未找到直接相关的其他记录。近期原话、角色设定等仍可能影响回复。</small>}
    <section>
      <h4>从哪里来</h4>
      <small>{sources[m.source]||"来源不详"}{m.scope!=="unknown"?"，"+scopes[m.scope]:""}{m.updated_at?"。更新于 "+displayTime(m.updated_at):""}</small>
      {m.created_at&&<small>记下时间　{displayTime(m.created_at)}</small>}
      {m.cue_tags?.length?<p><small>线索词　{m.cue_tags.join("、")}</small></p>:null}
      {canEdit&&detail.evidence.map((e,i)=><div class="ml-excerpt" key={i}>
        <small>{e.date}　{e.role==="user"?"我":"角色"}的原话</small><p>{e.text}</p>
      </div>)}
      {canEdit&&detail.evidence.length>0&&<small>这些摘录没有消息编号，无法定位到具体楼层。{origin&&"返回原对话会回到你打开记忆时的消息。"}</small>}
      {canEdit&&!detail.evidence.length&&m.source==="auto"&&<p><small>当前主线没有可核对的原话。</small></p>}
      {canEdit&&m.source==="manual"&&!detail.evidence.length&&<p><small>手动写入或修正的内容，不沿用旧说法的证据。</small></p>}
    </section>
    {canEdit&&detail.history.length>0&&<details>
      <summary>修改历史（{detail.history.length}）</summary>
      <small>下列内容是修改前的版本，保留近 90 天内最近 10 条。</small>
      {detail.history.map(h=><div key={h.id} class="ml-excerpt">
        <small>{displayTime(h.created_at)}　{changes[h.action]||labels[h.action as MemoryAction]||"更新"}</small>
        <p>{h.text}</p>
        {h.restorable&&can("restore")&&<button disabled={busy} onClick={()=>perform(m,"restore",h)}>恢复此版本</button>}
      </div>)}
    </details>}
    {!matching&&canEdit&&!isDraft&&!isWorking&&<Preview key={m.version} item={m} primary={primary}/>}
    {canEdit&&<details>
      <summary>还有哪些内容会影响回复？</summary>
      <p><small>近期原话、角色设定和你的人设独立保存。修改这条记忆不会同时改动它们。</small></p>
      <div class="ml-row ml-secondary">
        {primaryOpen&&<button disabled={busy} onClick={()=>onOpenSource("chat")}>返回主线查看原话</button>}
        <button disabled={busy} onClick={()=>onOpenSource("card")}>角色档案</button>
        <button disabled={busy} onClick={()=>onOpenSource("world_info")}>世界设定</button>
        <button disabled={busy} onClick={()=>onOpenSource("persona")}>我的人设</button>
      </div>
    </details>}
  </div>;
}
