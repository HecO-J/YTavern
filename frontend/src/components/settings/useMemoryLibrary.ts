import {useEffect,useState} from "preact/hooks";
import {captureCharacterContext} from "../../state/appStore";
import {memoryLibrary as api} from "../../services/apiMemoryLibrary";
import type {MemoryDetail,MemoryKey,MemoryList,MemoryQuery} from "../../types/memoryLibrary";
import {errorText,keyOf} from "./memoryPresentation";

interface Context {character:string; sessionId:string|null; revision:number; revoke:()=>void}
interface Result<T> {key:string;data?:T;error?:string}
function failure(error:unknown,ctx:Context,fallback:string) {
  if ([401,403].includes((error as {status:number}).status)) ctx.revoke();
  return errorText(error,fallback);
}

export function useMemoryList(ctx:Context,query:MemoryQuery,cursor:string,enabled:boolean) {
  const {character,sessionId,revision}=ctx;
  const [state,setState]=useState<Result<MemoryList>>();
  const values={...query,q:query.q?.trim()||undefined,date_from:query.date_from||undefined,date_to:query.date_to||undefined,
    cursor:cursor||undefined,limit:50};
  const key=JSON.stringify([character,sessionId,revision,values,enabled]);
  const dateError=query.date_from&&query.date_to&&query.date_to<query.date_from;
  useEffect(()=>{
    if (!enabled||dateError)return;
    const current=captureCharacterContext(sessionId);
    const controller=new AbortController();
    const timer=window.setTimeout(()=>{
      void api.list(character,values,controller.signal).then(data=>{
        if (!controller.signal.aborted&&current())setState({key,data});
      }).catch(e=>{
        if (!controller.signal.aborted&&current())setState({key,error:failure(e,ctx,"记忆读取失败，请检查连接。")});
      });
    },values.q?180:0);
    return ()=>{clearTimeout(timer);controller.abort();};
  },[key,dateError]);
  return dateError?{error:"结束日期不能早于开始日期。",data:undefined}:state?.key===key?state:undefined;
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
