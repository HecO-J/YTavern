import { useEffect, useState } from "preact/hooks";
import type { QuickReplyItem } from "../../types";
import { AppleSelect } from "../AppleSelect";
import { normalizeQuickReplyList, type SettingsTabContextProps } from "./SettingsShared";
import { uiError } from "../../utils/uiError";
import { activeCharacterSignal, characterNickname } from "../../state/appStore";

export function QuickRepliesTab(props: SettingsTabContextProps) {
  const { config, updateCfg, flashStatus } = props;
  const [items, setItems] = useState<QuickReplyItem[]>(() => normalizeQuickReplyList(config.quick_replies));
  const [bulkMode, setBulkMode] = useState(false);
  const [bulkJson, setBulkJson] = useState("");
  const [draftLabel, setDraftLabel] = useState("");
  const [draftText, setDraftText] = useState("");
  const [draftCategory, setDraftCategory] = useState("日常");
  const [draftMode, setDraftMode] = useState<"send" | "fill">("send");

  useEffect(() => {
    setItems(normalizeQuickReplyList(config.quick_replies));
  }, [config.quick_replies]);

  const persistItems = async (next: QuickReplyItem[], msg?: string) => {
    const clean = next.filter((x) => x.text.trim() !== "");
    setItems(clean);
    try {
      await updateCfg({ quick_replies: clean });
      if (msg) flashStatus(msg);
    } catch (err) {
      flashStatus(uiError("保存快捷回复失败，请重试。", err));
    }
  };

  const addDraft = async () => {
    const text = (draftText || draftLabel).trim();
    const label = (draftLabel || draftText).trim();
    if (!text) return;
    const next: QuickReplyItem[] = [
      ...items,
      {
        id: `qr_${Date.now().toString(36)}`,
        label,
        text,
        category: draftCategory.trim() || "日常",
        enabled: true,
        send_mode: draftMode,
      },
    ];
    setDraftLabel("");
    setDraftText("");
    await persistItems(next, "已添加快捷回复");
  };

  const move = async (idx: number, delta: -1 | 1) => {
    const target = idx + delta;
    if (target < 0 || target >= items.length) return;
    const next = [...items];
    [next[idx], next[target]] = [next[target], next[idx]];
    await persistItems(next);
  };

  return (
    <section class="settings-group">
      <div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:8px;">
        <h3 class="section-heading">快捷回复 ({items.length})</h3>
        <div style="display:flex;gap:6px;flex-wrap:wrap;">
          <button
            type="button"
            onClick={() => {
              if (!bulkMode) setBulkJson(JSON.stringify(items, null, 2));
              setBulkMode(!bulkMode);
            }}
          >
            {bulkMode ? "逐条编辑" : "批量编辑"}
          </button>
          <button
            type="button"
            onClick={() => {
              const def = normalizeQuickReplyList(activeCharacterSignal.value?.quick_replies);
              setBulkJson(JSON.stringify(def, null, 2));
              void persistItems(def, "已恢复默认快捷回复");
            }}
          >
            恢复默认
          </button>
        </div>
      </div>

      {bulkMode ? (
        <>
          <textarea
            rows={8}
            placeholder="每行写一条回复，也可以粘贴备份内容"
            value={bulkJson}
            onInput={(e) => setBulkJson(e.currentTarget.value)}
          />
          <div style="display:flex;justify-content:flex-end;">
            <button
              type="button"
              class="primary-btn"
              onClick={() => {
                const raw = bulkJson.trim();
                let parsed: Array<QuickReplyItem | string> = [];
                if (raw.startsWith("[")) {
                  try {
                    const arr = JSON.parse(raw);
                    if (Array.isArray(arr)) parsed = arr;
                  } catch {
                    flashStatus("备份格式有误，请检查后再保存。");
                    return;
                  }
                } else {
                  parsed = raw.split(/\r?\n/).map((s) => s.trim()).filter(Boolean);
                }
                void persistItems(normalizeQuickReplyList(parsed), "批量快捷回复已保存");
              }}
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
                  onInput={(e) => setDraftLabel(e.currentTarget.value)}
                />
              </label>
              <label class="field-label">
                <span>分组</span>
                <input
                  type="text"
                  placeholder="日常 / 陪伴 / 话题"
                  value={draftCategory}
                  onInput={(e) => setDraftCategory(e.currentTarget.value)}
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
                  onChange={(v) => setDraftMode(v as "send" | "fill")}
                />
              </label>
            </div>
            <div style="display:flex;gap:8px;align-items:center;">
              <input
                type="text"
                placeholder="回复内容，留空时使用按钮名称"
                value={draftText}
                onInput={(e) => setDraftText(e.currentTarget.value)}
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
                      void persistItems(next);
                    }}
                  />
                  <input
                    type="text"
                    style="width:120px;"
                    title="显示标签"
                    value={qr.label}
                    onInput={(e) => setItems(items.map((x, i) => (i === idx ? { ...x, label: e.currentTarget.value } : x)))}
                  />
                  <input
                    type="text"
                    style="width:76px;"
                    title="分组"
                    value={qr.category}
                    onInput={(e) => setItems(items.map((x, i) => (i === idx ? { ...x, category: e.currentTarget.value } : x)))}
                  />
                  <input
                    type="text"
                    style="flex:1;min-width:150px;"
                    title="实际发送内容"
                    value={qr.text}
                    onInput={(e) => setItems(items.map((x, i) => (i === idx ? { ...x, text: e.currentTarget.value } : x)))}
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
                      void persistItems(next);
                    }}
                  />
                  <button type="button" disabled={idx === 0} title="上移" onClick={() => void move(idx, -1)}>
                    ↑
                  </button>
                  <button type="button" disabled={idx === items.length - 1} title="下移" onClick={() => void move(idx, 1)}>
                    ↓
                  </button>
                  <button type="button" class="danger-btn" onClick={() => void persistItems(items.filter((_, i) => i !== idx))}>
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
            <button type="button" class="primary-btn" onClick={() => void persistItems(items, "快捷回复修改已保存")}>
              保存修改
            </button>
          </div>
        </>
      )}
    </section>
  );
}
