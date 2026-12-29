import { useEffect, useLayoutEffect, useRef, useState } from "preact/hooks";
import { configAccessRevision, switchingCharacterSignal } from "../../state/appStore";
import type { WorkbenchLeaveGuard } from "../context/ContextWorkbench";
import type { ModelEditor, ModelEditState } from "./ModelTab";
import type { QuickEditor } from "./QuickRepliesTab";
import { hasUnsavedSongDrafts } from "./songDraftStore";
import type { PendingChange } from "./UnsavedChanges";

type LeaveIntent = "navigate" | "close" | "finish";

interface DraftState {
  modelEdit: ModelEditState;
  switching: boolean;
  cardBusy: boolean;
  dirtyCard: boolean;
}

// Card drafts survive tab changes. Model credentials only live in the mounted editor.
export function leaveDecision(intent: LeaveIntent, state: DraftState) {
  const { switching, modelEdit, cardBusy, dirtyCard } = state;
  if (switching || modelEdit === "saving" || (intent !== "navigate" && cardBusy)) return "block";
  if (intent === "finish") return modelEdit === "dirty" || dirtyCard ? "save" : "proceed";
  if (modelEdit === "dirty") return "confirmModel";
  if (intent === "close" && dirtyCard) return "confirmCard";
  return "proceed";
}

export function useSettingsLeaveGuard({ open, tab, characterId, cardBusy, dirtyCard, saveCardDraft, discardDraft, closeSettings }: {
  open: boolean;
  characterId: string;
  tab: string;
  cardBusy: boolean;
  dirtyCard: boolean;
  saveCardDraft: () => Promise<boolean>;
  discardDraft: () => void;
  closeSettings: () => void;
}) {
  const quickEditor = useRef<QuickEditor | null>(null);
  const [songClose, setSongClose] = useState<{proceed: () => void} | null>(null);
  const modelEditor = useRef<ModelEditor>(null);
  const workbenchLeave = useRef<WorkbenchLeaveGuard | null>(null);
  const [modelEdit, setModelEdit] = useState<ModelEditState>("clean");
  const [pendingChange, setPendingChange] = useState<(PendingChange & {kind: "model" | "card" | "quick"}) | null>(null);
  const navigation = useRef(0);
  const latestModel = useRef(modelEdit);
  const access = configAccessRevision;
  useLayoutEffect(() => { latestModel.current = modelEdit; }, [modelEdit]);
  useLayoutEffect(() => {
    setPendingChange(null);
    setSongClose(null);
    return () => { navigation.current++; };
  }, [open, tab, characterId, access]);

  function onSameTab(proceed: () => void) {
    const version = navigation.current;
    return () => {
      if (navigation.current === version && access === configAccessRevision && !switchingCharacterSignal.peek()) proceed();
    };
  }

  function decision(intent: LeaveIntent) {
    return leaveDecision(intent, { switching: switchingCharacterSignal.peek(), modelEdit, cardBusy, dirtyCard });
  }

  function beforeModelChange(proceed: () => void) {
    const next = decision("navigate");
    if (next === "block") return;
    if (next !== "confirmModel" || !modelEditor.current) return proceed();
    setPendingChange({
      kind: "model",
      message: "对话模型设置尚未保存。放弃修改会清除刚输入的密钥。",
      saveLabel: "保存并继续",
      // Resolve the live draft after confirmation. A snapshot refresh while
      // the dialog is open may have invalidated the key or changed revision.
      save: () => modelEditor.current?.save() ?? Promise.resolve(false),
      discard: () => modelEditor.current?.discard(),
      proceed: onSameTab(proceed),
    });
  }

  function beforeNavigate(proceed: () => void) {
    if (switchingCharacterSignal.peek() || quickEditor.current?.saving) return;
    if (workbenchLeave.current) return workbenchLeave.current(onSameTab(proceed));
    if (quickEditor.current?.dirty) {
      setPendingChange({
        kind: "quick", message: "快捷回复尚未保存，放弃修改会清除本次草稿和批量编辑内容。",
        saveLabel: "保存并继续", save: quickEditor.current.save, discard: quickEditor.current.discard,
        proceed: onSameTab(proceed),
      });
      return;
    }
    beforeModelChange(proceed);
  }

  function confirmSongs(proceed: () => void) {
    if (hasUnsavedSongDrafts(characterId)) setSongClose({proceed: onSameTab(proceed)});
    else proceed();
  }

  function requestClose(proceed = closeSettings) {
    if (decision("close") === "block") return;
    beforeNavigate(() => {
      if (!dirtyCard) return confirmSongs(proceed);
      setPendingChange({
        kind: "card",
        message: "角色档案尚未保存，放弃修改会清除本次草稿。",
        saveLabel: "保存并完成", save: saveCardDraft, discard: discardDraft,
        proceed: onSameTab(() => confirmSongs(proceed)),
      });
    });
  }

  async function finishSettings(confirmed = false) {
    if (!confirmed && workbenchLeave.current) return workbenchLeave.current(onSameTab(() => void finishSettings(true)));
    const next = decision("finish");
    if (next === "block") return;
    const finish = onSameTab(() => confirmSongs(closeSettings));
    const quick = quickEditor.current;
    if (quick?.saving || (quick?.dirty && !await quick.save())) return;
    if (next === "save") {
      if (modelEdit === "dirty" && !await modelEditor.current?.save()) return;
      if (dirtyCard && (!await saveCardDraft() || latestModel.current !== "clean")) return;
    }
    finish();
  }

  useEffect(() => {
    const warn = (event: BeforeUnloadEvent) => {
      if (!hasUnsavedSongDrafts(characterId) && (!open || (modelEdit === "clean" && !dirtyCard && !quickEditor.current?.dirty))) return;
      event.preventDefault();
      event.returnValue = true;
    };
    window.addEventListener("beforeunload", warn);
    return () => window.removeEventListener("beforeunload", warn);
  }, [modelEdit, open, dirtyCard, characterId]);

  return {
    quickEditor, songClose, dismissSongClose: () => setSongClose(null),
    modelEditor, modelEdit, setModelEdit, workbenchLeave, beforeModelChange, beforeNavigate,
    requestClose, finishSettings, pendingChange, dismissChange: () => setPendingChange(null),
  };
}
