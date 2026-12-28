import { Component } from "preact";
import { useLayoutEffect, useMemo, useRef } from "preact/hooks";
import { makePageQueue, useDeferredPage } from "../../hooks/useDeferredPage";
import { characterDisplayName } from "../../state/appStore";
import type { MessageItem } from "../../types";
import { getActiveSwipe } from "./messageActions";
import { renderStyledContent } from "./styledTextCache";

interface HistoryProps {
  messages: MessageItem[];
  current: number;
  replay: (messageId: string, swipeId: string) => void;
  locate: (messageId: string) => void;
}

const PAGE = 16;
interface PageProps extends HistoryProps {
  start: number;
  enqueue: ReturnType<typeof makePageQueue>;
}

class Items extends Component<PageProps> {
  shouldComponentUpdate(next: PageProps) {
    const prev = this.props;
    for (let i = next.start; i < next.start + PAGE; i++) {
      if (prev.messages[i] !== next.messages[i] || (prev.current === i) !== (next.current === i)) return true;
    }
    return false;
  }

  render({messages, start, current, replay, locate}: PageProps) {
    return <>{messages.slice(start, start + PAGE).map((message, i) => {
      const swipe = getActiveSwipe(message);
      const text = swipe?.display_text || swipe?.raw_content || "";
      return <div key={message.id} class={`galgame-history-item role-${message.role}${start + i === current ? " is-current" : ""}`}>
        <div class="galgame-history-meta">
          <strong>{message.role === "user" ? "你" : characterDisplayName.value}</strong>
          <span class="mono">#{message.seq}</span>
          <div class="galgame-history-actions">
            {message.role === "assistant" && !!swipe?.segments?.length &&
              <button type="button" onClick={() => replay(message.id, swipe.id)}>重听</button>}
            <button type="button" onClick={() => locate(message.id)}>定位此句</button>
          </div>
        </div>
        <div class="galgame-history-text">{text ? renderStyledContent(text) : "（无正文）"}</div>
      </div>;
    })}</>;
  }
}

function HistoryPage(props: PageProps) {
  const {current, start, messages, enqueue} = props;
  const distance = Math.max(start - current, current - (start + PAGE - 1), 0);
  const spacer = useDeferredPage(distance < 5, enqueue, distance);
  const height = (Math.min(PAGE, messages.length - start) * 98 - 10) + "px";
  if (spacer) return <div ref={spacer} aria-hidden="true" style={{height, flexShrink: 0, overflowAnchor: "none"}} />;
  return <div style={{display: "flex", flexDirection: "column", gap: "inherit", flexShrink: 0,
    contentVisibility: distance ? "auto" : "visible", containIntrinsicBlockSize: "auto " + height}}>
    <Items {...props} />
  </div>;
}

function HistoryList(props: HistoryProps) {
  const enqueue = useMemo(makePageQueue, []);
  const pages = [];
  for (let start = 0; start < props.messages.length; start += PAGE) {
    pages.push(<HistoryPage {...props} key={start} start={start} enqueue={enqueue} />);
  }
  return <div class="galgame-history-list scroller">
    {pages.length ? pages : <p class="panel-note">当前还没有对话记录。</p>}
  </div>;
}

export function GalgameHistoryDialog(props: HistoryProps & {open: boolean; close: () => void}) {
  const {messages, current, open, close} = props;
  const dialog = useRef<HTMLDialogElement>(null);
  const latest = useRef(props);
  latest.current = props;
  const list = useMemo(() => open && <HistoryList messages={messages} current={current}
    locate={id => latest.current.locate(id)} replay={(id, swipe) => latest.current.replay(id, swipe)} />,
  [open, messages, current]);

  useLayoutEffect(() => {
    const element = dialog.current;
    if (!element) return;
    if (open && !element.open) {
      element.showModal();
      element.querySelector(".is-current")?.scrollIntoView({block: "center", behavior: "instant"});
    } else if (!open && element.open) element.close();
  }, [open]);

  return <dialog ref={dialog} class="modal-dialog galgame-history-dialog" aria-label="剧场历史记录"
    onClose={e => {
      if (e.currentTarget.open) return;
      e.currentTarget.returnValue = "";
      close();
    }}
    onClick={e => { if (e.target === dialog.current) close(); }}
    {...({closedby: "any"} as Record<string, unknown>)}>
    <div class="dialog-head">
      <h3 class="dialog-title" style="font-size:15px;">历史记录（共 {messages.length} 条）</h3>
      <button type="button" autofocus onClick={close}>关闭</button>
    </div>
    {list}
  </dialog>;
}
