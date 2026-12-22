import {useState} from "preact/hooks";
import type {MemoryEntry,MemoryList,MemoryQuery,MemoryState,MemoryView} from "../../types/memoryLibrary";
import {UiIcon} from "../UiIcon";
import {displayTime} from "./MemoryMaintenance";
import {changes,dateHeading,editable,editLabel,entryName,keyOf,kinds,scopes,sources,states,usage} from "./memoryPresentation";

const layouts:Record<MemoryView,string>={list:"列表",recent:"最近变化",timeline:"时间轴"};
interface Props {
  reminders:boolean;
  page?:MemoryList;
  query:MemoryQuery;
  canEdit:boolean;
  canNotify:boolean;
  busy:boolean;
  active:string;
  showDetail:boolean;
  change:(patch:MemoryQuery)=>void;
  add:()=>void;
  open:(item:MemoryEntry,edit:boolean)=>void;
  error:string;
  first:()=>void;
  back?:()=>void;
  next?:()=>void;
}
function Filter({label,choices,value,set}:{
  label:string;choices:Record<string,string>;value?:string;set:(value:string)=>void;
}){
  return <label class="field-label">{label}<select value={value||""} onChange={e=>set(e.currentTarget.value)}>
    <option value="">不限</option>
    {Object.entries(choices).map(([k,v])=><option key={k} value={k}>{v}</option>)}
  </select></label>;
}

