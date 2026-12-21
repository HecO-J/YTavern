import {useEffect, useRef, useState} from "preact/hooks";
import type {ComponentChildren} from "preact";
import {livingMemoryApi as memory} from "../../services/apiLivingMemory";
import type {ItemCategory, MemoryItem, ProfileSlot, SlotType} from "../../types/livingMemory";
import {ConfirmAction} from "./MemoryMaintenance";

export interface MemoryActions {
  character: string;
  canEdit: boolean;
  busy: boolean;
  feedback: ComponentChildren;
  run: (work: () => Promise<unknown>, success: string, done?: () => void) => Promise<void>;
}

const slotTypes: Record<SlotType,string> = {hard_fact:"明确事实",taboo:"禁忌",long_term_trait:"长期偏好",reflection:"反思"};
const slotStates = {draft:"草稿",active:"已生效",superseded:"已替代"};
export const categories: Record<ItemCategory,string> = {core_fact:"核心事实",milestone:"重要时刻",one_off_event:"一次性事件",
  background_fact:"背景事实",inside_joke:"共同玩笑"};

export function ProfileEditor({slots, outsidePrimary, ...actions}: MemoryActions & {slots: ProfileSlot[]; outsidePrimary: boolean}) {
  const {character,canEdit,busy,run} = actions;
  const [draft,setDraft] = useState("");
  const [type,setType] = useState<SlotType>("hard_fact");
  const [editing,setEditing] = useState<ProfileSlot | null>(null);
  function reset() {setDraft("");setType("hard_fact");setEditing(null);}
  return <>
    {canEdit && <form class="settings-group" onSubmit={e => {
      e.preventDefault();
      const body = {slot_type:type,content:draft.trim()};
      void run(() => editing ? memory.editSlot({character},editing.id,body) : memory.addSlot({character},{...body,status:"active"}),
        "档案已保存",reset);
    }}>
      <label class="field-label">档案类型<select value={type} onChange={e => setType(e.currentTarget.value as SlotType)}>
        {Object.entries(slotTypes).map(([value,name]) => <option key={value} value={value}>{name}</option>)}</select></label>
      <label class="field-label">档案内容<textarea value={draft} maxLength={2000} onInput={e => setDraft(e.currentTarget.value)}/></label>
      <div class="memory-actions"><button class="primary-btn" disabled={busy || !draft.trim()}>{editing ? "保存档案" : "添加档案"}</button>
        {editing && <button type="button" onClick={reset}>取消编辑</button>}</div>
    </form>}
    {actions.feedback}
    {(["active","draft","superseded"] as const).map(state => {
      const group = slots.filter(slot => slot.status === state);
      if (!group.length && state === "superseded") return null;
      return <section class="settings-group" key={state}><h3 class="section-heading">
        {state === "active" && outsidePrimary ? "主线已生效" : slotStates[state]} · {group.length}</h3>
        {!group.length && <p class="field-hint">{state === "draft" ? "还没有待转正的草稿。" : "还没有生效的档案。"}</p>}
        {group.map(slot => <article class="memory-record" key={slot.id}>
          <small>{slotTypes[slot.slot_type]}{slot.user_locked ? " · 已锁定" : ""}</small><p>{slot.content}</p>
          {canEdit && <div class="memory-actions">
            {state === "draft" && <button disabled={busy} onClick={() => void run(() => memory.editSlot({character},slot.id,{status:"active"}),"草稿已转正")}>转正</button>}
            <button disabled={busy} onClick={() => {setEditing(slot);setDraft(slot.content);setType(slot.slot_type);}}>编辑</button>
            <button disabled={busy} onClick={() => void run(() => memory.editSlot({character},slot.id,{user_locked:!slot.user_locked}),"锁定状态已更新")}>{slot.user_locked ? "解锁" : "锁定"}</button>
            <ConfirmAction label="删除" confirmLabel="确认删除" cancelLabel="取消" disabled={busy}
              detail="只删除这条核心档案。原聊天、摘要和其他记忆仍可能被引用。若要修改称呼，可直接编辑这条档案。"
              onConfirm={() => run(() => memory.deleteSlot({character},slot.id),"档案已删除",() => {if (editing?.id === slot.id) reset();})}/>
          </div>}
        </article>)}</section>;
    })}
  </>;
}

export interface ItemFilters {source: string; category: string; state: string; q: string}
export const emptyFilters: ItemFilters = {source:"",category:"",state:"",q:""};

export function ItemFilterFields({value,change}: {value: ItemFilters; change: (next: ItemFilters) => void}) {
  return <div class="settings-group memory-filter-grid">
    <label class="field-label">来源<select value={value.source} onChange={e => change({...value,source:e.currentTarget.value})}>
      <option value="">全部来源</option><option value="live">活记忆</option><option value="seed">出厂记忆</option></select></label>
    <label class="field-label">类别<select value={value.category} onChange={e => change({...value,category:e.currentTarget.value})}>
      <option value="">全部类别</option>{Object.entries(categories).map(([id,name]) => <option key={id} value={id}>{name}</option>)}</select></label>
    <label class="field-label">状态<select value={value.state} onChange={e => change({...value,state:e.currentTarget.value})}>
      <option value="">全部状态</option><option value="current">当前有效</option><option value="superseded">已标旧</option><option value="dormant">已休眠</option></select></label>
    <label class="field-label">搜索记忆<input type="search" value={value.q} onInput={e => change({...value,q:e.currentTarget.value})}/></label>
  </div>;
}

