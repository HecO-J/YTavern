import { useEffect, useRef, useState } from "preact/hooks";
import type { ChatAttachment, MessageItem, SpeechSegment, SwipeItem } from "../types";
import type { MemoryAction } from "../state/memoryLink";
import { UiIcon } from "./UiIcon";
import {
  activeSessionSignal, configSignal, characterDisplayName, characterNickname, statusNoticeSignal, streamingContentSignal, streamingThoughtSignal,
  streamingVoiceExpected, isSpeakingSignal, isBusySignal, streamingMsgIdSignal, failedReplySignal,
} from "../state/appStore";
import { safeUploadUrl } from "../utils/safeUrl";
import { conversationProvider, needsModelKey } from "../utils/modelSetup";

export function renderStyledContent(text: string) {
  const parts = text.split(/(\*[^*\n]{1,60}\*)/g);
  const firstNonEmpty = parts.findIndex((p) => p.length > 0);
  const leadingAction =
    firstNonEmpty >= 0 &&
    parts[firstNonEmpty].startsWith("*") &&
    parts[firstNonEmpty].endsWith("*") &&
    parts[firstNonEmpty].length >= 3 &&
    parts.slice(firstNonEmpty + 1).some((p) => p.trim().length > 0);
  return parts.map((part, idx) => {
    if (part.startsWith("*") && part.endsWith("*") && part.length >= 3) {
      const isLeading = leadingAction && idx === firstNonEmpty;
      return (
        <em key={idx} class={`stage-action-inline${isLeading ? " is-leading" : ""}`}>
          {part.slice(1, -1)}
        </em>
      );
    }
    const cleaned = leadingAction && idx === firstNonEmpty + 1 ? part.replace(/^[ \t]+/, "") : part;
    return <span key={idx}>{cleaned}</span>;
  });
}

function formatSpeechDuration(ms: number): string {
  if (!Number.isFinite(ms) || ms <= 0) return "";
  const sec = Math.max(0.1, ms / 1000);
  return `${sec.toFixed(1)}"`;
}

function formatSpeechSecondsLabel(ms: number): string {
  if (!Number.isFinite(ms) || ms <= 0) return "";
  const sec = Math.max(0.1, ms / 1000);
  return `${sec.toFixed(1)} 秒`;
}

export function EmptyReply({swipe, canRetry, hasNotice, onRetry}: {
  swipe: SwipeItem; canRetry: boolean; hasNotice: boolean; onRetry: () => void;
}) {
  const needsSetup = canRetry && !hasNotice && needsModelKey(conversationProvider(configSignal.value, activeSessionSignal.value));
  const [wasMissing] = useState(needsSetup);
  return (
    <div class="empty-reply">
      <span>{hasNotice ? "这次没收到回复" : swipe.reply_status === "stopped" ? "已停止生成" :
        needsSetup ? "当前模型缺少密钥，设置后可重试回复。" :
        wasMissing ? "这次没收到回复" : swipe.reply_notice || "这条回复没有正文"}</span>
      {canRetry && !hasNotice && <button type="button" disabled={isBusySignal} onClick={onRetry}>
        {needsSetup ? "模型设置" : wasMissing ? "重试回复" : "重新生成"}
      </button>}
    </div>
  );
}

// Only the visible conversational text is eligible for handoff, never hidden
// reasoning, raw tags, attachments or unrelated text in another message.
export function ChatMemoryActions({message, swipe, close, open}: {
  message: MessageItem; swipe: SwipeItem; close: () => void; open?: (action:MemoryAction) => void;
}) {
  const active = activeSessionSignal.value;
  if (!open || !active?.is_primary_companion || active.is_test_session ||
      active.id !== message.session_id || active.active_branch_id !== message.branch_id ||
      message.is_hidden || message.role === "system" || !swipe.display_text?.trim() ||
      configSignal.value?.memory_settings?.engine_version === "legacy") return null;
  const selection = window.getSelection();
  const selected = selection?.toString().trim() ?? "";
  const parent = selection?.anchorNode?.parentElement?.closest(".bubble-text");
  const sameMessage = parent?.classList.contains("galgame-text") ||
    parent?.closest<HTMLElement>("[data-message-id]")?.dataset.messageId === message.id;
  const excerpt = sameMessage && parent?.contains(selection?.focusNode ?? null) &&
    swipe.display_text.includes(selected) ? selected : "";
  return <>
    <button type="button" onClick={() => {
      close(); open({mode:"draft",message,swipe,selected:excerpt});
    }}>{excerpt ? "记住选中文段" : "记住这件事"}</button>
    {message.role === "assistant" && message.seq > 0 &&
      <button type="button" onClick={() => {close(); open({mode:"trace",message,swipe});}}>带入的记忆</button>}
  </>;
}

