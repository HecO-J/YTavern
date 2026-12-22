import {useEffect, useLayoutEffect, useRef, useState} from "preact/hooks";
import {requestJson} from "../services/apiHttp";
import {type MemoryAction, type MemoryLink} from "../state/memoryLink";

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
  const [trace, setTrace] = useState<TraceResult>();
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
      setTrace(undefined);
      if (document.hidden) return;
      void requestJson<TraceResult>("/api/chat/memory-trace", {
        signal, cache:"no-store", method:"POST", headers:{"Content-Type":"application/json"},
        body:JSON.stringify({character_id:character, session_id:message.session_id,
          branch_id:message.branch_id, message_id:message.id, swipe_id:swipe.id}),
      }).then(result => {
        if (!signal.aborted) setTrace(result);
      }).catch(err => {
        if (signal.aborted) return;
        setError(typeof err.detail === "string" ? err.detail : "读取失败，请检查连接与设备权限。");
      });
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
        {error ? <div role="alert">{error} <button onClick={()=>reload(v=>v+1)}>重新读取</button></div>
          : !trace ? <div role="status">正在核对这条回复…</div>
          : !trace.recorded ? <p>当时没有记录，或这条回复已经修改，无法核对。</p>
          : <>
            {trace.incomplete && <p class="field-hint">有记录已移除或未能完整核对，仅显示可确认的部分。</p>}
            {!trace.items.length && !trace.incomplete && <p>这条回复没有带入完整的长期记忆条目。</p>}
            {trace.items.map(item=><article key={item.kind+item.id} class="memory-record">
              <small>{item.kind==="seed"?"角色自带":"活记忆"}</small>
              <p>{item.changed?"内容后来发生了变化，当时的原文未保存。":item.text}</p>
              <button onClick={()=>open({kind:item.kind,id:item.id})}>查看当前记忆</button>
            </article>)}
          </>}
      </> : <>
        <label class="field-label" for="chat-memory-quote">原话较长，请选中要记下的部分</label>
        <textarea readOnly id="chat-memory-quote" rows={8} value={quote}
          onSelect={e=>{const input=e.currentTarget;select(quote.slice(input.selectionStart,input.selectionEnd).trim());}}/>
        <small class="field-hint">已选 {excerpt.length} / 2000 字。下一步可编辑并确认保存。</small>
        <button class="primary-btn" disabled={!excerpt || excerpt.length>2000}
          onClick={()=>open({kind:"draft",id:"",text:excerpt,message_id:message.id,swipe_id:swipe.id})}>下一步</button>
      </>}
    </div>
  </dialog>;
}
