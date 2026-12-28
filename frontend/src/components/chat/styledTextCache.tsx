import { useLayoutEffect, useMemo, useReducer } from "preact/hooks";
import { streamingContentSignal } from "../../state/appStore";

// Completed markers are immutable on append. Only an unmatched '*' followed
// by at most 60 non-newline characters can still become a new action.
function createParser() {
  let previous = "";
  let resume = 0;
  const actions: {start: number; end: number}[] = [];
  const marker = /\*[^*\n]{1,60}\*/g;
  return (text: string) => {
    if (!text.startsWith(previous)) {
      resume = 0;
      actions.length = 0;
    }
    previous = text;
    marker.lastIndex = resume;
    let match: RegExpExecArray | null;
    while ((match = marker.exec(text))) {
      actions.push({start: match.index, end: marker.lastIndex});
      resume = marker.lastIndex;
    }
    resume = Math.max(resume, text.length - 61);

    const parts = [];
    let cursor = 0;
    const leading = actions[0]?.start === 0 && (actions.length > 1 || !!text.slice(actions[0].end).trim());
    const plain = (end: number) => {
      const value = text.slice(cursor, end);
      const clean = leading && cursor === actions[0].end ? value.replace(/^[ \t]+/, "") : value;
      parts.push(<span key={cursor}>{clean}</span>);
    };
    for (const {start, end} of actions) {
      if (start > cursor) plain(start);
      parts.push(<em key={start} class={`stage-action-inline${leading && !start ? " is-leading" : ""}`}>
        {text.slice(start + 1, end - 1)}
      </em>);
      cursor = end;
    }
    if (cursor < text.length || !parts.length) plain(text.length);
    return parts;
  };
}

export function renderStyledContent(text: string) {
  return createParser()(text);
}

export function useStyledContent(text: string) {
  const parse = useMemo(createParser, []);
  return useMemo(() => parse(text), [parse, text]);
}

// Do not read the live signal during render: unrelated thought/audio updates
// between frames must also see the last published frame. Final swipes bypass
// the frame queue entirely, including when completion precedes the first frame.
export function useDisplayText(swipeId: string | undefined, streaming: boolean, finalized: string) {
  const frame = useMemo(() => ({text: streaming ? streamingContentSignal.peek() : ""}), [swipeId, streaming]);
  const [, publish] = useReducer((n: number) => n + 1, 0);
  useLayoutEffect(() => {
    if (!streaming) return;
    let ticket = 0;
    const unsubscribe = streamingContentSignal.subscribe(text => {
      if (ticket || text === frame.text) return;
      ticket = requestAnimationFrame(() => {
        ticket = 0;
        frame.text = streamingContentSignal.peek();
        publish(0);
      });
    });
    return () => {
      unsubscribe();
      cancelAnimationFrame(ticket);
    };
  }, [streaming, frame]);
  return streaming ? frame.text : finalized;
}
