import { useCallback, useEffect, useLayoutEffect, useRef, useState } from "preact/hooks";
import { ASR_QUEUE_FULL_HINT, type TranscriptionHint } from "../hooks/useAsrRecorder";
import { api } from "../services/api";
import { composerDraft, dismissFailedSend, draftStillReferences } from "../state/conversationDraft";
import type { AudioDownloads } from "../hooks/useAudioExport";
import { AudioDownloadLinks } from "./AudioDownloadLinks";
import { activeCharacterSignal, activeSessionSignal, captureCharacterContext, characterNickname, failedReplySignal,
  admissionPendingSignal, clearReplyFailure, configSignal, draftAcceptedSignal, failedSendSignal, stoppingSignal,
  messagesSignal, openingSessionSignal, readingHistorySignal, reconnectingSignal, speechGapSignal, timelineGeneration } from "../state/appStore";
import type { ChatAttachment, QuickReplyItem } from "../types";
import { ComposerFunctionMenu, ComposerPlusMenu } from "./ComposerPopoverMenus";
import { ModelQuickMenu } from "./ModelQuickMenu";
import { QuickReplies } from "./QuickReplies";
import { songRound } from "../services/songGames";

import { UiIcon } from "./UiIcon";
import { safeUploadUrl } from "../utils/safeUrl";
import { uiError, openDiagnostics } from "../utils/uiError";
import { handleStarlightSheenLeave, handleStarlightSheenMove } from "../utils/glassSheen";

const MAX_ATTACHMENTS = 6;
interface FileBatch {
  files: File[];
  progress: number;
  request?: AbortController;
}

interface ComposerBarProps {
  draft?: string;
  draftText?: string;
  attachments?: ChatAttachment[];
  canManageHistory?: boolean;
  onRetrySend: () => void;
  onRestoreSend: () => void;
  quickReplies: QuickReplyItem[];
  activeModelId: string;
  needsModelKey?: boolean;
  onSetSessionModel?: (id: string, profileId: string) => Promise<void>;
  authorNoteOpen: boolean;
  authorNoteDraft: string;
  hasAuthorNote: boolean;
  autoPlayTts: boolean;
  ttsUnavailable?: boolean;
  isBusy: boolean;
  isSpeaking: boolean;
  pendingSpeech?: boolean;
  hasActiveSession: boolean;
  statusNotice: string;
  downloads?: AudioDownloads;
  onRetryReply: (id: string) => void;
  onDismissNotice?: () => void;
  asrEnabled?: boolean;
  isRecordingAsr?: boolean;
  asrQueueFull?: boolean;
  recordingHint?: string | TranscriptionHint;
  onAsrPointerDown?: (pointer: number) => void;
  onAsrPointerUp?: (pointer: number) => void;
  onAsrCancel?: (pointer: number) => void;
  onDraftChange: (v: string) => void;
  onAttachmentsChange: (next: ChatAttachment[]) => void;
  onSend: (textOverride?: string) => void;
  onAbort: () => void;
  onAuthorNoteDraftChange: (v: string) => void;
  onSaveAuthorNote: () => Promise<void>;
  onToggleAuthorNote: () => void;
  onOpenInspector: () => void;
  onToggleAutoPlayTts: (nextVal: boolean) => void;
  onQuickCreateBranch: (isCheckpoint: boolean) => void;
  onOpenSettingsTab: (tab: "model" | "sessions" | "voice" | "quick" | "preset" | "world_info") => void;
  onUploadError: (msg: string) => void;
  onTypingActivity?: (typing: boolean) => void;
}

/** Bind typing-attention listeners exclusively to `#chat-composer-input`. */
export function bindComposerTyping(
  input: HTMLTextAreaElement,
  onTypingActivity?: (typing: boolean) => void,
): () => void {
  if (!onTypingActivity || input.id !== "chat-composer-input") return () => {};
  const emitFromValue = () => onTypingActivity(input.value.trim().length > 0);
  const onFocus = () => {
    if (input.value.trim().length > 0) onTypingActivity(true);
  };
  const onBlur = () => onTypingActivity(false);
  input.addEventListener("input", emitFromValue);
  input.addEventListener("focus", onFocus);
  input.addEventListener("blur", onBlur);
  return () => {
    input.removeEventListener("input", emitFromValue);
    input.removeEventListener("focus", onFocus);
    input.removeEventListener("blur", onBlur);
  };
}

