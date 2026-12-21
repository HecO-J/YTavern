import { useLayoutEffect, useRef, useState } from "preact/hooks";

export interface PendingChange {
  message: string;
  saveLabel: string;
  save: () => Promise<boolean>;
  discard?: () => void;
  proceed: () => void;
}

export function UnsavedChanges({change, close}: {change: PendingChange; close: () => void}) {
  const dialog = useRef<HTMLDialogElement>(null);
  const [saving, setSaving] = useState(false);
  useLayoutEffect(() => {
    const element = dialog.current!;
    element.showModal();
    return () => element.close();
  }, []);
  return (
    <dialog ref={dialog} class="modal-dialog unsaved-changes" aria-labelledby="unsaved-title"
      aria-describedby="unsaved-description" onCancel={event => {
        event.preventDefault();
        if (!saving) close();
      }}>
      <h2 class="dialog-title" id="unsaved-title">还有未保存的修改</h2>
      <p id="unsaved-description">{change.message}</p>
      <div>
        <button type="button" autofocus disabled={saving} onClick={close}>取消</button>
        <button type="button" disabled={saving} onClick={() => {
          change.discard?.();
          close();
          change.proceed();
        }}>放弃修改</button>
        <button type="button" class="primary-btn" disabled={saving} onClick={async () => {
          setSaving(true);
          const saved = await change.save();
          close();
          if (saved) change.proceed();
        }}>{saving ? "正在保存…" : change.saveLabel}</button>
      </div>
    </dialog>
  );
}
