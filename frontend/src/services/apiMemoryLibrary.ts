import type {MemoryDetail,MemoryEdit,MemoryKey,MemoryList,MemoryQuery,MemoryReceipt} from "../types/memoryLibrary";
import {requestJson} from "./apiHttp";

// Never put queries, drafts or citations in URLs, logs or web storage.
function post<T>(character:string,route:string,body:object,signal?:AbortSignal) {
  return requestJson<T>("/api/memory/v2/library"+route+"?character_id="+encodeURIComponent(character),{
    method:"POST",cache:"no-store",signal,headers:{"Content-Type":"application/json"},body:JSON.stringify(body),
  });
}
export const memoryLibrary = {
  list:(character:string,query:MemoryQuery,signal?:AbortSignal)=>post<MemoryList>(character,"",query,signal),
  detail:(character:string,{kind,id}:MemoryKey,signal?:AbortSignal)=>post<MemoryDetail>(character,"/detail",{kind,id},signal),
  change:(character:string,edit:MemoryEdit&{request_id:string})=>post<MemoryReceipt>(character,"/change",edit),
};
export function memoryRequestId(){
  return Array.from(crypto.getRandomValues(new Uint8Array(16)),n=>n.toString(16).padStart(2,"0")).join("");
}
