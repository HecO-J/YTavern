import type {ComponentChildren} from "preact";
import {useLayoutEffect, useRef, useState} from "preact/hooks";
import type {RetrievalCandidate} from "../../types";
import type {ContextDraft, ContextPreview, RecallNode} from "../../types/context";
import {retrievalReasons} from "../PromptMemoryDiagnostics";
import {budgetFields, budgetPresets, categoryLabels, cost, describe, fieldsForStrategy, flowChanged, fmt,
  longContextWarning, modelCapacity, rules, strategyLabel, title, tokens, type ChatBudget} from "./contextFlow";
import {views, type View} from "./workflowViews";

export function WorkbenchDialog({heading,children,close,busy=false}:{
  heading:string;children:ComponentChildren;close:()=>void;busy?:boolean;
}) {
  const ref = useRef<HTMLDialogElement>(null);
  useLayoutEffect(()=>{
    const dialog = ref.current!;
    dialog.showModal();
    return () => {dialog.close();};
  },[]);
  return <dialog class="cw-dialog scroller" ref={ref} aria-label={heading}
    onCancel={e=>{e.preventDefault();e.stopPropagation();if (!busy) close();}}>
    <div class="cw-line"><h3>{heading}</h3><button type="button" disabled={busy} onClick={close}>关闭</button></div>
    {children}
  </dialog>;
}

export function keyOf(item:{source_type:string;id:string}) {return item.source_type+":"+item.id;}
export function memoryReason(p:ContextPreview|undefined,item:RetrievalCandidate) {
  const r = p?.retrieval;
  if (r?.selected.some(x=>keyOf(x)===keyOf(item))) return "本轮入选";
  const code = r?.blocked.find(x=>keyOf(x)===keyOf(item))?.reason;
  return code && retrievalReasons[code] || "本轮未选";
}
function skipMessage(p?:ContextPreview) {
  const code = p?.retrieval?.skip_reason;
  return code && retrievalReasons[code] || "没有记忆符合当前条件";
}

export function FlowDetails({p,n,change,remove,inspect}:{
  p?:ContextPreview;n:RecallNode;change:(n:RecallNode)=>void;remove:()=>void;inspect:(key:string)=>void;
}) {
  const [missed,setMissed] = useState(false);
  const r = p?.retrieval, trace = r?.flow;
  const step = trace?.steps.find(x=>x.id===n.id);
  const all = trace?.items ?? r?.selected ?? [];
  const taken = step ? step.output.map(i=>all[i]) : r?.selected ?? [];
  const keys = new Set(taken.map(keyOf));
  const omitted = n.type==="source" ? (r?.candidates ?? []).filter(x=>!keys.has(keyOf(x))) :
    (n.type==="sink" || !step ? all : step.input.map(i=>all[i])).filter(x=>!keys.has(keyOf(x)));
  const list = missed?omitted:taken;
  return <div class="cw-detail">
    <div><h4>{title(n)}</h4>
      {n.type==="source" ? <p>在当前角色和分支内检索，按主题去重，排除证据不足、冷却中等记忆。后续步骤只能进一步筛选。</p> :
      n.type==="sink" ? <p>合并各分支并去重，按原优先级放入动态提示。记忆最多 350 token，与时间、场景等共享 L4 的 500 token。</p> : <>
        <p>{rules[n.type].description}。{n.type==="category"?"新旧事实对照时，按新记录类别整组筛选。":""}</p>
        {(n.type==="score"||n.type==="limit") && <label>{describe(n)}
          <input type="range" aria-label={title(n)} disabled={n.disabled} min={n.type==="score"?0:1} max={n.type==="score"?100:3}
            value={Number(n.value)} onInput={e=>change({...n,value:e.currentTarget.valueAsNumber})}/>
        </label>}
        {n.type==="kind" && <select aria-label="记忆来源" disabled={n.disabled} value={n.value} onChange={e=>change({...n,value:e.currentTarget.value==="seed"?"seed":"live"})}>
          <option value="live">仅活记忆</option><option value="seed">仅出厂记忆</option></select>}
        {n.type==="category" && <select aria-label="记忆类别" disabled={n.disabled} value={n.value}
          onChange={e=>change({...n,value:e.currentTarget.value as RecallNode["value"]})}>
          {Object.entries(categoryLabels).map(([id,label])=><option key={id} value={id}>{label}</option>)}</select>}
        <div class="cw-row"><button onClick={()=>change({...n,disabled:!n.disabled})}>{n.disabled?"启用":"停用"}</button>
          <button onClick={remove}>移除步骤</button></div>
      </>}
    </div>
    {p?.workbench.redacted ? <div><h4>试算统计</h4>
      <p>共 {p.workbench.candidate_count} 条候选，最终入选 {p.workbench.selected_count} 条。</p>
    </div> : <div><div class="cw-row"><button aria-pressed={!missed} onClick={()=>setMissed(false)}>保留 {taken.length}</button>
      <button aria-pressed={missed} onClick={()=>setMissed(true)}>未选 {omitted.length}</button></div>
      {list.length===0 && <p>{!p?"等待试算":missed?"此步没有筛掉记忆。":skipMessage(p)}</p>}
      {list.slice(0,12).map(item=><button key={keyOf(item)} class="cw-result" onClick={()=>inspect(keyOf(item))}>
        <span>{("text_full" in item && typeof item.text_full==="string" && item.text_full) || item.text_preview || item.topic_cluster || "查看记忆"}</span>
        <small>{missed && n.type==="source" ? memoryReason(p,item) : "综合分 "+item.final_score.toFixed(2)} ›</small>
      </button>)}
      {list.length>12 && <small>仅列出前 12 条，可在记忆图谱中查找。</small>}
    </div>}
  </div>;
}

