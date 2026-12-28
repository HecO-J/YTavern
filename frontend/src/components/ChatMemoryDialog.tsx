import {useEffect, useLayoutEffect, useRef, useState} from "preact/hooks";
import {errorText} from "./settings/memoryPresentation";
import {requestJson} from "../services/apiHttp";
import {type MemoryAction, type MemoryLink} from "../state/memoryLink";
import {activeSessionSignal, captureCharacterContext, messagesSignal, statusNoticeSignal} from "../state/appStore";

function floor(id:string) {
  return document.querySelector<HTMLElement>(`.chat-scroll [data-message-id="${CSS.escape(id)}"]`);
}

// Never put chat text into a URL, a memory key, or browser storage.
function captureOrigin({message,swipe}:MemoryAction, character:string) {
  const row = floor(message.id);
  const scroller = row?.closest<HTMLElement>(".chat-scroll") ?? document.querySelector<HTMLElement>(".galgame-body");
  const messages = messagesSignal.peek();
  const index = messages.findIndex(m=>m.id===message.id);
  const prior = message.role==="user" ? message : messages[index-1];
  const question = (!message.source || message.source==="chat") && prior?.role==="user" && !prior.is_hidden
    && prior.session_id===message.session_id && prior.branch_id===message.branch_id
    ? prior.swipes.find(s=>s.swipe_index===prior.active_swipe_index) : undefined;
  return {character, session:message.session_id, branch:message.branch_id, message:message.id, swipe:swipe.id,
    updated:message.updated_at, question:question?.id, questionUpdated:prior?.updated_at,
    top:scroller?.scrollTop ?? 0, offset:row && scroller ? row.getBoundingClientRect().top-scroller.getBoundingClientRect().top : null,
    current:captureCharacterContext(message.session_id)};
}

let origin:ReturnType<typeof captureOrigin>|undefined;
export function rememberMemoryOrigin(action:MemoryAction, character:string) {
  const saved = origin = captureOrigin(action, character);
  requestAnimationFrame(()=>{
    const drawer = document.querySelector("dialog.apple-settings-dialog[open]");
    const clear = ()=>{ if(origin===saved) origin=undefined; };
    if (drawer) drawer.addEventListener("close",clear,{once:true});
    else clear();
  });
}

export function memoryOrigin(character:string) {
  const saved=origin;
  if (!saved || saved.character!==character) return;
  const isAvailable=()=>{
    const session=activeSessionSignal.value;
    const row=messagesSignal.value.find(m=>m.id===saved.message);
    return !!(saved.current() && session?.id===saved.session && session.active_branch_id===saved.branch &&
      (!session.library_state || session.library_state==="active") && row && !row.is_hidden &&
      row.session_id===saved.session && row.branch_id===saved.branch && row.updated_at===saved.updated &&
      row.swipes.some(s=>s.swipe_index===row.active_swipe_index && s.id===saved.swipe));
  };
  const available=isAvailable();
  const messages=messagesSignal.value;
  const question=available && saved.question ? messages.find(m=>m.role==="user" && !m.is_hidden &&
    m.session_id===saved.session && m.branch_id===saved.branch && m.updated_at===saved.questionUpdated &&
    m.swipes.some(s=>s.id===saved.question && s.swipe_index===m.active_swipe_index)) : undefined;
  const text=question?.swipes.find(s=>s.id===saved.question)?.display_text.trim();
  return {available, session:saved.session, branch:saved.branch, question:text && text.length<=2000 ? text : "",
    back(close:()=>void) {
      if (!available || !saved.current()) return;
      close();
      requestAnimationFrame(()=>{
        if (!isAvailable() || document.querySelector("dialog.apple-settings-dialog[open]")) return;
        const item=floor(saved.message);
        const scroller=item?.closest<HTMLElement>(".chat-scroll") ?? document.querySelector<HTMLElement>(".galgame-body");
        if (!scroller) { statusNoticeSignal.value="原消息已不在当前视图，无法定位。"; return; }
        scroller.scrollTop=saved.top;
        if (item && saved.offset!==null) {
          scroller.scrollTop+=item.getBoundingClientRect().top-scroller.getBoundingClientRect().top-saved.offset;
          item.querySelector<HTMLElement>(".message-more")?.focus({preventScroll:true});
        }
      });
    }};
}

interface TraceResult {
  recorded: boolean;
  incomplete?: boolean;
  items: Array<{id:string; kind:"live"|"seed"; changed:boolean; text:string}>;
}

interface Props {
  action: MemoryAction;
  close: () => void;
  open: (link:MemoryLink) => void;
  character: string;
}

