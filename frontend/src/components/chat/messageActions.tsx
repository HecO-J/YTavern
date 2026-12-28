import { useLayoutEffect, useRef, useState } from "preact/hooks";
import { characterNickname, configSignal, openingSessionSignal, switchingCharacterSignal } from "../../state/appStore";
import type { MessageEdit, MessageItem } from "../../types";
import { unsavedEdits } from "./messageDraftStore";

export function DraftRecoveryAction({scope, id, close, view}: {
  scope: string; id: string; close: () => void; view: (edits: MessageEdit[]) => void;
}) {
  // Take a read-only snapshot across versions, including a swipe that is no
  // longer selected. Opening it must not suspend a different active editor.
  const edits = unsavedEdits(scope, id);
  if (!edits.length) return null;
  return <button type="button" onClick={() => { close(); view(edits); }}>查看未保存草稿</button>;
}

export function useDraftViewer() {
  const [edits, view] = useState<MessageEdit[]>([]);
  const dialog = useRef<HTMLDialogElement>(null);
  useLayoutEffect(() => {
    if (edits.length) dialog.current?.showModal();
  }, [edits]);
  const viewer = edits.length > 0 && <dialog ref={dialog} class="modal-dialog thought-viewer-dialog"
    aria-label="未保存草稿" onClose={() => view([])}>
    <div class="dialog-head">
      <h3 class="dialog-title">未保存草稿</h3>
      <button type="button" autofocus onClick={() => dialog.current?.close()}>关闭</button>
    </div>
    <div class="thought-viewer-body scroller">
      {edits.map((edit, i) => <div class="message-edit-fields" key={edit.expected_swipe_id}>
        <label class="field-label">台词内容{edits.length > 1 && ` · 草稿 ${i + 1}`}
          <textarea rows={4} readOnly value={edit.raw_content} />
        </label>
        {(edit.thought_text || edit.expected_thought) && <label class="field-label">思考记录
          <textarea rows={2} readOnly value={edit.thought_text} />
        </label>}
      </div>)}
    </div>
  </dialog>;
  return {view, viewer};
}

export function getActiveSwipe(message: MessageItem) {
  return message.swipes.find(s => s.swipe_index === message.active_swipe_index) ?? message.swipes[0];
}

interface Capabilities {
  can_edit?: boolean;
  can_regen?: boolean;
  can_switch_swipe?: boolean;
  can_delete?: boolean;
  reason?: string;
}

export function messageActions(message?: MessageItem) {
  const caps = (message as (MessageItem & {capabilities?: Capabilities}) | undefined)?.capabilities;
  const edit = caps?.can_edit !== false;
  const regenerate = caps?.can_regen !== false;
  const switchSwipe = caps?.can_switch_swipe !== false;
  const remove = caps?.can_delete !== false;
  // A user turn has no regenerate action, and one version has no switch.
  // Neither fact by itself makes a row read-only.
  const locked = !edit && !remove;
  const reason = caps?.reason?.trim() || (locked ? "已整理，仅可查看" : !edit ? "此消息不可编辑" : "");
  const label = locked && reason.length > 20 ? "仅可查看" : reason;
  return {edit, regenerate, switchSwipe, remove, reason, label};
}

export interface HistoryState {
  loading?: boolean;
  error?: string | null;
  onRetry?: () => void;
}

export function HistoryPlaceholder({loading, error, onRetry}: HistoryState) {
  if (error) return <div role="alert"><p>{error}</p>
    {onRetry && <button type="button" onClick={onRetry}>重试</button>}</div>;
  if (loading ?? (!configSignal.value || switchingCharacterSignal.value || !!openingSessionSignal.value)) {
    return <p role="status">正在加载对话…</p>;
  }
  return <><h2>和{characterNickname.value}聊聊</h2><p>写下第一句话，也可以拖入图片或文档。</p></>;
}

async function copyText(text: string) {
  try {
    if (navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(text);
      return true;
    }
  } catch { /* Older webviews may only support execCommand. */ }
  const input = document.createElement("textarea");
  const focused = document.activeElement;
  const selection = window.getSelection();
  const ranges = selection ? Array.from({length: selection.rangeCount}, (_, i) => selection.getRangeAt(i)) : [];
  try {
    input.value = text;
    input.style.cssText = "position:fixed;opacity:0;pointer-events:none";
    // Stay inside the open popover so its outside-focus handler does not dismiss it.
    (focused?.closest(".floor-dropdown, .galgame-overflow-menu") ?? document.body).appendChild(input);
    input.select();
    return document.execCommand("copy");
  } catch {
    return false;
  } finally {
    input.remove();
    if (focused instanceof HTMLElement) focused.focus({preventScroll: true});
    if (selection && ranges.length) {
      selection.removeAllRanges();
      for (const range of ranges) selection.addRange(range);
    }
  }
}

function quoteToComposer(text: string) {
  const input = document.getElementById("chat-composer-input");
  if (!(input instanceof HTMLTextAreaElement) || input.disabled || input.readOnly) return false;
  const prefix = input.value && !input.value.endsWith("\n") ? "\n" : "";
  input.value += prefix + text.replace(/^/gm, "> ") + "\n";
  input.dispatchEvent(new Event("input", {bubbles: true}));
  input.focus();
  input.setSelectionRange(input.value.length, input.value.length);
  return true;
}

export function TextActions({text, close, onQuote}: {
  text: string; close: () => void; onQuote?: (text: string) => void;
}) {
  const [result, setResult] = useState("");
  const live = useRef(true);
  const timer = useRef<number>();
  useLayoutEffect(() => () => {
    live.current = false;
    window.clearTimeout(timer.current);
  }, []);
  async function copy() {
    const ok = await copyText(text);
    if (!live.current) return;
    setResult(ok ? "✓ 已复制" : "复制失败，请手动选择文字");
    window.clearTimeout(timer.current);
    timer.current = window.setTimeout(() => {
      setResult("");
      if (ok) close();
    }, ok ? 900 : 2400);
  }
  return <>
    <button type="button" disabled={!text} class={result.startsWith("✓") ? "is-copied" : undefined}
      aria-live="polite" onClick={copy}>{result || "复制文本"}</button>
    <button type="button" disabled={!text} onClick={() => {
      if (onQuote) onQuote(text);
      else if (!quoteToComposer(text)) return;
      close();
    }}>引用到输入框</button>
  </>;
}
