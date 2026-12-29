import {useLayoutEffect, useRef, useState} from "preact/hooks";
import {useMemoryAccess} from "../../hooks/useMemoryAccess";
import type {ContextDraft, Link, RecallFlow} from "../../types/context";
import {activeSessionSignal, captureCharacterContext, configAccessRevision, messagesSignal} from "../../state/appStore";
import {peekConversationDraft} from "../../state/conversationDraft";
import type {SettingsTabContextProps} from "../settings/SettingsShared";
import {UiIcon} from "../UiIcon";
import {ContextCanvas} from "./ContextCanvas";
import {Comparison, DiagramDetails, FlowDetails, InputLayers, WorkbenchDialog} from "./ContextPanels";
import {MemoryGraph} from "./MemoryGraph";
import {changedSettings,cost,directFlow,fieldsForStrategy,fmt,insert,linkError,problems,readSettings,removeStep,rules,ruleTypes,sameEdge,title} from "./contextFlow";
import {useContextPreview} from "./useContextPreview";
import {diagram,initialNode,views,type View} from "./workflowViews";

type Modal = {type:"review"|"question"} | {type:"leave"; proceed:()=>void} | {type:"insert"; edge?:Link; from?:string};
export type WorkbenchLeaveGuard = (proceed:()=>void)=>void;
type History = {past: ContextDraft[]; next:ContextDraft[]; draft?:ContextDraft};
const emptyHistory = ():History=>({past:[],next:[]});
const workflows:View[] = ["recall","history","sleep","budget","identity","bridge","assemble"];
interface Props extends Pick<SettingsTabContextProps,"config"|"updateCfg"> {
  character:string;sessionId:string|null;leaveGuard:{current:WorkbenchLeaveGuard|null};
}

