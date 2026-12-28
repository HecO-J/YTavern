import { useLayoutEffect, useRef, useState } from "preact/hooks";
import type { GlobalImpressionItem } from "../../types";
import { api } from "../../services/api";
import { legacyKeywords, ConfirmDeleteButton } from "./SettingsShared";
import { TermTip } from "../TermTip";
import {activeCharacterSignal, captureCharacterContext, switchingCharacterSignal} from "../../state/appStore";
import {uiError} from "../../utils/uiError";

interface GlobalImpressionsSectionProps {
  enabled: boolean;
  isCurrentSessionTest: boolean;
  refreshSignal: number;
  onToggleEnabled: (next: boolean) => void;
  flashStatus: (msg: string) => void;
}

export function GlobalImpressionsSection(props: GlobalImpressionsSectionProps) {
  const { enabled, isCurrentSessionTest, refreshSignal, onToggleEnabled, flashStatus } = props;
  const [items, setItems] = useState<GlobalImpressionItem[]>([]);
  const submitting = useRef(false);
  const [adding, setAdding] = useState(false);
  const [draftText, setDraftText] = useState("");
  const [draftKeys, setDraftKeys] = useState("");
  const [editingId, setEditingId] = useState<string | null>(null);
  const [editText, setEditText] = useState("");
  const [editKeys, setEditKeys] = useState("");

  const [revision, setRevision] = useState(0);
  const [listState, setListState] = useState<"pending"|"slow"|"ready"|"error">("pending");
  const request = useRef<AbortController | null>(null);
  const mounted = useRef(false);
  const character = activeCharacterSignal.value?.id;
  const switching = switchingCharacterSignal.value;
  const currentPack = captureCharacterContext();
  const current = () => mounted.current && currentPack();
  useLayoutEffect(() => {
    mounted.current = true;
    return () => { mounted.current = false; };
  }, []);
  useLayoutEffect(() => {
    if (switching) return;
    const controller = new AbortController();
    request.current = controller;
    setListState("pending");
    const delay = window.setTimeout(() => { if (current()) setListState("slow"); }, 200);
    void api.listGlobalImpressions(character, controller.signal).then(result => {
      if (controller.signal.aborted || !current()) return;
      setItems(result.impressions || []);
      setListState("ready");
    }).catch(() => {
      if (!controller.signal.aborted && current()) setListState("error");
    }).finally(() => {
      window.clearTimeout(delay);
      if (request.current === controller) request.current = null;
    });
    return () => { window.clearTimeout(delay); controller.abort(); };
  }, [character, switching, refreshSignal, revision]);

  function refreshIfReading() {
    if (request.current || listState !== "ready") {
      request.current?.abort();
      setRevision(value => value + 1);
    }
  }

  return (
    <section class="settings-group">
      <label class="live-switch">
        <h3 class="section-heading" style="margin:0;"><TermTip id="global_impressions" /></h3>
        <input
          type="checkbox"
          checked={enabled}
          onChange={(e) => onToggleEnabled(e.currentTarget.checked)}
        />
      </label>

      {isCurrentSessionTest && (
        <div class="mono" style="font-size:12px;color:var(--text-primary);padding:6px 10px;border-radius:8px;background:var(--accent-soft);">
          测试对话单独保存记忆。
        </div>
      )}

      <div style="display:flex;gap:6px;flex-wrap:wrap;">
        <input
          type="text"
          style="flex:2;min-width:200px;"
          placeholder="写下要在其他对话里记住的事"
          value={draftText}
          onInput={(e) => setDraftText(e.currentTarget.value)}
        />
        <input
          type="text"
          style="flex:1;min-width:110px;"
          placeholder="关键词（逗号分隔）"
          value={draftKeys}
          onInput={(e) => setDraftKeys(e.currentTarget.value)}
        />
        <button
          type="button"
          class="primary-btn"
          disabled={adding || !draftText.trim()}
          onClick={async () => {
            if (submitting.current || !draftText.trim() || !current()) return;
            submitting.current = true;
            setAdding(true);
            const kws = draftKeys.split(/[,，]/).map((x) => x.trim()).filter(Boolean);
            try {
              const res = await api.createGlobalImpression(draftText.trim(), kws, character);
              if (!current()) return;
              setItems(rows => [res.impression, ...rows]);
              setDraftText(text => text === draftText ? "" : text);
              setDraftKeys(keys => keys === draftKeys ? "" : keys);
              refreshIfReading();
              flashStatus("已添加共享记忆");
            } catch (err) { if (current()) flashStatus(uiError("共享记忆未能添加，请重试。", err)); }
            finally { submitting.current = false; setAdding(false); }
          }}
        >
          添加
        </button>
      </div>

      {listState === "slow" && <p class="panel-note" role="status">正在读取共享记忆…</p>}
      {listState === "error" && <div class="bgm-error" role="alert">未能读取共享记忆。
        <button type="button" onClick={() => setRevision(value => value + 1)}>重新读取共享记忆</button></div>}
      <div style="display:flex;flex-direction:column;gap:6px;max-height:220px;overflow-y:auto;">
        {items.map((item) => {
          const kwArr = legacyKeywords(item.keywords_json);
          if (editingId === item.id) {
            return (
              <div key={item.id} class="model-row" style="flex-direction:column;align-items:stretch;">
                <textarea rows={2} value={editText} onInput={(e) => setEditText(e.currentTarget.value)} />
                <input type="text" value={editKeys} placeholder="关键词（逗号分隔）" onInput={(e) => setEditKeys(e.currentTarget.value)} />
                <div style="display:flex;gap:6px;justify-content:flex-end;">
                  <button type="button" onClick={() => setEditingId(null)}>取消</button>
                  <button
                    type="button"
                    class="primary-btn"
                    onClick={async () => {
                      const kws = editKeys.split(/[,，]/).map((x) => x.trim()).filter(Boolean);
                      try {
                        const res = await api.patchGlobalImpression(item.id, { summary_text: editText.trim(), keywords: kws });
                        if (!current()) return;
                        setItems(rows => rows.map(x => x.id === item.id ? res.impression : x));
                        setEditingId(id => id === item.id ? null : id);
                        refreshIfReading();
                        flashStatus("共享记忆已更新");
                      } catch (err) { if (current()) flashStatus(uiError("共享记忆未能保存，请重试。", err)); }
                    }}
                  >
                    保存
                  </button>
                </div>
              </div>
            );
          }
          return (
            <div key={item.id} class="model-row settings-record-row">
              <div class="settings-record-copy">
                <div style="font-size:13px;">{item.summary_text}</div>
                <div class="mono" style="font-size:11px;color:var(--text-muted);margin-top:2px;">
                  {item.source_session_title ? `源自「${item.source_session_title}」` : "手动录入"}
                  {kwArr.length > 0 ? ` · ${kwArr.join(" / ")}` : ""}
                </div>
              </div>
              <div class="settings-record-actions">
                <button
                  type="button"
                  onClick={() => {
                    setEditingId(item.id);
                    setEditText(item.summary_text);
                    setEditKeys(kwArr.join(", "));
                  }}
                >
                  编辑
                </button>
                <ConfirmDeleteButton
                  label="删"
                  onConfirm={async () => {
                    try {
                      await api.deleteGlobalImpression(item.id);
                      if (!current()) return;
                      setItems(rows => rows.filter(x => x.id !== item.id));
                      refreshIfReading();
                      flashStatus("已移除共享记忆");
                    } catch (err) { if (current()) flashStatus(uiError("共享记忆未能删除，请重试。", err)); }
                  }}
                />
              </div>
            </div>
          );
        })}
        {listState === "ready" && items.length === 0 && (
          <div style="font-size:12.5px;color:var(--text-muted);">
            还没有共享记忆
          </div>
        )}
      </div>
    </section>
  );
}
