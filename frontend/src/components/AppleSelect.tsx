import { Fragment } from "preact";
import { useEffect, useId, useLayoutEffect, useRef, useState } from "preact/hooks";
import { SearchChoices } from "./SearchChoices";

export interface AppleSelectOption {
  value: string;
  label: string;
  hint?: string;
  group?: string;
}

interface AppleSelectProps {
  value: string;
  options: AppleSelectOption[];
  ariaLabel?: string;
  placeholder?: string;
  compact?: boolean;
  busy?: boolean;
  disabled?: boolean;
  searchLabel?: string;
  onChange: (val: string) => void;
}

export function AppleSelect({ value, options, ariaLabel, placeholder, compact, searchLabel, busy, disabled, onChange }: AppleSelectProps) {
  const [open, setOpen] = useState(false);
  const [placement, setPlacement] = useState({ above: false, height: 260 });
  const wrap = useRef<HTMLDivElement>(null);
  const trigger = useRef<HTMLButtonElement>(null);
  const list = useRef<HTMLDivElement>(null);
  const listId = useId();
  const selected = options.find(o => o.value === value);
  const label = selected?.label || placeholder || value || "请选择";
  const searchable = searchLabel && options.length > 7;
  const focusSearch = useRef(false);

  function positionMenu() {
    if (!options.length || !trigger.current) return;
    const rect = trigger.current.getBoundingClientRect();
    const pane = trigger.current.closest(".settings-content-pane")?.getBoundingClientRect();
    const below = Math.min(window.innerHeight, pane?.bottom ?? Infinity) - rect.bottom - 8;
    const above = rect.top - Math.max(0, pane?.top ?? 0) - 8;
    const limit = searchable ? 357 : 260;
    const upwards = below < Math.min(limit, options.length * 36 + 12) && above > below;
    setPlacement({ above: upwards, height: Math.min(limit, Math.max(36, upwards ? above : below)) });
  }

  function show(keyboard = true) {
    if (disabled || !options.length) return;
    focusSearch.current = keyboard || !matchMedia("(pointer: coarse)").matches;
    positionMenu();
    setOpen(true);
  }

  function closeAndFocus() { setOpen(false); trigger.current?.focus({ preventScroll: true }); }
  function choose(next: string) {
    closeAndFocus();
    if (disabled || !options.some(option => option.value === next)) return;
    if (next !== value || busy) onChange(next);
  }

  useLayoutEffect(() => {
    if (open && (disabled || !options.length)) { setOpen(false); return; }
    if (!open || !list.current || !wrap.current) return;
    positionMenu();
    const menu = list.current;
    const pane = wrap.current.closest(".settings-content-pane, [role=dialog]")?.getBoundingClientRect();
    const left = Math.max(0, pane?.left ?? 0) + 6;
    const right = Math.min(window.innerWidth, pane?.right ?? window.innerWidth) - 6;
    const start = wrap.current.getBoundingClientRect().left;
    menu.style.maxWidth = `${Math.min(320, right - left)}px`;
    const position = Math.max(left, Math.min(start, right - menu.offsetWidth));
    menu.style.left = `${Math.round(position - start)}px`;
    if (searchable) return;
    const target = list.current.querySelector<HTMLButtonElement>('[aria-selected="true"]') ?? list.current.querySelector("button");
    target?.focus({preventScroll: true});
    if (target) list.current.scrollTop = target.offsetTop - list.current.clientHeight / 2 + target.offsetHeight / 2;
  }, [open, searchable, disabled, options.length, value]);

  useEffect(() => {
    if (!open) return;
    const outside = (event: PointerEvent) => { if (!wrap.current?.contains(event.target as Node)) setOpen(false); };
    const width = window.innerWidth;
    const resized = () => {
      if (searchable && width === window.innerWidth) positionMenu();
      else setOpen(false);
    };
    document.addEventListener("pointerdown", outside);
    window.addEventListener("resize", resized);
    return () => { document.removeEventListener("pointerdown", outside); window.removeEventListener("resize", resized); };
  }, [open, searchable]);

  return <div ref={wrap} class={`apple-select-wrap ${compact ? "is-compact" : ""}`}
    onFocusOut={e => { if (e.relatedTarget && !wrap.current?.contains(e.relatedTarget as Node)) setOpen(false); }}
    onKeyDown={e => {
      if (e.isComposing || e.altKey || e.ctrlKey || e.metaKey) return;
      if (open && e.key === "Escape") { e.preventDefault(); e.stopPropagation(); closeAndFocus(); return; }
      if (open && searchable) return;
      if (!["ArrowUp", "ArrowDown", "Home", "End"].includes(e.key)) return;
      e.preventDefault();
      if (!open) { show(); return; }
      const items = Array.from(list.current?.querySelectorAll("button") || []);
      const index = items.indexOf(document.activeElement as HTMLButtonElement);
      const next = e.key === "Home" ? 0 : e.key === "End" ? items.length - 1 :
        Math.max(0, Math.min(items.length - 1, index + (e.key === "ArrowDown" ? 1 : -1)));
      items[next]?.focus();
    }}>
    <button ref={trigger} type="button" class="apple-select-trigger" aria-label={ariaLabel}
      aria-haspopup="listbox" aria-expanded={open} aria-controls={open ? listId : undefined}
      aria-busy={busy} disabled={disabled || !options.length} onClick={e => open ? setOpen(false) : show(e.detail === 0)}>
      <span class="apple-select-label" title={label}>{label}</span>
      <svg class={`apple-select-chevron ${open ? "is-open" : ""}`} viewBox="0 0 16 16" aria-hidden="true" fill="none" stroke="currentColor" strokeWidth="1.6">
        <path d="m4 6 4 4 4-4" strokeLinecap="round" strokeLinejoin="round" />
      </svg>
    </button>
    {open && searchable ? (
      <div ref={list} class="apple-select-menu has-search" data-above={placement.above}
        style={{maxHeight: placement.height}}>
        <SearchChoices options={options} value={value} listId={listId} label={searchLabel}
          focusSearch={focusSearch.current} choose={choose} />
      </div>
    ) : open && <div ref={list} id={listId} class="apple-select-menu scroller" role="listbox" aria-label={ariaLabel}
      data-above={placement.above} style={{ maxHeight: placement.height }}>
      {options.map((opt, index) => <Fragment key={opt.value}>
        {opt.group && opt.group !== options[index - 1]?.group &&
          <div class="apple-select-group" role="presentation">{opt.group}</div>}
        <button type="button" role="option" tabIndex={-1}
          aria-selected={opt.value === value} class={`apple-select-item ${opt.value === value ? "is-selected" : ""}`}
          onClick={() => choose(opt.value)}>
          <span class="apple-select-check" aria-hidden="true">{opt.value === value ? "✓" : ""}</span>
          <span class="apple-select-item-text"><span>{opt.label || opt.value}</span>{opt.hint && <span class="apple-select-item-hint">{opt.hint}</span>}</span>
        </button>
      </Fragment>)}
    </div>}
  </div>;
}
