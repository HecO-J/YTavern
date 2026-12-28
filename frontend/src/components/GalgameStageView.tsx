import { cloneElement } from "preact";
import { useLayoutEffect, useMemo, useRef, useState } from "preact/hooks";
import { readProfileItem, writeProfileItem } from "../utils/profileStorage";
import type { ChatAttachment, MessageItem, SpeechSegment } from "../types";
import { UiIcon } from "./UiIcon";
import { ChatMemoryActions, EmptyReply, type SaveMessageEdit, useMessageEditor } from "./MessageBubble";
import { GalgameHistoryDialog } from "./chat/GalgameHistoryDialog";
import {
  DraftRecoveryAction, getActiveSwipe, HistoryPlaceholder, type HistoryState, messageActions, TextActions, useDraftViewer,
} from "./chat/messageActions";
import { useEditorFocus, useMessageMutation } from "./chat/messageDraftStore";
import { readAnchor, rememberAnchor, timelineKey, timelineOf } from "./chat/readingAnchor";
import { useDisplayText, useStyledContent } from "./chat/styledTextCache";
import type { MemoryAction } from "../state/memoryLink";
import {
  characterDisplayName,
  readingHistorySignal,
  failedReplySignal,
  isBusySignal,
  statusNoticeSignal,
  streamingMsgIdSignal,
  streamingThoughtSignal,
  streamingVoiceExpected,
} from "../state/appStore";
import { safeUploadUrl } from "../utils/safeUrl";
import { handleStarlightSheenLeave, handleStarlightSheenMove } from "../utils/glassSheen";

interface GalgameStageViewProps extends HistoryState {
  onQuote?: (text: string) => void;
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
  onEditSave: SaveMessageEdit;
  onToggleHide: (msgId: string, hide: boolean) => void;
  onDelete: (msgId: string, truncateAfter: boolean) => void;
  onBranchFrom: (msgId: string, isCheckpoint: boolean) => void;
  onExportMessageAudio: (msgId: string) => void;
  onExitGalgame: () => void;
}

const FOLLOW_KEY = "ytavern.galgame.follow";

// Match from both ends so a repeated phrase needs enough surrounding
// segments to identify its position unambiguously.
export function spokenRange(text: string, segments: SpeechSegment[], active: number) {
  const sentence = segments[active]?.display_text?.trim();
  if (!sentence) return null;
  let left = 0;
  let right = text.length;
  for (let i = 0; i < active; i++) {
    const part = segments[i].display_text?.trim();
    if (!part) continue;
    const pos = text.indexOf(part, left);
    if (pos < 0) return null;
    left = pos + part.length;
  }
  for (let i = segments.length - 1; i > active; i--) {
    const part = segments[i].display_text?.trim();
    if (!part) continue;
    if (right < part.length) return null;
    right = text.lastIndexOf(part, right - part.length);
    if (right < 0) return null;
  }
  const start = text.indexOf(sentence, left);
  if (start < 0 || start + sentence.length > right || start !== text.lastIndexOf(sentence, right - sentence.length)) return null;
  return {start, end: start + sentence.length};
}

function renderDialogue(text: string, parts: ReturnType<typeof useStyledContent>, range: ReturnType<typeof spokenRange>) {
  if (!range) return parts;
  // Keep action markup and line breaks exactly as in the normal renderer.
  let cursor = 0;
  return parts.map(part => {
    const content = part.props.children;
    if (typeof content !== "string" || !content) return part;
    const start = text.indexOf(content, cursor);
    if (start < 0) return part;
    cursor = start + content.length;
    if (part.type === "em" || range.end <= start || range.start >= cursor) return part;
    const from = Math.max(0, range.start - start);
    const to = range.end - start;
    return cloneElement(part, {}, content.slice(0, from),
      <mark aria-current="true" style="background:var(--accent-soft);color:inherit;text-decoration:underline var(--accent-primary);text-underline-offset:0.2em">
        {content.slice(from, to)}
      </mark>, content.slice(to));
  });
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
  return <StageDialogue key={timelineKey(timelineOf(props.messages[0]))} {...props} />;
}