function History({character,id}: {character: string; id: string}) {
  const [rows,setRows] = useState<MemoryItem[] | null>(null);
  const [error,setError] = useState(false);
  const [loading,setLoading] = useState(false);
  async function show() {
    if (rows) {setRows(null);return;}
    setLoading(true);setError(false);
    try {setRows((await memory.history({character},id)).items);}
    catch {setError(true);}
    finally {setLoading(false);}
  }
  return <div><button disabled={loading} aria-expanded={!!rows} onClick={() => void show()}>{rows ? "收起演进链" : loading ? "正在读取…" : "查看演进链"}</button>
    {error && <span role="alert">读取失败，可重新查看。</span>}
    {rows && <ol aria-label="从旧到新的记忆">{rows.map(row => <li key={row.id}>{row.text_full}</li>)}</ol>}</div>;
}

export function ItemEditor({items, ...actions}: MemoryActions & {items: MemoryItem[]}) {
  const {character,canEdit,busy,run} = actions;
  const [draft,setDraft] = useState("");
  const [category,setCategory] = useState<ItemCategory>("background_fact");
  const [tags,setTags] = useState("");
  const [editing,setEditing] = useState<string | null>(null);
  const [open,setOpen] = useState(false);
  const input = useRef<HTMLTextAreaElement>(null);
  const add = useRef<HTMLButtonElement>(null);
  useEffect(() => {if (open) input.current?.focus();},[open,editing]);
  function reset() {
    setDraft("");setCategory("background_fact");setTags("");setEditing(null);setOpen(false);
    requestAnimationFrame(() => add.current?.focus({preventScroll:true}));
  }
  return <>
    {canEdit && !open && <div class="memory-actions"><button type="button" ref={add}
      disabled={busy} onClick={() => setOpen(true)}>新建活记忆</button></div>}
    {canEdit && open && <form class="settings-group" onSubmit={e => {
      e.preventDefault();const body = {text_full:draft.trim(),category,cue_tags:tags.split(/[,，]/).map(t => t.trim()).filter(Boolean)};
      void run(() => editing ? memory.editItem({character},editing,body) : memory.addItem({character},body),"记忆已保存",reset);
    }}>
      <label class="field-label">记忆内容<textarea ref={input} value={draft} maxLength={2000} onInput={e => setDraft(e.currentTarget.value)}/></label>
      <label class="field-label">记忆类别<select value={category} onChange={e => setCategory(e.currentTarget.value as ItemCategory)}>
        {Object.entries(categories).map(([id,name]) => <option key={id} value={id}>{name}</option>)}</select></label>
      <label class="field-label">线索词（用逗号分隔）<input value={tags} onInput={e => setTags(e.currentTarget.value)}/></label>
      <div class="memory-actions"><button class="primary-btn" disabled={busy || !draft.trim()}>{editing ? "保存记忆" : "添加活记忆"}</button>
        <button type="button" disabled={busy} onClick={reset}>取消编辑</button></div>
    </form>}
    {actions.feedback}
    {items.length === 0 && <p class="field-hint">没有符合条件的记忆。</p>}
    {items.map(row => <article class="settings-group memory-record" key={row.source_type + row.id}>
      <small>{row.source_type === "seed" ? "出厂记忆 · 只读" : "活记忆"} · {categories[row.category]}
        {row.superseded_by ? " · 已标旧" : row.is_archived_dormant ? " · 已休眠" : ""}{row.user_locked ? " · 已锁定" : ""}</small>
      <p>{row.text_full}</p>
      {row.cue_tags.length > 0 && <small>{row.cue_tags.join("、")}</small>}
      <div class="memory-actions"><History character={character} id={row.id}/>
        {canEdit && row.source_type === "live" && <>
          <button disabled={busy} onClick={() => {setEditing(row.id);setDraft(row.text_full);setCategory(row.category);setTags(row.cue_tags.join("，"));setOpen(true);}}>编辑</button>
          <button disabled={busy} onClick={() => void run(() => memory.editItem({character},row.id,{user_locked:!row.user_locked}),"锁定状态已更新")}>{row.user_locked ? "解锁" : "锁定"}</button>
          <ConfirmAction label="删除" confirmLabel="确认删除" cancelLabel="取消" disabled={busy}
            detail="只删除这条活记忆。原聊天、摘要和档案仍可能被引用，较早的记忆也可能重新生效。"
            onConfirm={() => run(() => memory.deleteItem({character},row.id),"记忆已删除",() => {if (editing === row.id) reset();})}/>
        </>}
      </div></article>)}
  </>;
}
