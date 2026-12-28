import {useEffect,useRef,useState} from "preact/hooks";
import {captureCharacterContext} from "../../state/appStore";
import {memoryLibrary as api} from "../../services/apiMemoryLibrary";
import type {MemoryDetail,MemoryKey,MemoryList,MemoryQuery,MemoryReceipt} from "../../types/memoryLibrary";
import {errorText,keyOf} from "./memoryPresentation";

interface Context {access:string;character:string; sessionId:string|null; revision:number; revoke:()=>void}
interface Result<T> {key:string;data?:T;error?:string}
function failure(error:unknown,ctx:Context,fallback:string) {
  if ([401,403].includes((error as {status:number}).status)) ctx.revoke();
  return errorText(error,fallback);
}

export function useMemoryList(ctx:Context,query:MemoryQuery,cursors:string[],enabled:boolean) {
  const {character,sessionId,revision}=ctx;
  const scope=JSON.stringify([character,sessionId,ctx.access,enabled]);
  const cursor=cursors.at(-1);
  const [state,setState]=useState<Result<MemoryList>&{scope:string}>();
  const repaired=useRef<string[]>();
  const request=useRef(0);
  const byUpdate=query.view!=="timeline";
  const values={...query,q:query.q?.trim()||undefined,date_from:query.date_from||undefined,date_to:query.date_to||undefined,
    date_from_offset:byUpdate&&query.date_from?-new Date(query.date_from+"T00:00:00").getTimezoneOffset():undefined,
    date_to_offset:byUpdate&&query.date_to?-new Date(query.date_to+"T23:59:59").getTimezoneOffset():undefined,
    cursor:cursor||undefined,limit:50};
  const key=JSON.stringify([scope,revision,values]);
  const dateError=query.date_from&&query.date_to&&query.date_to<query.date_from;
  useEffect(()=>{
    if (!enabled||dateError)return;
    const current=captureCharacterContext(sessionId);
    const controller=new AbortController();
    const seq=++request.current;
    const latest=()=>!controller.signal.aborted&&current()&&request.current===seq;
    async function read() {
      // Cursors are signed for a specific library revision. Keep the edited page
      // in place and obtain fresh cursors only on the next page navigation.
      const chain=repaired.current;
      if (!chain || !cursor) return api.list(character,values,controller.signal);
      // Reuse each reissued cursor. Sequential page turns cost one read again.
      let depth=Math.min(cursors.length,chain.length);
      let page=await api.list(character,{...values,cursor:chain[depth-1]},controller.signal);
      while (latest() && page.next_cursor) {
        chain[depth]=page.next_cursor;
        if (depth>=cursors.length) break;
        depth++;
        page=await api.list(character,{...values,cursor:chain[depth-1]},controller.signal);
      }
      return page;
    }
    const timer=window.setTimeout(()=>{
      void read().then(data=>{
        if (!latest())return;
        if(!cursor)repaired.current=undefined;
        setState({scope,key,data});
      }).catch(e=>{
        if (latest())setState({scope,key,error:failure(e,ctx,"记忆读取失败，请检查连接。")});
      });
    },values.q?180:0);
    return ()=>{clearTimeout(timer);controller.abort();};
  },[key,dateError]);

  function patch(receipt:MemoryReceipt) {
    const row=receipt.item;
    if (!row || state?.key!==key || !state.data?.items.some(m=>keyOf(m)===keyOf(row))) return false;
    request.current++;
    if (state.data.revision!==receipt.revision) repaired.current=[];
    const updates=new Map([...(receipt.related ?? []),row].map(m=>[keyOf(m),m]));
    setState({...state,data:{...state.data,revision:receipt.revision,
      items:state.data.items.map(m=>updates.get(keyOf(m))??m)}});
    return true;
  }
  const matching=state?.scope===scope&&enabled&&!dateError;
  return {patch,loading:enabled&&!dateError&&state?.key!==key,
    error:dateError?"结束日期不能早于开始日期。":state?.key===key?state.error:undefined,
    data:matching?state.data:undefined};
}

export function useMemoryRecord(ctx:Context,selection?:MemoryKey) {
  const {character,sessionId,revision}=ctx;
  const [state,setState]=useState<Result<MemoryDetail>>();
  const key=JSON.stringify([character,sessionId,revision,selection&&keyOf(selection)]);
  useEffect(()=>{
    if(!selection){setState(undefined);return;}
    const current=captureCharacterContext(sessionId);
    const controller=new AbortController();
    void api.detail(character,selection,controller.signal).then(data=>{
      if (controller.signal.aborted||!current())return;
      if(keyOf(data.item)!==keyOf(selection)) throw Error("record mismatch");
      setState({key,data});
    }).catch(e=>{
      if(!controller.signal.aborted&&current())setState({key,error:failure(e,ctx,"这条记忆已变化或无法读取。")});
    });
    return ()=>controller.abort();
  },[key]);
  return state?.key===key?state:undefined;
}
