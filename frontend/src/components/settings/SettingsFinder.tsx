import { useLayoutEffect, useRef, useState } from "preact/hooks";
import { UiIcon } from "../UiIcon";
import { findSettings, type SettingsCategoryDef, type SettingsCategoryId, type SettingsTabId } from "./settingsNavigation";

const NAV_PATHS: Record<SettingsCategoryId | "search", string> = {
  search: "M17 17l4 4M19 11a8 8 0 1 1-16 0 8 8 0 1 1 16 0Z",
  theme: "M12 3a9 9 0 0 0 0 18c4 0-2-6 3-6h2a4 4 0 0 0 4-4c0-4-4-8-9-8ZM7 12h.5M10 8h.5M15 8h.5",
  character_visual: "M5 21v-1a7 5 0 0 1 14 0v1M17 8a5 5 0 1 1-10 0 5 5 0 1 1 10 0Z",
  model: "M4 18a2 2 0 0 1-1-2V6a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2v10a2 2 0 0 1-2 2h-9l-6 3ZM8 9h8M8 13h5",
  voice: "M3 10v4m4.5-8v12M12 3v18m4.5-13v8M21 10v4",
  music_library: "M9 17V6l11-3v12M9 17a3.5 3 0 1 1-7 0 3.5 3 0 1 1 7 0ZM20 15a3.5 3 0 1 1-7 0 3.5 3 0 1 1 7 0Z",
  preset: "M3 6h4m4 0h10M3 12h10m4 0h4M3 18h4m4 0h10M7 4h4v4H7ZM13 10h4v4h-4ZM7 16h4v4H7Z",
  card: "M3 4h18v16H3ZM15 9h3m-3 5h3M6 16a3 3 0 0 1 6 0M11 9a2 2 0 1 1-4 0 2 2 0 1 1 4 0Z",
  world_info: "M12 6Q8 3 2 5v14q6-2 10 1 4-3 10-1V5Q16 3 12 6v14",
  persona: "M5 21l1-5L18 4a2 2 0 0 1 3 3L9 19ZM15 7l3 3m-5 10h8",
  advanced_interaction: "M3 14v-3a9 9 0 1 1 18 0v6q0 4-6 4M3 11h4v7H3Zm14 0h4v7h-4Z",
  dialogue_management: "M3 4v6h6M3 10a9 9 0 1 1 1 7m8-10v6l4 2",
  memory: "M3 7l9-4 9 4-9 4ZM3 12l9 4 9-4M3 17l9 4 9-4",
  context: "M3 3h7v7H3zM14 14h7v7h-7zM6.5 10v5a2.5 2.5 0 0 0 2.5 2.5h5M17.5 3v7M14 6.5h7",
  remote: "M7 2h10a1 1 0 0 1 1 1v18a1 1 0 0 1-1 1H7a1 1 0 0 1-1-1V3a1 1 0 0 1 1-1ZM11 18h2",
  plugins: "M8 3v5m8-5v5M5 8h14v3a7 7 0 1 1-14 0ZM12 18v4",
  diagnostics: "M2 12h5l3-9 4 18 3-9h5",
  about: "M21 12a9 9 0 1 1-18 0 9 9 0 1 1 18 0ZM12 8h.01M11 11h1v5h1",
};

export function NavIcon({ name }: { name: keyof typeof NAV_PATHS }) {
  return <svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.7"
    strokeLinecap="round" strokeLinejoin="round" aria-hidden="true"><path d={NAV_PATHS[name]} /></svg>;
}

export function SettingsFinder({ categories, remote, memoryEngine, choose, close }: {
  categories: SettingsCategoryDef[];
  remote: boolean;
  memoryEngine?: string;
  choose: (id: SettingsTabId, anchor: string) => void;
  close: () => void;
}) {
  const ref = useRef<HTMLDialogElement>(null);
  const [query, setQuery] = useState("");
  const [index, setIndex] = useState(0);
  const results = findSettings(categories, query, remote, memoryEngine);
  const active = results[index] ?? results[0];

  useLayoutEffect(() => {
    const dialog = ref.current!;
    dialog.showModal();
    return () => dialog.close();
  }, []);
  useLayoutEffect(() => {
    ref.current?.querySelector('[aria-selected="true"]')?.scrollIntoView({ block: "nearest" });
  }, [active?.id, query]);

  return (
    <dialog ref={ref} class="modal-dialog settings-finder" aria-label="搜索设置"
      onCancel={e => { e.preventDefault(); close(); }} onClick={e => { if (e.target === ref.current) close(); }}>
      <div class="settings-finder-head">
        <NavIcon name="search" />
        <input autoFocus role="combobox" aria-label="搜索设置" placeholder="搜索设置，如壁纸、语速、唱歌"
          autoComplete="off" aria-autocomplete="list" aria-expanded="true" aria-controls="settings-results"
          aria-activedescendant={active && `settings-result-${active.id}`} value={query}
          onInput={e => { setQuery(e.currentTarget.value); setIndex(0); }}
          onKeyDown={e => {
            if (e.isComposing || !active || !["ArrowUp", "ArrowDown", "Enter"].includes(e.key)) return;
            e.preventDefault();
            if (e.key === "Enter") choose(active.id, active.anchor);
            else setIndex((index + (e.key === "ArrowDown" ? 1 : -1) + results.length) % results.length);
          }} />
        <button class="ghost-btn" type="button" aria-label="关闭搜索" onClick={close}><UiIcon name="close" /></button>
      </div>
      <div class="settings-finder-results scroller" id="settings-results" role="listbox" aria-label="匹配的设置">
        {results.map(({id, label, cat, anchor, field}) => (
          <button key={id} type="button" tabIndex={-1} role="option" aria-selected={id === active?.id}
            id={`settings-result-${id}`} onMouseDown={e => e.preventDefault()} onClick={() => choose(id, anchor)}>
            <NavIcon name={cat.id} />{label}{field && <span> · {field}</span>}
            {label !== cat.label && <span>{cat.label}</span>}
          </button>
        ))}
      </div>
      {!results.length && <p role="status">没找到相关设置，换个关键词试试。</p>}
    </dialog>
  );
}
