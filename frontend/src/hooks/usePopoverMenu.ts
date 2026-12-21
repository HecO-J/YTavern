import { useEffect } from "preact/hooks";
import type { RefObject } from "preact";

export function closePopoverMenu(
  menuEl: HTMLDivElement | null,
  triggerEl: HTMLButtonElement | null,
  fromPointer = true
): void {
  try {
    menuEl?.hidePopover?.();
  } catch {
    // ignore
  }
  menuEl?.classList.remove("is-open");
  if (menuEl && !Object.hasOwn(HTMLElement.prototype, "popover")) {
    menuEl.style.display = "none";
  }
  triggerEl?.setAttribute("aria-expanded", "false");
  if (fromPointer) {
    triggerEl?.focus({ focusVisible: false } as FocusOptions);
  } else {
    triggerEl?.focus();
  }
}

export function usePopoverMenu(
  triggerRef: RefObject<HTMLButtonElement>,
  menuRef: RefObject<HTMLDivElement>,
  groupRef: RefObject<HTMLDivElement>
): void {
  useEffect(() => {
    const triggerEl = triggerRef.current;
    const menuEl = menuRef.current;
    const focusgroupEl = groupRef.current;
    if (!triggerEl || !menuEl) return;

    const cleanups: Array<() => void> = [];
    const hasPopover = Object.hasOwn(HTMLElement.prototype, "popover");
    const hasInvoker = hasPopover && "commandForElement" in HTMLButtonElement.prototype;
    const hasFocusGroup = "focusGroup" in HTMLElement.prototype;
    const hasAnchorPos = typeof CSS !== "undefined" && CSS.supports("position-area", "block-start");

    const positionFallback = () => {
      if (hasAnchorPos) return;
      const r = triggerEl.getBoundingClientRect();
      menuEl.style.position = "fixed";
      menuEl.style.inset = "auto";
      menuEl.style.margin = "0";
      menuEl.style.zIndex = "80";
      menuEl.style.left = `${Math.max(10, Math.min(window.innerWidth - menuEl.offsetWidth - 10, r.left))}px`;
      const mw = menuEl.offsetHeight || 168;
      menuEl.style.top = `${Math.max(12, r.top - mw - 8)}px`;
    };

    if (!hasPopover) {
      const setOpen = (open: boolean) => {
        menuEl.classList.toggle("is-open", open);
        menuEl.style.display = open ? "block" : "none";
        triggerEl.setAttribute("aria-expanded", open ? "true" : "false");
        if (open) positionFallback();
      };
      const onDocDown = (e: PointerEvent) => {
        if (menuEl.classList.contains("is-open") && !menuEl.contains(e.target as Node) && !triggerEl.contains(e.target as Node)) {
          setOpen(false);
        }
      };
      const onTriggerClick = (e: MouseEvent) => {
        e.preventDefault();
        setOpen(!menuEl.classList.contains("is-open"));
      };
      triggerEl.addEventListener("click", onTriggerClick);
      document.addEventListener("pointerdown", onDocDown);
      cleanups.push(() => {
        triggerEl.removeEventListener("click", onTriggerClick);
        document.removeEventListener("pointerdown", onDocDown);
      });
    } else {
      const onToggle = (ev: Event) => {
        const isOpen = (ev as ToggleEvent).newState === "open" || menuEl.matches(":popover-open");
        triggerEl.setAttribute("aria-expanded", isOpen ? "true" : "false");
        if (isOpen) positionFallback();
      };
      menuEl.addEventListener("toggle", onToggle);
      cleanups.push(() => menuEl.removeEventListener("toggle", onToggle));

      if (!hasInvoker) {
        const onClick = (ev: MouseEvent) => {
          ev.preventDefault();
          if (menuEl.matches(":popover-open")) {
            menuEl.hidePopover();
          } else {
            (menuEl as HTMLElement & { showPopover: (opts?: { source?: HTMLElement }) => void }).showPopover({
              source: triggerEl,
            });
          }
        };
        triggerEl.addEventListener("click", onClick);
        cleanups.push(() => triggerEl.removeEventListener("click", onClick));
      }
    }

    if (!hasFocusGroup && focusgroupEl) {
      focusgroupEl.setAttribute("role", "menu");
      focusgroupEl.querySelectorAll("button:not([role])").forEach((b) => b.setAttribute("role", "menuitem"));
      const onKeyDown = (event: KeyboardEvent) => {
        if (!["ArrowDown", "ArrowUp", "Home", "End"].includes(event.key)) return;
        const items = Array.from(focusgroupEl.querySelectorAll<HTMLButtonElement>("button")).filter((b) => !b.disabled);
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
  }, [triggerRef, menuRef, groupRef]);
}
