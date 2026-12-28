import { useEffect, useId, useRef, useState } from "preact/hooks";
import type { ComponentChildren } from "preact";
import { TERM_GLOSSARY, type TermGlossaryId } from "./settings/termGlossary";
import { isPopoverOpen, positionFallback, registerPopoverEscape, supportsNativePopover } from "../hooks/usePopoverMenu";

let hintMode: "hint" | "auto" | undefined;
let fallbackHint: { element: HTMLDivElement; close: () => void } | undefined;

function nativeHintMode(): "hint" | "auto" {
  if (!hintMode) {
    const probe = document.createElement("div");
    probe.setAttribute("popover", "hint");
    hintMode = probe.popover === "hint" ? "hint" : "auto";
  }
  return hintMode;
}

interface TermTipProps {
  id: TermGlossaryId;
  children?: ComponentChildren;
  title?: string;
  text?: string;
}

export function TermTip({ id, children, title, text }: TermTipProps) {
  const entry = TERM_GLOSSARY[id];
  const uid = useId().replace(/[^a-zA-Z0-9_-]/g, "");
  const popoverId = `term-tip-${id}-${uid}`;
  const triggerRef = useRef<HTMLSpanElement>(null);
  const popoverRef = useRef<HTMLDivElement | null>(null);
  const titleRef = useRef<HTMLElement | null>(null);
  const bodyRef = useRef<HTMLParagraphElement | null>(null);
  const [open, setOpen] = useState(false);
  const showTimerRef = useRef<number | null>(null);
  const hideTimerRef = useRef<number | null>(null);

  const heading = title || ("title" in entry && entry.title) || entry.label;
  const description = text || entry.description;
  const display = children ?? entry.label;

  const clearTimers = () => {
    if (showTimerRef.current !== null) {
      window.clearTimeout(showTimerRef.current);
      showTimerRef.current = null;
    }
    if (hideTimerRef.current !== null) {
      window.clearTimeout(hideTimerRef.current);
      hideTimerRef.current = null;
    }
  };

  const openPopover = () => {
    const el = popoverRef.current;
    const trigger = triggerRef.current;
    if (!el || !trigger || isPopoverOpen(el)) return;
    if (!supportsNativePopover()) {
      // Tabbing to another term can outrun the previous hint's hide delay.
      fallbackHint?.close();
      fallbackHint = { element: el, close: closePopover };
      el.classList.add("is-open");
      positionFallback(el, trigger);
      setOpen(true);
      return;
    }
    try {
      (el as HTMLElement & { showPopover(opts: { source: HTMLElement }): void }).showPopover({ source: trigger });
    } catch {
      // Earlier implementations do not accept a source option.
      if (el.isConnected && !isPopoverOpen(el)) el.showPopover();
    }
  };

  const closePopover = () => {
    const el = popoverRef.current;
    if (!el || !isPopoverOpen(el)) return;
    if (supportsNativePopover()) el.hidePopover();
    else {
      if (fallbackHint?.element === el) fallbackHint = undefined;
      el.classList.remove("is-open");
    }
    setOpen(false);
  };

  const scheduleShow = (delayMs = 150) => {
    clearTimers();
    showTimerRef.current = window.setTimeout(openPopover, delayMs);
  };

  const scheduleHide = () => {
    clearTimers();
    hideTimerRef.current = window.setTimeout(closePopover, 180);
  };

  useEffect(() => {
    if (typeof document === "undefined") return;
    const host = triggerRef.current?.closest("dialog") || document.body;
    const el = document.createElement("div");
    el.id = popoverId;
    el.setAttribute("role", "tooltip");
    if (supportsNativePopover()) el.setAttribute("popover", nativeHintMode());
    el.dataset.termTip = "1";
    el.className = "term-tip-popover";

    const titleEl = document.createElement("strong");
    titleEl.className = "term-tip-title";
    titleEl.textContent = heading;

    const bodyEl = document.createElement("p");
    bodyEl.className = "term-tip-body";
    bodyEl.textContent = description;

    el.append(titleEl, bodyEl);
    host.appendChild(el);
    popoverRef.current = el;
    titleRef.current = titleEl;
    bodyRef.current = bodyEl;

    const unregister = registerPopoverEscape(el, () => {
      clearTimers();
      closePopover();
      triggerRef.current?.focus({ preventScroll: true });
      // Restoring focus to a hover-opened term schedules a new show.
      clearTimers();
    });
    const onToggle = () => setOpen(isPopoverOpen(el));
    const onEnter = () => clearTimers();
    const onLeave = () => scheduleHide();

    el.addEventListener("toggle", onToggle);
    el.addEventListener("mouseenter", onEnter);
    el.addEventListener("mouseleave", onLeave);

    return () => {
      clearTimers();
      el.removeEventListener("toggle", onToggle);
      el.removeEventListener("mouseenter", onEnter);
      el.removeEventListener("mouseleave", onLeave);
      unregister();
      if (fallbackHint?.element === el) fallbackHint = undefined;
      el.remove();
      popoverRef.current = null;
      titleRef.current = null;
      bodyRef.current = null;
    };
  }, [popoverId]);

  useEffect(() => {
    if (titleRef.current) titleRef.current.textContent = heading;
    if (bodyRef.current) bodyRef.current.textContent = description;
  }, [heading, description]);

  return (
    <span
      ref={triggerRef}
      role="button"
      tabIndex={0}
      class="term-tip-trigger"
      aria-expanded={open}
      aria-controls={popoverId}
      onClick={(e) => {
        // Prevent clicking an inline term inside a <label> from toggling a checkbox or focusing an input.
        e.preventDefault();
        e.stopPropagation();
        clearTimers();
        openPopover();
      }}
      onKeyDown={(e) => {
        if (e.key === "Enter" || e.key === " ") {
          e.preventDefault();
          e.stopPropagation();
          clearTimers();
          openPopover();
        } else if (e.key === "Escape") {
          // An unopened hover timer must not consume the dialog's Escape.
          clearTimers();
        }
      }}
      onMouseEnter={() => scheduleShow(150)}
      onMouseLeave={scheduleHide}
      onFocus={() => scheduleShow(0)}
      onBlur={scheduleHide}
    >
      {display}
    </span>
  );
}
