import type { RefObject } from "preact";
import { closePopoverMenu, usePopoverMenu } from "../hooks/usePopoverMenu";
import { configAccessUnverified } from "../state/appStore";

interface ComposerPopoverMenusProps {
  canManageHistory: boolean;
  imgInputRef: RefObject<HTMLInputElement>;
  fileInputRef: RefObject<HTMLInputElement>;
  plusBtnRef: RefObject<HTMLButtonElement>;
  plusMenuRef: RefObject<HTMLDivElement>;
  plusGroupRef: RefObject<HTMLDivElement>;
  attachmentCount: number;
  fnBtnRef: RefObject<HTMLButtonElement>;
  fnMenuRef: RefObject<HTMLDivElement>;
  fnGroupRef: RefObject<HTMLDivElement>;
  hasActiveSession: boolean;
  authorNoteOpen: boolean;
  hasAuthorNote: boolean;
  autoPlayTts: boolean;
  ttsUnavailable?: boolean;
  onToggleAuthorNote: () => void;
  onOpenInspector: () => void;
  onOpenModels: () => void;
  onQuickCreateBranch: (isCheckpoint: boolean) => void;
  onToggleAutoPlayTts: (nextVal: boolean) => void;
  onOpenSettingsTab: (tab: "model" | "sessions" | "voice" | "quick") => void;
}

export function ComposerPlusMenu(props: Pick<ComposerPopoverMenusProps, "plusBtnRef" | "plusMenuRef" | "plusGroupRef" | "imgInputRef" | "fileInputRef" | "attachmentCount">) {
  const { plusBtnRef, plusMenuRef, plusGroupRef, imgInputRef, fileInputRef, attachmentCount } = props;
  usePopoverMenu(plusBtnRef, plusMenuRef, plusGroupRef);

  return (
    <>
      <button
        ref={plusBtnRef}
        id="composer-plus-trigger"
        type="button"
        class="capsule-icon-btn"
        aria-haspopup="menu"
        aria-expanded="false"
        aria-label="添加图片或文档"
        aria-description={attachmentCount ? `已添加 ${attachmentCount} 个附件` : undefined}
        title="上传图片、文本或 Word (.docx) 文档"
        {...({ commandfor: "composer-plus-menu", command: "toggle-popover" } as Record<string, unknown>)}
      >
        <svg width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="1.9" strokeLinecap="round" aria-hidden="true">
          <path d="M8 3.2v9.6M3.2 8h9.6" />
        </svg>
        {attachmentCount > 0 && <span aria-hidden="true" class="attachment-count">{attachmentCount}</span>}
      </button>
      <div ref={plusMenuRef} id="composer-plus-menu" popover="auto" class="composer-popover-menu">
        <div ref={plusGroupRef} {...({ focusgroup: "menu nomemory" } as Record<string, unknown>)} aria-labelledby="composer-plus-trigger">
          <button
            type="button"
            onClick={(ev) => {
              closePopoverMenu(plusMenuRef.current, plusBtnRef.current, ev.detail > 0);
              imgInputRef.current?.click();
            }}
          >
            上传图片（识图对话）
          </button>
          <button
            type="button"
            onClick={(ev) => {
              closePopoverMenu(plusMenuRef.current, plusBtnRef.current, ev.detail > 0);
              fileInputRef.current?.click();
            }}
          >
            上传文档 (.docx / 文本 / 代码)
          </button>
        </div>
      </div>
    </>
  );
}

