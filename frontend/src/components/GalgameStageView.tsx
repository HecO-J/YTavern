import { useEffect, useLayoutEffect, useMemo, useRef, useState } from "preact/hooks";
import type { ChatAttachment, MessageItem, SpeechSegment, SwipeItem } from "../types";
import { UiIcon } from "./UiIcon";
import { ChatMemoryActions, EmptyReply, renderStyledContent } from "./MessageBubble";
import type { MemoryAction } from "../state/memoryLink";
import {
  characterDisplayName,
  characterNickname,
  failedReplySignal,
  isBusySignal,
  statusNoticeSignal,
  streamingContentSignal,
  streamingMsgIdSignal,
  streamingThoughtSignal,
} from "../state/appStore";
import { safeUploadUrl } from "../utils/safeUrl";
import { handleStarlightSheenLeave, handleStarlightSheenMove } from "../utils/glassSheen";

interface GalgameStageViewProps {
  onMemoryAction?: (action: MemoryAction) => void;
  canManageHistory: boolean;
  messages: MessageItem[];
  streamingMsgId: string | null;
  activeSegment: { swipeId: string; segIdx: number } | null;
  showThoughtInline: boolean;
  onSwipe: (msgId: string, delta: number) => void;
  onRegenerate: (msgId: string) => void;
  onSynthesize: (msgId: string, swipeId: string, segIdx?: number) => void;
  onReplayAudio: (msgId: string, swipeId: string, segIdx?: number) => void;
  onEditSave: (msgId: string, rawContent: string, thoughtText: string) => void | Promise<boolean | void>;
  onToggleHide: (msgId: string, hide: boolean) => void;
  onDelete: (msgId: string, truncateAfter: boolean) => void;
  onBranchFrom: (msgId: string, isCheckpoint: boolean) => void;
  onExportMessageAudio: (msgId: string) => void;
  onExitGalgame: () => void;
}

function getActiveSwipe(msg: MessageItem): SwipeItem | undefined {
  return msg.swipes.find((s) => s.swipe_index === msg.active_swipe_index) || msg.swipes[0];
}

function formatSpeechDuration(ms: number): string {
  if (!Number.isFinite(ms) || ms <= 0) return "";
  return `${Math.max(0.1, ms / 1000).toFixed(1)}"`;
}

function formatSpeechSecondsLabel(ms: number): string {
  if (!Number.isFinite(ms) || ms <= 0) return "";
  return `${Math.max(0.1, ms / 1000).toFixed(1)} 秒`;
}

