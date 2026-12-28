import { Component, createContext, type ComponentChildren } from "preact";
import { useContext, useLayoutEffect, useState } from "preact/hooks";
import type { QuickReplyItem, SettingsPatch, UserConfig } from "../../types";
export type { SettingsPatch } from "../../types";

// View preferences, including search filters, stay in drawer memory only.
export const SettingsView = createContext<Map<string, unknown> | null>(null);
export function useViewState<T>(key: string, initial: T) {
  const cache = useContext(SettingsView);
  const state = useState<T>(() => cache?.has(key) ? cache.get(key) as T : initial);
  useLayoutEffect(() => { cache?.set(key, state[0]); }, [cache, key, state[0]]);
  return state;
}

export interface SettingsTabContextProps {
  config: UserConfig;
  updateCfg: (patch: SettingsPatch) => Promise<void>;
  flashStatus: (msg: string) => void;
}

export class RecoveryBoundary extends Component<{children: ComponentChildren}, {failed: boolean}> {
  state = {failed: false};
  static getDerivedStateFromError() { return {failed: true}; }
  render() {
    return this.state.failed ? <section class="settings-group" role="alert">
      此页暂时无法显示，请重试或切换到其他页面。
      <button type="button" onClick={() => this.setState({failed: false})}>重新打开</button>
    </section> : this.props.children;
  }
}

export function legacyKeywords(raw: unknown): string[] {
  try {
    const parsed: unknown = typeof raw === "string" ? JSON.parse(raw) : raw;
    return Array.isArray(parsed) ? parsed.filter((v): v is string => typeof v === "string") : [];
  } catch { return []; }
}

interface DeleteProps {
  targetId?: string;
  label?: string;
  disabled?: boolean;
  onConfirm: () => void | Promise<void>;
}

export function ConfirmDeleteButton(props: DeleteProps) {
  return <DeleteAction key={props.targetId} {...props} />;
}

function DeleteAction(props: DeleteProps) {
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

function isQuickReplyRecord(value: unknown): value is Partial<QuickReplyItem> {
  if (!value || typeof value !== "object" || Array.isArray(value)) return false;
  const item = value as Record<string, unknown>;
  return ["id", "label", "text", "category"].every(k => item[k] === undefined || typeof item[k] === "string")
    && (item.enabled === undefined || typeof item.enabled === "boolean")
    && (item.send_mode === undefined || item.send_mode === "send" || item.send_mode === "fill")
    && (item.extensions === undefined || (item.extensions !== null
      && typeof item.extensions === "object" && !Array.isArray(item.extensions)));
}

export function normalizeQuickReplyList(raw: unknown[] | undefined): QuickReplyItem[] {
  const out: QuickReplyItem[] = [];
  (raw || []).forEach((item, idx) => {
    if (typeof item === "string") {
      const t = item.trim();
      if (!t) return;
      out.push({ id: `qr_${idx + 1}`, label: t, text: t, category: "日常", enabled: true, send_mode: "send" });
      return;
    }
    if (!isQuickReplyRecord(item)) return;
    const label = item.label?.trim();
    const text = item.text?.trim() || label;
    if (!text) return;
    out.push({
      id: item.id?.trim() || `qr_${idx + 1}`,
      label: label || text,
      text,
      category: item.category?.trim() || "日常",
      enabled: item.enabled !== false,
      send_mode: item.send_mode === "fill" ? "fill" : "send",
      ...(item.extensions && {extensions: item.extensions}),
    });
  });
  return out;
}
