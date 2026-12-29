import {useEffect, useState} from "preact/hooks";
import {signal} from "@preact/signals";
import {requestJson} from "../../services/apiHttp";
import {captureCharacterContext, configAccessRevision} from "../../state/appStore";
import {conversationTarget} from "../../utils/modelSetup";
import type {ChatAttachment, SessionInfo, UserConfig} from "../../types";
import type {ContextDraft, ContextPreview} from "../../types/context";

export interface PreviewScope {
  character: string; sessionId: string | null; branch: string; timeline:string; text: string; attachments: ChatAttachment[];
  config:UserConfig; session:SessionInfo|null; canEdit:boolean;
}

// A preset can be saved in place while the drawer switches back to the workbench.
export const presetRevision = signal(0);

interface PreviewState {
  key: string;
  data?: ContextPreview;
  error?: string;
}

// The baseline stays fixed while editing a rule. Never display an older response
// under a new question, branch or configuration.
export function useContextPreview(scope: PreviewScope, changes: ContextDraft | null, revision: number, editing=false, details=false) {
  const {sessionId, character, branch, text, attachments,config,session,canEdit} = scope;
  const [result,setResult] = useState<PreviewState>();
  const {provider,modelId} = conversationTarget(config,session);
  const model = provider?.models?.find(m=>m.id===modelId);
  const accessRevision = configAccessRevision;
  const includeMessages = canEdit && details;
  const key = JSON.stringify([character,sessionId,branch,scope.timeline,text,attachments.map(a=>a.id),changes,revision,
    session?.profile_id,config.active_provider_id,provider?.id,modelId,provider?.protocol,provider?.revision,model?.capabilities,
    model?.context_window_override,model?.context_window,model?.input_token_limit,model?.output_token_limit,
    model?.thinking_mode,model?.reasoning_effort,config.providers_revision,config.version,config.memory_settings?.auto_summarize,session?.updated_at,
    session?.preset_id,config.active_preset_id,presetRevision.value,accessRevision,canEdit,includeMessages]);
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
            draft_text:text,attachments,include_messages:includeMessages,context_draft:changes}),
        });
        if (controller.signal.aborted || accessRevision!==configAccessRevision) return;
        if (!current() || data.workbench?.character_id !== character || (branch && data.workbench.branch_id !== branch)) {
          setResult({key,error:"对话或服务版本已变化，请重新打开工作台。"});return;
        }
        // Only retain statistics for restricted devices, even with an older server.
        if (!canEdit || data.workbench.redacted) {
          setResult({key,data:{workbench:{...data.workbench,redacted:true},token_breakdown:data.token_breakdown,
            context_budget:data.context_budget,total_estimated_tokens:data.total_estimated_tokens,
            static_prefix_tokens:data.static_prefix_tokens}});
        } else {
          setResult({key,data:includeMessages ? data : {...data,messages:undefined}});
        }
      } catch (err) {
        const e = err as {detail?:unknown};
        if (!controller.signal.aborted && accessRevision===configAccessRevision)
          setResult({key,error:canEdit && typeof e.detail === "string" ? e.detail : "读取失败，请检查当前对话并重试。"});
      }
    }, editing ? 260 : 100);
    return () => {window.clearTimeout(timer); controller.abort();};
  }, [key,enabled]);
  const match = enabled && key === result?.key ? result : undefined;
  return {data:match?.data,error:match?.error,pending:enabled && !match};
}
