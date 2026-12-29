import { useLayoutEffect } from "preact/hooks";
import type { RefObject } from "preact";

let nativePopover: boolean | undefined;
const dismissers = new WeakMap<HTMLElement, () => void>();

export function supportsNativePopover(): boolean {
  if (nativePopover !== undefined) return nativePopover;
  try {
    const probe = document.createElement("div");
    if (!("popover" in probe) || typeof probe.showPopover !== "function" ||
        typeof probe.hidePopover !== "function") return nativePopover = false;
    // Older WebViews and partial polyfills can expose the API but reject the selector.
    probe.matches(":popover-open");
    document.querySelector(":popover-open");
    return nativePopover = true;
  } catch {
    return nativePopover = false;
  }
}

export function isPopoverOpen(el: HTMLElement): boolean {
  return el.classList.contains("is-open") || (supportsNativePopover() && el.matches(":popover-open"));
}

export function hasOpenPopover(): boolean {
  return !!document.querySelector(".composer-popover-menu.is-open, .term-tip-popover.is-open, [popover].is-open") ||
    (supportsNativePopover() && !!document.querySelector(":popover-open"));
}

export function registerPopoverEscape(el: HTMLElement, dismiss: () => void): () => void {
  dismissers.set(el, dismiss);
  return () => dismissers.delete(el);
}

/** Capture before the underlying menu, recorder or native dialog sees the same key. */
export function handlePopoverEscape(event: KeyboardEvent): void {
  if (event.key !== "Escape" || event.defaultPrevented || event.isComposing || event.keyCode === 229) return;
  const dialog = document.activeElement?.closest("dialog[open]") ?? document.querySelector("dialog[open]");
  const scope = dialog ?? document;
  for (const selector of [".term-tip-popover", ".composer-popover-menu"]) {
    for (const el of scope.querySelectorAll<HTMLElement>(selector)) {
      const dismiss = dismissers.get(el);
      if (!dismiss || el.closest("dialog") !== dialog || !isPopoverOpen(el)) continue;
      event.preventDefault();
      event.stopPropagation();
      if (!event.repeat) dismiss();
      return;
    }
  }
}

// A frosted parent or transformed dialog can establish the fixed containing
// block. Subtract its origin rather than positioning twice from the viewport.
export function positionFallback(el: HTMLElement, trigger: HTMLElement): void {
  const r = trigger.getBoundingClientRect();
  Object.assign(el.style, { position: "fixed", inset: "0 auto auto 0", margin: "0", zIndex: "80" });
  const origin = el.getBoundingClientRect();
  const style = getComputedStyle(el);
  const inset = (side: string) => parseFloat(style.getPropertyValue("--menu-safe-" + side)) || 0;
  const view = window.visualViewport;
  const minTop = (view?.offsetTop ?? 0) + inset("top") + 12;
  const maxBottom = (view?.offsetTop ?? 0) + (view?.height ?? window.innerHeight) - inset("bottom") - 12;
  const left = Math.max(10 + inset("left"), Math.min(window.innerWidth - el.offsetWidth - 10 - inset("right"), r.left));
  const above = r.top - el.offsetHeight - 8;
  const top = Math.max(minTop, Math.min(above >= minTop ? above : r.bottom + 8, maxBottom - el.offsetHeight));
  el.style.left = `${left - origin.left}px`;
  el.style.top = `${top - origin.top}px`;
}

function setFallbackOpen(menu: HTMLElement, open: boolean, dock = menu.closest(".composer-dock-floating")): void {
  menu.classList.toggle("is-open", open);
  menu.style.display = open ? "block" : "none";
  dock?.classList.toggle("has-fallback-menu", open || !!dock.querySelector(".composer-popover-menu.is-open"));
}

export function closePopoverMenu(
  menuEl: HTMLDivElement | null,
  triggerEl: HTMLButtonElement | null,
  fromPointer = true
): void {
  try {
    if (supportsNativePopover()) menuEl?.hidePopover?.();
  } catch {
    // ignore
  }
  if (menuEl && !supportsNativePopover()) setFallbackOpen(menuEl, false);
  else menuEl?.classList.remove("is-open");
  triggerEl?.setAttribute("aria-expanded", "false");
  if (fromPointer) {
    triggerEl?.focus({ focusVisible: false } as FocusOptions);
  } else {
    triggerEl?.focus({ preventScroll: true });
  }
}

