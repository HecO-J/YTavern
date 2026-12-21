const INTERVAL = 4000;

/** WebView2 can keep document.visibilityState visible after its WinForms window is hidden. */
export function pollWhileVisible(read: (signal: AbortSignal) => Promise<void>, delay = 0) {
  let active: AbortController | undefined;
  let timer: number | undefined;

  function stop() {
    active?.abort();
    active = undefined;
    window.clearTimeout(timer);
  }
  function sync() {
    if (document.hidden || document.documentElement.hasAttribute("data-desktop-hidden")) { stop(); return; }
    if (active) return;
    const controller = new AbortController();
    active = controller;
    async function poll() {
      try { await read(controller.signal); }
      finally { if (!controller.signal.aborted) timer = window.setTimeout(poll, INTERVAL); }
    }
    timer = window.setTimeout(poll, delay);
  }
  document.addEventListener("visibilitychange", sync);
  window.addEventListener("desktopvisibilitychange", sync);
  sync();
  return () => {
    stop();
    document.removeEventListener("visibilitychange", sync);
    window.removeEventListener("desktopvisibilitychange", sync);
  };
}