export function GalgameStageView(props: GalgameStageViewProps) {
  const {
    messages,
    streamingMsgId,
    activeSegment,
    showThoughtInline,
    onSwipe,
    onRegenerate,
    onSynthesize,
    onReplayAudio,
    onEditSave,
    onBranchFrom,
    onExportMessageAudio,
    onExitGalgame,
  } = props;

  const [pinnedMsgId, setPinnedMsgId] = useState<string | null>(null);
  const [expanded, setExpanded] = useState(false);
  const [menuOpen, setMenuOpen] = useState(false);
  const [segmentsOpen, setSegmentsOpen] = useState(false);
  const [historyOpen, setHistoryOpen] = useState(false);
  const [thoughtModal, setThoughtModal] = useState<string | null>(null);
  const [lightboxAtt, setLightboxAtt] = useState<ChatAttachment | null>(null);
  const [editing, setIsEditing] = useState(false);
  const isEditing = props.canManageHistory && editing;
  const [editRaw, setEditRaw] = useState("");
  const [editThought, setEditThought] = useState("");
  const [copiedFeedback, setCopiedFeedback] = useState(false);

  const historyDialogRef = useRef<HTMLDialogElement>(null);
  const thoughtDialogRef = useRef<HTMLDialogElement>(null);
  const lightboxRef = useRef<HTMLDialogElement>(null);
  const menuWrapRef = useRef<HTMLDivElement>(null);
  const bodyRef = useRef<HTMLDivElement>(null);
  const copyTimerRef = useRef<number | undefined>();
  const prevCountRef = useRef(messages.length);

  // Return to latest line when a new turn arrives or streaming starts
  useEffect(() => {
    if (messages.length > prevCountRef.current || streamingMsgId) {
      setPinnedMsgId(null);
      setSegmentsOpen(false);
    }
    prevCountRef.current = messages.length;
  }, [messages.length, streamingMsgId]);

  useEffect(() => {
    return () => {
      if (copyTimerRef.current !== undefined) window.clearTimeout(copyTimerRef.current);
    };
  }, []);

  useLayoutEffect(() => {
    const dlg = historyDialogRef.current;
    if (!dlg) return;
    if (historyOpen && !dlg.open) dlg.showModal();
    if (!historyOpen && dlg.open) dlg.close();
  }, [historyOpen]);

  useLayoutEffect(() => {
    const dlg = thoughtDialogRef.current;
    if (!dlg) return;
    if (thoughtModal !== null && !dlg.open) dlg.showModal();
    if (thoughtModal === null && dlg.open) dlg.close();
  }, [thoughtModal]);

  useLayoutEffect(() => {
    const dlg = lightboxRef.current;
    if (!dlg) return;
    if (lightboxAtt && !dlg.open) dlg.showModal();
    if (!lightboxAtt && dlg.open) dlg.close();
  }, [lightboxAtt]);

  // Remove the menu's capture listener before the new dialog receives its first Escape.
  useLayoutEffect(() => {
    if (!menuOpen) {
      if (copiedFeedback) setCopiedFeedback(false);
      return;
    }
    const onOutside = (evt: Event) => {
      if (evt.target instanceof Node && !menuWrapRef.current?.contains(evt.target)) {
        setMenuOpen(false);
      }
    };
    const onKey = (evt: KeyboardEvent) => {
      if (evt.key === "Escape") {
        evt.preventDefault();
        evt.stopPropagation();
        setMenuOpen(false);
      }
    };
    document.addEventListener("pointerdown", onOutside, true);
    document.addEventListener("keydown", onKey, true);
    return () => {
      document.removeEventListener("pointerdown", onOutside, true);
      document.removeEventListener("keydown", onKey, true);
    };
  }, [menuOpen]);

  const focusedIndex = useMemo(() => {
    if (messages.length === 0) return -1;
    if (pinnedMsgId) {
      const idx = messages.findIndex((m) => m.id === pinnedMsgId);
      if (idx >= 0) return idx;
    }
    return messages.length - 1;
  }, [messages, pinnedMsgId]);

  const focusedMsg = focusedIndex >= 0 ? messages[focusedIndex] : null;
  const swipe = focusedMsg ? getActiveSwipe(focusedMsg) : undefined;
  const prevMsg = focusedIndex > 0 ? messages[focusedIndex - 1] : null;
  const prevUserText =
    focusedMsg?.role === "assistant" && prevMsg?.role === "user"
      ? (getActiveSwipe(prevMsg)?.display_text || getActiveSwipe(prevMsg)?.raw_content || "").trim()
      : "";

  const isStreamingThis = Boolean(focusedMsg && streamingMsgId === focusedMsg.id);
  const thoughtText = isStreamingThis ? streamingThoughtSignal.value : swipe?.thought_text || "";
  const displayText = isStreamingThis
    ? streamingContentSignal.value
    : swipe?.display_text || swipe?.raw_content || "";
  const isLastMsg = focusedIndex === messages.length - 1;
  const empty = Boolean(
    focusedMsg &&
      focusedMsg.role === "assistant" &&
      !isStreamingThis &&
      !displayText &&
      !swipe?.segments?.length &&
      !swipe?.attachments?.length
  );
  const thinking = Boolean(
    focusedMsg &&
      ((isStreamingThis && !displayText) ||
        (empty && isLastMsg && isBusySignal.value && !streamingMsgIdSignal.value))
  );
  const hasNotice = Boolean(
    empty &&
      swipe &&
      failedReplySignal.value?.swipeId === swipe.id &&
      statusNoticeSignal.value === failedReplySignal.value?.notice
  );

  // Keep scrolling smoothly to bottom of dialogue box while streaming
  useEffect(() => {
    if (isStreamingThis && bodyRef.current) {
      bodyRef.current.scrollTop = bodyRef.current.scrollHeight;
    }
  }, [isStreamingThis, displayText]);

  const segments: SpeechSegment[] =
    focusedMsg?.role === "assistant" && swipe?.segments ? swipe.segments : [];
  const playingHere = swipe && activeSegment?.swipeId === swipe.id ? activeSegment.segIdx : null;
  const activeSegIndex = playingHere !== null ? segments.findIndex((s) => s.seg_idx === playingHere) : -1;
  const isPlayingAny = activeSegIndex >= 0;
  const totalDurationMs = segments.reduce(
    (sum, s) => sum + (Number.isFinite(s.duration_ms) && s.duration_ms > 0 ? s.duration_ms : 0),
    0
  );
  const totalSwipes = props.canManageHistory ? focusedMsg?.swipes.length || 0 : 0;
  const hasThought = Boolean(focusedMsg?.role === "assistant" && thoughtText.trim().length > 0);
  const canStepPrev = focusedIndex > 0;
  const canStepNext = focusedIndex >= 0 && focusedIndex < messages.length - 1;

  function stepTurn(delta: -1 | 1) {
    const nextIdx = focusedIndex + delta;
    if (nextIdx < 0 || nextIdx >= messages.length) return;
    setIsEditing(false);
    setMenuOpen(false);
    setSegmentsOpen(false);
    setPinnedMsgId(nextIdx === messages.length - 1 ? null : messages[nextIdx].id);
  }

  return (
    <section class="galgame-stage" aria-label="剧场字幕">
      <div class="galgame-stage-aura" aria-hidden="true" />
      <div class={`galgame-dialogue-box${expanded ? " is-expanded" : ""}`} aria-busy={isStreamingThis}>
        {!focusedMsg || !swipe ? (
          <div
            class="galgame-panel"
            onPointerMove={handleStarlightSheenMove}
            onPointerLeave={handleStarlightSheenLeave}
          >
            <div class="galgame-empty">
              <h2>和{characterNickname.value}聊聊</h2>
              <p>写下第一句话，也可以拖入图片或文档。</p>
            </div>
          </div>
        ) : (
          <>
            <div class="galgame-top-ridge">
              <div class={`galgame-nameplate role-${focusedMsg.role}`}>
                <span class="galgame-nameplate-dot" aria-hidden="true" />
                <span class={`galgame-speaker role-${focusedMsg.role}`}>
                  {focusedMsg.role === "user" ? "你" : characterDisplayName.value}
                </span>
                {!isStreamingThis && focusedMsg.role === "assistant" && displayText && swipe.reply_status === "stopped" && (
                  <span class="galgame-status-tag" title="停止前收到的内容已保留">已停止</span>
                )}
                {!isStreamingThis && focusedMsg.role === "assistant" && displayText && swipe.reply_status === "interrupted" && (
                  <span class="galgame-status-tag" title={swipe.reply_notice || "已保留收到的部分，可以重新生成"}>回复中断</span>
                )}
                {!isStreamingThis && displayText && swipe.reply_status === "retry_failed" && (
                  <span class="galgame-status-tag" title={swipe.reply_notice}>已保留原回复</span>
                )}
              </div>

              <div class="galgame-ridge-tools">
                {focusedMsg.role === "assistant" && segments.length > 0 && (
                  <div class={`voice-capsule-group galgame-voice${isPlayingAny ? " is-playing" : ""}`}>
                    <button
                      type="button"
                      class={`seg-pill voice-capsule-main mono ${isPlayingAny ? "is-playing" : ""}`}
                      aria-label={isPlayingAny ? "正在播放语音" : "重听语音"}
                      title={`重听语音${totalDurationMs > 0 ? " · " + formatSpeechSecondsLabel(totalDurationMs) : ""}`}
                      onClick={() => onReplayAudio(focusedMsg.id, swipe.id)}
                    >
                      <UiIcon name="play" />
                      <span class="voice-wave" aria-hidden="true"><i /><i /><i /><i /></span>
                      <span class="seg-duration">
                        {isPlayingAny && segments.length > 1
                          ? `${activeSegIndex + 1}/${segments.length}`
                          : (formatSpeechDuration(totalDurationMs) || "语音")}
                      </span>
                    </button>
                    {segments.length > 1 && (
                      <button
                        type="button"
                        class={`voice-capsule-toggle mono ${segmentsOpen ? "is-open" : ""}`}
                        aria-expanded={segmentsOpen}
                        aria-label={segmentsOpen ? "收起按句重听" : `展开按句重听（共 ${segments.length} 句）`}
                        onClick={() => setSegmentsOpen((v) => !v)}
                      >
                        <span>{segments.length}句</span>
                        <UiIcon name="chevron" />
                      </button>
                    )}
                  </div>
                )}

                {focusedMsg.role === "assistant" && segments.length === 0 && displayText && !isStreamingThis && (
                  <button
                    type="button"
                    class="galgame-tool-btn"
                    onClick={() => onReplayAudio(focusedMsg.id, swipe.id)}
                  >
                    朗读
                  </button>
                )}

                <button
                  type="button"
                  class="galgame-tool-btn"
                  aria-expanded={expanded}
                  onClick={() => setExpanded((v) => !v)}
                >
                  {expanded ? "收起" : "展开"}
                </button>

                <button
                  type="button"
                  class="galgame-tool-btn"
                  aria-label="历史记录"
                  title="查看完整对话记录"
                  onClick={() => setHistoryOpen(true)}
                >
                  <UiIcon name="history" /><span>历史</span>
                </button>

                <div class="galgame-menu-wrap" ref={menuWrapRef}>
                  <button
                    type="button"
                    class="galgame-icon-btn"
                    aria-label="更多操作"
                    aria-expanded={menuOpen}
                    onClick={() => setMenuOpen((v) => !v)}
                  >
                    <UiIcon name="more" />
                  </button>
                  {menuOpen && (
                    <div class="galgame-overflow-menu" role="menu">
                      <button
                        type="button"
                        class={copiedFeedback ? "is-copied" : undefined}
                        onClick={() => {
                          if (!displayText) { setMenuOpen(false); return; }
                          const done = (ok: boolean) => {
                            if (ok) {
                              statusNoticeSignal.value = "已复制消息内容";
                              setCopiedFeedback(true);
                              window.clearTimeout(copyTimerRef.current);
                              copyTimerRef.current = window.setTimeout(() => {
                                setCopiedFeedback(false);
                                setMenuOpen(false);
                              }, 550);
                            } else {
                              statusNoticeSignal.value = "复制失败，请稍后重试";
                              setMenuOpen(false);
                            }
                          };
                          if (navigator.clipboard?.writeText) {
                            void navigator.clipboard.writeText(displayText).then(() => done(true), () => done(false));
                          } else {
                            done(false);
                          }
                        }}
                      >
                        {copiedFeedback ? "✓ 已复制" : "复制文本"}
                      </button>
                      {props.canManageHistory && !isStreamingThis && swipe &&
                        <ChatMemoryActions message={focusedMsg} swipe={swipe} close={()=>setMenuOpen(false)} open={props.onMemoryAction}/>}
                      {props.canManageHistory && focusedMsg.role === "assistant" && focusedMsg.seq > 0 && (
                        <button
                          type="button"
                          disabled={isBusySignal}
                          onClick={() => { setMenuOpen(false); onRegenerate(focusedMsg.id); }}
                        >
                          重新生成
                        </button>
                      )}
                      {props.canManageHistory && <button
                        type="button"
                        onClick={() => {
                          setMenuOpen(false);
                          setEditRaw(swipe.raw_content || swipe.display_text || "");
                          setEditThought(swipe.thought_text || "");
                          setIsEditing(true);
                        }}
                      >
                        编辑台词
                      </button>}
                      {focusedMsg.role === "assistant" && (
                        <button type="button" onClick={() => { setMenuOpen(false); onSynthesize(focusedMsg.id, swipe.id); }}>
                          重抽语音
                        </button>
                      )}
                      {props.canManageHistory && focusedMsg.role === "assistant" && segments.length > 0 && (
                        <button type="button" onClick={() => { setMenuOpen(false); onExportMessageAudio(focusedMsg.id); }}>
                          导出音频与字幕
                        </button>
                      )}
                      {hasThought && (
                        <button type="button" onClick={() => { setMenuOpen(false); setThoughtModal(thoughtText); }}>
                          查看思考记录
                        </button>
                      )}
                      {props.canManageHistory && <>
                        <button type="button" onClick={() => { setMenuOpen(false); onBranchFrom(focusedMsg.id, false); }}>
                          从这里分支
                        </button>
                        <button type="button" onClick={() => { setMenuOpen(false); onBranchFrom(focusedMsg.id, true); }}>
                          存为检查点
                        </button>
                      </>}
                      <button type="button" onClick={() => { setMenuOpen(false); onExitGalgame(); }}>
                        切回常规气泡
                      </button>
                    </div>
                  )}
                </div>
              </div>
            </div>

            <div
              class="galgame-panel"
              onPointerMove={handleStarlightSheenMove}
              onPointerLeave={handleStarlightSheenLeave}
            >
              {prevUserText && !isEditing && (
                <div class="galgame-prompt-echo" title={prevUserText}>
                  <span>你：</span>{prevUserText}
                </div>
              )}

              {showThoughtInline && hasThought && !isEditing && (
                <details class="thought-disclosure galgame-thought">
                  <summary>查看思考过程</summary>
                  <div class="thought-body">{thoughtText}</div>
                </details>
              )}

              <div class="galgame-body scroller" ref={bodyRef}>
                {isEditing ? (
                  <div class="galgame-edit-box">
                    <textarea
                      rows={3}
                      value={editRaw}
                      onInput={(e) => setEditRaw(e.currentTarget.value)}
                      aria-label="编辑台词内容"
                    />
                    {focusedMsg.role === "assistant" && (
                      <details class="edit-thought-fold">
                        <summary>编辑思考记录</summary>
                        <textarea rows={2} value={editThought} onInput={(e) => setEditThought(e.currentTarget.value)} />
                      </details>
                    )}
                    <div class="galgame-edit-actions">
                      <button type="button" onClick={() => setIsEditing(false)}>取消</button>
                      <button
                        type="button"
                        class="primary-btn"
                        onClick={async () => {
                          try {
                            const ok = await onEditSave(focusedMsg.id, editRaw, editThought);
                            if (ok !== false) setIsEditing(false);
                          } catch {
                            // Keep editor open on save failure
                          }
                        }}
                      >
                        保存
                      </button>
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
                              <button
                                key={att.id}
                                type="button"
                                class="msg-img-thumb-btn"
                                title={`查看大图: ${att.name}`}
                                onClick={() => setLightboxAtt({ ...att, url: safeUrl })}
                              >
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
                          return null;
                        })}
                      </div>
                    )}

                    {thinking && (
                      <div class="reply-pending" role="status">
                        <span class="reply-dots" aria-hidden="true"><i /><i /><i /></span>
                        <span>正在输入…</span>
                      </div>
                    )}

                    {empty && !thinking && (
                      <EmptyReply key={swipe.id} swipe={swipe} canRetry={props.canManageHistory && focusedMsg.seq > 0} hasNotice={hasNotice}
                        onRetry={() => onRegenerate(focusedMsg.id)} />
                    )}

                    {displayText && (
                      <div class="bubble-text galgame-text">
                        {renderStyledContent(displayText)}
                        {isStreamingThis && <span class="reply-caret" aria-hidden="true" />}
                      </div>
                    )}

                    {segmentsOpen && segments.length > 1 && (
                      <div class="voice-seg-drawer galgame-seg-drawer" role="group" aria-label="按句重听">
                        {segments.map((seg, index) => {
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
                              title={`重听${sentence}${secLabel ? " · " + secLabel : ""}`}
                              onClick={() => onReplayAudio(focusedMsg.id, swipe.id, seg.seg_idx)}
                            >
                              <UiIcon name="play" />
                              <span>{sentence}</span>
                              {dur && <span class="seg-duration">{dur}</span>}
                            </button>
                          );
                        })}
                      </div>
                    )}
                  </>
                )}
              </div>

              {!isEditing && (messages.length > 1 || totalSwipes > 1) && (
                <div class="galgame-footer-rail">
                  <div class="galgame-turn-nav" role="group" aria-label="切换回合">
                    <button
                      type="button"
                      class="galgame-nav-pill"
                      disabled={!canStepPrev}
                      aria-label="上一条对话"
                      title="查看上一条"
                      onClick={() => stepTurn(-1)}
                    >
                      ‹ 上一句
                    </button>
                    <span class="galgame-seq mono">
                      #{focusedMsg.seq} · {focusedIndex + 1}/{messages.length}
                    </span>
                    <button
                      type="button"
                      class="galgame-nav-pill"
                      disabled={!canStepNext}
                      aria-label="下一条对话"
                      title="查看下一条"
                      onClick={() => stepTurn(1)}
                    >
                      下一句 ›
                    </button>
                  </div>

                  {totalSwipes > 1 && (
                    <div class="galgame-swipe-group" role="group" aria-label="切换版本">
                      <button type="button" class="galgame-icon-btn" aria-label="上一版本" disabled={isBusySignal} onClick={() => onSwipe(focusedMsg.id, -1)}>‹</button>
                      <span class="mono galgame-swipe-count">{focusedMsg.active_swipe_index + 1}/{totalSwipes}</span>
                      <button type="button" class="galgame-icon-btn" aria-label="下一版本" disabled={isBusySignal} onClick={() => onSwipe(focusedMsg.id, 1)}>›</button>
                    </div>
                  )}
                </div>
              )}
            </div>
          </>
        )}
      </div>

      <dialog
        ref={historyDialogRef}
        class="modal-dialog galgame-history-dialog"
        aria-label="剧场历史记录"
        onClose={() => {
          if (historyDialogRef.current) historyDialogRef.current.returnValue = "";
          setHistoryOpen(false);
        }}
        onClick={(e) => {
          if (e.target === historyDialogRef.current) setHistoryOpen(false);
        }}
        {...({ closedby: "any" } as Record<string, unknown>)}
      >
        <div class="dialog-head">
          <h3 class="dialog-title" style="font-size:15px;">历史记录（共 {messages.length} 条）</h3>
          <button type="button" autofocus onClick={() => setHistoryOpen(false)}>关闭</button>
        </div>
        <div class="galgame-history-list scroller">
          {messages.length === 0 ? (
            <p class="panel-note">当前还没有对话记录。</p>
          ) : (
            messages.map((m, idx) => {
              const sw = getActiveSwipe(m);
              const text = sw?.display_text || sw?.raw_content || "";
              const isCurrent = m.id === focusedMsg?.id;
              return (
                <div key={m.id} class={`galgame-history-item role-${m.role}${isCurrent ? " is-current" : ""}`}>
                  <div class="galgame-history-meta">
                    <strong>{m.role === "user" ? "你" : characterDisplayName.value}</strong>
                    <span class="mono">#{m.seq}</span>
                    <div class="galgame-history-actions">
                      {m.role === "assistant" && sw && sw.segments?.length > 0 && (
                        <button type="button" onClick={() => onReplayAudio(m.id, sw.id)}>重听</button>
                      )}
                      <button
                        type="button"
                        onClick={() => {
                          setPinnedMsgId(idx === messages.length - 1 ? null : m.id);
                          setHistoryOpen(false);
                        }}
                      >
                        定位此句
                      </button>
                    </div>
                  </div>
                  <div class="galgame-history-text">{text ? renderStyledContent(text) : "（无正文）"}</div>
                </div>
              );
            })
          )}
        </div>
      </dialog>

      <dialog
        ref={thoughtDialogRef}
        class="modal-dialog thought-viewer-dialog"
        aria-label="思考记录"
        onClose={() => {
          if (thoughtDialogRef.current) thoughtDialogRef.current.returnValue = "";
          setThoughtModal(null);
        }}
        onClick={(e) => {
          if (e.target === thoughtDialogRef.current) setThoughtModal(null);
        }}
        {...({ closedby: "any" } as Record<string, unknown>)}
      >
        <div class="dialog-head">
          <h3 class="dialog-title" style="font-size:14.5px;">思考记录</h3>
          <button type="button" autofocus onClick={() => setThoughtModal(null)}>关闭</button>
        </div>
        <div class="thought-viewer-body scroller">{thoughtModal}</div>
      </dialog>

      <dialog
        ref={lightboxRef}
        class="modal-dialog image-lightbox-dialog"
        aria-label={lightboxAtt?.name || "图片预览"}
        onClose={() => {
          if (lightboxRef.current) lightboxRef.current.returnValue = "";
          setLightboxAtt(null);
        }}
        onClick={(e) => {
          if (e.target === lightboxRef.current) setLightboxAtt(null);
        }}
        {...({ closedby: "any" } as Record<string, unknown>)}
      >
        <div class="dialog-head">
          <h3 class="dialog-title" style="font-size:14px;">{lightboxAtt?.name || "图片预览"}</h3>
          <button type="button" autofocus onClick={() => setLightboxAtt(null)}>关闭</button>
        </div>
        {lightboxAtt && safeUploadUrl(lightboxAtt.url) && (
          <div style="padding:12px;display:flex;justify-content:center;align-items:center;overflow:auto;">
            <img src={safeUploadUrl(lightboxAtt.url)} alt={lightboxAtt.name} style="max-width:100%;max-height:74dvh;border-radius:10px;object-fit:contain;" />
          </div>
        )}
      </dialog>
    </section>
  );
}
