import {useEffect, useState} from "preact/hooks";
import type {MemoryItem} from "../../types";
import type {ContextPreview} from "../../types/context";
import {livingMemoryApi as memory} from "../../services/apiLivingMemory";
import {memoryLibrary,memoryRequestId} from "../../services/apiMemoryLibrary";
import {errorText} from "../settings/memoryPresentation";
import {captureCharacterContext} from "../../state/appStore";
import {categories} from "../settings/MemoryEditors";
import {ContextCanvas} from "./ContextCanvas";
import {keyOf, memoryReason, WorkbenchDialog} from "./ContextPanels";
import type {PreviewScope} from "./useContextPreview";

interface Props {
  scope: PreviewScope;
  data?: ContextPreview;
  canEdit: boolean;
  full: boolean;
  focus: string;
  onFocus: (value:string)=>void;
  onSaved: ()=>void;
  onFlow: ()=>void;
}

type Family = Awaited<ReturnType<typeof memory.trace>>;
export function MemoryGraph({scope,data,canEdit,full,focus,onFocus,onSaved,onFlow}:Props) {
  const {character,sessionId,branch} = scope;
  const [selected,choose] = useState("item");
  const [revision,reload] = useState(0);
  const [family,setFamily] = useState<Family>();
  const [search,setSearch] = useState("");
  const [matches,setMatches] = useState<MemoryItem[]>();
  const [error,setError] = useState("");
  const [saved,setSaved] = useState("");
  const r = data?.retrieval;
  const options = new Map<string,string>();
  for (const m of r?.selected || []) options.set(keyOf(m),"入选 · "+m.text_full);
  for (const m of r?.candidates || []) if (!options.has(keyOf(m))) options.set(keyOf(m),"候选 · "+(m.text_preview || m.topic_cluster || m.id));
  const library = !!search.trim() || !options.size || (!!focus && !options.has(focus));
  useEffect(()=>{
    if (!library) return;
    const controller = new AbortController();
    const current = captureCharacterContext(sessionId);
    setMatches(undefined);
    const timer = window.setTimeout(()=>{
      void memory.items({character,signal:controller.signal},{state:"current",q:search.trim(),limit:"50"}).then(result=>{
        if (current()&&!controller.signal.aborted) setMatches(result.items.slice(0,50));
      }).catch(()=>{if (!controller.signal.aborted) setError("未能读取记忆库，请重试。");});
    },200);
    return ()=>{clearTimeout(timer);controller.abort();};
  },[library,search,character,sessionId,revision]);
  if (search.trim()) options.clear();
  if (library) for (const m of matches||[]) if (!options.has(keyOf(m))) options.set(keyOf(m),m.text_full);
  const key = options.has(focus)?focus:Array.from(options.keys())[0] || "";
  const current = family?.items.find(m=>keyOf(m)===key);
  useEffect(()=>{
    const controller = new AbortController();
    setError("");setFamily(undefined);
    if (!key) return;
    const valid = captureCharacterContext(sessionId);
    void memory.trace({character,signal:controller.signal},key.slice(key.indexOf(":")+1),canEdit?sessionId:null,branch)
      .then(f=>{if (!controller.signal.aborted && valid()) {
        setFamily(f);
        if (!f.items.some(item=>keyOf(item)===key)) setError("这条记忆已不在当前角色中。");
      }}).catch(()=>{if (!controller.signal.aborted) setError("无法读取这条记忆，可能已经更新。");});
    return ()=>controller.abort();
  },[character,sessionId,branch,key,revision,canEdit]);
  const [editing,edit] = useState<MemoryItem|null>(null);
  const [text,setText] = useState("");
  const [saving,setSaving] = useState(false);
  const [writeError,setWriteError] = useState("");
  const [version,setVersion] = useState<string>();
  const [attempt,setAttempt] = useState<{text:string;id:string}>();
  useEffect(()=>{
    setVersion(undefined);setAttempt(undefined);
    if(!editing)return;
    if(!canEdit){edit(null);setText("");return;}
    const controller=new AbortController();
    const {signal}=controller;
    const valid=captureCharacterContext(sessionId);
    void (async()=>{
      const status=await memory.status({character,signal});
      if(signal.aborted||!valid())return;
      if(!status.library_version){setVersion("");return;}
      const {item}=await memoryLibrary.detail(character,{kind:"live",id:editing.id},signal);
      if(signal.aborted||!valid())return;
      if(!item.actions.includes("correct")||item.text!==editing.text_full){
        setWriteError("记录已变化，请前往「记忆」核对后修改。");
      }else setVersion(item.version);
    })().catch(()=>{if(!signal.aborted)setWriteError("未能核对这条记忆，请关闭后重试。");});
    return ()=>controller.abort();
  },[editing,canEdit,character,sessionId,branch]);
  async function save() {
    const valid = captureCharacterContext(sessionId);
    if (!editing || editing.source_type!=="live" || !text.trim() || !valid() || !canEdit || saving || version===undefined) return;
    setSaving(true);
    try {
      if(version){
        const request=attempt?.text===text?attempt:{text,id:memoryRequestId()};
        setAttempt(request);
        await memoryLibrary.change(character,{kind:"live",id:editing.id,text:text.trim(),version,action:"correct",
          locked:true,request_id:request.id});
      }else await memory.editItem({character},editing.id,{text_full:text.trim()});
      if (!valid()) return;
      setSaved("活记忆已保存，原话保持不变。");edit(null);reload(n=>n+1);onSaved();
    } catch (e){setWriteError(errorText(e,"保存未确认，请重新读取后检查。"));}
    finally {setSaving(false);}
  }
  const candidate = r?.candidates.find(item=>keyOf(item)===key) ?? r?.selected.find(item=>keyOf(item)===key);
  const reason = data?.workbench.redacted?"只读设备仅显示总数":candidate?memoryReason(data,candidate):"不在本轮候选中";
  const sources = canEdit ? family?.evidence || [] : [];
  return <>
    <div class="cw-lookup">
      <input type="search" aria-label="查找当前角色的记忆" value={search} placeholder="按内容查找当前角色的记忆"
        onInput={e=>{setSearch(e.currentTarget.value);setSaved("");onFocus("");}}/>
      <select aria-label="选择记忆" value={key} disabled={!key} onChange={e=>{onFocus(e.currentTarget.value);choose("item");setSaved("");}}>
        {!key && <option>{!matches?"正在读取…":"暂无匹配记忆"}</option>}
        {Array.from(options,([id,label])=><option value={id} key={id}>{label.slice(0,55)}</option>)}
      </select>
    </div>
    {library && matches?.length===50 && <p><small>显示前 50 条，输入关键词可以缩小范围。</small></p>}
    {error && <p role="alert">{error} <button onClick={()=>reload(n=>n+1)}>重试</button></p>}
    {saved && <p role="status">{saved}</p>}
    {!error && !current && <p>{key||!matches?"正在读取记忆…":"没有匹配的记忆。可在「设置 → 记忆」中管理。"}</p>}
    {current && <>
      <ContextCanvas layoutKey="graph" selected={selected} full={full} onSelect={choose}
        onOpen={id=>id==="usage"?onFlow():choose(id)}
        nodes={[
          {id:"evidence",title:"来源依据",hint:current.source_type==="seed"?"来自角色包":"已核验的主线原话",result:sources.length?sources.length+" 条原话":"无可展示原话",tone:"source"},
          {id:"item",title:current.source_type==="seed"?"出厂记忆":"活记忆",hint:categories[current.category],result:current.text_full.slice(0,12)+(current.text_full.length>12?"…":""),tone:"step"},
          {id:"usage",title:"本轮引用",hint:candidate?"综合分 "+candidate.final_score.toFixed(2):"当前试算",result:reason,tone:"output"},
        ]} edges={[["evidence","item"],["item","usage"]]}/>
      <div class="cw-detail">
        <div><h4>{current.source_type==="seed"?"出厂记忆 · 只读":"活记忆"}</h4><p>{current.text_full}</p>
          {current.cue_tags.length>0 && <small>线索 · {current.cue_tags.join("、")}</small>}
          {current.source_type==="live" && canEdit && <button onClick={()=>{setVersion(undefined);edit(current);setText(current.text_full);setWriteError("");}}>编辑记忆</button>}
        </div>
        <div>{selected==="usage"?<>
          <h4>{reason}</h4><p>入选表示被召回，不能据此判断模型是否采纳。</p><button onClick={onFlow}>查看召回流程 ›</button>
        </>:<>
          <h4>原话依据</h4>
          {!sources.length && <p>仅显示当前主陪伴分支中可核验、可见的原话。此条暂无可展示内容。</p>}
          {sources.map((s,i)=><p key={i}><small>{s.date} · {s.role==="user"?"用户":"角色"}</small>{s.text}</p>)}
          {family && family.items.length>1 && <details><summary>查看记忆演进 · {family.items.length} 个版本</summary>
            {family.items.map(m=><p key={keyOf(m)}>{m.text_full}</p>)}</details>}
          <button onClick={onFlow}>{reason} · 查看召回 ›</button>
        </>}</div>
      </div>
    </>}
    {editing && <WorkbenchDialog heading="编辑活记忆" close={()=>edit(null)} busy={saving}>
      <label>记忆内容<textarea rows={5} maxLength={2000} value={text} onInput={e=>setText(e.currentTarget.value)}/></label>
      <p>保存后会更新当前角色的记忆，不改变原始聊天记录。此操作独立于工作流草稿。</p>
      {version&&<p>这里按纠错保存，并保护你的修改。要保留当时的真实情况，请在「设置 → 记忆」选择「后来情况变了」。</p>}
      {writeError && <div role="alert">{writeError}</div>}
      <button class="primary-btn" disabled={!canEdit||saving||version===undefined||!text.trim()||text.trim()===editing.text_full} onClick={()=>void save()}>保存记忆</button>
    </WorkbenchDialog>}
  </>;
}