function StageDialogue(props: GalgameStageViewProps) {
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

  const [scope] = useState(() => timelineOf(messages[0]));
  const [saved] = useState(() => readAnchor(scope));
  const key = timelineKey(scope);
  const {editor, startEdit} = useMessageEditor(onEditSave, key, messages, !props.loading && !props.error);
  const {view, viewer} = useDraftViewer();
  // The reader may be partway through the latest line. Editor ownership is
  // independent so locating that same line cannot remove its editing pin.
  const [pinnedMsgId, setPinnedMsgId] = useState<string | null>(() =>
    saved && !saved.pinnedToBottom ? saved.anchorMessageId : null);
  const latestId = messages.at(-1)?.id;
  const seenLatest = useRef(latestId);
  const [expanded, setExpanded] = useState(false);
  const [menuOpen, setMenuOpen] = useState(false);
  const [segmentsOpen, setSegmentsOpen] = useState(false);
  const [historyOpen, setHistoryOpen] = useState(false);
  const [thoughtModal, setThoughtModal] = useState<string | null>(null);
  const [lightboxAtt, setLightboxAtt] = useState<ChatAttachment | null>(null);
  const thoughtDialogRef = useRef<HTMLDialogElement>(null);
  const lightboxRef = useRef<HTMLDialogElement>(null);
  const menuWrapRef = useRef<HTMLDivElement>(null);
  const bodyRef = useRef<HTMLDivElement>(null);
  useLayoutEffect(() => { readingHistorySignal.value = false; }, []);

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
    if (!menuOpen) return;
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
    if (props.canManageHistory && editor) {
      const idx = messages.findIndex(m => m.id === editor.id && getActiveSwipe(m)?.id === editor.swipeId);
      if (idx >= 0) return idx;
    }
    if (pinnedMsgId) {
      const idx = messages.findIndex((m) => m.id === pinnedMsgId);
      if (idx >= 0) return idx;
    }
    return messages.length - 1;
  }, [messages, pinnedMsgId, props.canManageHistory, editor?.id, editor?.swipeId]);

  const focusedMsg = focusedIndex >= 0 ? messages[focusedIndex] : null;
  const swipe = focusedMsg ? getActiveSwipe(focusedMsg) : undefined;
  const rights = messageActions(focusedMsg ?? undefined);
  const isEditing = props.canManageHistory && editor && editor.id === focusedMsg?.id && editor.swipeId === swipe?.id;
  const {input, trigger} = useEditorFocus(isEditing ? editor : null, swipe?.id ?? "");
  const {pending, run} = useMessageMutation(key, focusedMsg?.id ?? "");
  const busy = pending ? true : isBusySignal;
  const switchSwipe = (delta: number) => focusedMsg && run("切换版本中", () => onSwipe(focusedMsg.id, delta));
  const regenerate = () => focusedMsg && run("重新生成中", () => onRegenerate(focusedMsg.id));
  const prevMsg = focusedIndex > 0 ? messages[focusedIndex - 1] : null;
  const prevUserText =
    focusedMsg?.role === "assistant" && prevMsg?.role === "user"
      ? (getActiveSwipe(prevMsg)?.display_text || getActiveSwipe(prevMsg)?.raw_content || "").trim()
      : "";

  const isStreamingThis = Boolean(focusedMsg && streamingMsgId === focusedMsg.id);
  const thoughtText = isStreamingThis ? streamingThoughtSignal.value : swipe?.thought_text || "";
  const displayText = useDisplayText(swipe?.id, isStreamingThis, swipe?.display_text || swipe?.raw_content || "");
  const styled = useStyledContent(displayText);
  const isLastMsg = focusedIndex === messages.length - 1;
  const reading = pinnedMsgId === focusedMsg?.id;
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

  const segments: SpeechSegment[] =
    focusedMsg?.role === "assistant" && swipe?.segments ? swipe.segments : [];
  const playingHere = swipe && activeSegment?.swipeId === swipe.id ? activeSegment.segIdx : null;
  const activeSegIndex = playingHere !== null ? segments.findIndex((s) => s.seg_idx === playingHere) : -1;
  const isPlayingAny = activeSegIndex >= 0;
  const [follow, setFollow] = useState(() => {
    try { return readProfileItem(localStorage, FOLLOW_KEY) !== "off"; } catch { return true; }
  });
  const [paused, setPaused] = useState(reading && (isLastMsg || !!saved?.offsetPx));
  const lastTop = useRef(0);
  const upwardTarget = useRef<number | null>(null);
  const range = follow && !isEditing ? spokenRange(displayText, segments, activeSegIndex) : null;
  const awaitingVoice = follow && isStreamingThis && streamingVoiceExpected.value && segments.length > 0 && playingHere === null;
  const scrollTail = !range && !awaitingVoice && isStreamingThis;

  function pauseFollow() {
    const body = bodyRef.current;
    if (!body || paused || body.scrollHeight <= body.clientHeight) return;
    upwardTarget.current = null;
    body.scrollTo({top: body.scrollTop, behavior: "instant"});
    setPaused(true);
  }

  function resumeFollow() {
    setPaused(false);
    if (isLastMsg && !isEditing) setPinnedMsgId(null);
  }

  useLayoutEffect(() => {
    upwardTarget.current = null;
    const prior = readAnchor(scope);
    const offset = prior && prior.anchorMessageId === focusedMsg?.id && !prior.pinnedToBottom ? prior.offsetPx : 0;
    setPaused(reading && (isLastMsg || offset < 0));
    setSegmentsOpen(false);
    bodyRef.current?.scrollTo({top: Math.max(0, -offset), behavior: "instant"});
    lastTop.current = bodyRef.current?.scrollTop ?? 0;
  }, [focusedMsg?.id, swipe?.id]);

  useLayoutEffect(() => {
    if (!focusedMsg) return;
    if (isLastMsg) seenLatest.current = latestId;
    else if (isEditing) setPinnedMsgId(focusedMsg.id);
    const prior = readAnchor(scope);
    const offset = prior?.anchorMessageId === focusedMsg.id ? prior.offsetPx : 0;
    rememberAnchor(scope, focusedMsg.id, isLastMsg && !isEditing && !reading, offset);
  }, [focusedMsg?.id, isLastMsg, isEditing, reading]);

  useLayoutEffect(() => {
    const body = bodyRef.current;
    const mark = body?.querySelector("mark");
    if (!body || !mark || paused || !range) return;
    const box = body.getBoundingClientRect();
    const line = mark.getBoundingClientRect();
    if (line.top >= box.top && line.bottom <= box.bottom) return;
    const top = Math.max(0, body.scrollTop + line.top - box.top - Math.max(0, (body.clientHeight - line.height) / 2));
    upwardTarget.current = top < body.scrollTop ? top : null;
    const reduced = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    body.scrollTo({top, behavior: reduced ? "instant" : "smooth"});
    lastTop.current = body.scrollTop;
    if (reduced) upwardTarget.current = null;
  }, [swipe?.id, range?.start, range?.end, expanded, paused]);

  // Text-only streams follow layout changes, never individual tokens.
  useLayoutEffect(() => {
    const body = bodyRef.current;
    const text = body?.querySelector(".galgame-text");
    if (!scrollTail || paused || !body || !text) return;
    const observer = new ResizeObserver(() => {
      body.scrollTop = body.scrollHeight;
      lastTop.current = body.scrollTop;
    });
    observer.observe(text);
    observer.observe(body);
    return () => observer.disconnect();
  }, [scrollTail, paused, !!displayText, swipe?.id]);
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

    locate(messages[nextIdx].id);
  }

  function locate(id: string) {
    if (id !== focusedMsg?.id) {
      if (isEditing) editor.suspend();
      setPinnedMsgId(id === latestId ? null : id);
    }
    setHistoryOpen(false);
    setSegmentsOpen(false);
    setMenuOpen(false);
  }

  return (
    <section class="galgame-stage" aria-label="剧场字幕">
      <div class="galgame-stage-aura" aria-hidden="true" />
      <div class={`galgame-dialogue-box${expanded ? " is-expanded" : ""}`} aria-busy={isStreamingThis || !!pending}>
        {!focusedMsg || !swipe ? (
          <div
            class="galgame-panel"
            onPointerMove={handleStarlightSheenMove}
            onPointerLeave={handleStarlightSheenLeave}
          >
            <div class="galgame-empty">
              <HistoryPlaceholder loading={props.loading} error={props.error} onRetry={props.onRetry} />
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
                {!isLastMsg && latestId && (
                  <button type="button" class="galgame-nav-pill" onClick={() => locate(latestId)}>
                    {seenLatest.current !== latestId || streamingMsgId === latestId ? "有新回复 · 回到最新" : "回到最新"}
                  </button>
                )}
                {paused && (range || scrollTail) && (
                  <button type="button" class="galgame-tool-btn" onClick={resumeFollow}>
                    {range ? "回到当前句" : "回到底部"}
                  </button>
                )}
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
                    ref={trigger}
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
                      <button type="button" aria-pressed={follow} aria-label="跟随朗读" onClick={() => {
                        setFollow(!follow);
                        setPaused(false);
                        setMenuOpen(false);
                        try { writeProfileItem(localStorage, FOLLOW_KEY, follow ? "off" : "on"); } catch { /* Session only. */ }
                      }}>跟随朗读 {follow ? "✓" : "关"}</button>
                      <TextActions key={swipe.id} text={displayText} close={() => setMenuOpen(false)} onQuote={props.onQuote} />
                      {props.canManageHistory && !rights.edit && !isEditing && <DraftRecoveryAction
                        scope={key} id={focusedMsg.id} close={() => setMenuOpen(false)} view={view} />}
                      {props.canManageHistory && !isStreamingThis && swipe &&
                        <ChatMemoryActions message={focusedMsg} swipe={swipe} close={()=>setMenuOpen(false)} open={props.onMemoryAction}/>}
                      {props.canManageHistory && rights.regenerate && focusedMsg.role === "assistant" && focusedMsg.seq > 0 && (
                        <button
                          type="button"
                          disabled={busy}
                          onClick={() => { setMenuOpen(false); void regenerate(); }}
                        >
                          重新生成
                        </button>
                      )}
                      {props.canManageHistory && rights.edit && <button
                        type="button"
                        disabled={isStreamingThis || Boolean(isEditing) || !!pending}
                        onClick={() => {
                          setMenuOpen(false);
                          startEdit(focusedMsg.id, swipe);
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
              {props.canManageHistory && rights.reason && <div class="galgame-prompt-echo" title={rights.reason} aria-label={rights.reason}>{rights.label}</div>}
              {pending && <div class="galgame-prompt-echo" role="status">{pending}…</div>}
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

              <div class="galgame-body scroller" ref={bodyRef}
                onPointerDown={pauseFollow}
                onWheel={pauseFollow}
                onTouchStart={pauseFollow}
                onKeyDown={e => { if (["PageUp", "ArrowUp", "Home"].includes(e.key)) pauseFollow(); }}
                onScroll={e => {
                  const body = e.currentTarget;
                  const top = body.scrollTop;
                  const target = upwardTarget.current;
                  if (target !== null && top <= target + 1) upwardTarget.current = null;
                  const upward = top < lastTop.current - 1 && (target === null || top < target - 1);
                  const bottom = body.scrollHeight - top - body.clientHeight <= 3;
                  if (upward) pauseFollow();
                  if (scrollTail && bottom) setPaused(false);
                  if (top !== lastTop.current && !isEditing) {
                    // A spoken line can scroll smoothly without any user input.
                    const rereading = !bottom && (upward || paused || reading || (!range && !scrollTail));
                    if (isLastMsg) setPinnedMsgId(rereading ? focusedMsg.id : null);
                    rememberAnchor(scope, focusedMsg.id, isLastMsg && !rereading, -top);
                  }
                  lastTop.current = top;
                }}>
                {isEditing ? (
                  <div class="galgame-edit-box">
                    <textarea
                      ref={input}
                      rows={3}
                      readOnly={!rights.edit || editor.saving}
                      value={editor.edit.raw_content}
                      onInput={(e) => editor.change("raw_content", e.currentTarget.value)}
                      aria-label="编辑台词内容"
                    />
                    {focusedMsg.role === "assistant" && (
                      <details class="edit-thought-fold">
                        <summary>编辑思考记录</summary>
                        <textarea rows={2} readOnly={!rights.edit || editor.saving} value={editor.edit.thought_text}
                          onInput={(e) => editor.change("thought_text", e.currentTarget.value)} />
                      </details>
                    )}
                    {!rights.edit && <span role="status">消息已变为只读，可复制草稿。</span>}
                    {editor.failed && <span role="alert">保存失败，草稿已保留。</span>}
                    <div class="galgame-edit-actions">
                      <button type="button" disabled={editor.saving} onClick={editor.cancel}>取消</button>
                      <button
                        type="button"
                        class="primary-btn"
                        disabled={!rights.edit || editor.saving || isStreamingThis || !!pending}
                        onClick={() => run("保存中", editor.save)}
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
                      <EmptyReply key={swipe.id} swipe={swipe} canRetry={props.canManageHistory && rights.regenerate && focusedMsg.seq > 0} hasNotice={hasNotice}
                        onRetry={regenerate} />
                    )}

                    {displayText && (
                      <div class="bubble-text galgame-text">
                        {renderDialogue(displayText, styled, range)}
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

                  {rights.switchSwipe && totalSwipes > 1 && (
                    <div class="galgame-swipe-group" role="group" aria-label="切换版本">
                      <button type="button" class="galgame-icon-btn" aria-label="上一版本" disabled={busy} onClick={() => switchSwipe(-1)}>‹</button>
                      <span class="mono galgame-swipe-count">{focusedMsg.swipes.indexOf(swipe) + 1}/{totalSwipes}</span>
                      <button type="button" class="galgame-icon-btn" aria-label="下一版本" disabled={busy} onClick={() => switchSwipe(1)}>›</button>
                    </div>
                  )}
                </div>
              )}
            </div>
          </>
        )}
      </div>

      <GalgameHistoryDialog open={historyOpen} close={() => setHistoryOpen(false)}
        messages={messages} current={focusedIndex} locate={locate} replay={onReplayAudio} />
      {viewer}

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
