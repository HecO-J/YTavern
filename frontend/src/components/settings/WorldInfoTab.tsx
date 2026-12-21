import { useState } from "preact/hooks";
import type { AssetWrite } from "../../hooks/useAssetDraft";
import type { WorldInfoBook, WorldInfoEntry } from "../../types";
import { api } from "../../services/api";
import { activeCharacterSignal } from "../../state/appStore";
import { TermTip } from "../TermTip";
import { ConfirmDeleteButton } from "./SettingsShared";
import { DeferredRows } from "../DeferredRows";

interface WorldInfoTabProps {
  worldInfo: WorldInfoBook | null;
  setWorldInfo: (next: WorldInfoBook) => void;
  busy: boolean;
  writeBook: AssetWrite<WorldInfoBook>;
}

// Match the book reader. A comma inside /.../flags belongs to the pattern.
function splitKeys(input: string) {
  const keys: string[] = [];
  for (let start = 0; start < input.length;) {
    while (start < input.length && /\s/.test(input[start])) start++;
    let end = start;
    if (input[start] === "/") {
      end++;
      while (end < input.length && input[end] !== "/") end += input[end] === "\\" ? 2 : 1;
      if (end >= input.length) end = start;
    }
    while (end < input.length && !",，".includes(input[end])) end++;
    const key = input.slice(start, end).trim();
    if (key) keys.push(key);
    start = end + 1;
  }
  return keys;
}

function KeywordInput({value, secondary, update}: {
  value?: string[] | string;
  secondary?: boolean;
  update: (keys: string[]) => void;
}) {
  // Formatting on each input used to eat a trailing comma, spaces and IME text.
  const [draft, setDraft] = useState<string | null>(null);
  const keys = Array.isArray(value) ? value : splitKeys(value || "");
  if (secondary && draft === null && !keys.length) return null;
  return (
    <input
      type="text"
      aria-label={secondary ? "次触发关键词" : "主触发关键词"}
      placeholder={secondary ? "次触发关键词（逗号分隔）" : "主触发关键词（逗号分隔，支持 /正则/flags）"}
      value={draft ?? keys.join(", ")}
      onInput={e => { setDraft(e.currentTarget.value); update(splitKeys(e.currentTarget.value)); }}
      onBlur={() => setDraft(null)}
    />
  );
}

function nextUid(entries: WorldInfoEntry[]) {
  const used = new Set(entries.map(entry => Number(entry.uid)).filter(Number.isSafeInteger));
  let next = 1;
  for (const uid of used) if (uid >= next && uid < Number.MAX_SAFE_INTEGER) next = uid + 1;
  while (used.has(next)) next++;
  return next;
}