interface MessageBubbleProps {
  onMemoryAction?: (action: MemoryAction) => void;
  canManageHistory: boolean;
  msg: MessageItem;
  swipe: SwipeItem;
  isLast?: boolean;
  inTail?: boolean;
  isStreamingThis: boolean;
  playingHere: number | null;
  autoCollapseThought: boolean;
  showThoughtInline: boolean;
  thoughtOverride?: boolean;
  isEditing: boolean;
  editRaw: string;
  editThought: string;
  menuOpen: boolean;
  confirmDeleteKey: string | null;
  onToggleThought: (swipeId: string, open: boolean) => void;
  onViewThought: (msgId: string, text: string) => void;
  onStartEdit: (msgId: string, raw: string, thought: string) => void;
  onCancelEdit: () => void;
  onSaveEdit?: (msgId: string) => void;
  onEditRawChange: (v: string) => void;
  onEditThoughtChange: (v: string) => void;
  onToggleMenu: (msgId: string) => void;
  onCloseMenu: () => void;
  onSetConfirmDeleteKey: (key: string | null) => void;
  onOpenLightbox: (att: ChatAttachment) => void;
  onSwipe: (msgId: string, delta: number) => void;
  onRegenerate: (msgId: string) => void;
  onSynthesize: (msgId: string, swipeId: string, segIdx?: number) => void;
  onReplayAudio: (msgId: string, swipeId: string, segIdx?: number) => void;
  onToggleHide: (msgId: string, hide: boolean) => void;
  onDelete: (msgId: string, truncateAfter: boolean) => void;
  onBranchFrom: (msgId: string, isCheckpoint: boolean) => void;
  onExportMessageAudio: (msgId: string) => void;
}

