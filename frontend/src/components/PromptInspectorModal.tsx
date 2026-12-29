import { useEffect, useLayoutEffect, useRef, useState } from "preact/hooks";
import { watchRemoteAccess } from "../hooks/useRemoteLock";
import { api } from "../services/api";
import { requestJson } from "../services/apiHttp";
import type { CacheLint, PromptInspectResponse, Usage } from "../types";
import { composerDraft } from "../state/conversationDraft";
import { configAccessRevision, configAccessSignal, configSignal, messagesSignal, usageReceipts } from "../state/appStore";
import { getActiveSwipe } from "./chat/messageActions";
import { modelCapacity, strategyLabel, tokens } from "./context/contextFlow";
import { CacheCheck, PromptMemoryDiagnostics } from "./PromptMemoryDiagnostics";

import { openDiagnostics, uiError } from "../utils/uiError";

interface PromptInspectorModalProps {
  open: boolean;
  sessionId: string;
  includeMessages: boolean;
  onClose: () => void;
}

type PreviewCounts = Pick<PromptInspectResponse, "total_estimated_tokens" | "static_prefix_tokens" | "context_budget">;

// Older servers may send extra fields. Only keep numeric counts on a chat device.
function previewCounts({total_estimated_tokens: total, static_prefix_tokens: prefix, context_budget: budget}: PreviewCounts) {
  if (!Number.isSafeInteger(total) || !Number.isSafeInteger(prefix)) throw new Error("预览统计不可用");
  const input = budget?.estimated_input;
  const limit = budget?.input_limit;
  return {
    total, prefix,
    input: Number.isSafeInteger(input) ? input : undefined,
    limit: Number.isSafeInteger(limit) ? limit : undefined,
  };
}

const SEG_COLORS: Array<{ key: string; label: string; color: string }> = [
  { key: "static_base", label: "角色档案", color: "#4e7c8c" },
  { key: "world_info_blue", label: "常驻世界设定", color: "#3e6496" },
  { key: "persona", label: "用户档案", color: "#7665a4" },
  { key: "capsules", label: "记忆胶囊", color: "#9c6d3e" },
  { key: "history", label: "近期完整对话", color: "#4b855e" },
  { key: "world_info_green_rag", label: "相关设定与记忆", color: "#a47a32" },
  { key: "author_and_director", label: "便签和对话指令", color: "#96505b" },
];

const LAYERS = [
  { key: "l1", label: "L1 角色与核心档案", color: "#4e7c8c" },
  { key: "l2", label: "L2 衔接摘要", color: "#7665a4" },
  { key: "l3", label: "L3 对话原话", color: "#4b855e" },
  { key: "l4", label: "L4 本轮动态内容", color: "#a47a32" },
  { key: "song_context", label: "歌单", color: "#3e6496" },
  { key: "plugin_context", label: "插件", color: "#96505b" },
  { key: "author_and_director", label: "便签和对话指令", color: "#9c6d3e" },
];
export function PromptInspectorModal(props: PromptInspectorModalProps) {
  return props.open ? <OpenInspector key={props.sessionId} {...props} /> : null;
}

function previousUsage(sessionId: string) {
  const rows = messagesSignal.value;
  for (let i=rows.length-1; i>=0; i--) {
    const row = rows[i];
    if (row.session_id===sessionId && row.role==="assistant" && !row.is_hidden) {
      const swipe = getActiveSwipe(row);
      if (!swipe) return;
      const receipt = usageReceipts.value.get(swipe.id);
      return {
        cache_write_tokens: receipt?.cache_write_tokens ?? swipe.cache_write_tokens,
        reasoning_tokens: receipt?.reasoning_tokens ?? swipe.reasoning_tokens,
      };
    }
  }
}

