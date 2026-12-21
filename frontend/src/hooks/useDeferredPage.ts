import { useLayoutEffect, useRef, useState } from "preact/hooks";

/** Fill one page per frame, prioritizing the visible area and browser find. */
export function makePageQueue(fromEnd = true) {
  const waiting = new Map<Element, () => void>();
  let observer: IntersectionObserver | undefined;
  let frame = 0;
  const reveal = (element: Element) => {
    const mount = waiting.get(element);
    if (!mount) return;
    waiting.delete(element);
    observer?.unobserve(element);
    mount();
  };
  function next() {
    frame = 0;
    const page = fromEnd ? Array.from(waiting.keys()).pop() : waiting.keys().next().value;
    if (page) reveal(page);
    if (waiting.size) frame = requestAnimationFrame(next);
  }
  const onFind = (event: KeyboardEvent) => {
    if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === "f") {
      for (const element of waiting.keys()) reveal(element);
    }
  };
  return (element: Element, mount: () => void) => {
    if (!waiting.size) {
      document.addEventListener("keydown", onFind, true);
      if (typeof IntersectionObserver !== "undefined") observer = new IntersectionObserver(entries => {
        for (const entry of entries) if (entry.isIntersecting) reveal(entry.target);
      }, {root: element.closest(".chat-scroll, .settings-content-pane, [role=listbox]"), rootMargin: "100% 0px"});
    }
    waiting.set(element, mount);
    observer?.observe(element);
    if (!frame) frame = requestAnimationFrame(next);
    return () => {
      waiting.delete(element);
      observer?.unobserve(element);
      if (!waiting.size) {
        cancelAnimationFrame(frame);
        frame = 0;
        observer?.disconnect();
        observer = undefined;
        document.removeEventListener("keydown", onFind, true);
      }
    };
  };
}

/** Keep mounted rows alive so find, selection, menus and edit focus survive scrolling. */
export function useDeferredPage(live: boolean, enqueue: ReturnType<typeof makePageQueue>) {
  const [ready, setReady] = useState(live);
  const spacer = useRef<HTMLDivElement>(null);
  useLayoutEffect(() => {
    if (ready) return;
    if (live) { setReady(true); return; }
    if (spacer.current) return enqueue(spacer.current, () => setReady(true));
  }, [ready, live, enqueue]);
  return ready || live ? null : spacer;
}