export function MessageBubble(props: MessageBubbleProps) {
  const {
    msg, swipe, isStreamingThis, playingHere, canManageHistory,
    autoCollapseThought, showThoughtInline, thoughtOverride, isEditing, editRaw, editThought, menuOpen, confirmDeleteKey,
    onToggleThought, onViewThought, onStartEdit, onCancelEdit, onSaveEdit, onEditRawChange, onEditThoughtChange,
    onToggleMenu, onCloseMenu, onSetConfirmDeleteKey, onOpenLightbox,
    onSwipe, onRegenerate, onSynthesize, onReplayAudio, onToggleHide, onDelete, onBranchFrom, onExportMessageAudio,
  } = props;

  const [segmentsExpanded, setSegmentsExpanded] = useState(false);
  const [copiedFeedback, setCopiedFeedback] = useState(false);
  const copyTimerRef = useRef<number | undefined>();

  useEffect(() => {
    if (!menuOpen && copiedFeedback) setCopiedFeedback(false);
    return () => {
      if (copyTimerRef.current !== undefined) {
        window.clearTimeout(copyTimerRef.current);
        copyTimerRef.current = undefined;
      }
    };
  }, [menuOpen]);

  // Subscribe only the growing bubble to token updates.
  const thoughtText = isStreamingThis ? streamingThoughtSignal.value : swipe.thought_text || "";
  const displayText = isStreamingThis
    ? streamingContentSignal.value
    : swipe.display_text || swipe.raw_content || "";
  const empty = msg.role === "assistant" && !isStreamingThis && !displayText && !swipe.segments?.length && !swipe.attachments?.length;
  const thinking = (isStreamingThis && !displayText) ||
    (empty && props.isLast && isBusySignal.value && !streamingMsgIdSignal.value);
  const hasNotice = empty && failedReplySignal.value?.swipeId === swipe.id &&
    statusNoticeSignal.value === failedReplySignal.value?.notice;
  const preparing = isStreamingThis && !!displayText && streamingVoiceExpected.value && !isSpeakingSignal.value && !swipe.segments?.length;
  const isThoughtOpen = thoughtOverride ?? (thinking || !autoCollapseThought);
  const isHidden = Boolean(msg.is_hidden);
  const totalSwipes = msg.swipes.length;
  const hasThought = msg.role === "assistant" && thoughtText.trim().length > 0;

  const segments = msg.role === "assistant" && swipe.segments ? swipe.segments : [];
  const activeSegIndex = playingHere !== null ? segments.findIndex((s) => s.seg_idx === playingHere) : -1;
  const isPlayingAny = activeSegIndex >= 0;
  const totalDurationMs = segments.reduce((sum, s) => sum + (Number.isFinite(s.duration_ms) && s.duration_ms > 0 ? s.duration_ms : 0), 0);

  const shortcuts = () => (
    <>
      {canManageHistory && totalSwipes > 1 && (
        <>
          <button type="button" aria-label="上一版本" disabled={isBusySignal} onClick={() => onSwipe(msg.id, -1)}>‹</button>
          <span class="mono" style="font-size:12px;padding:0 4px;">{msg.active_swipe_index + 1}/{totalSwipes}</span>
          <button type="button" aria-label="下一版本" disabled={isBusySignal} onClick={() => onSwipe(msg.id, 1)}>›</button>
        </>
      )}
      {msg.role === "assistant" && <button type="button" onClick={() => onReplayAudio(msg.id, swipe.id)}>朗读</button>}
      {canManageHistory && msg.role === "assistant" && msg.seq > 0 && (
        <button type="button" disabled={isBusySignal} onClick={() => onRegenerate(msg.id)}>重抽</button>
      )}
      {canManageHistory && <button type="button" onClick={() => onStartEdit(msg.id, swipe.raw_content || swipe.display_text, swipe.thought_text || "")}>
        编辑
      </button>}
    </>
  );

  return (
    <article key={msg.id} class={`message-floor role-${msg.role}${isHidden ? " is-hidden" : ""}${props.inTail ? " is-tail" : ""}`} data-message-id={msg.id}
      aria-busy={isStreamingThis}>
      <div class="bubble">
        <div class="floor-meta">
          <span>{msg.role === "user" ? "你" : characterDisplayName.value}</span>
          <span class="mono">#{msg.seq}</span>
          {msg.role === "assistant" && msg.source === "proactive" && <span>主动搭话</span>}
          {msg.role === "assistant" && msg.source === "screen_watch" && <span>看到画面变化</span>}
          {msg.role === "assistant" && msg.source === "sing_outro" && <span>唱后感想</span>}
          {!isStreamingThis && msg.role === "assistant" && displayText && swipe.reply_status === "stopped" &&
            <span class="reply-ending" title="停止前收到的内容已保留">已停止</span>}
          {!isStreamingThis && msg.role === "assistant" && displayText && swipe.reply_status === "interrupted" &&
            <span class="reply-ending" title={swipe.reply_notice || "已保留收到的部分，可以重新生成"}>回复中断</span>}
          {!isStreamingThis && displayText && swipe.reply_status === "retry_failed" &&
            <span class="reply-ending" title={swipe.reply_notice}>重抽失败，已保留原回复</span>}
          {isHidden && <span class="pill-badge is-ok">已屏蔽</span>}
          {!isStreamingThis && swipe.completion_tokens > 0 && (
            <span class="mono floor-usage" title="缓存命中 / 输入 Token">
              {swipe.cached_tokens > 0 ? `缓存 ${swipe.cached_tokens}/${swipe.prompt_tokens}` : `${swipe.prompt_tokens}t`}
            </span>
          )}
        </div>

        {showThoughtInline && hasThought && (
          <details class="thought-disclosure" open={isThoughtOpen}>
            <summary onClick={e => {
              e.preventDefault();
              onToggleThought(swipe.id, !isThoughtOpen);
            }}>
              <svg class="thought-chevron" viewBox="0 0 16 16" aria-hidden="true" fill="currentColor">
                <path d="M4.2 5.5a.75.75 0 0 1 1.06 0L8 8.24l2.74-2.74a.75.75 0 1 1 1.06 1.06l-3.27 3.27a.75.75 0 0 1-1.06 0L4.2 6.56a.75.75 0 0 1 0-1.06Z" />
              </svg>
              <span>{thinking ? "正在整理想法…" : preparing ? "想法完成 · 准备开麦…" :
                `${isThoughtOpen ? "收起" : "查看"}${characterNickname.value}的想法`}</span>
            </summary>
            <div class="thought-body">{thoughtText}</div>
          </details>
        )}

        {isEditing ? (
          <div class="message-edit-fields">
            <label class="field-label">
              <span>台词内容</span>
              <textarea rows={4} value={editRaw} onInput={(e) => onEditRawChange(e.currentTarget.value)} />
            </label>
            {msg.role === "assistant" && (
              <details class="edit-thought-fold">
                <summary>编辑思考记录</summary>
                <label class="field-label">
                  <span class="visually-hidden">思考记录</span>
                  <textarea rows={2} value={editThought} onInput={(e) => onEditThoughtChange(e.currentTarget.value)} />
                </label>
              </details>
            )}
            <div style="display:flex;gap:6px;justify-content:flex-end;">
              <button type="button" onClick={onCancelEdit}>取消</button>
              <button type="button" class="primary-btn" onClick={() => onSaveEdit?.(msg.id)}>保存</button>
            </div>
          </div>
        ) : (
          <>
            {swipe.attachments && swipe.attachments.length > 0 && (
              <div class="msg-attachments-grid">
                {swipe.attachments.map((att) => {
                  const safeUrl = safeUploadUrl(att.url);
                  if (att.kind === "image" && safeUrl) {
                    return (
                      <button key={att.id} type="button" class="msg-img-thumb-btn" title={`查看大图: ${att.name}`} onClick={() => onOpenLightbox({ ...att, url: safeUrl })}>
                        <img src={safeUrl} alt={att.name} class="msg-img-thumb" loading="lazy" />
                      </button>
                    );
                  }
                  if (safeUrl) {
                    return (
                      <a key={att.id} href={safeUrl} target="_blank" rel="noopener noreferrer" class="msg-file-pill" title={att.name}>
                        <span class="mono">{att.name.toLowerCase().endsWith(".docx") ? "DOCX" : "FILE"}</span>
                        <span>{att.name}</span>
                      </a>
                    );
                  }
                  return (
                    <span key={att.id} class="msg-file-pill" title={att.name}>
                      <span class="mono">{att.kind === "image" ? "IMG" : "FILE"}</span>
                      <span>{att.name}</span>
                    </span>
                  );
                })}
              </div>
            )}

            {thinking && (!showThoughtInline || !thoughtText.trim()) && (
              <div class="reply-pending" role="status">
                <span class="reply-dots" aria-hidden="true"><i /><i /><i /></span>
                <span>{showThoughtInline ? "正在整理想法…" : "正在输入…"}</span>
              </div>
            )}
            {empty && !thinking && (
              <EmptyReply key={swipe.id} swipe={swipe} canRetry={canManageHistory && msg.seq > 0} hasNotice={hasNotice}
                onRetry={() => onRegenerate(msg.id)} />
            )}
            {displayText && (
              <div class="bubble-text">
                {renderStyledContent(displayText)}
                {isStreamingThis && <span class="reply-caret" aria-hidden="true" />}
              </div>
            )}

            {segments.length === 1 && (() => {
              const seg = segments[0];
              const dur = formatSpeechDuration(seg.duration_ms);
              const secLabel = formatSpeechSecondsLabel(seg.duration_ms);
              return (
                <div class="seg-chip-bar voice-capsule-bar">
                  <button
                    key={`${seg.seg_idx}-${seg.revision}`}
                    type="button"
                    class={`seg-pill voice-capsule-main mono ${isPlayingAny ? "is-playing" : ""}`}
                    aria-label={`${isPlayingAny ? "正在播放语音" : "重听语音"}${secLabel ? "，" + secLabel : ""}`}
                    aria-current={isPlayingAny ? "true" : undefined}
                    title={`重听语音${secLabel ? " · " + secLabel : ""}`}
                    onClick={() => onReplayAudio(msg.id, swipe.id, seg.seg_idx)}
                  >
                    <UiIcon name="play" />
                    <span class="voice-wave" aria-hidden="true"><i /><i /><i /><i /></span>
                    <span class="seg-duration">{dur || "语音"}</span>
                  </button>
                </div>
              );
            })()}

            {segments.length > 1 && (() => {
              const totalDur = formatSpeechDuration(totalDurationMs);
              const totalSecLabel = formatSpeechSecondsLabel(totalDurationMs);
              const activeSeg = activeSegIndex >= 0 ? segments[activeSegIndex] : null;
              const activeDur = activeSeg ? formatSpeechDuration(activeSeg.duration_ms) : "";
              return (
                <div class="seg-chip-bar voice-capsule-bar">
                  <div class={`voice-capsule-group${isPlayingAny ? " is-playing" : ""}`}>
                    <button
                      type="button"
                      class={`seg-pill voice-capsule-main mono ${isPlayingAny ? "is-playing" : ""}`}
                      aria-label={isPlayingAny
                        ? `正在播放第 ${activeSegIndex + 1} 句，共 ${segments.length} 句`
                        : `重听整条语音，共 ${segments.length} 句${totalSecLabel ? "，" + totalSecLabel : ""}`}
                      aria-current={isPlayingAny ? "true" : undefined}
                      title={`重听整条语音（共 ${segments.length} 句${totalSecLabel ? " · " + totalSecLabel : ""}）`}
                      onClick={() => onReplayAudio(msg.id, swipe.id)}
                    >
                      <UiIcon name="play" />
                      <span class="voice-wave" aria-hidden="true"><i /><i /><i /><i /></span>
                      <span class="seg-duration">
                        {isPlayingAny
                          ? `${activeSegIndex + 1}/${segments.length}${activeDur ? " · " + activeDur : ""}`
                          : (totalDur || "语音")}
                      </span>
                    </button>
                    <button
                      type="button"
                      class={`voice-capsule-toggle mono ${segmentsExpanded ? "is-open" : ""}`}
                      aria-expanded={segmentsExpanded}
                      aria-label={segmentsExpanded ? "收起按句重听" : `展开按句重听（共 ${segments.length} 句）`}
                      title={segmentsExpanded ? "收起单句列表" : "按句重听"}
                      onClick={() => setSegmentsExpanded((v) => !v)}
                    >
                      <span>{segments.length} 句</span>
                      <UiIcon name="chevron" />
                    </button>
                  </div>
                  {segmentsExpanded && (
                    <div class="voice-seg-drawer" role="group" aria-label="按句重听">
                      {segments.map((seg: SpeechSegment, index) => {
                        const isPlaying = playingHere === seg.seg_idx;
                        const dur = formatSpeechDuration(seg.duration_ms);
                        const secLabel = formatSpeechSecondsLabel(seg.duration_ms);
                        const sentence = `第 ${index + 1} 句`;
                        return (
                          <button
                            key={`${seg.seg_idx}-${seg.revision}`}
                            type="button"
                            class={`seg-pill voice-seg-item mono ${isPlaying ? "is-playing" : ""}`}
                            aria-label={`${isPlaying ? "正在播放" : "重听"}${sentence}${secLabel ? "，" + secLabel : ""}`}
                            aria-current={isPlaying ? "true" : undefined}
                            title={`重听${sentence}${secLabel ? " · " + secLabel : ""}`}
                            onClick={() => onReplayAudio(msg.id, swipe.id, seg.seg_idx)}
                          >
                            <UiIcon name="play" />
                            <span>{sentence}</span>
                            {dur && <span class="seg-duration">{dur}</span>}
                          </button>
                        );
                      })}
                    </div>
                  )}
                </div>
              );
            })()}
          </>
        )}
      </div>

      {!isEditing && (
        <div class="floor-actions">
          {shortcuts()}
          <button type="button" class="message-more" aria-expanded={menuOpen} aria-label="更多操作"
            aria-controls={menuOpen ? "message-actions-" + msg.id : undefined} onClick={() => onToggleMenu(msg.id)}>
            <UiIcon name="more" />
          </button>
        </div>
      )}

      {menuOpen && !isEditing && (
        <div class="floor-dropdown" id={"message-actions-" + msg.id} role="group" aria-label="消息操作">
          <div class="floor-compact-actions">{shortcuts()}</div>
          <button
            type="button"
            class={copiedFeedback ? "is-copied" : undefined}
            onClick={() => {
              const textToCopy = isStreamingThis ? displayText : swipe.display_text || swipe.raw_content || "";
              if (!textToCopy) { onCloseMenu(); return; }
              const finishCopy = (ok: boolean) => {
                if (ok) {
                  statusNoticeSignal.value = "已复制消息内容";
                  setCopiedFeedback(true);
                  window.clearTimeout(copyTimerRef.current);
                  copyTimerRef.current = window.setTimeout(() => {
                    copyTimerRef.current = undefined;
                    setCopiedFeedback(false);
                    onCloseMenu();
                  }, 550);
                } else {
                  statusNoticeSignal.value = "复制失败，请稍后重试";
                  onCloseMenu();
                }
              };
              if (navigator.clipboard?.writeText) {
                void navigator.clipboard.writeText(textToCopy).then(
                  () => finishCopy(true),
                  () => finishCopy(false),
                );
              } else {
                const ta = document.createElement("textarea");
                const focused = document.activeElement;
                try {
                  ta.value = textToCopy;
                  ta.style.position = "fixed";
                  ta.style.opacity = "0";
                  document.body.appendChild(ta);
                  ta.select();
                  const ok = document.execCommand("copy");
                  if (!ok) statusNoticeSignal.value = "复制失败，请手动选择文字。";
                  finishCopy(ok);
                } catch {
                  finishCopy(false);
                } finally {
                  ta.remove();
                  if (focused instanceof HTMLElement) focused.focus({ preventScroll: true });
                }
              }
            }}
          >
            {copiedFeedback ? "✓ 已复制" : "复制文本"}
          </button>
          {canManageHistory && !isStreamingThis &&
            <ChatMemoryActions message={msg} swipe={swipe} close={onCloseMenu} open={props.onMemoryAction}/>}
          {canManageHistory && <>
            <button type="button" onClick={() => { onCloseMenu(); onBranchFrom(msg.id, false); }}>从这里分支</button>
            <button type="button" onClick={() => { onCloseMenu(); onBranchFrom(msg.id, true); }}>存为检查点</button>
            <button type="button" onClick={() => { onCloseMenu(); onToggleHide(msg.id, !isHidden); }}>
              {isHidden ? "恢复上下文" : "屏蔽此楼"}
            </button>
          </>}
          {msg.role === "assistant" && (
            <button type="button" onClick={() => { onCloseMenu(); onSynthesize(msg.id, swipe.id); }}>重抽语音</button>
          )}
          {canManageHistory && msg.role === "assistant" && swipe.segments.length > 0 && (
            <button type="button" onClick={() => { onCloseMenu(); onExportMessageAudio(msg.id); }}>导出音频与字幕</button>
          )}
          {hasThought && !showThoughtInline && (
            <button type="button" onClick={() => { onCloseMenu(); onViewThought(msg.id, thoughtText); }}>查看思考记录</button>
          )}
          {canManageHistory && msg.seq > 0 && (
            <>
              <button
                type="button"
                class="danger-btn"
                onClick={() => {
                  const key = `${msg.id}:single`;
                  if (confirmDeleteKey === key) { onCloseMenu(); onDelete(msg.id, false); }
                  else onSetConfirmDeleteKey(key);
                }}
              >
                {confirmDeleteKey === `${msg.id}:single` ? "确认删除此楼？" : "删除此楼"}
              </button>
              <button
                type="button"
                class="danger-btn"
                onClick={() => {
                  const key = `${msg.id}:after`;
                  if (confirmDeleteKey === key) { onCloseMenu(); onDelete(msg.id, true); }
                  else onSetConfirmDeleteKey(key);
                }}
              >
                {confirmDeleteKey === `${msg.id}:after` ? "确认清除此楼及后续？" : "删此楼及之后"}
              </button>
            </>
          )}
        </div>
      )}
    </article>
  );
}