export function BudgetPresets({draft,choose,disabled=false}:{
  draft:ContextDraft; choose:(settings:ChatBudget)=>void; disabled?:boolean;
}) {
  return <div class="cw-presets" role="group" aria-label="聊天预算档位">
    {budgetPresets.map(({id,label,settings})=>{
      const active = settings.window_strategy===draft.window_strategy && budgetFields.every(f=>settings[f.name]===draft[f.name]);
      return <button key={id} type="button" aria-pressed={active} disabled={disabled}
        onClick={()=>{if (!active) choose(settings);}}>{label}</button>;
    })}
  </div>;
}

export function BudgetFields({draft,change,whole}:{
  draft: ContextDraft;change:(next:ContextDraft)=>void;whole:boolean;
}) {
  return <div class="cw-fields">{fieldsForStrategy(draft.window_strategy).filter(f=>(f.name==="max_context_tokens")===whole).map(f=>
    <label key={f.name}>{f.label}<input type="number" inputMode="numeric" aria-label={f.label}
      required step={1} min={f.min} max={f.max} value={draft[f.name] || ""}
      onInput={e=>change({...draft,[f.name]:Number(e.currentTarget.value)})}/>
      <small>{fmt(f.min)}–{fmt(f.max)} {f.name==="max_window_turns"?"轮":"token"}</small>
    </label>)}</div>;
}

export function InputLayers({p,open}: {p?:ContextPreview;open:(view:View)=>void}) {
  if (!p) return <p>完成试算后可查看分层用量和输入文本。</p>;
  const t = p.token_breakdown;
  const layers:[View,string,number][] = [
    ["identity","L1 · 角色与设定",t.l1||0],["bridge","L2 · 衔接摘要",t.l2||0],
    ["history","L3 · 原话与提问",t.l3||0],["recall","L4 · 动态提示",t.l4||0],
    ["assemble","便签、歌单、插件",(t.author_and_director||0)+(t.song_context||0)+(t.plugin_context||0)],
  ];
  const total = layers.reduce((sum,[,,v])=>sum+v,0);
  return <div class="cw-layers">
    <h4>本轮预计 {tokens(cost(p))}</h4>
    {layers.map(([id,label,value])=>{
      const percent=total?(value/total*100):0;
      return <button class="cw-layer" key={id} onClick={()=>open(id)}>
        <span>{label}</span><i><i style={{width:percent+"%"}}/></i><b>{fmt(value)}</b><small>{percent.toFixed(1)}% ›</small>
      </button>;
    })}
    <small>占比按各段文本估算。整轮另计消息格式、图片等开销。静态前缀约 {tokens(p.static_prefix_tokens)}。</small>
    {!p.workbench.redacted && p.messages && <details><summary>查看待发送内容 · {p.messages.length} 条</summary>
      {p.messages.map((m,i)=><div key={i} class="cw-prompt"><strong>{m.role==="user"?"用户":m.role==="assistant"?"角色":"系统"}</strong>
        <p>{m.content}</p></div>)}</details>}
  </div>;
}

