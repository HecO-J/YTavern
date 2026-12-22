import {useLayoutEffect,useRef,useState} from "preact/hooks";
import type {MemoryEntry,MemoryAction,MemoryEdit,MemoryScope} from "../../types/memoryLibrary";
import {categories} from "./MemoryEditors";
import {withLocalOffset} from "./MemoryMaintenance";
import {entryName,labelOf,scopes,slotNames} from "./memoryPresentation";
import {UiIcon} from "../UiIcon";

export type Editing = {item?:MemoryEntry; action:MemoryAction; history_id?:string; historyText?:string;
  creating?:"live"|"slot"|"promise"; text?:string; message_id?:string; swipe_id?:string; version:string};
export type EditorError = {message:string; latest?:MemoryEntry; revision?:string; blocked?:boolean};
interface Props {
  editing:Editing; busy:boolean; error?:EditorError; close:()=>void; submit:(body:MemoryEdit)=>void;
  primary:boolean; canNotify:boolean;
}

function localInput(iso:string|undefined){
  if(!iso) return "";
  const d=new Date(iso);
  if(!Number.isFinite(d.getTime()))return "";
  return new Date(d.getTime()-d.getTimezoneOffset()*60_000).toISOString().slice(0,16);
}

function note(row:MemoryEntry,action:MemoryAction){
  switch(action){
    case "delete": return "这会从当前角色的记忆库删除本条、它的修改历史和防重复标记，无法撤销。原聊天、相关记录、已有备份和已发出的请求将保留。以后仍可能从原话重新记起。想让旧来源不再生成这条记忆，请改用停用。";
    case "disable":
      if(row.kind==="promise")return "将停止使用这条约定，并取消尚未发送的提醒，已发出的提醒不会被撤回。";
      if(row.kind==="seed")return "本角色所有对话将停用此条自带记忆，包括临时对话。不会改动角色包。";
      return "这条记忆会退出聊天，但不会删除原话、小结或其他相关记录。可在「已停用」中恢复。";
    case "restore": return "将此版本作为当前内容，保留修改记录，不改动原聊天或其他记忆。";
    case "reset": return "将永久清除这条记忆的个人版本与修改历史，无法撤销。原版可能重新进入聊天。角色包、收藏和停用状态保持原样。";
    case "promote": return "主线会优先使用核心档案。仍受对话设置和容量限制。";
    case "complete": return "约定将标为已完成，不再发送后续提醒。";
    case "accept": return "将这条建议用于当前记忆，之前的错误说法将不再作为历史事实。";
    case "evolve": return "记录新的情况，并保留真实的过去。";
    case "unlock": return "后台整理将可以再次更新这条记忆。";
    default: return "";
  }
}
export function LibraryEditor({editing,busy,error,close,submit,primary,canNotify}:Props) {
  const {item,creating}=editing;
  const [kind,setKind]=useState(item?.kind||creating||"live");
  const [action,setAction]=useState(editing.action);
  const [text,setText]=useState(item?.text||editing.text||"");
  const [scope,setScope]=useState<MemoryScope>(item?.scope||"user");
  const [originalDate,changeDate]=useState(item?.event_date?.slice(0,10)||"");
  const [effectiveDate,changeEffectiveDate]=useState("");
  const event=action==="evolve"?effectiveDate:originalDate;
  const [slot,setSlot]=useState(item?.slot_type||"hard_fact");
  const [type,setType]=useState(item?.promise_type||"scheduled_event");
  const [trigger,setTrigger]=useState(localInput(item?.trigger_at));
  const [expires,setExpires]=useState(localInput(item?.expires_at));
  const [tags,setTags]=useState(item?.cue_tags?.join("，")||"");
  const [category,setCategory]=useState(item?.category||"background_fact");
  const [locked,setLocked]=useState(true);
  const [confidence,setConfidence]=useState(item?.confidence||"confirmed");
  const [importance,setImportance]=useState(item?.importance||3);
  const [topic,setTopic]=useState(item?.topic_cluster||"");
  const [durability,setDurability]=useState(item?.durability||"durable_trait");
  const [embed,setEmbed]=useState(item?.embed_text||"");
  const [discard,setDiscard]=useState(false);
  const [dirty,setDirty]=useState(false);
  const [override,setOverride]=useState("");
  const ref=useRef<HTMLDialogElement>(null),input=useRef<HTMLTextAreaElement>(null),alert=useRef<HTMLDivElement>(null);
  const isForm=["create","edit","correct"].includes(editing.action);
  const isLive=kind==="live", isSlot=kind==="slot", isReminder=kind==="promise";
  const title=creating?creating==="promise"?"添加约定":"记一件事":isForm?"修改记忆":labelOf(item!,action);
  const dateError=isReminder&&isForm&&(!primary?"请先在「管理与备份」选择主陪伴对话。":
    trigger&&trigger!==localInput(item?.trigger_at)&&Date.parse(trigger)<=Date.now()?"请选择将来的提醒时间。":
    expires&&trigger&&Date.parse(expires)<=Date.parse(trigger)?"到期时间需晚于提醒时间。":"");
  const correctedText=text.trim()!==item?.text;
  const suggestedTags=tags.split(/[,，]/).map(t=>t.trim()).filter(Boolean);
  const tagsInvalid=isLive&&(suggestedTags.length>32||suggestedTags.some(t=>Array.from(t).length>100));
  const conflictVersion=error?.latest?.version||error?.revision;
  const requestClose=()=>{if (!busy) dirty&&!discard?setDiscard(true):close();};
  useLayoutEffect(()=>{
    const d=ref.current!;
    d.showModal();
    input.current?.focus();
    return ()=>d.close();
  },[]);
  useLayoutEffect(()=>{if (error||discard)alert.current?.scrollIntoView({block:"nearest"});},[error,discard]);

  function save(){
    const body:MemoryEdit={kind,id:item?.id||"",version:override||editing.version,action};
    if(editing.history_id)body.history_id=editing.history_id;
    if(isForm){
      body.text=text.trim();
      if(isLive||isSlot)body.locked=locked;
      if(isSlot)body.slot_type=slot;
      if(isLive){
        if(scope!=="unknown")body.scope=scope;
        if(event||action!=="evolve"&&item?.event_date)body.event_date=event;
        body.category=category;
        if(!item||tags!==(item.cue_tags||[]).join("，"))body.cue_tags=suggestedTags;
        if(topic.trim()&&topic!==item?.topic_cluster)body.topic_cluster=topic.trim();
        if(embed.trim()&&embed!==item?.embed_text)body.embed_text=embed.trim();
        if(item?.importance!==importance)body.importance=importance;
        if(item?.durability!==durability)body.durability=durability;
        if(item?.confidence!==confidence)body.confidence=confidence;
        if(!item && editing.text===body.text && editing.message_id && editing.swipe_id){
          body.message_id=editing.message_id;body.swipe_id=editing.swipe_id;
        }
      }
      if(isReminder){
        body.promise_type=type;
        body.trigger_at=trigger===localInput(item?.trigger_at)&&item?.trigger_at?item.trigger_at:withLocalOffset(trigger);
        if(expires!==localInput(item?.expires_at))body.expires_at=expires?withLocalOffset(expires):"";
      }
    }
    submit(body);
  }
  const confirm=!!conflictVersion && override!==conflictVersion;
  return <dialog ref={ref} aria-label={title} class="modal-dialog ml-editor"
    onCancel={e=>{if(e.target===ref.current){e.preventDefault();if(discard)setDiscard(false);else requestClose();}}}>
    <form onInput={()=>setDirty(true)} onSubmit={e=>{e.preventDefault();if(!busy&&!discard&&!error?.blocked&&!confirm&&!dateError&&!tagsInvalid)save();}}>
      <header class="ml-row ml-between"><h3>{title}</h3>
        <button type="button" class="ghost-btn" aria-label="关闭编辑" disabled={busy} onClick={requestClose}><UiIcon name="close"/></button>
      </header>
      <div class="ml-fields scroller">
        {!isForm&&item && <>
          <p>{note(item,action)}</p>
          <small>{editing.history_id?"将恢复为":entryName(item)}</small>
          <blockquote>{editing.historyText||item.text}</blockquote>
        </>}
        {isForm&&<>
          {creating==="live"&&<label class="field-label">记到哪里
            <select value={kind} onChange={e=>setKind(e.currentTarget.value as typeof kind)}>
              <option value="live">日常记忆，聊到相关话题时使用</option><option value="slot">核心档案，优先带入主线</option>
            </select>
          </label>}
          {item?.actions.includes("evolve")&&item.actions.includes("correct")&&<fieldset class="ml-choice">
            <legend>为什么要修改？</legend>
            {(["correct","evolve"] as const).map(a=><label key={a}>
              <input type="radio" name="edit-reason" value={a} checked={action===a} onChange={()=>setAction(a)}/>
              <span>{a==="correct"?"原来记错了":"后来情况变了"}</span>
              <small>{a==="correct"?"旧说法不再参与记忆调用":"保留当时的真实情况"}</small>
            </label>)}
          </fieldset>}
          <label class="field-label">记忆内容
            <textarea ref={input} rows={4} value={text} required maxLength={kind==="glow"?100:kind==="summary"?500:2000} placeholder="写下一件希望记住的事" onInput={e=>setText(e.currentTarget.value)}/>
          </label>
          {editing.text&&<small>{!isLive?"档案由你手动确认，不会附上原话。":editing.text===text.trim()?"这段文字来自当前对话，保存后成为长期记忆。":"你修改了原文，这条会标记为手写。"}</small>}
          {item?.kind==="seed" && <p class="ml-hint">这个版本只用于允许个人记忆的主线。角色包保持原样，其他对话仍按原设置使用原版。</p>}
          {(kind==="glow"||kind==="summary") && <p class="ml-hint">最多 {kind==="glow"?100:500} 字，会随对话更新。长期有效的事实可以单独记到核心档案。
            {item?.state==="disabled"&&"此条已停用，保存后会恢复使用。"}
            {kind==="summary"&&"请核对保存后的相关底稿。停用的底稿需要检查内容后单独恢复。"}
          </p>}
          {isSlot&&<label class="field-label">档案类型<select value={slot} onChange={e=>setSlot(e.currentTarget.value)}>
            {Object.entries(slotNames).map(([k,v])=><option key={k} value={k}>{v}</option>)}
          </select></label>}
          {isLive&&<>
            <div class="ml-form-grid">
              <label class="field-label">关于谁<select value={scope} onChange={e=>setScope(e.currentTarget.value as MemoryScope)}>
                {Object.entries(scopes).filter(([k])=>k!=="unknown"||item?.scope==="unknown").map(([k,v])=><option value={k} key={k}>{v}</option>)}
              </select></label>
              <label class="field-label">{action==="evolve"?"生效日期（选填）":"事件日期（选填）"}
                <input type="date" value={event} onInput={e=>(action==="evolve"?changeEffectiveDate:changeDate)(e.currentTarget.value)}/>
              </label>
            </div>
            <details><summary>类别与检索设置</summary>
              <div class="ml-form-grid">
                <label class="field-label">类别<select value={category} onChange={e=>setCategory(e.currentTarget.value)}>
                  {Object.entries(categories).map(([k,v])=><option value={k} key={k}>{v}</option>)}
                </select></label>
                <label class="field-label">重要程度<select value={importance} onChange={e=>setImportance(Number(e.currentTarget.value))}>
                  {[1,2,3,4,5].map(n=><option key={n} value={n}>{n}</option>)}
                </select></label>
                <label class="field-label">有效性<select value={durability} onChange={e=>setDurability(e.currentTarget.value)}>
                  <option value="durable_trait">长期特征</option><option value="temporary_state">临时状态</option>
                  <option value="milestone_event">重要事件</option>
                </select></label>
                <label class="field-label">确认程度<select value={confidence} onChange={e=>setConfidence(e.currentTarget.value)}>
                  <option value="confirmed">已确认</option><option value="low_confidence">待确认</option>
                </select></label>
                <label class="field-label">话题<input maxLength={100} value={topic} onInput={e=>setTopic(e.currentTarget.value)}/></label>
                <label class="field-label">线索词（逗号隔开）<input value={tags} onInput={e=>setTags(e.currentTarget.value)}/></label>
              </div>
              <label class="field-label">检索用语<textarea rows={2} value={embed} maxLength={2000} onInput={e=>setEmbed(e.currentTarget.value)}/></label>
              {item&&correctedText&&<small>改写正文后，未手动更改的检索用语将按新内容更新。</small>}
            </details>
            {tagsInvalid&&<p role="alert">最多 32 个线索词，每个不超过 100 个字。</p>}
          </>}
          {(isLive||isSlot)&&<label class="ml-check"><input type="checkbox" checked={locked} onChange={e=>setLocked(e.currentTarget.checked)}/>保护我的修改，防止自动整理覆盖</label>}
          {isReminder&&<>
            <label class="field-label">约定类型<select value={type} onChange={e=>setType(e.currentTarget.value)}>
              <option value="scheduled_event">约定事项</option><option value="care_followup">关怀回访</option>
            </select></label>
            <div class="ml-form-grid">
              <label class="field-label">提醒时间（本地时间）<input type="datetime-local" required value={trigger} onInput={e=>setTrigger(e.currentTarget.value)}/></label>
              <label class="field-label">到期时间（选填）<input type="datetime-local" value={expires} min={trigger||undefined} onInput={e=>setExpires(e.currentTarget.value)}/></label>
            </div>
            <small>本机时区 {Intl.DateTimeFormat().resolvedOptions().timeZone}。{trigger?"提醒时间为 "+new Date(trigger).toLocaleString("zh-CN")+"。":""}
              {canNotify?"提醒会使用对话模型，可能产生费用。":"当前只记下约定，不会主动提醒。"}</small>
            {dateError&&<p role="alert">{dateError}</p>}
          </>}
        </>}
        {item?.slot_type==="taboo"&&<p role="alert">这是一条禁忌。修改或停用后，原有限制可能不再生效。</p>}
        {(error||discard)&&<div ref={alert} role="alert" class="ml-warning">
          {discard?<><p>放弃尚未保存的修改？</p>
            <div class="ml-row"><button type="button" onClick={close}>放弃草稿</button>
              <button type="button" onClick={()=>setDiscard(false)}>继续编辑</button></div></>:<>
            <p>{error?.message}</p>
            {error?.latest&&<><small>最新内容</small><blockquote>{error.latest.text}</blockquote></>}
            {confirm&&isForm&&<button type="button" onClick={()=>setOverride(conflictVersion!)}>已核对，按最新版本继续编辑</button>}
          </>}
        </div>}
      </div>
      {!discard&&<footer class="ml-row">
        <button type="button" onClick={requestClose} disabled={busy}>取消</button>
        <button class={action==="delete"?"danger-btn":"primary-btn"} type="submit"
          disabled={busy||error?.blocked||confirm||isForm&&(!text.trim()||!!dateError||tagsInvalid||isReminder&&!trigger)}>
          {busy?"正在保存…":creating?isReminder?"保存约定":"保存记忆":isForm?"保存修改":action==="delete"?"确认删除":"确认"+labelOf(item!,action)}
        </button>
      </footer>}
    </form>
  </dialog>;
}