export function usePopoverMenu(
  triggerRef: RefObject<HTMLButtonElement>,
  menuRef: RefObject<HTMLDivElement>,
  groupRef: RefObject<HTMLDivElement>,
  // A menu mounted on demand can be opened from more than one control.
  dismissOnClose?: () => void,
): void {
  useLayoutEffect(() => {
    const triggerEl = triggerRef.current;
    const menuEl = menuRef.current;
    const focusgroupEl = groupRef.current;
    if (!triggerEl || !menuEl) return;

    const cleanups = [registerPopoverEscape(menuEl, () => {
      closePopoverMenu(menuEl, triggerEl, false);
      dismissOnClose?.();
    })];
    const hasPopover = supportsNativePopover();
    const hasInvoker = hasPopover && "commandForElement" in HTMLButtonElement.prototype;
    const hasFocusGroup = "focusGroup" in HTMLElement.prototype;
    const hasAnchorPos = hasPopover && typeof CSS !== "undefined" && CSS.supports("position-area", "block-start");

    if (!hasPopover) {
      menuEl.removeAttribute("popover");
      const dock = menuEl.closest(".composer-dock-floating");
      const setOpen = (open: boolean) => {
        setFallbackOpen(menuEl, open, dock);
        triggerEl.setAttribute("aria-expanded", open ? "true" : "false");
        if (open && !dismissOnClose) positionFallback(menuEl, triggerEl);
      };
      const onOutside = (e: PointerEvent | FocusEvent) => {
        if (menuEl.classList.contains("is-open") && !menuEl.contains(e.target as Node) && !triggerEl.contains(e.target as Node)) {
          setOpen(false);
          dismissOnClose?.();
        }
      };
      const onTriggerClick = (e: MouseEvent) => {
        e.preventDefault();
        setOpen(!menuEl.classList.contains("is-open"));
      };
      if (dismissOnClose) setOpen(true);
      else triggerEl.addEventListener("click", onTriggerClick);
      document.addEventListener("pointerdown", onOutside);
      document.addEventListener("focusin", onOutside);
      cleanups.push(() => {
        setOpen(false);
        triggerEl.removeEventListener("click", onTriggerClick);
        document.removeEventListener("pointerdown", onOutside);
        document.removeEventListener("focusin", onOutside);
      });
    } else {
      const onToggle = () => {
        const isOpen = isPopoverOpen(menuEl);
        triggerEl.setAttribute("aria-expanded", isOpen ? "true" : "false");
        if (!isOpen) dismissOnClose?.();
        else if (!hasAnchorPos && !dismissOnClose) positionFallback(menuEl, triggerEl);
      };
      menuEl.addEventListener("toggle", onToggle);
      cleanups.push(() => menuEl.removeEventListener("toggle", onToggle));

      const show = () => (menuEl as HTMLElement & { showPopover: (opts: {source: HTMLElement}) => void })
        .showPopover({source: triggerEl});
      if (dismissOnClose) {
        show();
      } else if (!hasInvoker) {
        const onClick = (ev: MouseEvent) => {
          ev.preventDefault();
          if (isPopoverOpen(menuEl)) {
            menuEl.hidePopover();
          } else {
            show();
          }
        };
        triggerEl.addEventListener("click", onClick);
        cleanups.push(() => triggerEl.removeEventListener("click", onClick));
      }
    }

    if (dismissOnClose) {
      const place = () => {
        if (!triggerEl.getClientRects().length) return dismissOnClose();
        if (isPopoverOpen(menuEl)) positionFallback(menuEl, triggerEl);
      };
      place();
      const checked = focusgroupEl?.querySelector<HTMLElement>('[aria-checked="true"]:not(:disabled)');
      (checked ?? menuEl.querySelector<HTMLElement>("[autofocus]"))?.focus();
      const observer = new ResizeObserver(place);
      observer.observe(menuEl);
      observer.observe(triggerEl);
      window.addEventListener("resize", place);
      window.visualViewport?.addEventListener("resize", place);
      window.visualViewport?.addEventListener("scroll", place);
      cleanups.push(() => {
        observer.disconnect();
        window.removeEventListener("resize", place);
        window.visualViewport?.removeEventListener("resize", place);
        window.visualViewport?.removeEventListener("scroll", place);
        triggerEl.setAttribute("aria-expanded", "false");
      });
    }

    if (!hasFocusGroup && focusgroupEl) {
      focusgroupEl.setAttribute("role", "menu");
      focusgroupEl.querySelectorAll("button:not([role])").forEach((b) => b.setAttribute("role", "menuitem"));
      const onKeyDown = (event: KeyboardEvent) => {
        if (!["ArrowDown", "ArrowUp", "Home", "End"].includes(event.key)) return;
        const items = Array.from(focusgroupEl.querySelectorAll<HTMLButtonElement>("button"))
          .filter(b => !b.disabled && b.getClientRects().length);
        if (!items.length) return;
        const idx = items.indexOf(document.activeElement as HTMLButtonElement);
        const nextIdx =
          event.key === "Home"
            ? 0
            : event.key === "End"
            ? items.length - 1
            : idx < 0
            ? 0
            : (idx + (event.key === "ArrowUp" ? -1 : 1) + items.length) % items.length;
        event.preventDefault();
        items[nextIdx].focus();
      };
      focusgroupEl.addEventListener("keydown", onKeyDown, true);
      cleanups.push(() => focusgroupEl.removeEventListener("keydown", onKeyDown, true));
    }

    return () => cleanups.forEach((fn) => fn());
  }, [triggerRef, menuRef, groupRef, dismissOnClose]);
}
