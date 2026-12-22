import {useEffect, useState} from "preact/hooks";
import {requestJson} from "../../services/apiHttp";
import {captureCharacterContext} from "../../state/appStore";
import type {ChatAttachment} from "../../types";
import type {ContextDraft, ContextPreview} from "../../types/context";

export interface PreviewScope {
  character: string; sessionId: string | null; branch: string; timeline:string; text: string; attachments: ChatAttachment[];
}

interface PreviewState {
  key: string;
  data?: ContextPreview;
  error?: string;
}

// The baseline stays fixed while editing a rule. Never display an older response
// under a new question, branch or configuration.
export function useContextPreview(scope: PreviewScope, changes: ContextDraft | null, revision: number, editing=false) {
  const {sessionId, character, branch, text, attachments} = scope;
  const [result,setResult] = useState<PreviewState>();
  const key = JSON.stringify([character,sessionId,branch,scope.timeline,text,attachments.map(a=>a.id),changes,revision]);
  const enabled = !!sessionId && !!changes;
  useEffect(() => {
    if (!enabled) return;
    const controller = new AbortController();
    const current = captureCharacterContext(sessionId);
    const timer = window.setTimeout(async () => {
      try {
        const data = await requestJson<ContextPreview>("/api/chat/inspect",{
          signal:controller.signal,method:"POST",headers:{"Content-Type":"application/json"},
          body:JSON.stringify({session_id:sessionId,character_id:character,branch_id:branch || undefined,
            draft_text:text,attachments,context_draft:changes}),
        });
        if (controller.signal.aborted) return;
        if (!current() || data.workbench?.character_id !== character || (branch && data.workbench.branch_id !== branch)) {
          setResult({key,error:"对话或服务版本已变化，请重新打开工作台。"});return;
        }
        setResult({key,data});
      } catch (err) {
        const e = err as {detail?:unknown};
        if (!controller.signal.aborted) setResult({key,error:typeof e.detail === "string" ? e.detail : "读取失败，请检查当前对话并重试。"});
      }
    }, editing ? 260 : 100);
    return () => {window.clearTimeout(timer); controller.abort();};
  }, [key,enabled]);
  const match = enabled && key === result?.key ? result : undefined;
  return {data:match?.data,error:match?.error,pending:enabled && !match};
}
