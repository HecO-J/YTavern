import { Component, type FunctionComponent } from "preact";
import { useLayoutEffect, useMemo, useRef, useState } from "preact/hooks";
import type { ChatAttachment, MessageItem, SwipeItem } from "../types";
import { MessageBubble as Bubble, type SaveMessageEdit, useMessageEditor } from "./MessageBubble";
import type { MemoryAction } from "../state/memoryLink";
import { TranscriptRows } from "./TranscriptRows";
import { getActiveSwipe, HistoryPlaceholder, type HistoryState, useDraftViewer } from "./chat/messageActions";
import { forgetDeletedDrafts } from "./chat/messageDraftStore";
import { readAnchor, rememberAnchor, timelineKey, timelineOf, visibleAnchor } from "./chat/readingAnchor";
import { readingHistorySignal } from "../state/appStore";
import { safeUploadUrl } from "../utils/safeUrl";

interface MessageListProps extends HistoryState {
  onQuote?: (text: string) => void;
  onMemoryAction?: (action: MemoryAction) => void;
  canManageHistory: boolean;
  messages: MessageItem[];
  streamingMsgId: string | null;
  activeSegment: { swipeId: string; segIdx: number } | null;
  autoCollapseThought: boolean;
  showThoughtInline: boolean;
  onSwipe: (msgId: string, delta: number) => void;
  onRegenerate: (msgId: string) => void;
  onSynthesize: (msgId: string, swipeId: string, segIdx?: number) => void;
  onReplayAudio: (msgId: string, swipeId: string, segIdx?: number) => void;
  onEditSave: SaveMessageEdit;
  onToggleHide: (msgId: string, hide: boolean) => void;
  onDelete: (msgId: string, truncateAfter: boolean) => Promise<boolean> | void;
  onBranchFrom: (msgId: string, isCheckpoint: boolean) => void;
  onExportMessageAudio: (msgId: string) => void;
}

// Keep native input/change semantics across the app, including range controls.
function withStableProps<P extends object>(View: FunctionComponent<P>) {
  return class extends Component<P> {
    shouldComponentUpdate(next: P) {
      for (const key in next) if (next[key] !== this.props[key]) return true;
      for (const key in this.props) if (!(key in next)) return true;
      return false;
    }
    render() { return <View {...this.props} />; }
  };
}
const MessageBubble = withStableProps(Bubble);

// The compact trigger sits in the header of a reply that may be many screens
// tall. Keep its actions in the visible transcript, outside the row's layout.
function anchorActions(scroll: HTMLElement, trigger: HTMLElement, panel: HTMLElement, close: () => void) {
  if (!panel.showPopover) {
    panel.scrollIntoView({block: "nearest"});
    return;
  }
  panel.setAttribute("popover", "manual");
  panel.showPopover();
  let frame = 0;
  let size: {width: number; height: number} | undefined;
  const place = () => {
    frame = 0;
    const view = scroll.getBoundingClientRect();
    const button = trigger.getBoundingClientRect();
    if (button.bottom <= view.top || button.top >= view.bottom || !button.width) {
      close();
      return;
    }
    const gap = 6;
    const top = view.top + 16;
    const bottom = view.bottom - gap;
    const above = button.top - top - gap;
    const below = bottom - button.bottom - gap;
    // In a very short split view, allow at least one row of usable controls.
    const room = Math.min(bottom - top, Math.max(60, above, below));
    // Read the unconstrained content height before touching the inline style.
    size ??= {width: panel.offsetWidth, height: panel.scrollHeight + panel.offsetHeight - panel.clientHeight};
    const height = Math.min(size.height, Math.max(0, room));
    const y = above > below ? button.top - gap - height : button.bottom + gap;
    Object.assign(panel.style, {
      maxHeight: Math.max(0, room) + "px",
      top: Math.max(top, Math.min(y, bottom - height)) + "px",
      left: Math.max(view.left + gap, Math.min(button.right - size.width, view.right - size.width - gap)) + "px",
    });
  };
  const schedule = () => {
    if (!frame) frame = requestAnimationFrame(place);
  };
  place();
  const observer = new ResizeObserver(entries => {
    if (entries.some(entry => entry.target === panel)) size = undefined;
    schedule();
  });
  observer.observe(scroll);
  observer.observe(panel);
  const floor = trigger.closest(".message-floor");
  if (floor) observer.observe(floor);
  scroll.addEventListener("scroll", schedule, {passive: true});
  return () => {
    cancelAnimationFrame(frame);
    observer.disconnect();
    scroll.removeEventListener("scroll", schedule);
  };
}

