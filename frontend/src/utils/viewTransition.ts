import { isBusySignal, isSingingSignal } from "../state/appStore";

let transitionInFlight = false;

export interface ViewTransitionOrigin {
  x: number;
  y: number;
}

interface ViewTransitionLike {
  ready: Promise<void>;
  finished: Promise<void>;
}

/**
 * Run a synchronous visual DOM flip inside a lightweight View Transition
 * when safe. When a pointer origin is provided, radiates a circular reveal
 * from the toggle control; otherwise falls back to a calm crossfade.
 * Never awaits network writes inside the callback, and degrades silently
 * during streaming, singing, hidden tabs, or reduced motion.
 */
export function runSafeViewTransition(
  applyDomSync: () => void,
  origin?: ViewTransitionOrigin,
): void {
  const doc = typeof document !== "undefined" ? (document as Document & {
    startViewTransition?: (cb: () => void | Promise<void>) => ViewTransitionLike;
  }) : undefined;
  const reducedMotion = typeof window !== "undefined" &&
    typeof window.matchMedia === "function" &&
    window.matchMedia("(prefers-reduced-motion: reduce)").matches;

  if (
    !doc?.startViewTransition ||
    doc.visibilityState !== "visible" ||
    reducedMotion ||
    transitionInFlight ||
    isBusySignal.peek() ||
    isSingingSignal.peek()
  ) {
    applyDomSync();
    return;
  }

  const useRadial = Boolean(
    origin &&
    Number.isFinite(origin.x) &&
    Number.isFinite(origin.y) &&
    (origin.x > 0 || origin.y > 0) &&
    typeof document.documentElement.animate === "function",
  );

  transitionInFlight = true;
  if (useRadial) doc.documentElement.dataset.vtRadial = "1";
  try {
    const vt = doc.startViewTransition(() => {
      applyDomSync();
      // Yield one microtask so Preact signal updates (wallpaper, button labels, layout)
      // flush into the DOM before the browser captures the new View Transition snapshot.
      return Promise.resolve();
    });
    if (useRadial && origin) {
      void vt.ready.then(() => {
        const x = Math.max(0, Math.min(window.innerWidth, origin.x));
        const y = Math.max(0, Math.min(window.innerHeight, origin.y));
        const maxR = Math.hypot(
          Math.max(x, window.innerWidth - x),
          Math.max(y, window.innerHeight - y),
        );
        doc.documentElement.animate(
          {
            clipPath: [
              `circle(0px at ${x}px ${y}px)`,
              `circle(${Math.ceil(maxR)}px at ${x}px ${y}px)`,
            ],
          },
          {
            duration: 420,
            easing: "cubic-bezier(0.22, 1, 0.36, 1)",
            pseudoElement: "::view-transition-new(root)",
          },
        );
      }).catch(() => {});
    } else {
      void vt.ready.catch(() => {});
    }
    void vt.finished.catch(() => {}).finally(() => {
      delete doc.documentElement.dataset.vtRadial;
      transitionInFlight = false;
    });
  } catch {
    delete doc.documentElement.dataset.vtRadial;
    transitionInFlight = false;
    applyDomSync();
  }
}
