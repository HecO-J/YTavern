const pendingFrames = new WeakMap<HTMLElement, number>();
const pendingCoords = new WeakMap<HTMLElement, { x: number; y: number }>();

function isFloatingTopBarActive(topBar: Element | null): boolean {
  return (
    document.documentElement.dataset.topBar === "floating" &&
    document.documentElement.dataset.desktopMode !== "mini" &&
    window.innerWidth >= 1041 &&
    !topBar?.querySelector(".live-sensors")
  );
}

export function handleStarlightSheenMove(ev: PointerEvent): void {
  if (ev.pointerType !== "mouse" || document.documentElement.dataset.uiStyle !== "starlight") return;
  const el = ev.currentTarget as HTMLElement | null;
  if (!el) return;

  if (el.classList.contains("top-bar")) {
    if (isFloatingTopBarActive(el)) return;
  } else if (el.classList.contains("brand-cluster") || el.classList.contains("top-actions")) {
    if (!isFloatingTopBarActive(el.closest(".top-bar"))) return;
  }

  pendingCoords.set(el, { x: ev.clientX, y: ev.clientY });
  if (pendingFrames.has(el)) return;
  const rafId = window.requestAnimationFrame(() => {
    pendingFrames.delete(el);
    const coords = pendingCoords.get(el);
    if (!coords || document.documentElement.dataset.uiStyle !== "starlight") return;
    const rect = el.getBoundingClientRect();
    el.style.setProperty("--spot-x", `${Math.round(coords.x - rect.left)}px`);
    el.style.setProperty("--spot-y", `${Math.round(coords.y - rect.top)}px`);
    el.style.setProperty("--sheen-o", "1");
  });
  pendingFrames.set(el, rafId);
}

export function handleStarlightSheenLeave(ev: PointerEvent): void {
  const el = ev.currentTarget as HTMLElement | null;
  if (!el) return;
  const rafId = pendingFrames.get(el);
  if (rafId !== undefined) {
    window.cancelAnimationFrame(rafId);
    pendingFrames.delete(el);
  }
  pendingCoords.delete(el);
  el.style.setProperty("--sheen-o", "0");
}