export function ChatMemoryDialog({action, close, open, character}:Props) {
  const dialog = useRef<HTMLDialogElement>(null);
  const {message, swipe, mode} = action;
  const [traceRead, setTrace] = useState<{scope:string; data:TraceResult}>();
  const [checking, setChecking] = useState(false);
  const scope = JSON.stringify([character,message.session_id,message.branch_id,message.id,swipe.id]);
  const trace = traceRead?.scope === scope ? traceRead.data : undefined;
  const [error, setError] = useState("");
  const [revision, reload] = useState(0);
  const [excerpt, select] = useState("");
  const quote = action.selected || swipe.display_text;
  useLayoutEffect(() => {
    const element = dialog.current!;
    element.showModal();
    return () => element.close();
  }, []);
  useEffect(() => {
    if (mode !== "trace") return;
    let controller = new AbortController();
    function load() {
      controller.abort();
      controller = new AbortController();
      const signal = controller.signal;
      setError("");
      // A foreground check can cross an authorization boundary.
      if (document.hidden) { setTrace(undefined); return; }
      setChecking(true);
      void requestJson<TraceResult>("/api/chat/memory-trace", {
        signal, cache:"no-store", method:"POST", headers:{"Content-Type":"application/json"},
        body:JSON.stringify({character_id:character, session_id:message.session_id,
          branch_id:message.branch_id, message_id:message.id, swipe_id:swipe.id}),
      }).then(result => {
        if (!signal.aborted) setTrace({scope, data:result});
      }).catch(err => {
        if (signal.aborted) return;
        setTrace(undefined);
        setError(typeof err?.detail === "string" ? err.detail : errorText(err,"读取失败，请检查连接与设备权限。"));
      }).finally(() => { if (!signal.aborted) setChecking(false); });
    }
    load();
    window.addEventListener("focus",load);
    document.addEventListener("visibilitychange",load);
    return () => {
      controller.abort();
      window.removeEventListener("focus",load);
      document.removeEventListener("visibilitychange",load);
    };
  }, [action,character,revision]);
  return <dialog ref={dialog} class="modal-dialog chat-memory-source" aria-labelledby="chat-memory-title"
    onCancel={event=>{event.preventDefault();close();}}>
    <div class="dialog-head">
      <h2 id="chat-memory-title" class="dialog-title">{mode==="trace"?"带入的记忆":"记住这件事"}</h2>
      <button type="button" onClick={close}>关闭</button>
    </div>
    <div class="settings-content-pane scroller">
      {mode==="trace" ? <>
        <div class="field-hint">这里只列有记录可查的长期记忆，不含聊天原话、档案和小结。发给模型时可能只用了大意，模型也未必采用。</div>
        {checking && trace && <small role="status">正在重新核对…</small>}
        {error ? <div role="alert">{error} <button onClick={()=>reload(v=>v+1)}>重新读取</button></div>
          : !trace ? <div role="status">正在核对这条回复…</div>
          : !trace.recorded ? <p>当时没有记录，或这条回复已经修改，无法核对。</p>
          : <>
            {trace.incomplete && <p class="field-hint">有记录已移除或未能完整核对，仅显示可确认的部分。</p>}
            {!trace.items.length && !trace.incomplete && <p>这条回复没有带入完整的长期记忆条目。</p>}
            {trace.items.map(item=><article key={item.kind+item.id} class="memory-record">
              <small>{item.kind==="seed"?"角色自带":"活记忆"}</small>
              <p>{item.changed?"内容后来发生了变化，当时的原文未保存。":item.text}</p>
              <button disabled={checking} onClick={()=>{
                rememberMemoryOrigin(action,character);
                open({kind:item.kind,id:item.id});
              }}>查看当前记忆</button>
            </article>)}
          </>}
      </> : <>
        <label class="field-label" for="chat-memory-quote">原话较长，请选中要记下的部分</label>
        <textarea readOnly id="chat-memory-quote" rows={8} value={quote}
          onSelect={e=>{const input=e.currentTarget;select(quote.slice(input.selectionStart,input.selectionEnd).trim());}}/>
        <small class="field-hint">已选 {excerpt.length} / 2000 字。下一步可编辑并确认保存。</small>
        <button class="primary-btn" disabled={!excerpt || excerpt.length>2000}
          onClick={()=>{
            rememberMemoryOrigin(action,character);
            open({kind:"draft",id:"",text:excerpt,message_id:message.id,swipe_id:swipe.id});
          }}>下一步</button>
      </>}
    </div>
  </dialog>;
}