function OpenInspector({ sessionId, includeMessages, onClose }: PromptInspectorModalProps) {
  const [access] = useState(configAccessRevision);
  const authorized = access === configAccessSignal.value;
  const [{text: draftText, attachments}] = useState(() => composerDraft.peek());
  const dialogRef = useRef<HTMLDialogElement>(null);
  const [data, setData] = useState<(PromptInspectResponse & {usage?: Partial<Usage>}) | null>(null);
  const [counts, setCounts] = useState<ReturnType<typeof previewCounts>>();
  const [loading, setLoading] = useState(true);
  const [err, setErr] = useState("");
  const [failedLint, setFailedLint] = useState<CacheLint | null>(null);

  useLayoutEffect(() => {
    const dlg = dialogRef.current;
    if (!dlg || !authorized || access !== configAccessRevision) return;
    if (!dlg.open) dlg.showModal();
    const stopWatching = watchRemoteAccess();
    const controller = new AbortController();
    const current = () => !controller.signal.aborted && access === configAccessRevision;
    // An empty context draft selects the read-only, offline preview on the server.
    const preview = includeMessages
      ? api.inspectPrompt(sessionId, draftText, attachments, controller.signal)
        .then(res => { if (current()) setData(res); })
      : requestJson<PreviewCounts>("/api/chat/inspect", {
          method: "POST", headers: {"Content-Type": "application/json"}, signal: controller.signal,
          body: JSON.stringify({session_id: sessionId, draft_text: draftText, attachments, context_draft: {}, include_messages: false}),
        }).then(res => { if (current()) setCounts(previewCounts(res)); });
    void preview
      .catch((e) => {
        if (!current()) return;
        if (!includeMessages) {
          setErr("试算失败，请稍后重试。");
        } else if (e?.status === 422 && e.detail?.passed === false && Array.isArray(e.detail.issues)) {
          setFailedLint(e.detail);
        } else if (e?.status === 422 && typeof e.detail === "string" && e.detail.startsWith("上下文长度超出本轮预算")) {
          setErr("上下文长度超出本轮预算，请缩短消息、减少附件或检查模型容量与回复上限。");
        } else {
          setErr(uiError("预览失败，请重试。", e));
        }
      })
      .finally(() => {
        if (current()) setLoading(false);
      });
    return () => {
      stopWatching();
      controller.abort();
    };
  }, [sessionId, draftText, attachments, authorized, includeMessages]);

  useEffect(() => {
    const dlg = dialogRef.current;
    if (!dlg || "closedBy" in HTMLDialogElement.prototype) return;
    let downOutside = false;
    const isOutside = (e: PointerEvent) => {
      const r = dlg.getBoundingClientRect();
      return e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom;
    };
    const onDown = (e: PointerEvent) => {
      downOutside = isOutside(e);
    };
    const onUp = (e: PointerEvent) => {
      if (downOutside && isOutside(e)) dlg.close();
    };
    dlg.addEventListener("pointerdown", onDown);
    dlg.addEventListener("pointerup", onUp);
    return () => {
      dlg.removeEventListener("pointerdown", onDown);
      dlg.removeEventListener("pointerup", onUp);
    };
  }, []);

  if (!authorized) return null;
  const total = Math.max(1, data?.total_estimated_tokens || 1);
  const boundaryIdx = data?.static_prefix_message_count ?? -1;
  const fourLayers = data && "l1" in data.token_breakdown;
  const segments = fourLayers ? LAYERS : SEG_COLORS;
  const budget = data?.context_budget;
  const capacity = modelCapacity(budget);
  const strategy = budget?.window_strategy ?? configSignal.value?.memory_settings?.window_strategy;
  const responseUsage = data?.usage;
  const hasReceipt = responseUsage?.cache_write_tokens != null || responseUsage?.reasoning_tokens != null;
  const usage = hasReceipt ? responseUsage : includeMessages ? previousUsage(sessionId) : undefined;

  return (
    <dialog
      ref={dialogRef}
      class="modal-dialog"
      aria-labelledby="inspector-title"
      onClose={() => {
        if (dialogRef.current) dialogRef.current.returnValue = "";
        onClose();
      }}
      {...({ closedby: "any" } as Record<string, unknown>)}
    >
      <div class="dialog-head">
        <h2 id="inspector-title" class="dialog-title">
          待发送的内容
        </h2>
        <button type="button" autofocus onClick={() => dialogRef.current?.close()}>
          关闭
        </button>
      </div>

      <div class="settings-content-pane scroller">
        {loading && <p>正在计算长度…</p>}
        {err && <div class="badge-warn">{err} {includeMessages && <button onClick={openDiagnostics}>查看日志</button>}</div>}
        {!includeMessages && counts && <div class="settings-group">
          <p class="field-hint">只读设备仅显示试算统计，不展示原文和来源。</p>
          <div>总计约 {tokens(counts.total)} · 静态可缓存前缀 {tokens(counts.prefix)}</div>
          {counts.input != null && counts.limit != null &&
            <div>本轮预估输入 / 有效输入上限　{counts.input} / {counts.limit} tokens</div>}
        </div>}
        {includeMessages && failedLint && <div class="settings-group badge-warn" role="alert"><CacheCheck lint={failedLint}/></div>}
        {includeMessages && data && !loading && (
          <>
            <div class="settings-group">
              <div style="display:flex;justify-content:space-between;flex-wrap:wrap;gap:8px;align-items:center;">
                <span class="mono" style="font-size:13px;">
                  总计约 <strong>{data.total_estimated_tokens}</strong> tokens · 静态可缓存前缀{" "}
                  <strong>{data.static_prefix_tokens}</strong> ({Math.round((data.static_prefix_tokens / total) * 100)}%)
                </span>
                <span class="mono" style="font-size:12px;color:var(--text-muted);">
                  {data.model_id} · 校准系数 {data.token_scale}
                </span>
              </div>

              {budget && <div class="field-hint">
                <div>模型标称容量（{capacity.source}{capacity.inputOnly?" · 仅输入":""}） {capacity.value ? tokens(capacity.value) : "未知"}</div>
                <div>聊天预算目标 {tokens(budget.target)} · {strategyLabel(strategy)}</div>
                <strong>本轮预估输入 / 有效输入上限　{budget.estimated_input} / {budget.input_limit} tokens</strong>
                {budget.input_limit < budget.target && "（已按模型容量收紧）"}
                <div>有效上限已考虑回复预留{budget.reserved_output_tokens!=null && " "+tokens(budget.reserved_output_tokens)}
                  和安全余量{budget.safety_margin_tokens!=null && " "+tokens(budget.safety_margin_tokens)}。</div>
                <div>已计入消息格式与图片余量，实际用量以服务商回执为准。</div>
                <div>保留 {budget.retained_user_messages} 条用户侧消息（含本轮和自动提示）。
                  {budget.summary_pending && "后台整理中。"}
                  {budget.removed_for_window > 0 && `原话窗口移出 ${budget.removed_for_window} 轮。`}
                  {budget.removed_for_capacity > 0 && `整轮预算另移出 ${budget.removed_for_capacity} 轮。`}
                  {budget.song_reduced && "已精简歌单。"}
                  {budget.plugin_omitted && "本轮略去插件补充内容。"}
                </div>
              </div>}
              {(usage?.cache_write_tokens!=null || usage?.reasoning_tokens!=null) && <div class="field-hint">
                {hasReceipt ? "服务商回执" : "上轮回复回执"}
                {usage.cache_write_tokens!=null && " · 缓存写入 "+tokens(usage.cache_write_tokens)}
                {usage.reasoning_tokens!=null && " · 推理 "+tokens(usage.reasoning_tokens)}
              </div>}
              <div class="token-stack-bar" role="img" aria-label="各部分占比">
                {segments.map((seg) => {
                  const val = data.token_breakdown[seg.key] || 0;
                  if (val <= 0) return null;
                  const pct = Math.max(2, (val / total) * 100);
                  return (
                    <div
                      key={seg.key}
                      style={`width:${pct.toFixed(1)}%;background:${seg.color};`}
                      title={`${seg.label}: ${val} tokens`}
                    />
                  );
                })}
              </div>

              <div style="display:flex;flex-wrap:wrap;gap:10px;font-size:12px;">
                {segments.map((seg) => {
                  const val = data.token_breakdown[seg.key] || 0;
                  return (
                    <span key={seg.key} style="display:inline-flex;align-items:center;gap:5px;">
                      <span style={`width:9px;height:9px;border-radius:2px;background:${seg.color};display:inline-block;`} />
                      {seg.label} <span class="mono">{val} · {Math.round(val * 100 / total)}%</span>
                    </span>
                  );
                })}
              </div>

              {data.cache_lint_warnings.length > 0 ? (
                <div class="badge-warn">
                  {data.cache_lint_warnings.map((w, i) => (
                    <div key={i}>⚠ {w}</div>
                  ))}
                </div>
              ) : !fourLayers && (
                <div style="font-size:12px;color:var(--text-ok);">
                  固定设定排在前面，可重复利用缓存。
                </div>
              )}

              {(data.activated_world_info.length > 0 || data.activated_capsules.length > 0) && (
                <div style="display:flex;flex-direction:column;gap:6px;">
                  <div style="display:flex;flex-wrap:wrap;gap:6px;">
                    {(data.activated_world_info_details || []).map((w) => (
                      <span key={w.label} class="pill-badge is-ok">
                        匹配的世界设定「{w.label}」
                        {w.matched_keys.length > 0 ? ` [${w.matched_keys.join(", ")}]` : ""}
                      </span>
                    ))}
                    {!(data.activated_world_info_details?.length) &&
                      data.activated_world_info.map((w) => (
                        <span key={w} class="pill-badge is-ok">
                          匹配的世界设定「{w}」
                        </span>
                      ))}
                  </div>
                  {(data.activated_capsule_details || []).map((cap) => (
                    <div key={cap.id} class="pill-badge is-blue" style="white-space:normal;border-radius:10px;padding:4px 10px;">
                      <span>
                        记忆召回 ({cap.source} · {cap.score}): {cap.summary_text}
                        {cap.matched_keywords.length > 0 ? ` [${cap.matched_keywords.join("/")}]` : ""}
                      </span>
                    </div>
                  ))}
                </div>
              )}
            </div>

            {fourLayers && <PromptMemoryDiagnostics data={data} />}
            <div class="settings-group">
              <h3 class="section-heading">发送给模型的消息 ({data.messages.length} 段)</h3>
              <div class="inspector-msgs scroller">
                {data.messages.map((m, idx) => (
                  <div key={idx}>
                    {boundaryIdx > 0 && idx === boundaryIdx && (
                      <div class="cache-boundary-divider mono">
                        可复用内容到这里结束
                      </div>
                    )}
                    <div class="inspector-msg-row">
                      <div class="mono" style="font-weight:700;margin-bottom:4px;color:var(--accent-primary);">
                        [{idx + 1}] role={m.role} ({m.content.length} 字)
                      </div>
                      <div>{m.content}</div>
                    </div>
                  </div>
                ))}
              </div>
            </div>
          </>
        )}
      </div>
    </dialog>
  );
}
