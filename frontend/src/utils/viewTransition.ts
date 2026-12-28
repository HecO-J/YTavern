import { isBusySignal, isSingingSignal } from "../state/appStore";

let transitionInFlight = false;

export interface ViewTransitionOrigin {
  x: number;
  y: number;
}

/** Capture only the optimistic DOM change. Never hold a snapshot open for a network write. */
export function runSafeViewTransition(
  applyDomSync: () => void | Promise<void>,
  _origin?: ViewTransitionOrigin,
): void {
  // The browser can invoke this after the caller has returned. Observe the write
  // here, including on the fallback path. The store handles optimistic rollback.
  let applied = false;
  const apply = () => {
    if (applied) return;
    applied = true;
    const pending = applyDomSync();
    if (pending) void pending.catch(() => {});
  };

  if (
    typeof document === "undefined" ||
    typeof document.startViewTransition !== "function" ||
    document.visibilityState !== "visible" ||
    (typeof window !== "undefined" && window.matchMedia?.("(prefers-reduced-motion: reduce)").matches) ||
    transitionInFlight ||
    isBusySignal.peek() ||
    isSingingSignal.peek()
  ) {
    apply();
    return;
  }

  transitionInFlight = true;
  try {
    const transition = document.startViewTransition(async () => {
      apply();
      // Allow Preact's queued signal updates to flush before the new snapshot.
      await Promise.resolve();
    });
    // Skipped transitions and failed updates can reject independently.
    void transition.ready.catch(() => {});
    void transition.updateCallbackDone?.catch(() => {});
    void transition.finished.catch(() => {}).finally(() => { transitionInFlight = false; });
  } catch {
    transitionInFlight = false;
    apply();
  }
}
