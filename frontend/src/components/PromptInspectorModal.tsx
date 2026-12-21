import { useEffect, useRef, useState } from "preact/hooks";
import { api } from "../services/api";
import type { CacheLint, ChatAttachment, PromptInspectResponse } from "../types";
import { CacheCheck, PromptMemoryDiagnostics } from "./PromptMemoryDiagnostics";

import { openDiagnostics, uiError } from "../utils/uiError";

interface PromptInspectorModalProps {
  open: boolean;
  sessionId: string;
  draftText: string;
  attachments?: ChatAttachment[];
  onClose: () => void;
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
const EMPTY_ATTACHMENTS: ChatAttachment[] = [];

export function PromptInspectorModal(props: PromptInspectorModalProps) {
  const { open, sessionId, draftText, attachments = EMPTY_ATTACHMENTS, onClose } = props;
  const dialogRef = useRef<HTMLDialogElement>(null);
  const [data, setData] = useState<PromptInspectResponse | null>(null);
  const [loading, setLoading] = useState(false);
  const [err, setErr] = useState("");
  const [failedLint, setFailedLint] = useState<CacheLint | null>(null);

  const reqSeqRef = useRef(0);

  useEffect(() => {
    const dlg = dialogRef.current;
    if (!dlg) return;
    if (open) {
      if (!dlg.open) dlg.showModal();
      const controller = new AbortController();
      const seq = ++reqSeqRef.current;
      setLoading(true);
      setData(null);
      setFailedLint(null);
      setErr("");
      api
        .inspectPrompt(sessionId, draftText, attachments, controller.signal)
        .then((res) => {
          if (!controller.signal.aborted && reqSeqRef.current === seq) {
            setData(res);
          }
        })
        .catch((e) => {
          if (controller.signal.aborted || reqSeqRef.current !== seq) return;
          if (e?.status === 422 && e.detail?.passed === false && Array.isArray(e.detail.issues)) {
            setFailedLint(e.detail);
          } else {
            setErr(uiError("预览失败，请重试。", e));
          }
        })
        .finally(() => {
          if (!controller.signal.aborted && reqSeqRef.current === seq) {
            setLoading(false);
          }
        });
      return () => controller.abort();
    } else if (dlg.open) {
      ++reqSeqRef.current;
      dlg.close();
    }
  }, [open, sessionId, draftText, attachments]);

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

  const total = Math.max(1, data?.total_estimated_tokens || 1);
  const boundaryIdx = data?.static_prefix_message_count ?? -1;
  const fourLayers = data && "l1" in data.token_breakdown;
  const segments = fourLayers ? LAYERS : SEG_COLORS;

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
        {err && <div class="badge-warn">{err} <button onClick={openDiagnostics}>查看日志</button></div>}
        {failedLint && <div class="settings-group badge-warn" role="alert"><CacheCheck lint={failedLint}/></div>}
        {data && !loading && (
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
                      {seg.label} <span class="mono">{val}</span>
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
