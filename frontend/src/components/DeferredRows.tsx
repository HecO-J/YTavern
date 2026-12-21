import type { ComponentChildren } from "preact";
import { useMemo } from "preact/hooks";
import { makePageQueue, useDeferredPage } from "../hooks/useDeferredPage";

const PAGE = 24;
interface Records<T> {
  rows: T[];
  priority?: number;
  render: (record: T, index: number) => ComponentChildren;
}

function Page<T>({rows, render, start, priority = -1, enqueue}: Records<T> & {
  start: number;
  enqueue: ReturnType<typeof makePageQueue>;
}) {
  const urgent = priority >= start && priority < start + PAGE;
  const spacer = useDeferredPage(start === 0 || urgent, enqueue);
  const size = "calc(var(--record-height) * " + Math.min(PAGE, rows.length - start) + ")";
  if (spacer) {
    return <div ref={spacer} aria-hidden="true" style={{height: size}} />;
  }
  return <div role="presentation" class="deferred-rows-page"
    style={urgent ? undefined : {contentVisibility: "auto", containIntrinsicBlockSize: "auto " + size}}>
    {rows.slice(start, start + PAGE).map((row, idx) => render(row, start + idx))}
  </div>;
}

/** Start with the visible records. All rows remain available to find and keyboard navigation. */
export function DeferredRows<T>(props: Records<T>) {
  const enqueue = useMemo(() => makePageQueue(false), []);
  if (props.rows.length <= PAGE * 3) return <>{props.rows.map(props.render)}</>;
  const pages = [];
  for (let i = 0; i < props.rows.length; i += PAGE) {
    pages.push(<Page key={i} {...props} start={i} enqueue={enqueue} />);
  }
  return <>{pages}</>;
}
