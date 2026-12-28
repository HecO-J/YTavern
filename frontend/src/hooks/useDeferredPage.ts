import { useLayoutEffect, useRef, useState } from "preact/hooks";

/** Render at most one background page per frame. Preact commits the state
 * change in a microtask, so timing the enqueue call alone understates its cost. */
export function makePageQueue(fromEnd = true) {
  const waiting = new Map<Element, {mount: () => void; priority: number}>();
  const visible = new Set<Element>();
  let observer: IntersectionObserver | undefined;
  let root: Element | null;
  let frame = 0, skipped = 0;
  function remove(element: Element) {
    if (!waiting.delete(element)) return;
    visible.delete(element);
    observer?.unobserve(element);
    if (waiting.size) return;
    cancelAnimationFrame(frame);
    frame = 0;
    observer?.disconnect();
    observer = undefined;
    document.removeEventListener("keydown", onFind, true);
    document.removeEventListener("selectionchange", onSelect);
  }
  function reveal(element: Element) {
    const page = waiting.get(element);
    if (!page) return;
    remove(element);
    page.mount();
  }
  function next(timestamp: number) {
    frame = 0;
    if (!waiting.size) return;
    if (performance.now() - timestamp < 8 || skipped >= 2) {
      skipped = 0;
      let page: Element | undefined;
      let best = Infinity;
      for (const [element, {priority}] of waiting) {
        if (visible.size && !visible.has(element)) continue;
        if (priority < best || (priority === best && fromEnd)) {
          best = priority;
          page = element;
        }
      }
      if (page) reveal(page);
    } else skipped++;
    if (waiting.size) frame = requestAnimationFrame(next);
  }
  function revealAll() {
    for (const element of waiting.keys()) reveal(element);
  }
  function onFind(event: KeyboardEvent) {
    if (!event.ctrlKey && !event.metaKey) return;
    const key = event.key.toLowerCase();
    if (key === "f" || (key === "a" && !(event.target instanceof Element &&
        event.target.closest("input,textarea,[contenteditable]")))) revealAll();
  }
  function onSelect() {
    const selection = window.getSelection();
    if (selection && !selection.isCollapsed && root?.contains(selection.anchorNode)) revealAll();
  }
  return (element: Element, mount: () => void, priority = 0) => {
    if (!waiting.size) {
      root = element.closest(".chat-scroll, .galgame-history-list, .settings-content-pane, [role=listbox]");
      document.addEventListener("keydown", onFind, true);
      document.addEventListener("selectionchange", onSelect);
      if (typeof IntersectionObserver !== "undefined") observer = new IntersectionObserver(entries => {
        for (const entry of entries) {
          if (!waiting.has(entry.target)) continue;
          if (entry.isIntersecting) visible.add(entry.target);
          else visible.delete(entry.target);
        }
      }, {root, rootMargin: "100% 0px"});
    }
    waiting.set(element, {mount, priority});
    observer?.observe(element);
    if (!frame) frame = requestAnimationFrame(next);
    return () => remove(element);
  };
}

/** Keep mounted rows alive so find, selection, menus and edit focus survive scrolling. */
export function useDeferredPage(live: boolean, enqueue: ReturnType<typeof makePageQueue>, priority = 0) {
  const [ready, setReady] = useState(live);
  const spacer = useRef<HTMLDivElement>(null);
  useLayoutEffect(() => {
    if (ready) return;
    if (live) { setReady(true); return; }
    if (spacer.current) return enqueue(spacer.current, () => setReady(true), priority);
  }, [ready, live, enqueue, priority]);
  return ready || live ? null : spacer;
}
