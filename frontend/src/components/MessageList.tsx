import { Component, type FunctionComponent } from "preact";
import { useLayoutEffect, useMemo, useRef, useState } from "preact/hooks";
import type { ChatAttachment, MessageItem, SwipeItem } from "../types";
import { MessageBubble as Bubble } from "./MessageBubble";
import type { MemoryAction } from "../state/memoryLink";
import { TranscriptRows } from "./TranscriptRows";
import { characterNickname, readingHistorySignal } from "../state/appStore";
import { safeUploadUrl } from "../utils/safeUrl";

interface MessageListProps {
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
  onEditSave: (msgId: string, rawContent: string, thoughtText: string) => void | Promise<boolean | void>;
  onToggleHide: (msgId: string, hide: boolean) => void;
  onDelete: (msgId: string, truncateAfter: boolean) => void;
  onBranchFrom: (msgId: string, isCheckpoint: boolean) => void;
  onExportMessageAudio: (msgId: string) => void;
}

function getActiveSwipe(msg: MessageItem): SwipeItem | undefined {
  return msg.swipes.find((s) => s.swipe_index === msg.active_swipe_index) || msg.swipes[0];
}

// Keep native input/change semantics across the app. Importing preact/compat
// just for memo would also convert range change handlers to input handlers.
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
  const place = () => {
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
    panel.style.maxHeight = Math.max(0, room) + "px";
    const y = above > below ? button.top - gap - panel.offsetHeight : button.bottom + gap;
    panel.style.top = Math.max(top, Math.min(y, bottom - panel.offsetHeight)) + "px";
    panel.style.left = Math.max(view.left + gap, Math.min(button.right - panel.offsetWidth,
      view.right - panel.offsetWidth - gap)) + "px";
  };
  place();
  const observer = new ResizeObserver(place);
  observer.observe(scroll);
  observer.observe(panel);
  const floor = trigger.closest(".message-floor");
  if (floor) observer.observe(floor);
  scroll.addEventListener("scroll", place);
  return () => {
    observer.disconnect();
    scroll.removeEventListener("scroll", place);
  };
}

export function MessageList(props: MessageListProps) {
  // Draft edits re-render the shell. Forward actions to its latest closures
  // without diffing every history row for each keystroke.
  const latest = useRef(props);
  latest.current = props;
  const actions = useMemo(() => ({
    onSwipe: (id: string, delta: number) => latest.current.onSwipe(id, delta),
    onRegenerate: (id: string) => latest.current.onRegenerate(id),
    onSynthesize: (id: string, sw: string, seg?: number) => latest.current.onSynthesize(id, sw, seg),
    onReplayAudio: (id: string, sw: string, seg?: number) => latest.current.onReplayAudio(id, sw, seg),
    onEditSave: (id: string, raw: string, thought: string) => latest.current.onEditSave(id, raw, thought),
    onToggleHide: (id: string, hide: boolean) => latest.current.onToggleHide(id, hide),
    onDelete: (id: string, after: boolean) => latest.current.onDelete(id, after),
    onBranchFrom: (id: string, checkpoint: boolean) => latest.current.onBranchFrom(id, checkpoint),
    onExportMessageAudio: (id: string) => latest.current.onExportMessageAudio(id),
    onMemoryAction: (action: MemoryAction) => latest.current.onMemoryAction?.(action),
  }), []);
  return <MessageTimeline {...props} {...actions} />;
}

const MessageTimeline = withStableProps(function MessageTimeline(props: MessageListProps) {
  const {
    messages, streamingMsgId, activeSegment, autoCollapseThought, showThoughtInline,
    onSwipe, onRegenerate, onSynthesize, onReplayAudio, onEditSave, onToggleHide, onDelete, onBranchFrom, onExportMessageAudio,
  } = props;

  const [editingId, setEditingId] = useState<string | null>(null);
  const [editRaw, setEditRaw] = useState("");
  const [editThought, setEditThought] = useState("");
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
  const rowActions = useMemo(() => ({
    onToggleThought: (sid: string, open: boolean) => setUserToggledThought(prev => ({ ...prev, [sid]: open })),
    onViewThought: (msgId: string, text: string) => setThoughtModal({ msgId, text }),
    onStartEdit: (id: string, raw: string, thought: string) => {
      setEditingId(id);
      setEditRaw(raw);
      setEditThought(thought);
      setOpenMenuId(null);
    },
    onCancelEdit: () => setEditingId(null),
    onToggleMenu: (id: string) => {
      setConfirmDeleteKey(null);
      setOpenMenuId(prev => prev === id ? null : id);
    },
    onCloseMenu: () => {
      setOpenMenuId(null);
      setConfirmDeleteKey(null);
    },
  }), []);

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

  const followTail = () => {
    const el = scrollerRef.current;
    if (!el || readingHistorySignal.peek()) return;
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
        if (gap <= 3) readingHistorySignal.value = false;
        else if (top < lastTop.current - 1) readingHistorySignal.value = true;
        lastTop.current = top;
      }}
    >
      <div ref={trackRef} class="chat-track">
        {messages.length === 0 && (
          <div class="empty-chat-stage">
            <h2>和{characterNickname.value}聊聊</h2>
            <p>写下第一句话，也可以拖入图片或文档。</p>
          </div>
        )}

        <TranscriptRows messages={messages}
          autoCollapseThought={autoCollapseThought}
          showThoughtInline={showThoughtInline}
          thoughtOverrides={userToggledThought}
          active={msg => msg.id === streamingMsgId || msg.id === openMenuId || msg.id === editingId ||
            msg.id === thoughtModal?.msgId ||
            (!!activeSegment && msg.swipes.some(s => s.id === activeSegment.swipeId))}
          renderRow={(msg) => {
          const swipe = getActiveSwipe(msg);
          if (!swipe) return null;
          const isStreamingThis = streamingMsgId === msg.id;
          const playingHere = activeSegment?.swipeId === swipe.id ? activeSegment.segIdx : null;

          return (
            <MessageBubble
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
              isEditing={props.canManageHistory && editingId === msg.id}
              editRaw={editingId === msg.id ? editRaw : ""}
              editThought={editingId === msg.id ? editThought : ""}
              menuOpen={openMenuId === msg.id}
              confirmDeleteKey={openMenuId === msg.id ? confirmDeleteKey : null}
              {...rowActions}
              onSaveEdit={editingId !== msg.id ? undefined : async (id) => {
                try {
                  const ok = await onEditSave(id, editRaw, editThought);
                  if (ok !== false) setEditingId(null);
                } catch {
                  // Keep edit box open so user edits are not lost on failure.
                }
              }}
              onEditRawChange={setEditRaw}
              onEditThoughtChange={setEditThought}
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
