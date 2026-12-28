import { useEffect, useLayoutEffect, useRef, useState } from "preact/hooks";
import type { QuickReplyItem } from "../../types";
import { AppleSelect } from "../AppleSelect";
import { normalizeQuickReplyList, type SettingsTabContextProps } from "./SettingsShared";
import { uiError } from "../../utils/uiError";
import { activeCharacterSignal, characterNickname } from "../../state/appStore";

export interface QuickEditor { dirty: boolean; saving: boolean; save: () => Promise<boolean>; discard: () => void }

export function QuickRepliesTab(props: SettingsTabContextProps & {editor: {current: QuickEditor | null}}) {
  const { config, updateCfg, flashStatus } = props;
  const [items, setItems] = useState<QuickReplyItem[]>(() => normalizeQuickReplyList(config.quick_replies));
  const [bulkMode, setBulkMode] = useState(false);
  const [bulkJson, setBulkJson] = useState("");
  const [draftLabel, setDraftLabel] = useState("");
  const [draftText, setDraftText] = useState("");
  const [draftCategory, setDraftCategory] = useState("日常");
  const [draftMode, setDraftMode] = useState<"send" | "fill">("send");
  const revision = useRef(0);
  const pending = useRef(false);
  const [dirty, setDirty] = useState(false);
  const [saving, setSaving] = useState(false);
  const [bulkDirty, setBulkDirty] = useState(false);
  const newItem = !!(draftLabel.trim() || draftText.trim());
  const changed = dirty || bulkDirty || newItem;

  useEffect(() => {
    if (changed || pending.current) return;
    const next = normalizeQuickReplyList(config.quick_replies);
    setItems(next);
    if (bulkMode) setBulkJson(JSON.stringify(next, null, 2));
  }, [config.quick_replies]);

  function markEdited() {
    revision.current++;
    setDirty(true);
  }
  function editItems(next: QuickReplyItem[]) {
    markEdited();
    setItems(next);
  }
  function editField(idx: number, field: "label" | "text" | "category", value: string) {
    editItems(items.map((item, i) => i === idx ? { ...item, [field]: value } : item));
  }
  function withNewItem() {
    if (!newItem) return items;
    return [...items, {
      id: "qr_" + Date.now().toString(36), label: draftLabel.trim() || draftText.trim(),
      text: draftText.trim() || draftLabel.trim(), category: draftCategory.trim() || "日常",
      enabled: true, send_mode: draftMode,
    }];
  }
  function readItems() {
    let next: unknown[] = withNewItem();
    if (bulkMode && bulkDirty) {
      const raw = bulkJson.trim();
      if (/^[\[{]/.test(raw)) {
        try {
          const parsed: unknown = JSON.parse(raw);
          if (!Array.isArray(parsed)) throw new Error();
          next = parsed;
        } catch {
          flashStatus("备份格式有误，请检查后再保存。");
          return;
        }
      } else next = raw.split(/\r?\n/).map(s => s.trim()).filter(Boolean);
      if (!next.length) { flashStatus("备份内容为空，原有回复未更改。"); return; }
    }
    const clean = normalizeQuickReplyList(next);
    if (clean.length !== next.length) {
      flashStatus("快捷回复格式有误，请检查每一条的名称、正文和选项。原有回复未更改。");
      return;
    }
    return clean;
  }
  function toggleBulk() {
    const next = readItems();
    if (!next) return;
    if (newItem || bulkDirty) markEdited();
    if (newItem) { setDraftLabel(""); setDraftText(""); }
    setItems(next);
    setBulkJson(JSON.stringify(next, null, 2));
    setBulkDirty(false);
    setBulkMode(!bulkMode);
  }
  async function save() {
    if (pending.current) return false;
    const clean = readItems();
    if (!clean) return false;
    const request = revision.current;
    pending.current = true;
    setSaving(true);
    try {
      await updateCfg({ quick_replies: clean });
      if (request !== revision.current) {
        flashStatus("上次修改已保存，新修改还未保存。");
        return false;
      }
      setDirty(false);
      setBulkDirty(false);
      setItems(clean);
      setDraftLabel("");
      setDraftText("");
      if (bulkMode) setBulkJson(JSON.stringify(clean, null, 2));
      flashStatus(bulkMode ? "批量快捷回复已保存" : "快捷回复修改已保存");
      return true;
    } catch (err) {
      flashStatus(uiError("保存快捷回复失败，请重试。", err));
      return false;
    } finally {
      pending.current = false;
      setSaving(false);
    }
  }
  function discard() {
    const saved = normalizeQuickReplyList(config.quick_replies);
    revision.current++;
    setItems(saved);
    setDirty(false);
    setBulkDirty(false);
    setBulkJson(bulkMode ? JSON.stringify(saved, null, 2) : "");
    setDraftLabel("");
    setDraftText("");
    setDraftCategory("日常");
    setDraftMode("send");
  }
  useLayoutEffect(() => {
    props.editor.current = {dirty: changed, saving, save, discard};
    return () => { props.editor.current = null; };
  });

  function addDraft() {
    if (!newItem) return;
    editItems(withNewItem());
    setDraftLabel("");
    setDraftText("");
  }
  function move(idx: number, delta: -1 | 1) {
    const target = idx + delta;
    if (target < 0 || target >= items.length) return;
    const next = [...items];
    [next[idx], next[target]] = [next[target], next[idx]];
    editItems(next);
  }

  return (
    <section class="settings-group">
      <div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:8px;">
        <h3 class="section-heading">快捷回复 ({items.length})</h3>
        <div style="display:flex;gap:6px;flex-wrap:wrap;">
          <button
            type="button"
            onClick={toggleBulk}
          >
            {bulkMode ? "逐条编辑" : "批量编辑"}
          </button>
          <button
            type="button"
            disabled={bulkDirty || newItem} onClick={() => {
              const def = normalizeQuickReplyList(activeCharacterSignal.value?.quick_replies);
              setBulkJson(JSON.stringify(def, null, 2));
              editItems(def);
            }}
          >
            恢复默认
          </button>
        </div>
      </div>

      {changed && <p role="status" class="panel-note">快捷回复有未保存的修改。{bulkDirty && "切回逐条编辑会先校验并应用批量内容。"}</p>}
      {bulkMode ? (
        <>
          <textarea
            rows={8}
            placeholder="每行写一条回复，也可以粘贴备份内容"
            value={bulkJson}
            onInput={(e) => { revision.current++; setBulkDirty(true); setBulkJson(e.currentTarget.value); }}
          />
          <div style="display:flex;justify-content:flex-end;gap:6px;">
            {bulkDirty && <button type="button" onClick={() => {
              revision.current++;
              setBulkDirty(false);
              setBulkJson(JSON.stringify(items, null, 2));
            }}>撤销批量修改</button>}
            <button
              type="button"
              class="primary-btn"
              disabled={saving} onClick={() => void save()}
            >
              保存回复
            </button>
          </div>
        </>
      ) : (
        <>
          <div style="padding:10px;border:1px solid var(--border-hairline);border-radius:10px;display:flex;flex-direction:column;gap:8px;">
            <div class="form-grid">
              <label class="field-label">
                <span>按钮名称</span>
                <input
                  type="text"
                  placeholder={`问候${characterNickname.value}`}
                  value={draftLabel}
                  onInput={(e) => { revision.current++; setDraftLabel(e.currentTarget.value); }}
                />
              </label>
              <label class="field-label">
                <span>分组</span>
                <input
                  type="text"
                  placeholder="日常 / 陪伴 / 话题"
                  value={draftCategory}
                  onInput={(e) => { revision.current++; setDraftCategory(e.currentTarget.value); }}
                />
              </label>
              <label class="field-label">
                <span>点击行为</span>
                <AppleSelect
                  ariaLabel="点击行为"
                  value={draftMode}
                  options={[
                    { value: "send", label: "直接发送" },
                    { value: "fill", label: "填入草稿" },
                  ]}
                  onChange={(v) => { revision.current++; setDraftMode(v as "send" | "fill"); }}
                />
              </label>
            </div>
            <div style="display:flex;gap:8px;align-items:center;">
              <input
                type="text"
                placeholder="回复内容，留空时使用按钮名称"
                value={draftText}
                onInput={(e) => { revision.current++; setDraftText(e.currentTarget.value); }}
                onKeyDown={(e) => {
                  if (e.key === "Enter" && !e.isComposing) void addDraft();
                }}
              />
              <button type="button" class="primary-btn" onClick={() => void addDraft()}>
                + 添加
              </button>
            </div>
          </div>

          <div style="display:flex;flex-direction:column;gap:6px;">
            {items.map((qr, idx) => (
              <div key={qr.id} class="model-row" style="padding:8px 10px;">
                <div style="display:flex;align-items:center;gap:6px;flex:1;min-width:220px;flex-wrap:wrap;">
                  <input
                    type="checkbox"
                    title="在聊天栏显示"
                    checked={qr.enabled}
                    onChange={(e) => {
                      const next = items.map((x, i) => (i === idx ? { ...x, enabled: e.currentTarget.checked } : x));
                      editItems(next);
                    }}
                  />
                  <input
                    type="text"
                    style="width:120px;"
                    title="显示标签"
                    value={qr.label}
                    onInput={(e) => editField(idx, "label", e.currentTarget.value)}
                  />
                  <input
                    type="text"
                    style="width:76px;"
                    title="分组"
                    value={qr.category}
                    onInput={(e) => editField(idx, "category", e.currentTarget.value)}
                  />
                  <input
                    type="text"
                    style="flex:1;min-width:150px;"
                    title="实际发送内容"
                    value={qr.text}
                    onInput={(e) => editField(idx, "text", e.currentTarget.value)}
                  />
                </div>
                <div style="display:flex;gap:4px;align-items:center;">
                  <AppleSelect
                    compact
                    ariaLabel="发送模式"
                    value={qr.send_mode}
                    options={[
                      { value: "send", label: "直发" },
                      { value: "fill", label: "填入" },
                    ]}
                    onChange={(v) => {
                      const next = items.map((x, i) => (i === idx ? { ...x, send_mode: v as "send" | "fill" } : x));
                      editItems(next);
                    }}
                  />
                  <button type="button" disabled={idx === 0} title="上移" onClick={() => void move(idx, -1)}>
                    ↑
                  </button>
                  <button type="button" disabled={idx === items.length - 1} title="下移" onClick={() => void move(idx, 1)}>
                    ↓
                  </button>
                  <button type="button" class="danger-btn" onClick={() => editItems(items.filter((_, i) => i !== idx))}>
                    删
                  </button>
                </div>
              </div>
            ))}
            {items.length === 0 && (
              <div style="font-size:12.5px;color:var(--text-muted);">还没有快捷回复</div>
            )}
          </div>

          <div style="display:flex;justify-content:flex-end;">
            <button type="button" class="primary-btn" disabled={saving} onClick={() => void save()}>
              保存修改
            </button>
          </div>
        </>
      )}
    </section>
  );
}
