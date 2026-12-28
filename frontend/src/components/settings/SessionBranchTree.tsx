import { uiError } from "../../utils/uiError";
import { useEffect, useRef, useState } from "preact/hooks";
import type { BranchItem, SessionInfo } from "../../types";
import { api } from "../../services/api";
import { useAudioExport } from "../../hooks/useAudioExport";
import { AudioDownloadLinks } from "../AudioDownloadLinks";
import { captureCharacterContext, characterNickname } from "../../state/appStore";
import { ConfirmDeleteButton } from "./SettingsShared";
import { TermTip } from "../TermTip";
import { UiIcon } from "../UiIcon";

interface SessionBranchTreeProps {
  canManage: boolean;
  sessionItem: SessionInfo;
  isCurrentSession: boolean;
  beginSelection: () => () => boolean;
  branches: BranchItem[];
  onBranchesChange: (next: BranchItem[], active?: string) => void;
  onSelectSession: (id: string, success: string) => Promise<void>;
  onSessionReload: () => void;
  flashStatus: (msg: string) => void;
}

export function SessionBranchTree(props: SessionBranchTreeProps) {
  const currentPack = captureCharacterContext();
  const { canManage, sessionItem, isCurrentSession, branches, onBranchesChange, onSelectSession, onSessionReload, flashStatus } = props;
  const [renamingId, setRenamingId] = useState<string | null>(null);
  const [renameDraft, setRenameDraft] = useState("");
  const [previewId, setPreviewId] = useState<string | null>(null);
  const previewRequest = useRef<AbortController | null>(null);
  const [previewState, setPreviewState] = useState<"loading" | "ready" | "error">("ready");
  const [previewData, setPreviewData] = useState<Array<{ id: string; seq: number; role: string; display_text: string }>>([]);
  const audio = useAudioExport(sessionItem.id, sessionItem.active_branch_id);
  const [switching, setSwitching] = useState(false);
  useEffect(() => () => previewRequest.current?.abort(), []);

  function closePreview() {
    previewRequest.current?.abort();
    previewRequest.current = null;
    setPreviewId(null);
    setPreviewData([]);
  }

  async function showPreview(id: string) {
    closePreview();
    const request = new AbortController();
    previewRequest.current = request;
    setPreviewId(id);
    setPreviewState("loading");
    try {
      const res = await api.previewBranch(sessionItem.id, id, request.signal);
      if (request.signal.aborted || !currentPack()) return;
      if (!Array.isArray(res.recent) || (res.branch_id && res.branch_id !== id)) throw new Error("预览与分支不符");
      setPreviewData(res.recent);
      setPreviewState("ready");
    } catch {
      if (!request.signal.aborted && currentPack()) setPreviewState("error");
    } finally {
      if (previewRequest.current === request) previewRequest.current = null;
    }
  }

  const byId = new Map(branches.map((b) => [b.id, b]));
  const activeBrId = sessionItem.active_branch_id;
  const writableBranches = branches.filter((b) => !b.is_checkpoint);
  const roots = writableBranches.filter((b) => !b.parent_branch_id);

  return (
    <div class="session-timeline">
      <div class="timeline-header">
        <span style="font-size:12px;color:var(--text-muted);font-weight:600;">
          <TermTip id="branch_checkpoint" /> ({branches.length})
        </span>
        {canManage && <div style="display:flex;gap:6px;flex-wrap:wrap;">
          <a
            class="btn-like"
            style="font-size:11.5px;padding:3px 8px;"
            href={`/api/sessions/${encodeURIComponent(sessionItem.id)}/export?format=jsonl&branch_id=${encodeURIComponent(activeBrId)}`}
            download={`${sessionItem.title || sessionItem.id}.jsonl`}
          >
            备份对话
          </a>
          <a
            class="btn-like"
            style="font-size:11.5px;padding:3px 8px;"
            href={`/api/sessions/${encodeURIComponent(sessionItem.id)}/export?format=md&branch_id=${encodeURIComponent(activeBrId)}`}
            download={`${sessionItem.title || sessionItem.id}.md`}
          >
            导出文本
          </a>
          <button
            type="button"
            style="font-size:11.5px;padding:3px 8px;"
            disabled={audio.feedback?.pending}
            aria-busy={!!audio.feedback?.pending}
            onClick={async () => {
              const files = await audio.start();
              if (files && currentPack()) flashStatus(files.missing_segments ? "部分录音缺失，已导出其余片段" : "语音与字幕已生成");
            }}
          >
            {audio.feedback?.pending ? "正在导出…" : "导出语音字幕"}
          </button>
        </div>}
      </div>
      {canManage && audio.feedback && <div class="timeline-read" role="status">
        <span>{audio.feedback.notice}</span>
        {audio.feedback.files && <AudioDownloadLinks files={audio.feedback.files} />}
      </div>}

      <div class="timeline-branches">
        {branches.map((b) => {
          const isRoot = !b.parent_branch_id;
          const isMain = roots.length === 1 && roots[0].id === b.id;
          const isActive = b.id === activeBrId;
          const parentName = b.parent_branch_id ? byId.get(b.parent_branch_id)?.name || "上游分支" : "";
          const isRenaming = canManage && renamingId === b.id;

          return (
            <div
              key={b.id}
              class={`branch-record${isActive ? " is-active" : ""}${isRoot ? "" : " has-parent"}`}
            >
              <div class="settings-record-row">
                {isRenaming ? (
                  <div class="settings-record-rename">
                    <input type="text" aria-label="分支名称" value={renameDraft} onInput={(e) => setRenameDraft(e.currentTarget.value)} />
                    <button
                      type="button"
                      class="primary-btn"
                      onClick={async () => {
                        const nm = renameDraft.trim();
                        try {
                          if (nm) {
                            const res = await api.renameBranch(sessionItem.id, b.id, nm);
                            if (!currentPack()) return;
                            onBranchesChange(res.branches);
                            if (isCurrentSession) onSessionReload();
                            flashStatus("分支已重命名");
                          }
                          setRenamingId(null);
                        } catch (err) {
                          if (currentPack()) flashStatus(uiError("重命名分支失败，请重试。", err));
                        }
                      }}
                    >
                      保存
                    </button>
                    <button type="button" onClick={() => setRenamingId(null)}>取消</button>
                  </div>
                ) : (
                  <div class="settings-record-copy">
                    <div class="record-title">
                      <UiIcon name={b.is_checkpoint ? "bookmark" : isRoot ? "timeline" : "branch"} />
                      {b.name}
                      {isMain && <span class="pill-badge is-blue">主线</span>}
                      {b.is_checkpoint ? <span class="pill-badge">只读检查点</span> : null}
                      {isActive && <span class="pill-badge is-ok">当前</span>}
                    </div>
                    <div class="record-meta">
                      {b.message_count ?? "-"} 条消息
                      {parentName && ` · 源自「${parentName}」${b.fork_message_seq != null ? ` #${b.fork_message_seq}` : ""}`}
                    </div>
                  </div>
                )}

                {!isRenaming && (
                  <div class="settings-record-actions">
                    {canManage && (Boolean(b.is_checkpoint) || !isActive || !isCurrentSession) && (
                      <button
                        type="button"
                        class="soft-btn"
                        disabled={switching}
                        onClick={async () => {
                          const selected = props.beginSelection();
                          setSwitching(true);
                          try {
                            if (b.is_checkpoint) {
                              const res = await api.createBranch(sessionItem.id, {
                                name: `${b.name}的分支`,
                                source_branch_id: b.id,
                              });
                              if (!currentPack()) return;
                              onBranchesChange(res.branches, res.active_branch_id ?? res.session.active_branch_id);
                            } else {
                              const res = await api.patchSession(sessionItem.id, { active_branch_id: b.id });
                              if (!currentPack()) return;
                              onBranchesChange(res.branches, res.active_branch_id ?? res.session.active_branch_id);
                            }
                            if (!selected()) return;
                            const message = b.is_checkpoint ? `已从「${b.name}」创建分支` : `已切换至「${b.name}」`;
                            if (!isCurrentSession) await onSelectSession(sessionItem.id, message);
                            else {
                              onSessionReload();
                              flashStatus(message);
                            }
                          } catch (err) {
                            if (selected()) flashStatus(uiError(b.is_checkpoint ? "创建分支失败，请重试。" : "切换分支失败，请重试。", err));
                          } finally {
                            setSwitching(false);
                          }
                        }}
                      >
                        {b.is_checkpoint ? "从此创建分支" : "切换"}
                      </button>
                    )}
                    <button
                      type="button"
                      class="ghost-btn"
                      aria-expanded={previewId === b.id}
                      onClick={() => previewId === b.id ? closePreview() : void showPreview(b.id)}
                    >
                      {previewId === b.id ? "收起" : "预览"}
                    </button>
                    {canManage && <button
                      type="button"
                      onClick={() => {
                        setRenamingId(b.id);
                        setRenameDraft(b.name);
                      }}
                    >
                      改名
                    </button>}
                    {canManage && <ConfirmDeleteButton
                      label="删除"
                      disabled={branches.length <= 1 || (!b.is_checkpoint && writableBranches.length === 1)}
                      onConfirm={async () => {
                        try {
                          const res = await api.deleteBranch(sessionItem.id, b.id);
                          if (!currentPack()) return;
                          if (previewId === b.id) closePreview();
                          onBranchesChange(res.branches, res.active_branch_id);
                          if (isCurrentSession) onSessionReload();
                          flashStatus(`已删除分支「${b.name}」`);
                        } catch (err) {
                          flashStatus(uiError("删除分支失败，请重试。", err));
                        }
                      }}
                    />}
                  </div>
                )}
              </div>

              {previewId === b.id && (
                <div class="branch-preview scroller" aria-busy={previewState === "loading"}>
                  {previewState === "loading" ? <span role="status">正在读取预览…</span> : previewState === "error" ? (
                    <div class="timeline-read" role="alert">未能读取预览。
                      <button type="button" onClick={() => void showPreview(b.id)}>重新读取预览</button>
                    </div>
                  ) : previewData.length === 0 ? (
                    <span style="color:var(--text-muted);">该分支暂无消息。</span>
                  ) : (
                    previewData.slice(-6).map((m) => (
                      <div key={m.id}>
                        <strong>{m.role === "user" ? "你" : characterNickname.value} <span class="mono">#{m.seq}</span></strong>
                        <span>{m.display_text || "这条消息暂无正文"}</span>
                      </div>
                    ))
                  )}
                </div>
              )}
            </div>
          );
        })}
      </div>
    </div>
  );
}