export function ComposerFunctionMenu(
  props: Pick<
    ComposerPopoverMenusProps,
    | "fnBtnRef"
    | "fnMenuRef"
    | "fnGroupRef"
    | "canManageHistory"
    | "hasActiveSession"
    | "authorNoteOpen"
    | "hasAuthorNote"
    | "autoPlayTts"
    | "ttsUnavailable"
    | "onToggleAuthorNote"
    | "onOpenInspector"
    | "onOpenModels"
    | "onQuickCreateBranch"
    | "onToggleAutoPlayTts"
    | "onOpenSettingsTab"
  >
) {
  const {
    fnBtnRef, fnMenuRef, fnGroupRef, hasActiveSession, authorNoteOpen, hasAuthorNote, autoPlayTts,
    onToggleAuthorNote, onOpenInspector, onQuickCreateBranch, onToggleAutoPlayTts, onOpenSettingsTab,
  } = props;
  usePopoverMenu(fnBtnRef, fnMenuRef, fnGroupRef);

  const actAndClose = (ev: MouseEvent, cb: () => void) => {
    closePopoverMenu(fnMenuRef.current, fnBtnRef.current, ev.detail > 0);
    cb();
  };

  return (
    <>
      <button
        ref={fnBtnRef}
        id="composer-fn-trigger"
        type="button"
        class={`capsule-pill-btn ${props.canManageHistory && (hasAuthorNote || authorNoteOpen) ? "is-marked" : ""}`}
        aria-haspopup="menu"
        aria-expanded="false"
        {...({ commandfor: "composer-fn-menu", command: "toggle-popover" } as Record<string, unknown>)}
      >
        <svg width="14" height="14" viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="1.6" strokeLinecap="round" aria-hidden="true">
          <path d="M2.5 5h11M2.5 11h11" />
          <circle cx="5.5" cy="5" r="1.6" fill="var(--accent-primary)" stroke="none" />
          <circle cx="10.5" cy="11" r="1.6" fill="var(--accent-primary)" stroke="none" />
        </svg>
        <span>功能</span>
      </button>
      <div ref={fnMenuRef} id="composer-fn-menu" popover="auto" class="composer-popover-menu">
        <div ref={fnGroupRef} {...({ focusgroup: "menu nomemory" } as Record<string, unknown>)} aria-labelledby="composer-fn-trigger">
          {props.canManageHistory && <button
            type="button"
            role="menuitemcheckbox"
            aria-checked={authorNoteOpen ? "true" : "false"}
            onClick={(ev) => actAndClose(ev, onToggleAuthorNote)}
          >
            场景导演便签{hasAuthorNote ? "（已设）" : ""}
          </button>}
          {!configAccessUnverified.value &&
            <button type="button" disabled={!hasActiveSession} onClick={(ev) => actAndClose(ev, onOpenInspector)}>
              预览发送内容
            </button>}
          {props.canManageHistory && <>
            <button type="button" disabled={!hasActiveSession} onClick={(ev) => actAndClose(ev, () => onQuickCreateBranch(true))}>
              保存当前检查点
            </button>
            <button type="button" disabled={!hasActiveSession} onClick={(ev) => actAndClose(ev, () => onQuickCreateBranch(false))}>
              分叉新时间线
            </button>
          </>}
          <hr />
          {props.ttsUnavailable ? <button type="button" onClick={ev => actAndClose(ev, () => onOpenSettingsTab("voice"))}>
            朗读未就绪 · 查看语音设置
          </button> : <button
            type="button"
            role="menuitemcheckbox"
            aria-checked={autoPlayTts ? "true" : "false"}
            onClick={(ev) => actAndClose(ev, () => onToggleAutoPlayTts(!autoPlayTts))}
          >
            回复自动朗读语音
          </button>}
          <button type="button" onClick={(ev) => actAndClose(ev, () => onOpenSettingsTab("quick"))}>
            编辑快捷回复词条
          </button>
          <button type="button" onClick={(ev) => actAndClose(ev, () => onOpenSettingsTab("sessions"))}>
            {props.canManageHistory ? "对话列表与导出管理" : "对话列表"}
          </button>
          <button class="composer-model-entry" type="button" aria-haspopup="dialog"
            onClick={ev => actAndClose(ev, props.onOpenModels)}>
            {props.canManageHistory ? "切换对话模型" : "查看当前对话模型"}
          </button>
        </div>
      </div>
    </>
  );
}
