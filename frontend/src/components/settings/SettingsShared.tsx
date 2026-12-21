import { useState } from "preact/hooks";
import type { QuickReplyItem, SettingsPatch, UserConfig } from "../../types";
export type { SettingsPatch } from "../../types";

export interface SettingsTabContextProps {
  config: UserConfig;
  updateCfg: (patch: SettingsPatch) => Promise<void>;
  flashStatus: (msg: string) => void;
}

export function ConfirmDeleteButton(props: {
  label?: string;
  disabled?: boolean;
  onConfirm: () => void | Promise<void>;
}) {
  const { label = "删除", disabled = false, onConfirm } = props;
  const [armed, setArmed] = useState(false);

  const [pending, setPending] = useState(false);
  async function confirm() {
    if (pending) return;
    setPending(true);
    try { await onConfirm(); }
    finally { setPending(false); setArmed(false); }
  }

  return (
    <span class="confirm-delete">
      <button type="button" class="danger-btn" disabled={pending || disabled}
        onClick={() => armed ? void confirm() : setArmed(true)}>
        {armed ? "确认删除" : label}
      </button>
      {armed && <button type="button" disabled={pending} onClick={() => setArmed(false)}>取消</button>}
    </span>
  );
}

export function normalizeQuickReplyList(raw: Array<QuickReplyItem | string> | undefined): QuickReplyItem[] {
  const out: QuickReplyItem[] = [];
  (raw || []).forEach((item, idx) => {
    if (typeof item === "string") {
      const t = item.trim();
      if (!t) return;
      out.push({ id: `qr_${idx + 1}`, label: t, text: t, category: "日常", enabled: true, send_mode: "send" });
      return;
    }
    const text = String(item.text || "").trim();
    if (!text) return;
    out.push({
      id: item.id || `qr_${idx + 1}`,
      label: String(item.label || text).trim() || text,
      text,
      category: String(item.category || "日常").trim() || "日常",
      enabled: item.enabled !== false,
      send_mode: item.send_mode === "fill" ? "fill" : "send",
    });
  });
  return out;
}