export function MessageList(props: MessageListProps) {
  // Draft edits re-render the shell. Forward actions to its latest closures
  // without diffing every history row for each keystroke.
  const latest = useRef(props);
  latest.current = props;
  const hasQuote = !!props.onQuote;
  const actions = useMemo(() => ({
    onQuote: hasQuote ? (text: string) => latest.current.onQuote?.(text) : undefined,
    onSwipe: (id: string, delta: number) => latest.current.onSwipe(id, delta),
    onRegenerate: (id: string) => latest.current.onRegenerate(id),
    onSynthesize: (id: string, sw: string, seg?: number) => latest.current.onSynthesize(id, sw, seg),
    onReplayAudio: (id: string, sw: string, seg?: number) => latest.current.onReplayAudio(id, sw, seg),
    onEditSave: (...args: Parameters<SaveMessageEdit>) => latest.current.onEditSave(...args),
    onToggleHide: (id: string, hide: boolean) => latest.current.onToggleHide(id, hide),
    async onDelete(id: string, after: boolean) {
      const {messages, onDelete} = latest.current;
      const scope = timelineKey(timelineOf(messages[0]));
      const index = messages.findIndex(message => message.id === id);
      // The request can finish after navigation. Only touch the originating
      // timeline and only when deletion actually succeeded.
      const deleted = await onDelete(id, after);
      if (deleted) {
        const ids = after && index >= 0 ? messages.slice(index).map(message => message.id) : [id];
        forgetDeletedDrafts(scope, new Set(ids));
      }
      return !!deleted;
    },
    onBranchFrom: (id: string, checkpoint: boolean) => latest.current.onBranchFrom(id, checkpoint),
    onExportMessageAudio: (id: string) => latest.current.onExportMessageAudio(id),
    onMemoryAction: (action: MemoryAction) => latest.current.onMemoryAction?.(action),
  }), [hasQuote]);
  return <MessageTimeline key={timelineKey(timelineOf(props.messages[0]))} {...props} {...actions} />;
}

