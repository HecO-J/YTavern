import { useEffect, useId, useRef, useState } from "preact/hooks";
import type { ComponentChildren } from "preact";
import { TERM_GLOSSARY, type TermGlossaryId } from "./settings/termGlossary";

let hintFallbackInstalled = false;
let supportsNativeHint: boolean | null = null;

function ensureHintFallback() {
  if (hintFallbackInstalled || typeof document === "undefined") return;
  hintFallbackInstalled = true;
  try {
    const probe = document.createElement("div") as HTMLDivElement & { popover?: string };
    probe.popover = "hint";
    supportsNativeHint = probe.popover === "hint";
  } catch {
    supportsNativeHint = false;
  }
  if (!supportsNativeHint) {
    document.addEventListener(
      "beforetoggle",
      (event: Event) => {
        const target = event.target as (HTMLElement & { popover?: string }) | null;
        const nextState = (event as Event & { newState?: string }).newState;
        if (nextState === "open" && target?.dataset?.termTip === "1" && target.getAttribute("popover") === "hint") {
          target.popover = "auto";
        }
      },
      true,
    );
  }
}

type PopoverDiv = HTMLDivElement & {
  showPopover?: (opts?: { source?: HTMLElement }) => void;
  hidePopover?: () => void;
};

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
  const popoverRef = useRef<PopoverDiv | null>(null);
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
    if (!el) return;
    try {
      if (!el.matches(":popover-open")) {
        const src = triggerRef.current || undefined;
        try {
          el.showPopover?.(src ? { source: src } : undefined);
        } catch {
          el.showPopover?.();
        }
      }
    } catch {
      // Ignore if unsupported in a minimal DOM environment.
    }
  };

  const closePopover = () => {
    const el = popoverRef.current;
    if (!el) return;
    try {
      if (el.matches(":popover-open")) el.hidePopover?.();
    } catch {
      // Ignore if already closed.
    }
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
    ensureHintFallback();
    if (typeof document === "undefined") return;
    const host = triggerRef.current?.closest("dialog") || document.body;
    const el = document.createElement("div") as PopoverDiv;
    el.id = popoverId;
    el.setAttribute("role", "tooltip");
    el.setAttribute("popover", "hint");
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

    const onToggle = (e: Event) => {
      const next = (e as Event & { newState?: string }).newState;
      setOpen(next === "open");
    };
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
      try {
        if (el.matches(":popover-open")) el.hidePopover?.();
      } catch {
        // Ignore cleanup errors.
      }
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
          clearTimers();
          closePopover();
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
