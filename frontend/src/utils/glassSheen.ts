interface Sheen {
  host: HTMLElement;
  clip: HTMLSpanElement;
  pool: HTMLSpanElement;
  edge: HTMLSpanElement;
}

const layers = new WeakMap<HTMLElement, Sheen>();
let active: Sheen | undefined;
let frame: number | undefined;
let clientX = 0;
let clientY = 0;
let reducedMotion: MediaQueryList | undefined;
let hostObserver: MutationObserver | undefined;

function isFloatingTopBarActive(topBar: Element | null): boolean {
  return (
    document.documentElement.dataset.topBar === "floating" &&
    document.documentElement.dataset.desktopMode !== "mini" &&
    window.innerWidth >= 1041 &&
    !topBar?.querySelector(".live-sensors")
  );
}

// Clip just the highlight, never the host's menus or focus rings. The border
// mask stays in surface coordinates while both pre-painted spots move inside.
function sheenFor(host: HTMLElement): Sheen {
  const cached = layers.get(host);
  if (cached?.clip.parentElement === host) return cached;
  const clip = document.createElement("span");
  clip.className = "glass-sheen";
  clip.setAttribute("aria-hidden", "true");
  const pool = document.createElement("span");
  const rim = document.createElement("span");
  rim.className = "glass-sheen-rim";
  const edge = document.createElement("span");
  rim.append(edge);
  clip.append(pool, rim);
  host.append(clip);
  const sheen = { host, clip, pool, edge };
  layers.set(host, sheen);
  return sheen;
}

export function resetStarlightSheen(): void {
  if (frame !== undefined) window.cancelAnimationFrame(frame);
  frame = undefined;
  hostObserver?.disconnect();
  active?.clip.classList.remove("is-lit");
  active = undefined;
  if (reducedMotion?.removeEventListener) reducedMotion.removeEventListener("change", resetStarlightSheen);
  else reducedMotion?.removeListener?.(resetStarlightSheen);
}

// Removal need not dispatch pointerleave. Watch only the ancestor chain so
// streaming chat and lyric updates inside sibling subtrees stay off this path.
function watchActiveHost(): void {
  if (!active?.host.isConnected) {
    resetStarlightSheen();
    return;
  }
  hostObserver ??= new MutationObserver(watchActiveHost);
  hostObserver.disconnect();
  for (let parent = active.host.parentNode; parent; parent = parent.parentNode) {
    hostObserver.observe(parent, { childList: true });
  }
}

function drawSheen(): void {
  frame = undefined;
  if (!active?.host.isConnected || reducedMotion?.matches ||
      document.documentElement.dataset.uiStyle !== "starlight") {
    resetStarlightSheen();
    return;
  }
  const { host, clip, pool, edge } = active;
  const rect = host.getBoundingClientRect();
  const x = Math.round(clientX - rect.left);
  const y = Math.round(clientY - rect.top);
  const transform = `translate3d(${x}px, ${y}px, 0)`;
  pool.style.transform = transform;
  edge.style.transform = transform;
  if (!clip.classList.contains("is-lit")) clip.classList.add("is-lit");
}

export function handleStarlightSheenMove(ev: PointerEvent): void {
  if (ev.pointerType !== "mouse" || document.documentElement.dataset.uiStyle !== "starlight") return;
  const el = ev.currentTarget as HTMLElement | null;
  if (!el?.isConnected || window.innerWidth < 769) return;
  reducedMotion ??= window.matchMedia?.("(prefers-reduced-motion: reduce)");
  if (reducedMotion?.matches) return;

  if (el.classList.contains("top-bar")) {
    if (isFloatingTopBarActive(el)) return;
  } else if (el.classList.contains("brand-cluster") || el.classList.contains("top-actions")) {
    if (!isFloatingTopBarActive(el.closest(".top-bar"))) return;
  }

  if (active?.host !== el) {
    if (active) resetStarlightSheen();
    active = sheenFor(el);
    watchActiveHost();
    if (reducedMotion?.addEventListener) reducedMotion.addEventListener("change", resetStarlightSheen);
    else reducedMotion?.addListener?.(resetStarlightSheen);
  }
  clientX = ev.clientX;
  clientY = ev.clientY;
  frame ??= window.requestAnimationFrame(drawSheen);
}

export function handleStarlightSheenLeave(ev: PointerEvent): void {
  if (active?.host === ev.currentTarget) resetStarlightSheen();
}
