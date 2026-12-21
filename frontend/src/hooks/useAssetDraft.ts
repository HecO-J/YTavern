import { useRef, useState } from "preact/hooks";
import { captureCharacterContext } from "../state/appStore";
import { uiError } from "../utils/uiError";

export type AssetWrite<T> = (operation: () => Promise<T>, success: string, failure: string, replacing?: boolean) => Promise<boolean>;

/** Keep the edit and its pending write together even when the tab unmounts. */
export function useAssetDraft<T>(initial: T | null, notify: (message: string) => void,
  updateRevision?: (draft: T, result: T) => T) {
  const [draft, setDraft] = useState<T | null>(initial);
  const [busy, setBusy] = useState(false);
  const [replacing, setReplacing] = useState(false);
  const latest = useRef(initial);
  const saved = useRef<T | null>(null);
  const writing = useRef(false);
  const current = captureCharacterContext();

  function edit(value: T) {
    latest.current = value;
    setDraft(value);
  }

  function load(value: T) {
    saved.current = value;
    edit(value);
  }

  const write: AssetWrite<T> = async (operation, success, failure, replace = false) => {
    if (writing.current || !current()) return false;
    writing.current = true;
    setBusy(true);
    setReplacing(replace);
    try {
      const result = await operation();
      if (!current()) return false;
      saved.current = result;
      if (latest.current === draft) {
        edit(result);
        notify(success);
      } else {
        if (updateRevision && latest.current) edit(updateRevision(latest.current, result));
        notify(success + "，之后的改动还未保存。");
        return false;
      }
      return true;
    } catch (error) {
      if (current()) notify(uiError(failure, error));
      return false;
    } finally {
      writing.current = false;
      setBusy(false);
      setReplacing(false);
    }
  };
  return [draft, edit, write, busy, load, saved.current, replacing] as const;
}