export function ContextWorkbench({character,sessionId,config,updateCfg,leaveGuard}:Props) {
  const {access,checked,canEdit,revoke} = useMemoryAccess(character);
  const host = useRef<HTMLElement>(null);
  const [view,setView] = useState<View>("overview");
  const [selection,select] = useState(initialNode.overview);
  const [focus,setFocus] = useState("");
  const [full,setFull] = useState(false);
  const [pro,setPro] = useState(false);
  const [modal,setModal] = useState<Modal|null>(null);
  const [saving,setSaving] = useState(false);
  const [message,setMessage] = useState("");
  const [saveError,setSaveError] = useState("");
  const [revision,refresh] = useState(0);
  const [history,setHistory] = useState<History>(emptyHistory);
  const [previous,setPrevious] = useState<ContextDraft>();
  const [original] = useState(()=>peekConversationDraft(character,sessionId));
  const [question,setQuestion] = useState(original.text);
  const [text,setText] = useState("");
  const [attachments,include] = useState(true);
  const [testAttachments,setTestAttachments] = useState(true);
  const session = activeSessionSignal.value;
  const branch = session?.active_branch_id || "";
  const latest = messagesSignal.value.at(-1);
  const timeline = [latest?.id,latest?.updated_at,latest?.active_swipe_index,session?.persona_id,access].join("/");
  const accessRevision = configAccessRevision;
  const scope = {character,sessionId,branch,timeline,text:question,attachments:attachments?original.attachments:[],config,session,canEdit};
  const base = readSettings(config.memory_settings), draft = history.draft ?? base;
  const patch = changedSettings(base,draft);
  const dirty = !!Object.keys(patch).length;
  useLayoutEffect(()=>{
    if (!dirty && !saving) return;
    leaveGuard.current = proceed => {
      if (!saving) setModal({type:"leave",proceed});
    };
    return ()=>{leaveGuard.current=null;};
  },[leaveGuard,dirty,saving]);
  const flow = draft.recall_flow, disconnected = problems(flow);
  const invalid = fieldsForStrategy(draft.window_strategy).find(f=>!Number.isInteger(draft[f.name])||draft[f.name]<f.min||draft[f.name]>f.max);
  const valid = !invalid && !disconnected.length;
  // The stats response also omits retrieval traces and activated world entries.
  const details = ["input","recall","graph","identity"].includes(view);
  const compareRecall = !!patch.recall_flow && (view==="recall" || modal?.type==="review");
  const baseline = useContextPreview(scope,checked ? base : null,revision,false,compareRecall || (details && !dirty));
  const trial = useContextPreview(scope,checked && dirty && valid ? draft : null,revision,true,details || compareRecall);
  const preview = dirty ? trial : baseline;
  const data = preview.data;
  const editable = canEdit && !data?.workbench.redacted && !baseline.data?.workbench.redacted;
  const current = diagram(view,draft,data);
  const selected = current.nodes.some(n=>n.id===selection) ? selection : initialNode[view];
  const rule = flow.nodes.find(n=>n.id===selected) || flow.nodes[0];
  const recall = view==="recall";
  const parent = workflows.includes(view) ? "workflows" : view;
  const [lastFlow,remember] = useState<View>("recall");
  const rangeSession = captureCharacterContext(sessionId);

  function go(next:View, id?:string) {
    if (workflows.includes(next)) remember(next);
    setMessage("");setView(next);select(id ?? initialNode[next]);
  }
  function change(next:ContextDraft) {
    setMessage("");setSaveError("");
    setHistory({draft:next,past:[...history.past.slice(-39),draft],next:[]});
  }
  function undo() {
    if (!history.past.length) return;
    setMessage("");setHistory({past:history.past.slice(0,-1),draft:history.past.at(-1),next:[draft,...history.next]});
  }
  function redo() {
    if (!history.next.length) return;
    setMessage("");setHistory({past:[...history.past,draft],draft:history.next[0],next:history.next.slice(1)});
  }
  function replaceFlow(next: RecallFlow, id?:string) {
    change({...draft,recall_flow:next});
    if (id) select(id);
    setModal(null);
  }
  function connect(from:string,to:string|null) {
    if (to===null) {setModal({type:"insert",from});return;}
    const error = linkError(flow.edges,from,to);
    if (error) {setMessage(error);return;}
    replaceFlow({...flow,edges:[...flow.edges,[from,to]]},to);
  }
  function editQuestion() {
    setText(question);setTestAttachments(attachments);setModal({type:"question"});
  }
  async function apply() {
    if (saving || !data || !dirty || !valid || !rangeSession() || !editable || accessRevision!==configAccessRevision) return;
    setSaving(true);setSaveError("");
    try {
      await updateCfg({memory_settings:patch});
      if (!rangeSession()) return;
      setPrevious(base);setHistory(emptyHistory());setModal(null);refresh(n=>n+1);
      setMessage("已应用到所有角色的后续对话。");
    } catch (error) {
      if ([401,403].includes((error as {status:number}).status)) revoke();
      const detail = (error as {detail?:unknown}).detail;
      setSaveError(typeof detail==="string"?detail:"未能确认保存结果，草稿已保留。请检查连接和权限。");
    } finally {setSaving(false);}
  }
  useLayoutEffect(()=>{
    const parent = host.current?.closest(".settings-content-pane");
    if (parent) parent.scrollTop=0;
  },[full,view]);
  // Escape can arrive before passive effects run after the full-screen toggle.
  useLayoutEffect(()=>{
    const dlg = host.current?.closest("dialog");
    if (!dlg || !full) return;
    const cancel = (e:Event)=>{
      if (e.target!==dlg || modal) return;
      e.preventDefault();e.stopImmediatePropagation();setFull(false);
    };
    dlg.addEventListener("cancel",cancel,true);
    return ()=>dlg.removeEventListener("cancel",cancel,true);
  },[full,modal]);

  const label = (key:string)=>title(flow.nodes.find(n=>n.id===key)!);
  const edge = modal?.type==="insert"?modal.edge:undefined;
  const packet = edge && data?.retrieval?.flow?.steps.find(s=>s.id===edge[0]);
  const amount = cost(data);
  const tabs = [
    ["overview","全局总览","branch"],["input","本轮输入","timeline"],["graph","记忆图谱","bookmark"],["workflows","工作流","settings"],
  ] as const;

  return <section class={"cw"+(full?" cw-full":"")} aria-label="上下文工作台" ref={host}
    onKeyDown={e=>{
      if (modal || (e.target as HTMLElement).closest("input,textarea,select,dialog:not(.apple-settings-dialog)")) return;
      if ((e.ctrlKey||e.metaKey)&&e.key.toLowerCase()==="z") {e.preventDefault(); if (e.shiftKey) redo();else undo();}
    }}>
    <div class="cw-head cw-line">
      {full && <h3>上下文工作台</h3>}
      <div class="cw-row">
        {dirty && <small>草稿</small>}
        <button class="ghost-btn" onClick={()=>setFull(!full)} aria-pressed={full}>
          <UiIcon name="window"/>{full?"退出全屏":"全屏"}</button>
        <button class="primary-btn" disabled={!data||baseline.pending||!valid}
          onClick={()=>{setSaveError("");setModal({type:"review"});}}><UiIcon name="play"/>试算对比</button>
      </div>
      <div class="cw-tabs" role="group" aria-label="工作台视图">
        {tabs.map(([id,label,icon])=><button key={id} aria-pressed={parent===id} onClick={()=>go(id==="workflows"?lastFlow:id)}>
          <UiIcon name={icon}/>{label}</button>)}
      </div>
    </div>
    <div class="cw-scope cw-line">
      <button class="cw-query" onClick={editQuestion} disabled={!sessionId} aria-label="修改试算提问">
        <UiIcon name="edit"/><span>{question || "输入一句话试算"}</span>{scope.attachments.length>0 && <small>{scope.attachments.length} 个附件</small>}
      </button>
      <div class="cw-row" aria-live="polite">
        <small>{preview.pending?"试算中…":amount==null?"暂未估算":"本轮估算"}</small>
        {amount!=null && <span class="cw-amount"><b>{fmt(amount)}</b>
          {data?.context_budget?.input_limit!=null && " / "+fmt(data.context_budget.input_limit)} token</span>}
        <button class="ghost-btn" onClick={()=>refresh(n=>n+1)} disabled={!sessionId||preview.pending}>刷新</button>
      </div>
    </div>
    <div class="cw-info">
      <small>{sessionId?(session?.title||"当前对话")+" · 离线试算，不会发送": "请先选择一段对话再试算。"}
        {data&&!data.workbench.model_configured?" · 模型未配置，按默认容量估算":""}
        {data?.workbench.plugins_skipped?" · 已跳过插件":""}
        {data?.workbench.redacted?" · 只读设备仅显示试算统计，不展示原文和来源":!canEdit?" · 只读设备":""}</small>
      {preview.error && <div role="alert">{preview.error}</div>}
      {message && <div role="status">{message}</div>}
      {!!disconnected.length && <div role="alert">连线不完整，暂不能应用。
        <button onClick={()=>{setPro(true);go("recall",disconnected.find(n=>n.id!=="out"&&n.id!=="in")?.id);}}>检查连线</button></div>}
      {invalid && <div role="alert">{invalid.label}应为 {invalid.min}–{invalid.max} 的整数。
        <button onClick={()=>go(invalid.name==="max_context_tokens"?"budget":"history")}>定位</button></div>}
    </div>
    {workflows.includes(view) && <div class="cw-line cw-tools">
      <div class="cw-row">
        <button class="ghost-btn" onClick={()=>go("overview",view==="sleep"?"history":view)}>总览</button>›
        <select aria-label="选择子流程" value={view} onChange={e=>go(e.currentTarget.value as View)}>
          {workflows.map(id=><option value={id} key={id}>{views[id]}</option>)}
        </select>
      </div>
      <div class="cw-row">
        <button disabled={!history.past.length} onClick={undo}>撤销</button>
        <button disabled={!history.next.length} onClick={redo}>重做</button>
        {recall&&pro && <button onClick={()=>setModal({type:"insert"})} disabled={flow.nodes.length>=8}>＋ 节点</button>}
        {recall && <button aria-pressed={pro} onClick={()=>setPro(!pro)}>专业编辑</button>}
      </div>
    </div>}
    <div class="cw-workspace">
    {view==="input"? <InputLayers p={data} open={go}/> : view==="graph" && !editable ?
      <div class="cw-explain"><h4>活记忆</h4><p>只读设备仅显示试算统计，无法查看记忆原文和来源。</p></div> : view==="graph"? <MemoryGraph
      key={access} scope={scope} data={data} canEdit={canEdit} full={full} focus={focus} onFocus={setFocus}
      onSaved={()=>refresh(n=>n+1)} onFlow={()=>go("recall","out")}/> : <>
      <ContextCanvas layoutKey={view} nodes={current.nodes} edges={current.edges} selected={selected} full={full}
        professional={recall&&pro} onSelect={select} onOpen={view==="overview"?id=>go(id as View):undefined}
        onEdge={recall?i=>setModal({type:"insert",edge:flow.edges[i]}):undefined}
        onConnect={recall&&pro?connect:undefined}/>
      {recall?<FlowDetails key={selected} p={data} n={rule}
        change={next=>replaceFlow({...flow,nodes:flow.nodes.map(n=>n.id===next.id?next:n)})}
        remove={()=>replaceFlow(removeStep(flow,selected),"in")}
        inspect={id=>{setFocus(id);go("graph");}}/>:
        <DiagramDetails view={view} selected={selected} draft={draft} p={data} open={go} change={change}/>}
    </>}
    </div>
    {(dirty||previous||recall) && <div class="cw-line cw-bottom">
      <small>{dirty?"仅试算。请在「试算对比」中应用规则。":"角色边界和整轮预算检查始终生效。"}</small>
      <div class="cw-row">
        {recall && flow.nodes.length>2 && <button onClick={()=>replaceFlow(directFlow(),"in")}>恢复直连</button>}
        {dirty && <button onClick={()=>{setHistory(emptyHistory());setMessage("");}}>放弃草稿</button>}
        {!dirty && previous && <button onClick={()=>change(previous)}>载入上次方案</button>}
      </div>
    </div>}
    {modal?.type==="question" && <WorkbenchDialog heading="修改试算提问" close={()=>setModal(null)}>
      <p>只在本工作台试算，聊天输入框里的草稿保持不变。</p>
      <textarea aria-label="试算提问" value={text} rows={4} onInput={e=>setText(e.currentTarget.value)}/>
      {original.attachments.length>0 && <label><input type="checkbox" checked={testAttachments}
        onChange={e=>setTestAttachments(e.currentTarget.checked)}/>包含原草稿中的 {original.attachments.length} 个附件</label>}
      <div class="cw-row"><button onClick={()=>{setText(original.text);setTestAttachments(true);}}>用聊天草稿</button>
        <button class="primary-btn" onClick={()=>{setQuestion(text);include(testAttachments);setModal(null);refresh(n=>n+1);}}>离线试算</button></div>
    </WorkbenchDialog>}
    {modal?.type==="insert" && <WorkbenchDialog heading={edge?"插入步骤":"添加节点"} close={()=>setModal(null)}>
      <p>{edge?label(edge[0])+" → "+label(edge[1])+"，插入后自动连接两端。":modal.from?"从「"+label(modal.from)+"」拉出新分支。":"节点放入画布后，请连接输入与输出。"}</p>
      {packet && <details><summary>这条线传递 {packet.output.length} 条记忆</summary>
        {packet.output.map(i=><p key={i}>{data?.retrieval?.flow?.items[i]?.text_full}</p>)}</details>}
      {flow.nodes.length>=8 ? <p>当前最多支持 8 个节点。可先移除一个步骤。</p> :
        ruleTypes.map(type=><button key={type} class="cw-add" onClick={()=>{
          const next = insert(flow,type,edge,modal.from);replaceFlow(next.flow,next.id);
        }}><UiIcon name="plus"/><span>{rules[type].label}<small>{rules[type].description}</small></span></button>)}
      {edge && pro && <div class="cw-row">
        <button class="danger-btn" onClick={()=>replaceFlow({...flow,edges:flow.edges.filter(link=>!sameEdge(link,edge))})}>断开连线</button>
        <select aria-label="改接终点" value="" onChange={e=>{
          const next = e.currentTarget.value;
          if (next) replaceFlow({...flow,edges:flow.edges.map(link=>sameEdge(link,edge)?[edge[0],next]:link)},next);
        }}>
          <option value="">改接终点…</option>
          {flow.nodes.filter(n=>!linkError(flow.edges,edge[0],n.id)).map(n=><option key={n.id} value={n.id}>{title(n)}</option>)}
        </select>
      </div>}
    </WorkbenchDialog>}
    {modal?.type==="review" && <WorkbenchDialog heading="试算对比" close={()=>setModal(null)} busy={saving}>
      {preview.pending || baseline.pending ? <p role="status">正在读取对比明细…</p> :
      !data ? <p role="alert">{preview.error || "试算不可用，请关闭后重试。"}</p> : <>
      <Comparison base={base} draft={draft} before={baseline.data} after={data}/>
      {saveError && <p role="alert">{saveError}</p>}
      {!dirty?<p>尚未调整规则。可在工作流中修改原话窗口、预算或召回步骤。</p>:
        editable?<button class="primary-btn" disabled={saving} onClick={()=>void apply()}>{saving?"应用中…":"应用到所有角色"}</button>:<p>当前设备只可试算。</p>}
      </>}
    </WorkbenchDialog>}
    {modal?.type==="leave" && <WorkbenchDialog heading="离开工作台？" close={()=>setModal(null)}>
      <p>尚未应用的规则会丢失。已经保存的记忆不受影响。</p>
      <div class="cw-row"><button onClick={()=>{setModal(null);setHistory(emptyHistory());modal.proceed();}}>放弃修改</button><button class="primary-btn" onClick={()=>setModal(null)}>继续编辑</button></div>
    </WorkbenchDialog>}
  </section>;
}