export function WorldInfoTab(props: WorldInfoTabProps) {
  const { worldInfo, setWorldInfo, writeBook, busy } = props;
  const characterId = activeCharacterSignal.value?.id;
  if (!worldInfo) return null;

  function editKeys(index: number, keys: string[], secondary = false) {
    if (!worldInfo) return;
    const entries = [...worldInfo.entries];
    const entry = {...entries[index]};
    const field = secondary ? "secondary_keys" : "keys";
    const legacy = secondary ? "keysecondary" : "key";
    if (field in entry || !(legacy in entry)) entry[field] = keys;
    if (legacy in entry) entry[legacy] = keys;
    entries[index] = entry;
    setWorldInfo({...worldInfo, entries});
  }

  const downloadJson = () => {
    const blob = new Blob([JSON.stringify(worldInfo, null, 2)], { type: "application/json;charset=utf-8" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = `${characterId || "character"}_world_info.json`;
    a.click();
    window.setTimeout(() => URL.revokeObjectURL(url), 1000);
  };

  return (
    <section class="settings-group">
      <div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:8px;">
        <h3 class="section-heading">
          <TermTip id="world_info" />（<TermTip id="world_info_trigger">常驻或关键词触发</TermTip>，共 {worldInfo.entries.length} 条）
        </h3>
        <div style="display:flex;gap:6px;flex-wrap:wrap;align-items:center;">
          <button
            type="button"
            onClick={() => {
              setWorldInfo({
                ...worldInfo,
                entries: [
                  {
                    uid: nextUid(worldInfo.entries),
                    comment: "新设定词条",
                    content: "",
                    keys: ["关键词"],
                    constant: false,
                    selective: false,
                    disable: false,
                    position: 4,
                    depth: 3,
                    order: 100,
                    probability: 100,
                  },
                  ...worldInfo.entries,
                ],
              });
            }}
          >
            + 新增词条
          </button>
          <label class="file-btn">
            导入世界设定
            <input
              type="file"
              disabled={busy}
              accept=".json"
              class="visually-hidden"
              onChange={async (e) => {
                const input = e.currentTarget;
                const file = input.files?.[0];
                if (!file) return;
                await writeBook(() => api.importWorldInfoFile(file, characterId), "世界设定已导入", "导入失败，请检查文件。");
                input.value = "";
              }}
            />
          </label>
          <button type="button" onClick={downloadJson}>
            导出世界设定
          </button>
          <button
            type="button"
            disabled={busy}
            onClick={() => void writeBook(() => api.resetWorldInfoOverride(characterId), "已还原默认世界设定", "还原世界设定失败，请重试。")}
          >
            还原默认
          </button>
          <button
            type="button"
            class="primary-btn"
            disabled={busy}
            onClick={() => void writeBook(() => api.saveWorldInfo(worldInfo, characterId), "世界设定已保存", "保存世界设定失败，请重试。")}
          >
            保存世界设定
          </button>
        </div>
      </div>

      <div class="world-info-list">
      <DeferredRows rows={worldInfo.entries} render={(entry, idx) => (
        <div
          key={String(entry.uid ?? "entry") + ":" + idx}
          class="world-info-entry"
        >
          <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap;">
            <label style="display:flex;align-items:center;gap:6px;font-weight:600;font-size:13px;flex:1;min-width:min(180px, 100%);">
              <input
                type="checkbox"
                aria-label="启用词条"
                checked={entry.disable == null ? entry.enabled !== false : !entry.disable}
                onChange={(e) => {
                  const entries = [...worldInfo.entries];
                  const enabled = e.currentTarget.checked;
                  entries[idx] = { ...entry, disable: !enabled, ...("enabled" in entry ? {enabled} : {}) };
                  setWorldInfo({ ...worldInfo, entries });
                }}
              />
              <input
                type="text"
                value={entry.comment || ""}
                placeholder={`词条 #${entry.uid}`}
                onInput={(e) => {
                  const entries = [...worldInfo.entries];
                  entries[idx] = { ...entry, comment: e.currentTarget.value };
                  setWorldInfo({ ...worldInfo, entries });
                }}
              />
            </label>

            <div style="display:flex;gap:6px;align-items:center;flex-wrap:wrap;">
              <span class="mono" style="font-size:11px;color:var(--text-muted);">
                <span title="词条编号">#{entry.uid ?? idx + 1}</span> · <TermTip id="world_info_order" /> {entry.order ?? 100}
              </span>
              <button
                type="button"
                class={`pill-badge ${entry.constant ? "is-blue" : "is-ok"}`}
                onClick={() => {
                  const entries = [...worldInfo.entries];
                  entries[idx] = { ...entry, constant: !entry.constant };
                  setWorldInfo({ ...worldInfo, entries });
                }}
              >
                {entry.constant ? "始终带入" : "关键词触发"}
              </button>
              <ConfirmDeleteButton
                label="删"
                onConfirm={() => {
                  setWorldInfo({ ...worldInfo, entries: worldInfo.entries.filter((_: WorldInfoEntry, i: number) => i !== idx) });
                }}
              />
            </div>
          </div>

          {!entry.constant && <KeywordInput
            value={entry.keys?.length ? entry.keys : entry.key}
            update={keys => editKeys(idx, keys)}
          />}
          {!entry.constant && <KeywordInput
            secondary
            value={entry.secondary_keys?.length ? entry.secondary_keys : entry.keysecondary}
            update={keys => editKeys(idx, keys, true)}
          />}

          <textarea
            aria-label="词条正文"
            rows={3}
            value={entry.content || ""}
            onInput={(e) => {
              const entries = [...worldInfo.entries];
              entries[idx] = { ...entry, content: e.currentTarget.value };
              setWorldInfo({ ...worldInfo, entries });
            }}
          />
        </div>
      )} />
      </div>
    </section>
  );
}