export function ComposerBar(props: ComposerBarProps) {
  const {
    canManageHistory = true, quickReplies, activeModelId, authorNoteOpen, authorNoteDraft, hasAuthorNote, autoPlayTts,
    isBusy, isSpeaking, hasActiveSession, statusNotice, asrEnabled = false, isRecordingAsr = false,
    onAsrPointerDown, onAsrPointerUp, onDraftChange, onAttachmentsChange, onSend, onAbort,
    onAuthorNoteDraftChange, onSaveAuthorNote, onToggleAuthorNote, onOpenInspector, onToggleAutoPlayTts,
    onQuickCreateBranch, onOpenSettingsTab, onUploadError, onTypingActivity,
  } = props;

  const draftText = props.draft ?? props.draftText ?? composerDraft.value.text;
  const attachments = props.attachments ?? composerDraft.value.attachments;
  const stopping = stoppingSignal.value;
  const admitting = admissionPendingSignal.value;
  const busy = stopping || isBusy || admitting;
  const [waiting, setWaiting] = useState(false);
  useEffect(() => {
    if (!waiting) return;
    if (!busy) { setWaiting(false); return; }
    const timer = window.setTimeout(() => setWaiting(false), 2200);
    return () => window.clearTimeout(timer);
  }, [waiting, busy]);
  const textareaRef = useRef<HTMLTextAreaElement>(null);
  const lastFill = useRef<{ text: string; value: string; time: number }>();
  const [quickPreview, setQuickPreview] = useState<QuickReplyItem | null>(null);
  const [savingNoteFor, setSavingNoteFor] = useState<number | null>(null);
  const timeline = timelineGeneration.value;
  const savingNote = savingNoteFor === timeline;
  const growMirrorRef = useRef<HTMLDivElement>(null);
  const imgInputRef = useRef<HTMLInputElement>(null);
  const fileInputRef = useRef<HTMLInputElement>(null);
  const plusBtnRef = useRef<HTMLButtonElement>(null);
  const plusMenuRef = useRef<HTMLDivElement>(null);
  const plusGroupRef = useRef<HTMLDivElement>(null);
  const fnBtnRef = useRef<HTMLButtonElement>(null);
  const fnMenuRef = useRef<HTMLDivElement>(null);
  const fnGroupRef = useRef<HTMLDivElement>(null);
  const modelBtnRef = useRef<HTMLButtonElement>(null);
  const [modelAnchor, setModelAnchor] = useState<typeof modelBtnRef | null>(null);
  const dismissModels = useCallback(() => setModelAnchor(null), []);
  useLayoutEffect(dismissModels, [timeline]);
  const manageModels = props.canManageHistory === true && !!props.onSetSessionModel;
  function openModels(anchor: typeof modelBtnRef) {
    if (manageModels && (props.needsModelKey || !activeModelId || !configSignal.peek()?.providers?.length)) {
      onOpenSettingsTab("model");
    } else setModelAnchor(previous => previous === anchor ? null : anchor);
  }

  const [uploading, setUploading] = useState("");
  const batchRef = useRef<FileBatch | null>(null);
  const latestAttachments = useRef(attachments);
  latestAttachments.current = attachments;
  const [dragOver, setDragOver] = useState(false);
  const [customHeightPx, setCustomHeightPx] = useState<number | null>(null);
  useLayoutEffect(() => {
    setCustomHeightPx(null);
    if (textareaRef.current) textareaRef.current.style.height = "";
  }, [draftAcceptedSignal.value]);
  const resizeDragRef = useRef<{ startY: number; startH: number } | null>(null);
  const onTypingActivityRef = useRef(onTypingActivity);
  onTypingActivityRef.current = onTypingActivity;
  const hadDraftRef = useRef(Boolean(draftText.trim()));
  const [docAccept, setDocAccept] = useState(".docx,.txt,.md,.json,.csv,.py,.js,.ts,.tsx,.yaml,.yml,.log,.srt,.xml,.html");

  useEffect(() => {
    const el = textareaRef.current;
    if (!el) return;
    const unbind = bindComposerTyping(el, (typing) => onTypingActivityRef.current?.(typing));
    return () => {
      unbind();
      onTypingActivityRef.current?.(false);
    };
  }, []);

  useEffect(() => {
    const hasDraft = Boolean(draftText.trim());
    if (hadDraftRef.current && !hasDraft) {
      onTypingActivityRef.current?.(false);
    }
    hadDraftRef.current = hasDraft;
  }, [draftText]);

  const currentPack = activeCharacterSignal.value?.id;
  useEffect(() => {
    if (!currentPack) return;
    const controller = new AbortController();
    void api.getAttachmentCapabilities(controller.signal).then((cap) => {
      if (controller.signal.aborted || !Array.isArray(cap.extensions)) return;
      const textExts = cap.extensions.filter((e) => ![".png", ".jpg", ".jpeg", ".webp", ".gif"].includes(e));
      if (textExts.length) setDocAccept(textExts.join(","));
    }).catch(() => {});
    return () => controller.abort();
  }, [currentPack]);

  useEffect(() => {
    const onWinResize = () => {
      const maxH = Math.max(80, Math.round(window.innerHeight * 0.42));
      setCustomHeightPx((cur) => (cur !== null && cur > maxH ? maxH : cur));
    };
    window.addEventListener("resize", onWinResize);
    return () => window.removeEventListener("resize", onWinResize);
  }, []);

  useEffect(() => {
    const ta = textareaRef.current;
    if (!ta) return;
    if (!draftText && customHeightPx === null) ta.style.height = "";
    if (growMirrorRef.current) growMirrorRef.current.dataset.replicatedValue = draftText;
  }, [draftText, customHeightPx]);

  function cancelUpload() {
    const pending = batchRef.current;
    batchRef.current = null;
    pending?.request?.abort();
    setUploading("");
  }

  function discardUnused(file: ChatAttachment, pack: string) {
    if (!file.draft_token || !file.stored_name || !pack || draftStillReferences(file)) return;
    const current = captureCharacterContext(activeSessionSignal.peek()?.id ?? null);
    void api.discardDraftUpload(file, pack).catch(() => {
      if (current()) onUploadError("附件已从草稿移除，电脑上的副本可能仍保留。");
    });
  }

  useLayoutEffect(() => {
    setUploading("");
    setDragOver(false);
    return () => {
      const pending = batchRef.current;
      batchRef.current = null;
      pending?.request?.abort();
    };
  }, [timelineGeneration.value, hasActiveSession]);

  async function processFiles(files: FileList | File[]) {
    const session = activeSessionSignal.peek();
    const current = captureCharacterContext(session?.id ?? null);
    if (!files.length || !hasActiveSession || !current()) return;
    const pack = session?.character_id || activeCharacterSignal.peek()?.id || "";
    const queued = batchRef.current;
    if (queued) {
      queued.files = queued.files.concat(Array.from(files));
      setUploading(`附件 ${queued.progress}/${queued.files.length}`);
      return;
    }
    const batch: FileBatch = { files: Array.from(files), progress: 0 };
    batchRef.current = batch;
    const active = () => batchRef.current === batch && current();
    const errors: string[] = [];
    try {
      while (active() && batch.progress < batch.files.length) {
        if (latestAttachments.current.length >= MAX_ATTACHMENTS) {
          errors.push(`每条消息最多 ${MAX_ATTACHMENTS} 个附件，其余 ${batch.files.length - batch.progress} 个未上传。`);
          break;
        }
        const file = batch.files[batch.progress++];
        setUploading(`附件 ${batch.progress}/${batch.files.length}`);
        const request = new AbortController();
        batch.request = request;
        const timeout = window.setTimeout(() => request.abort(), 90000);
        try {
          const uploaded = await api.uploadAttachment(file, request.signal, pack);
          if (!active()) { discardUnused(uploaded, pack);return; }
          if (latestAttachments.current.length >= MAX_ATTACHMENTS) {
            discardUnused(uploaded, pack);
            errors.push(`草稿已满，每条消息最多 ${MAX_ATTACHMENTS} 个附件。`);
            break;
          }
          const next = [...latestAttachments.current, uploaded];
          latestAttachments.current = next;
          onAttachmentsChange(next);
        } catch (err) {
          if (!active()) return;
          const name = file.name.length > 24 ? file.name.slice(0, 16) + "…" + file.name.slice(-7) : file.name;
          const reason = !file.size ? "文件是空的。" : file.size > 15 * 1024 * 1024 ? "文件超过了 15 MB。" :
            request.signal.aborted ? "上传超时，请重试。" : uiError("上传失败，请检查格式后重试。", err);
          errors.push(`${name} · ${reason}`);
        } finally {
          window.clearTimeout(timeout);
          batch.request = undefined;
        }
      }
      if (active() && errors.length) onUploadError(errors.length === 1 ? errors[0] : `${errors[0]} 另有 ${errors.length - 1} 项未完成。`);
    } finally {
      if (batchRef.current === batch) {
        batchRef.current = null;
        setUploading("");
      }
    }
  }

  function submitCurrent() {
    if (busy) { setWaiting(true); return; }
    if (batchRef.current || uploading || openingSessionSignal.peek() || !hasActiveSession ||
        (!draftText.trim() && attachments.length === 0)) return;
    onTypingActivityRef.current?.(false);
    const returnFocus = document.activeElement?.matches(".send-circle-btn");
    onSend();
    if (returnFocus && document.activeElement?.matches(".send-circle-btn")) textareaRef.current?.focus();
  }

  const round = songRound.value;
  const lyricInput = round?.kind === "relay" && round.phase !== "playing";
  const answerInput = round?.kind === "guess";
  const visibleQuick = lyricInput || answerInput ? [] : quickReplies.filter((qr) => qr.enabled !== false);
  const quickDisabled = !!(openingSessionSignal.value || busy || uploading || !hasActiveSession);
  useLayoutEffect(() => {
    setQuickPreview(null);
    lastFill.current = undefined;
  }, [timelineGeneration.value, activeSessionSignal.value?.id, round, quickDisabled]);
  function fillQuick(text: string) {
    setQuickPreview(null);
    const prior = lastFill.current;
    const time = performance.now();
    if (prior?.text === text && time - prior.time < 500 && prior.value === draftText) return;
    const value = draftText ? `${draftText} ${text}` : text;
    lastFill.current = {text, time, value};
    onDraftChange(value);
    textareaRef.current?.focus();
  }
  const failure = failedReplySignal.value;
  const rejected = failedSendSignal.value;
  const modelSettings = failure && ["key_missing", "credential", "billing", "model", "format", "request", "connection", "vision"].includes(failure.code);
  const opening = !!openingSessionSignal.value;
  const transcription = typeof props.recordingHint === "object" ? props.recordingHint : undefined;
  const queueFull = props.asrQueueFull ?? transcription?.full ?? props.recordingHint === ASR_QUEUE_FULL_HINT;
  const activity = stopping ? "正在停止…" : admitting ? "发送中…" : (typeof props.recordingHint === "string" ? props.recordingHint : transcription?.label) || (opening ? "切换中…" : reconnectingSignal.value ? "重连中…" :
    isSpeaking ? "语音中…" : isBusy ? "回复中…" : props.pendingSpeech ? (speechGapSignal.value ? "等下一句…" : "准备朗读…") : "");
  const canRetry = canManageHistory && failure && !busy && !opening && messagesSignal.value.some(m => m.id === failure.messageId &&
    m.role === "assistant" && m.swipes.some(sw => sw.swipe_index === m.active_swipe_index && sw.id === failure.swipeId));
  const diagnostics = /失败|没能|无法|请检查|请稍后|请重试|麦克风/.test(statusNotice);
  const canSend = !opening && !busy && !uploading && hasActiveSession && (draftText.trim().length > 0 || attachments.length > 0);

  return (
    <>
      <div class="composer-dock-floating">
        <div class="composer-inner">
          <div class="composer-context">
            {waiting && busy && <div class="composer-notice" role="status">请稍候，当前输入已保留。完成后按 Enter 发送。</div>}
            {rejected && <div class="badge-warn composer-notice" role="alert">
              <span class="notice-text">{rejected.notice}{rejected.restored ? "已放回草稿。" : rejected.draft.text.slice(0, 64)}</span>
              <div class="notice-actions">
                <button type="button" disabled={busy || opening} onClick={props.onRetrySend}>重试发送</button>
                {!rejected.restored && <button type="button" disabled={opening} onClick={props.onRestoreSend}>放回草稿</button>}
              </div>
              <button type="button" class="notice-dismiss" aria-label="关闭发送提示"
                onClick={dismissFailedSend}><UiIcon name="close" /></button>
            </div>}
            {failure && <div class="badge-warn composer-notice" role="alert">
              <span class="notice-text">{failure.notice}</span>
              <div class="notice-actions">
                {canManageHistory && modelSettings && <button type="button" onClick={() => onOpenSettingsTab("model")}>模型设置</button>}
                {canManageHistory && failure.code === "preset_rule" && <button type="button" onClick={() => onOpenSettingsTab("preset")}>查看预设</button>}
                {canManageHistory && failure.code === "world_rule" && <button type="button" onClick={() => onOpenSettingsTab("world_info")}>查看世界设定</button>}
                {canRetry && <button type="button" onClick={() => props.onRetryReply(failure.messageId)}>重试回复</button>}
                {canManageHistory
                  ? <button type="button" onClick={openDiagnostics}>查看日志</button>
                  : <button type="button" onClick={() => textareaRef.current?.focus()}>返回输入框</button>}
              </div>
              <button type="button" class="notice-dismiss" aria-label={statusNotice && statusNotice !== failure.notice ? "关闭回复提示" : "关闭提示"}
                onClick={clearReplyFailure}><UiIcon name="close" /></button>
            </div>}
            {statusNotice && statusNotice !== failure?.notice && <div class="badge-warn composer-notice" role="status">
              <span class="notice-text">{statusNotice}</span>
              <div class="notice-actions">
                {props.downloads && <AudioDownloadLinks files={props.downloads} />}
                {diagnostics && !failure && (canManageHistory
                  ? <button type="button" onClick={openDiagnostics}>查看日志</button>
                  : <button type="button" onClick={() => textareaRef.current?.focus()}>返回输入框</button>)}
              </div>
              {props.onDismissNotice && <button type="button" class="notice-dismiss" aria-label="关闭提示"
                onClick={props.onDismissNotice}><UiIcon name="close" /></button>}
            </div>}

            {quickPreview && !quickDisabled && visibleQuick.some(q => q.id === quickPreview.id && q.text === quickPreview.text) && (
              <div class="composer-notice" role="group" aria-label="快捷回复预览">
                <span class="notice-text quick-preview-text">{quickPreview.text}</span>
                <div class="notice-actions">
                  <button type="button" onClick={() => fillQuick(quickPreview.text)}>填入草稿</button>
                  <button type="button" onClick={() => { setQuickPreview(null); onSend(quickPreview.text); }}>发送这句</button>
                </div>
                <button type="button" class="notice-dismiss" aria-label="取消快捷回复" onClick={() => setQuickPreview(null)}>
                  <UiIcon name="close" />
                </button>
              </div>
            )}
            {(visibleQuick.length > 0 || readingHistorySignal.value) && (
              <div class="composer-shortcuts">
                {visibleQuick.length > 0 && <QuickReplies items={visibleQuick}
                  disabled={quickDisabled}
                  onChoose={qr => {
                    if (qr.send_mode === "fill") fillQuick(qr.text);
                    else if (qr.label !== qr.text) setQuickPreview(qr);
                    else { setQuickPreview(null); onSend(qr.text); }
                  }} />}
                {readingHistorySignal.value && (
                  <button type="button" class="return-latest" aria-label="回到最新消息"
                    onClick={() => { readingHistorySignal.value = false; }}>
                    <UiIcon name="chevron" />最新消息
                  </button>
                )}
              </div>
            )}

            {canManageHistory && authorNoteOpen && hasActiveSession && (
              <div class="author-note-bar">
                <input
                  type="text"
                  placeholder="写下这次对话的场景或提醒"
                  value={authorNoteDraft}
                  readOnly={savingNote}
                  onInput={(e) => onAuthorNoteDraftChange(e.currentTarget.value)}
                />
                <button type="button" class="primary-btn" disabled={savingNote} onClick={async () => {
                  setSavingNoteFor(timeline);
                  try { await onSaveAuthorNote(); }
                  finally { setSavingNoteFor(current => current === timeline ? null : current); }
                }}>{savingNote ? "保存中…" : "保存便签"}</button>
              </div>
            )}
          </div>

          <form
            class={`composer-capsule ${dragOver ? "is-dragover" : ""}`}
            onPointerMove={handleStarlightSheenMove}
            onPointerLeave={handleStarlightSheenLeave}
            onSubmit={(e) => { e.preventDefault(); submitCurrent(); }}
            onDragOver={(e) => { e.preventDefault(); setDragOver(true); }}
            onDragLeave={() => setDragOver(false)}
            onDrop={(e) => {
              e.preventDefault();
              setDragOver(false);
              if (e.dataTransfer?.files?.length) void processFiles(e.dataTransfer.files);
            }}
          >
            <button
              type="button"
              class="composer-resize-handle"
              aria-label="调节输入框高度"
              aria-controls="chat-composer-input"
              aria-description="使用上下方向键调节，按 Home 恢复自动高度"
              title="上下拖动或按方向键调整高度，双击或按 Home 还原"
              onKeyDown={(e) => {
                if (e.key === "Home") {
                  e.preventDefault();
                  setCustomHeightPx(null);
                } else if (e.key === "ArrowUp" || e.key === "ArrowDown") {
                  e.preventDefault();
                  const height = textareaRef.current?.offsetHeight ?? 44;
                  const max = Math.max(80, Math.round(window.innerHeight * 0.42));
                  setCustomHeightPx(Math.max(44, Math.min(max, height + (e.key === "ArrowUp" ? 24 : -24))));
                }
              }}
              onDblClick={() => setCustomHeightPx(null)}
              onPointerDown={(e) => {
                if (e.button !== 0 || !textareaRef.current) return;
                e.preventDefault();
                e.currentTarget.setPointerCapture(e.pointerId);
                resizeDragRef.current = {
                  startY: e.clientY,
                  startH: textareaRef.current.getBoundingClientRect().height,
                };
              }}
              onPointerMove={(e) => {
                const drag = resizeDragRef.current;
                if (!drag) return;
                const maxH = Math.max(80, Math.round(window.innerHeight * 0.42));
                const nextH = Math.round(Math.max(44, Math.min(maxH, drag.startH + (drag.startY - e.clientY))));
                setCustomHeightPx(nextH);
              }}
              onPointerUp={(e) => {
                if (resizeDragRef.current) {
                  resizeDragRef.current = null;
                  if (e.currentTarget.hasPointerCapture(e.pointerId)) e.currentTarget.releasePointerCapture(e.pointerId);
                }
              }}
              onPointerCancel={() => {
                resizeDragRef.current = null;
              }}
            >
              <svg width="11" height="11" viewBox="0 0 12 12" fill="none" stroke="currentColor" strokeWidth="1.4" strokeLinecap="round" aria-hidden="true">
                <path d="M2.5 5.5 6 2l3.5 3.5M3.5 9h5" />
              </svg>
            </button>
            {(uploading || attachments.length > 0) && (
              <div class="attachment-preview-strip">
                {uploading && (
                  <div class="attachment-chip upload-progress">
                    <span role="status">{uploading}</span>
                    <button type="button" class="attachment-remove" aria-label="取消上传" title="取消上传"
                      onClick={cancelUpload}><UiIcon name="close" /></button>
                  </div>
                )}
                {attachments.map((att) => (
                  <div key={att.id} class="attachment-chip">
                    {att.kind === "image" && safeUploadUrl(att.url) ? (
                      <img src={safeUploadUrl(att.url)} alt={att.name} class="attachment-thumb" />
                    ) : (
                      <span class="attachment-file-badge mono">{att.name.toLowerCase().endsWith(".docx") ? "DOCX" : att.kind === "image" ? "IMG" : "TXT"}</span>
                    )}
                    <span class="attachment-name" title={att.name}>{att.name}</span>
                    <button
                      type="button"
                      class="attachment-remove"
                      aria-label={`移除 ${att.name}`}
                      title={att.draft_token ? "移除附件，并清理未发送且没有其他草稿使用的本地副本" : "只从草稿移除，原副本保留"}
                      onClick={() => {
                        latestAttachments.current = latestAttachments.current.filter((x) => x.id !== att.id);
                        onAttachmentsChange(latestAttachments.current);
                        discardUnused(att, activeSessionSignal.peek()?.character_id || activeCharacterSignal.peek()?.id || "");
                      }}
                    >
                      <UiIcon name="close" />
                    </button>
                  </div>
                ))}
              </div>
            )}

            <label for="chat-composer-input" class="visually-hidden">输入对话消息</label>
            <div ref={growMirrorRef} class="growable-textarea" data-replicated-value={draftText}>
              <textarea
                id="chat-composer-input"
                aria-description="按 Enter 发送，按 Shift 和 Enter 换行"
                ref={textareaRef}
                class={`composer-textarea ${customHeightPx !== null ? "is-custom-height" : ""}`}
                style={customHeightPx !== null ? `height: ${customHeightPx}px;` : undefined}
                readOnly={!hasActiveSession}
                placeholder={!hasActiveSession ? "请先打开对话" : uploading ? "正在读取附件…" :
                  lyricInput ? "输入一句歌词，退出接唱后可聊天" : answerInput ? "输入歌名，或输入「揭晓」" :
                  `跟${characterNickname.value}说点什么…`}
                value={draftText}
                onInput={(e) => {
                  const val = e.currentTarget.value;
                  if (growMirrorRef.current) growMirrorRef.current.dataset.replicatedValue = val;
                  onDraftChange(val);
                }}
                onPaste={(e) => {
                  const items = e.clipboardData?.files;
                  if (items && items.length > 0) {
                    e.preventDefault();
                    const text = e.clipboardData?.getData("text/plain");
                    if (text && hasActiveSession) {
                      e.currentTarget.setRangeText(text, e.currentTarget.selectionStart, e.currentTarget.selectionEnd, "end");
                      e.currentTarget.dispatchEvent(new Event("input", {bubbles: true}));
                    }
                    void processFiles(items);
                  }
                }}
                onKeyDown={(e) => {
                  if (e.key === "Enter" && !e.shiftKey) {
                    if (e.isComposing || e.keyCode === 229) return;
                    e.preventDefault();
                    submitCurrent();
                  }
                }}
              />
            </div>

            <div class="capsule-toolbar">
              <div class="capsule-left-tools">
                <ComposerPlusMenu
                  attachmentCount={attachments.length}
                  plusBtnRef={plusBtnRef}
                  plusMenuRef={plusMenuRef}
                  plusGroupRef={plusGroupRef}
                  imgInputRef={imgInputRef}
                  fileInputRef={fileInputRef}
                />
                <ComposerFunctionMenu
                  canManageHistory={canManageHistory}
                  fnBtnRef={fnBtnRef}
                  fnMenuRef={fnMenuRef}
                  fnGroupRef={fnGroupRef}
                  hasActiveSession={hasActiveSession}
                  authorNoteOpen={authorNoteOpen}
                  hasAuthorNote={hasAuthorNote}
                  autoPlayTts={autoPlayTts}
                  ttsUnavailable={props.ttsUnavailable}
                  onToggleAuthorNote={onToggleAuthorNote}
                  onOpenInspector={onOpenInspector}
                  onQuickCreateBranch={onQuickCreateBranch}
                  onToggleAutoPlayTts={onToggleAutoPlayTts}
                  onOpenSettingsTab={onOpenSettingsTab}
                  onOpenModels={() => openModels(fnBtnRef)}
                />
                {activity && <span class="capsule-live-dot" role="status">{activity}</span>}
              </div>

              <div class="capsule-right-tools">
                <button ref={modelBtnRef} type="button" class="corner-model-tag" data-missing-key={manageModels && props.needsModelKey || undefined}
                  aria-haspopup="dialog" aria-expanded={modelAnchor === modelBtnRef}
                  title={!manageModels ? "查看当前对话模型" : props.needsModelKey ? "模型未连接，点此填写密钥" : activeModelId ? `切换对话模型，当前为${activeModelId}` : "选择对话模型"}
                  onClick={() => openModels(modelBtnRef)}>
                  <span>{manageModels && props.needsModelKey ? "未连接" : activeModelId || (manageModels ? "选择模型" : "当前模型")}</span><UiIcon name="chevron" />
                </button>
                {transcription && (
                  <button type="button" style={{minHeight:44, minWidth:44, whiteSpace:"nowrap"}}
                    onClick={transcription.cancel}>取消转写</button>
                )}
                {asrEnabled && onAsrPointerDown && onAsrPointerUp && (
                  <button
                    type="button"
                    class={`mic-hold-btn ${isRecordingAsr ? "is-recording" : ""}`}
                    aria-label="按住说话（松手转写）"
                    title={queueFull ? "正在转写，按 Esc 取消全部" : `开始录音后打断${characterNickname.value}播放，松手转写，Esc 取消全部`}
                    aria-busy={queueFull}
                    disabled={!hasActiveSession || queueFull}
                    onPointerDown={(e) => {
                      if (e.button !== 0 || !e.isPrimary) return;
                      try { e.currentTarget.setPointerCapture(e.pointerId); } catch { /* ignore unsupported */ }
                      onAsrPointerDown(e.pointerId);
                    }}
                    onPointerUp={e => onAsrPointerUp(e.pointerId)}
                    onPointerCancel={e => props.onAsrCancel?.(e.pointerId)}
                    onLostPointerCapture={e => props.onAsrCancel?.(e.pointerId)}
                    onKeyDown={e => {
                      if (e.isComposing || (e.key !== " " && e.key !== "Enter")) return;
                      e.preventDefault();
                      if (!e.repeat) onAsrPointerDown(-1);
                    }}
                    onKeyUp={e => {
                      if (e.key !== " " && e.key !== "Enter") return;
                      e.preventDefault();
                      onAsrPointerUp(-1);
                    }}
                    onBlur={() => props.onAsrCancel?.(-1)}
                    onContextMenu={e => e.preventDefault()}
                  >
                    <svg width="15" height="15" viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="1.7" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
                      <rect x="5.6" y="1.8" width="4.8" height="7.6" rx="2.4" />
                      <path d="M3.4 7.6a4.6 4.6 0 0 0 9.2 0M8 12.2v2.1M5.6 14.3h4.8" />
                    </svg>
                  </button>
                )}

                {(busy || isSpeaking || props.pendingSpeech) && (
                  <button type="button" class="danger-btn capsule-stop-btn" disabled={stopping} onClick={onAbort} title="立即中断回复或语音">{stopping ? "停止中…" : "停止"}</button>
                )}
                <button type="submit" class="send-circle-btn" disabled={!canSend} aria-label="发送消息" title="Enter 发送，Shift + Enter 换行">
                  <span class="send-btn-label" aria-hidden="true">发送</span>
                  <svg class="send-icon-arrow" width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="2.1" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
                    <path d="M8 12.6V3.4" />
                    <path d="M4.2 7.2 8 3.4l3.8 3.8" />
                  </svg>
                  <svg class="send-icon-plane" width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.1" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
                    <path d="M21.2 3.4 10.4 14.2" />
                    <path d="M21.2 3.4 14.4 20.6l-4-6.4-6.4-4 17.2-6.8Z" />
                  </svg>
                </button>
              </div>
            </div>

            <input
              ref={imgInputRef}
              type="file"
              accept="image/png,image/jpeg,image/webp,image/gif"
              multiple
              style="display:none;"
              onChange={(e) => { if (e.currentTarget.files) void processFiles(e.currentTarget.files); e.currentTarget.value = ""; }}
            />
            <input
              ref={fileInputRef}
              type="file"
              accept={docAccept}
              multiple
              style="display:none;"
              onChange={(e) => { if (e.currentTarget.files) void processFiles(e.currentTarget.files); e.currentTarget.value = ""; }}
            />
          </form>
          {modelAnchor && <ModelQuickMenu trigger={modelAnchor} dismiss={dismissModels}
            onSetSessionModel={manageModels ? props.onSetSessionModel : undefined}
            onManage={() => onOpenSettingsTab("model")} />}
        </div>
      </div>

    </>
  );
}
