import { useRef } from "preact/hooks";

export function SettingHint({ text }: { text: string }) {
  const triggerRef = useRef<HTMLSpanElement>(null);
  const tipRef = useRef<HTMLSpanElement>(null);

  const clampPosition = () => {
    const trigger = triggerRef.current;
    const tip = tipRef.current;
    if (!trigger || !tip) return;
    tip.style.setProperty("--hint-shift-x", "0px");
    const container = trigger.closest(".settings-content-pane, .settings-modal") as HTMLElement | null;
    const bounds = container
      ? container.getBoundingClientRect()
      : { left: 0, right: window.innerWidth };
    const tipRect = tip.getBoundingClientRect();
    if (tipRect.width <= 0) return;
    const pad = 12;
    let shift = 0;
    if (tipRect.right > bounds.right - pad) {
      shift = (bounds.right - pad) - tipRect.right;
    }
    if (tipRect.left + shift < bounds.left + pad) {
      shift = (bounds.left + pad) - tipRect.left;
    }
    tip.style.setProperty("--hint-shift-x", `${Math.round(shift)}px`);
  };

  return (
    <span
      ref={triggerRef}
      class="setting-hint"
      tabIndex={0}
      aria-label={text}
      onClick={(e) => e.preventDefault()}
      onMouseEnter={clampPosition}
      onFocus={clampPosition}
    >
      ?
      <span ref={tipRef} role="tooltip">{text}</span>
    </span>
  );
}