export function DiagramDetails({view,selected,draft,p,open,change}:{
  view:View;selected:string;draft:ContextDraft;p?:ContextPreview;open:(v:View)=>void;change:(d:ContextDraft)=>void;
}) {
  const w = p?.workbench, b = p?.context_budget;
  const capacity = modelCapacity(b);
  const watermark = draft.window_strategy==="watermark";
  const jump = (to:View,label=views[to])=><button onClick={()=>open(to)}>{label} ›</button>;
  if (view==="overview") {
    const topics:Partial<Record<View,string>> = {
      identity:"角色卡、核心档案和常驻世界书提供稳定设定。",bridge:"读取已有情节摘要，接续较早的对话。",
      history:"按长度和轮数保留最近原话。原聊天记录不受影响。",recall:"从相关记忆中筛选本轮要带入的内容。这里还包含场景、时间和动态世界书。",
      assemble:"合入便签、歌单等附加内容。",budget:"整轮超限时，先精简歌单，再略过插件，最后移出最旧的完整问答。",
      input:"查看本轮预计用量、各层占比和发送顺序。",
    };
    const target = selected as View;
    return <div class="cw-line cw-explain"><div><h4>{target==="recall"?"动态提示":views[target]}</h4><p>{topics[target]}</p></div>
      {jump(target,target==="recall"?"编辑记忆召回":"查看"+views[target])}</div>;
  }
  if (view==="identity") return <div class="cw-explain">
    <h4>{selected==="world"?"世界书命中":selected==="character"?"角色卡与核心档案":"固定设定"}</h4>
    <p>常驻 {w?.world_constant_count ?? "—"} 条，动态 {w?.world_dynamic_count ?? "—"} 条。常驻条目与角色设定合并计入 L1，动态条目计入 L4。</p>
    {!!p?.activated_world_info?.length && <p>{p.activated_world_info.join("、")}</p>}
    {jump("input","查看本轮输入")}
  </div>;
  if (view==="bridge") return <div class="cw-explain"><p>本轮使用已经完成的摘要。临时裁剪原话不会立即生成摘要。</p>{jump("sleep")}</div>;
  if (view==="history"||view==="sleep") return <div class="cw-detail">
    <div><h4>原话窗口 · 全角色共用</h4><BudgetFields draft={draft} change={change} whole={false}/></div>
    <div>{view==="history"?<>
      <p>{w && !w.window_enabled?"当前对话未启用主陪伴原话窗口，整轮上限仍然生效。":watermark
        ?"长度或轮数达到高水位后，分批整理旧问答至低水位。":"长度和轮数先到者生效。整理期间可能临时多留一段原话。"}
        {w?.history_truncated?"只统计本次读取的近期历史。":""}</p>
      {w&&<p>窗口移出 {b?.removed_for_window??0} 轮，整轮预算再移出 {w.removed_for_budget} 轮。</p>}
      <div class="cw-row">{jump("sleep")}{jump("budget")}</div></>:<>
      <p>主陪伴对话启用自动整理且至少有 12 轮完整问答后，{watermark
        ?"达到高水位时分批整理至低水位。":"达到任一上限时通常整理最旧一半。"}原始记录保留。</p>
      <p>这里只检查条件，不运行整理。</p>{jump("history")}
    </>}</div>
  </div>;
  if (view==="budget") return <div class="cw-detail">
    <div><h4>聊天预算 · 全角色共用</h4>
      <BudgetPresets draft={draft} choose={settings=>change({...draft,...settings})}/>
      <BudgetFields draft={draft} change={change} whole/>
      <p role="status">{watermark ? "已开启高低水位分段封窗以保护缓存命中。" : "当前使用常规半窗。"}
        {draft.max_context_tokens>=262144 && longContextWarning}</p>
      {jump("history","调整原话窗口")}
    </div>
    <div>
      <dl class="cw-budget">
        <dt>模型标称容量（{capacity.source}{capacity.inputOnly?" · 仅输入":""}）</dt>
        <dd>{capacity.value ? tokens(capacity.value) : p?"未知":"待试算"}</dd>
        <dt>聊天预算目标</dt><dd>{tokens(draft.max_context_tokens)}</dd>
        <dt>有效输入上限</dt><dd>{tokens(b?.input_limit)}</dd>
        <dt>本轮预估输入</dt><dd>{tokens(cost(p))}</dd>
      </dl>
      <p>有效输入上限受聊天目标和模型容量限制，已考虑回复预留{b?.reserved_output_tokens!=null && " "+tokens(b.reserved_output_tokens)}
        和安全余量{b?.safety_margin_tokens!=null && " "+tokens(b.safety_margin_tokens)}。</p>
      <p>超限时依次精简歌单、略过插件、移出最旧的完整问答。仍超限则停止发送。</p>{jump("input")}
    </div>
  </div>;
  return <div class="cw-explain"><p>{selected==="plugins"?"离线试算不会执行外部插件。正式发送时插件内容可能改变整轮用量。":
    selected==="music"?"歌单按本轮点歌需求提供，超过预算时优先精简。":
    selected==="notes"?"按预设加入作者便签和导演提示。":"先放入设定、摘要和历史，再合入附加内容和动态提示，最后放入本次提问。"}</p>{jump("input")}</div>;
}

