import { Component, type ComponentChildren } from "preact";
import { useMemo } from "preact/hooks";
import { makePageQueue, useDeferredPage } from "../hooks/useDeferredPage";
import type { MessageItem } from "../types";

const PAGE = 32;
const GROUP = 8;

interface TranscriptProps {
  priority?: number;
  canManageHistory: boolean;
  messages: MessageItem[];
  renderRow: (message: MessageItem) => ComponentChildren;
  active: (message: MessageItem) => boolean;
  autoCollapseThought: boolean;
  showThoughtInline: boolean;
  thoughtOverrides: Record<string, boolean>;
}

interface PageProps extends TranscriptProps {
  start: number;
  enqueue: ReturnType<typeof makePageQueue>;
}

// Per-token updates already go directly to the current bubble. Avoid creating
// thousands of virtual nodes when an edit, playback or a new turn starts.
class PageRows extends Component<PageProps> {
  shouldComponentUpdate(next: PageProps) {
    const prev = this.props;
    const end = next.start + PAGE;
    if (end + PAGE >= Math.min(prev.messages.length, next.messages.length) ||
        prev.canManageHistory !== next.canManageHistory ||
        prev.autoCollapseThought !== next.autoCollapseThought ||
        prev.showThoughtInline !== next.showThoughtInline) return true;
    for (let i = next.start; i < end; i++) {
      const msg = next.messages[i];
      if (msg !== prev.messages[i] || prev.active(msg) || next.active(msg)) return true;
      if (prev.thoughtOverrides !== next.thoughtOverrides &&
          msg.swipes.some(s => prev.thoughtOverrides[s.id] !== next.thoughtOverrides[s.id])) return true;
    }
    return false;
  }
  render({start, messages, renderRow}: PageProps) {
    // Rendering a whole page as it enters a phone viewport can miss a frame.
    // Let the browser lay it out in smaller groups, while keeping the DOM order.
    const groups = [];
    for (let i = start; i < Math.min(start + PAGE, messages.length); i += GROUP) {
      groups.push(<div class="history-page" key={i}>{messages.slice(i, i + GROUP).map(renderRow)}</div>);
    }
    return <>{groups}</>;
  }
}

function HistoryPage(props: PageProps) {
  const {messages, start, enqueue} = props;
  const urgent = props.priority !== undefined && props.priority >= start && props.priority < start + PAGE;
  const live = urgent || messages.length <= PAGE * 5 || start + 2 * PAGE >= messages.length;
  const spacer = useDeferredPage(live, enqueue);
  if (spacer) {
    return <div ref={spacer} class="history-space" aria-hidden="true" style={{height: PAGE * 145}} />;
  }
  return <PageRows {...props} />;
}

export function TranscriptRows(props: TranscriptProps) {
  const enqueue = useMemo(makePageQueue, []);
  const pages = [];
  for (let start = 0; start < props.messages.length; start += PAGE) {
    pages.push(<HistoryPage key={start} {...props} start={start} enqueue={enqueue} />);
  }
  return <>{pages}</>;
}
