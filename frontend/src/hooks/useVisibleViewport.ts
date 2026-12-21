import { useLayoutEffect } from "preact/hooks";

/** WebViews that ignore interactive-widget can pan a smaller viewport over the
 * layout viewport when the keyboard opens. Leave regular resizing and zoom to CSS. */
export function useVisibleViewport() {
  useLayoutEffect(() => {
    const view = window.visualViewport;
    if (!view) return;
    const root = document.documentElement;
    let frame = 0;
    const reset = () => {
      root.style.removeProperty("--visible-height");
      root.style.removeProperty("--visible-top");
      root.style.removeProperty("--visible-bottom");
    };
    const measure = () => {
      frame = 0;
      const hidden = innerHeight - view.height;
      if (view.height <= 0 || Math.abs(view.scale - 1) > .01 || hidden < 80) {
        reset();
        return;
      }
      const top = Math.max(0, Math.min(hidden, view.offsetTop));
      root.style.setProperty("--visible-height", `${view.height}px`);
      root.style.setProperty("--visible-top", `${top}px`);
      root.style.setProperty("--visible-bottom", `${hidden - top}px`);
    };
    const queue = () => { if (!frame) frame = requestAnimationFrame(measure); };
    measure();
    view.addEventListener("resize", queue);
    view.addEventListener("scroll", queue);
    window.addEventListener("resize", queue);
    return () => {
      cancelAnimationFrame(frame);
      view.removeEventListener("resize", queue);
      view.removeEventListener("scroll", queue);
      window.removeEventListener("resize", queue);
      reset();
    };
  }, []);
}