export function Comparison({base,draft,before,after}:{
  base:ContextDraft; draft:ContextDraft; before?:ContextPreview; after:ContextPreview;
}) {
  const old = before?.retrieval?.selected||[], now = after.retrieval?.selected||[];
  const only = (a:typeof old,b:typeof old)=>a.filter(x=>!b.some(y=>keyOf(x)===keyOf(y)));
  const added = only(now,old),removed = only(old,now);
  const delta = before ? (cost(after)??0)-(cost(before)??0) : null;
  const row = (label:string,x?:number,y?:number)=><tr key={label}><th scope="row">{label}</th>
    <td>{x==null?"—":fmt(x)}</td><td>{y==null?"—":fmt(y)}</td></tr>;
  return <>
    <p>{delta===null?"原方案不可用，仅显示草稿。":delta===0?"本轮估算用量不变。":"本轮预计"+(delta>0?"增加 ":"减少 ")+tokens(Math.abs(delta))+"。"}</p>
    <table><thead><tr><th>试算项目</th><th>原方案</th><th>草稿</th></tr></thead>
      <tbody>{row("本轮预估输入",cost(before),cost(after))}
        {row("有效输入上限",before?.context_budget?.input_limit,after.context_budget?.input_limit)}
        {base.window_strategy!==draft.window_strategy && <tr><th scope="row">封窗策略</th>
          <td>{strategyLabel(base.window_strategy)}</td><td>{strategyLabel(draft.window_strategy)}</td></tr>}
        {row("保留原话",before?.workbench.retained_history_turns,after.workbench.retained_history_turns)}
        {row("入选记忆",before?.workbench.selected_count??before?.retrieval?.selected.length,after.workbench.selected_count??now.length)}
        {budgetFields.filter(f=>base[f.name]!==draft[f.name]).map(f=>row(
          f.name==="max_context_tokens"?"聊天预算目标":f.label,base[f.name],draft[f.name]))}
      </tbody>
    </table>
    {flowChanged(base,draft)&&<p>召回规则已调整，共 {draft.recall_flow.nodes.length-2} 个自定义步骤。</p>}
    {before?.retrieval && after.retrieval && added.map(x=><p key={keyOf(x)}>加入 · {x.text_full}</p>)}
    {before?.retrieval && after.retrieval && removed.map(x=><p key={keyOf(x)}>移出 · {x.text_full}</p>)}
    <small>应用后影响所有角色的后续对话。不会重写聊天记录，也不会立即调用整理模型。</small>
  </>;
}