const MessageTimeline = withStableProps(function MessageTimeline(props: MessageListProps) {
  const {
    messages, streamingMsgId, activeSegment, autoCollapseThought, showThoughtInline,
    onSwipe, onRegenerate, onSynthesize, onReplayAudio, onEditSave, onToggleHide, onDelete, onBranchFrom, onExportMessageAudio,
  } = props;

  const [scope] = useState(() => timelineOf(messages[0]));
  const [saved] = useState(() => readAnchor(scope));
  const key = timelineKey(scope);
  const {editor, startEdit} = useMessageEditor(onEditSave, key, messages, !props.loading && !props.error);
  const {view, viewer} = useDraftViewer();
  const [openMenuId, setOpenMenuId] = useState<string | null>(null);
  const [confirmDeleteKey, setConfirmDeleteKey] = useState<string | null>(null);
  const [userToggledThought, setUserToggledThought] = useState<Record<string, boolean>>({});
  const [lightboxAtt, setLightboxAtt] = useState<ChatAttachment | null>(null);
  const [thoughtModal, setThoughtModal] = useState<{ msgId: string; text: string } | null>(null);
  const lightboxRef = useRef<HTMLDialogElement>(null);
  const thoughtDialogRef = useRef<HTMLDialogElement>(null);
  const scrollerRef = useRef<HTMLDivElement>(null);
  const trackRef = useRef<HTMLDivElement>(null);
  const lastTop = useRef(0);
  const reading = readingHistorySignal.value;
  const latestId = useRef("");
  latestId.current = messages.at(-1)?.id ?? "";
  const restored = useRef(false);
  const priority = !restored.current && saved && !saved.pinnedToBottom
    ? messages.findIndex(m => m.id === saved.anchorMessageId) : -1;
  const rowActions = useMemo(() => ({
    onToggleThought: (sid: string, open: boolean) => setUserToggledThought(prev => ({ ...prev, [sid]: open })),
    onViewThought: (msgId: string, text: string) => setThoughtModal({ msgId, text }),
    onStartEdit: (id: string, swipe: SwipeItem) => {
      startEdit(id, swipe);
      setOpenMenuId(null);
    },
    onToggleMenu: (id: string) => {
      setConfirmDeleteKey(null);
      setOpenMenuId(prev => prev === id ? null : id);
    },
    onCloseMenu: () => {
      setOpenMenuId(null);
      setConfirmDeleteKey(null);
    },
  }), [startEdit]);

  useLayoutEffect(() => {
    const dlg = lightboxRef.current;
    if (!dlg) return;
    if (lightboxAtt && !dlg.open) dlg.showModal();
    if (!lightboxAtt && dlg.open) dlg.close();
  }, [lightboxAtt]);

  useLayoutEffect(() => {
    const dlg = thoughtDialogRef.current;
    if (!dlg) return;
    if (thoughtModal && !dlg.open) dlg.showModal();
    if (!thoughtModal && dlg.open) dlg.close();
  }, [thoughtModal]);

  useLayoutEffect(() => {
    if (restored.current || !messages.length) return;
    restored.current = true;
    const el = scrollerRef.current;
    const row = priority >= 0 && saved
      ? trackRef.current?.querySelector<HTMLElement>(`[data-message-id="${CSS.escape(saved.anchorMessageId)}"]`) : null;
    if (row && el && saved && row.getClientRects().length) {
      readingHistorySignal.value = true;
      el.scrollTop += row.getBoundingClientRect().top - el.getBoundingClientRect().top - saved.offsetPx;
      lastTop.current = el.scrollTop;
    } else readingHistorySignal.value = false;
  }, [messages.length, priority]);

  const captureFrame = useRef(0);
  const awaitingPage = useRef<MutationObserver | null>(null);
  function cancelCapture() {
    cancelAnimationFrame(captureFrame.current);
    captureFrame.current = 0;
    awaitingPage.current?.disconnect();
    awaitingPage.current = null;
  }
  function scheduleCapture() {
    if (captureFrame.current || !readingHistorySignal.peek()) return;
    awaitingPage.current?.disconnect();
    awaitingPage.current = null;
    captureFrame.current = requestAnimationFrame(() => {
      captureFrame.current = 0;
      if (readingHistorySignal.peek()) captureReading();
    });
  }
  function captureReading(retry = true) {
    const el = scrollerRef.current;
    const track = trackRef.current;
    if (!el || !track || !latestId.current) return;
    const anchor = visibleAnchor(el, track);
    if (anchor?.id) rememberAnchor(scope, anchor.id, false, anchor.offset);
    else if (retry && anchor?.placeholder) {
      // A busy frame can leave the viewport entirely inside a spacer. Wait
      // for that specific page to commit, without polling or measuring others.
      const page = anchor.placeholder;
      const observer = new MutationObserver(() => {
        if (track.contains(page)) return;
        observer.disconnect();
        awaitingPage.current = null;
        scheduleCapture();
      });
      awaitingPage.current = observer;
      observer.observe(track, {childList: true});
    }
  }
  useLayoutEffect(() => () => {
    if (captureFrame.current) captureReading(false);
    cancelCapture();
  }, []);

  const followTail = () => {
    const el = scrollerRef.current;
    if (!el || readingHistorySignal.peek()) return;
    cancelCapture();
    rememberAnchor(scope, latestId.current, true);
    el.scrollTop = el.scrollHeight;
    lastTop.current = el.scrollTop;
  };
  useLayoutEffect(followTail, [messages.length, streamingMsgId, reading]);

  useLayoutEffect(() => {
    const scroller = scrollerRef.current;
    const track = trackRef.current;
    if (!scroller || !track) return;
    // Layout, not token count, determines whether scrolling is necessary.
    // Scrolling changes neither observed box, so this cannot form a resize loop.
    const obs = new ResizeObserver(followTail);
    obs.observe(track);
    obs.observe(scroller);
    return () => obs.disconnect();
  }, []);

  useLayoutEffect(() => {
    if (!openMenuId) return;
    const trigger = trackRef.current?.querySelector<HTMLButtonElement>('.message-more[aria-expanded="true"]');
    const close = () => {
      setOpenMenuId(null);
      setConfirmDeleteKey(null);
    };
    const panel = trigger?.closest(".message-floor")?.querySelector<HTMLElement>(".floor-dropdown");
    if (!trigger || !scrollerRef.current || !panel) return;
    const detach = anchorActions(scrollerRef.current, trigger, panel, close);
    if (trigger.matches(":focus-visible")) {
      const first = Array.from(panel.querySelectorAll<HTMLButtonElement>("button:enabled"))
        .find(el => el.getClientRects().length);
      first?.focus({ preventScroll: true });
    }
    const outside = (evt: Event) => {
      const target = evt.target;
      if (target instanceof Element && !panel.contains(target) && !trigger.contains(target)) close();
    };
    const dismiss = (evt: KeyboardEvent) => {
      if (evt.key !== "Escape" || evt.defaultPrevented) return;
      evt.preventDefault();
      evt.stopPropagation();
      close();
      trigger.focus({ preventScroll: true });
    };
    document.addEventListener("pointerdown", outside, true);
    document.addEventListener("focusin", outside, true);
    document.addEventListener("keydown", dismiss, true);
    return () => {
      detach?.();
      document.removeEventListener("pointerdown", outside, true);
      document.removeEventListener("focusin", outside, true);
      document.removeEventListener("keydown", dismiss, true);
    };
  }, [openMenuId]);

  return (
    <div
      ref={scrollerRef}
      class={`chat-scroll scroller${reading ? " is-reading" : ""}`}
      role="log"
      aria-label="对话消息"
      aria-live="polite"
      aria-relevant="additions"
      onScroll={(e) => {
        const el = e.currentTarget;
        const top = el.scrollTop;
        const gap = el.scrollHeight - top - el.clientHeight;
        if (gap <= 3) {
          readingHistorySignal.value = false;
          cancelCapture();
          rememberAnchor(scope, latestId.current, true);
        } else {
          if (top < lastTop.current - 1) readingHistorySignal.value = true;
          scheduleCapture();
        }
        lastTop.current = top;
      }}
    >
      <div ref={trackRef} class="chat-track">
        {messages.length === 0 && (
          <div class="empty-chat-stage">
            <HistoryPlaceholder loading={props.loading} error={props.error} onRetry={props.onRetry} />
          </div>
        )}

        <TranscriptRows messages={messages} priority={priority} canManageHistory={props.canManageHistory}
          autoCollapseThought={autoCollapseThought}
          showThoughtInline={showThoughtInline}
          thoughtOverrides={userToggledThought}
          active={msg => msg.id === streamingMsgId || msg.id === openMenuId || msg.id === editor?.id ||
            msg.id === thoughtModal?.msgId ||
            (!!activeSegment && msg.swipes.some(s => s.id === activeSegment.swipeId))}
          renderRow={(msg) => {
          const swipe = getActiveSwipe(msg);
          if (!swipe) return null;
          const isStreamingThis = streamingMsgId === msg.id;
          const playingHere = activeSegment?.swipeId === swipe.id ? activeSegment.segIdx : null;

          return (
            <MessageBubble
              scope={key}
              onViewDraft={view}
              onQuote={props.onQuote}
              onMemoryAction={props.onMemoryAction}
              canManageHistory={props.canManageHistory}
              key={msg.id}
              msg={msg}
              swipe={swipe}
              isLast={msg === messages[messages.length - 1]}
              inTail={msg === messages[messages.length - 1] || msg === messages[messages.length - 2]}
              isStreamingThis={isStreamingThis}
              playingHere={playingHere}
              autoCollapseThought={autoCollapseThought}
              showThoughtInline={showThoughtInline}
              thoughtOverride={userToggledThought[swipe.id]}
              editor={props.canManageHistory && editor?.id === msg.id ? editor : undefined}
              menuOpen={openMenuId === msg.id}
              confirmDeleteKey={openMenuId === msg.id ? confirmDeleteKey : null}
              {...rowActions}
              onSetConfirmDeleteKey={setConfirmDeleteKey}
              onOpenLightbox={setLightboxAtt}
              onSwipe={onSwipe}
              onRegenerate={onRegenerate}
              onSynthesize={onSynthesize}
              onReplayAudio={onReplayAudio}
              onToggleHide={onToggleHide}
              onDelete={onDelete}
              onBranchFrom={onBranchFrom}
              onExportMessageAudio={onExportMessageAudio}
            />
          );
        }} />
      </div>

      {viewer}
      <dialog
        ref={lightboxRef}
        class="modal-dialog image-lightbox-dialog"
        aria-label={lightboxAtt?.name || "图片预览"}
        onClose={() => {
          if (lightboxRef.current) lightboxRef.current.returnValue = "";
          setLightboxAtt(null);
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
        <div class="thought-viewer-body scroller">
          {thoughtModal?.text}
        </div>
      </dialog>
    </div>
  );
});