export function MemoryCatalog({reminders,page,query,canEdit,canNotify,busy,active,showDetail,change,add,open,error,first,back,next}:Props){
  const [filters,toggle]=useState(false);
  const view=query.view||"list",state=query.state||"current";
  const byDate=view==="timeline";
  const available=canEdit?states:Object.fromEntries(Object.entries(states).filter(([k])=>k!=="favorite"&&k!=="disabled"));
  const filterActive=query.activity||query.scope||query.source||query.date_from||query.date_to||!reminders&&query.kind;
  const selected=state!=="current"||query.q||filterActive;
  const count=page?.counts;
  const rest=count&&state==="current"&&(query.q||filterActive)?count.all-count.current:0;
  const reset=()=>change({q:"",activity:undefined,kind:reminders?"promise":undefined,scope:undefined,source:undefined,date_from:"",date_to:"",state:"current"});
  const stateButton=(s:MemoryState)=>(
    <button type="button" key={s} aria-pressed={state===s} onClick={()=>change({state:state===s?"current":s})}>
      {s==="all"?"查看全部状态":states[s]}{count&&<span>{count[s]}</span>}
    </button>
  );
  let previous="";
  return <div class={"ml-catalog ml-stack"+(showDetail?" ml-inset":"")} inert={busy}>
    <div class="ml-search ml-row">
      <input type="search" aria-label="搜索记忆" maxLength={200} placeholder={reminders?"搜索约定或提醒":"搜索记忆，例如生日、咖啡"}
        value={query.q||""} onInput={e=>change({q:e.currentTarget.value})}/>
      {canEdit&&<button class="primary-btn" disabled={!page} onClick={add}>
        <UiIcon name="plus"/>{reminders?"添加约定":"记一件事"}
      </button>}
    </div>
    {!reminders&&<div class="ml-row ml-between">
      <div class="ml-switch ml-row" role="group" aria-label="浏览方式">
        {(Object.keys(layouts) as MemoryView[]).filter(v=>canEdit||v!=="recent").map(v=><button type="button" key={v} aria-pressed={view===v}
          onClick={()=>change({view:v,activity:undefined,state:v==="recent"?"all":"current",kind:v==="timeline"?undefined:query.kind})}>
          {v!=="list"&&<UiIcon name={v==="recent"?"history":"timeline"}/>}{layouts[v]}
        </button>)}
      </div>
      <button class="ml-filter" aria-expanded={filters} onClick={()=>toggle(!filters)}>
        <UiIcon name="settings"/>{filterActive&&!filters?"已筛选":"筛选"}
      </button>
    </div>}
    {view==="recent"&&<small>每条只列最近一次变化。在筛选里可单看新增、修改、停用或自动整理。</small>}
    {byDate&&<small>按事件日期浏览日常和自带记忆。没有确切日期的放在末尾。</small>}
    {reminders&&<button class="ml-filter" aria-expanded={filters} onClick={()=>toggle(!filters)}><UiIcon name="settings"/>筛选</button>}
    {filters&&<div class="ml-form-grid ml-filters">
      {view==="recent"&&canEdit&&<Filter label="最近操作" value={query.activity}
        choices={{new:"新增",changed:"修改与变化",disabled:"停用",automatic:"自动整理"}}
        set={key=>change({activity:key as MemoryQuery["activity"]||undefined})}/>}
      {!reminders&&<>
        <Filter label="记忆类型" value={query.kind} choices={byDate?{live:kinds.live,seed:kinds.seed}:kinds}
          set={k=>change({kind:k as MemoryQuery["kind"]||undefined})}/>
        <Filter label="关于谁" value={query.scope} choices={scopes} set={s=>change({scope:s as MemoryQuery["scope"]||undefined})}/>
      </>}
      <Filter label="来源" value={query.source} choices={canEdit?sources:Object.fromEntries(Object.entries(sources).filter(([key])=>key!=="manual"))} set={s=>change({source:s as MemoryQuery["source"]||undefined})}/>
      <label class="field-label">记录状态<select value={state} onChange={e=>change({state:e.currentTarget.value as MemoryState})}>
        {Object.entries(available).map(([k,v])=><option value={k} key={k}>{v}</option>)}
      </select></label>
      <label class="field-label">{byDate?"事件开始日期":"更新开始日期"}<input type="date" value={query.date_from||""} onInput={e=>change({date_from:e.currentTarget.value})}/></label>
      <label class="field-label">{byDate?"事件结束日期":"更新结束日期"}<input type="date" value={query.date_to||""} onInput={e=>change({date_to:e.currentTarget.value})}/></label>
    </div>}
    <div class="ml-row ml-states">
      {!reminders&&!byDate&&<button aria-pressed={query.kind==="slot"} onClick={()=>change({kind:query.kind==="slot"?undefined:"slot"})}>核心档案</button>}
      {!reminders&&!byDate&&stateButton("pending")}
      {canEdit&&stateButton("disabled")}
      {canEdit&&stateButton("favorite")}
      {stateButton("all")}
      {selected&&<button onClick={reset}>清除筛选</button>}
    </div>
    {error?<p role="alert">{error} <button onClick={first}>重新读取</button></p>:!page?<p role="status">正在查找记忆…</p>:<>
      <div class="ml-row ml-between ml-counter">
        <small role="status">{states[state]}　{page.total} 条</small>
        {rest>0&&<button onClick={()=>change({state:"all"})}>另有 {rest} 条其他状态，查看</button>}
      </div>
      {!page.items.length&&<div class="ml-empty">
        <UiIcon name="bookmark"/>
        <p>{selected?"没有符合条件的记录。":reminders?"还没有待提醒的约定。":byDate?"目前没有可展示的事件。":"这里还没有记忆。"}</p>
        {selected?<button onClick={reset}>查看当前记录</button>:canEdit&&<small>从上方添加，也可以在聊天中选择想记下的话。</small>}
      </div>}
      <div class={byDate?"ml-sequence ml-events":"ml-sequence"}>
        {page.items.map(m=>{
          const stamp=dateHeading(m,byDate),group=stamp!==previous;
          previous=stamp;
          return <div key={keyOf(m)}>
            {group&&<h4 class="ml-date">{stamp}</h4>}
            <article class={"ml-entry"+(keyOf(m)===active?" ml-active":"")}>
              <button type="button" class="ml-open" aria-current={keyOf(m)===active?"true":undefined} onClick={()=>open(m,false)}>
                <span class="ml-tags">{m.favorite&&<UiIcon name="bookmark"/>}<span>{entryName(m)}</span>
                  {view==="recent"&&m.last_action&&changes[m.last_action]&&<span>{changes[m.last_action]}</span>}
                  {m.kind!=="seed"&&m.source!=="unknown"&&<span>{sources[m.source]}</span>}
                  {m.locked&&!(view==="recent"&&m.last_action==="lock")&&<span>已保护</span>}
                </span>
                <span class="ml-text">{m.text}</span>
                <small>{m.kind==="promise"&&m.trigger_at?displayTime(m.trigger_at)+"　":""}{usage(m,canNotify)}</small>
              </button>
              {canEdit&&editable(m)&&<button type="button" class="ml-edit" onClick={()=>open(m,true)}>{editLabel(m)}</button>}
            </article>
          </div>;
        })}
      </div>
      {(back||next)&&<div class="ml-row ml-between">
        <button disabled={!back} onClick={back}>上一页</button>
        <button disabled={!next} onClick={next}>下一页</button>
      </div>}
    </>}
  </div>;
}
