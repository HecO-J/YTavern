import { useLayoutEffect, useMemo, useRef, useState } from "preact/hooks";
import type { AppleSelectOption } from "./AppleSelect";
import { DeferredRows } from "./DeferredRows";

interface SearchChoicesProps {
  options: AppleSelectOption[];
  value: string;
  listId: string;
  label: string;
  focusSearch: boolean;
  choose: (val: string) => void;
}

/** Keep the filter outside the listbox so arrows can move through results without
 * taking the caret away from the search field or committing a conversation. */
export function SearchChoices({options, value, listId, label, choose, focusSearch}: SearchChoicesProps) {
  const [text, setText] = useState("");
  const [pointed, setPointed] = useState(value);
  const search = useRef<HTMLInputElement>(null);
  const list = useRef<HTMLDivElement>(null);
  const query = text.trim().toLowerCase();
  const matches = useMemo(() => !query ? options : options.filter(o =>
    o.label.toLowerCase().includes(query) || o.value.toLowerCase().includes(query)), [query, options]);
  const index = Math.max(0, matches.findIndex(o => o.value === pointed));
  const activeId = matches.length ? listId + "-" + index : undefined;

  useLayoutEffect(() => {
    // A tap should reveal the conversations without opening a soft keyboard.
    (focusSearch ? search : list).current?.focus({ preventScroll: true });
  }, []);

  useLayoutEffect(() => {
    const menu = list.current;
    const item = activeId && document.getElementById(activeId);
    if (!menu || !item) return;
    const y = item.offsetTop, end = y + item.offsetHeight;
    if (y < menu.scrollTop || end > menu.scrollTop + menu.clientHeight) {
      menu.scrollTop = Math.max(0, y - Math.max(0, (menu.clientHeight - item.offsetHeight) / 2));
    }
  }, [activeId, query]);

  return <div class="choice-search" onKeyDown={e => {
    if (e.isComposing || e.ctrlKey || e.altKey || e.metaKey || e.shiftKey) return;
    const key = e.key;
    if (key === "Enter") {
      e.preventDefault();
      if (matches[index]) choose(matches[index].value);
      return;
    }
    if (!["ArrowUp", "ArrowDown", "Home", "End"].includes(key)) return;
    e.stopPropagation();
    if (text && e.target === search.current && (key === "Home" || key === "End")) return;
    e.preventDefault();
    const end = matches.length - 1;
    if (end < 0) return;
    const next = key === "Home" ? 0 : key === "End" ? end :
      Math.min(end, Math.max(0, index + (key === "ArrowDown" ? 1 : -1)));
    setPointed(matches[next].value);
  }}>
    <input ref={search} type="search" role="combobox" aria-label={label} placeholder={label + "…"}
      autoComplete="off" aria-controls={listId} aria-expanded="true" aria-autocomplete="list"
      aria-activedescendant={activeId} value={text}
      onInput={e => { setText(e.currentTarget.value); setPointed(e.currentTarget.value.trim() ? "" : value); }} />
    <div ref={list} id={listId} role="listbox" aria-label={label} class="choice-results scroller"
      tabIndex={-1} aria-activedescendant={activeId}>
      <DeferredRows rows={matches} priority={index} render={(opt, i) => (
        <button key={opt.value} id={listId + "-" + i} type="button" role="option" tabIndex={-1}
          aria-selected={i === index} aria-posinset={i + 1} aria-setsize={matches.length}
          class={"apple-select-item" + (opt.value === value ? " is-selected" : "")}
          onMouseDown={e => e.preventDefault()} onClick={() => choose(opt.value)}>
          <span class="apple-select-check" aria-hidden="true">{opt.value === value ? "✓" : ""}</span>
          <span class="apple-select-item-text"><span>{opt.label}</span>
            {opt.hint && <span class="apple-select-item-hint">{opt.hint}</span>}
          </span>
        </button>
      )} />
    </div>
    {!matches.length && <div class="choice-empty" role="status">没有匹配的对话</div>}
  </div>;
}
