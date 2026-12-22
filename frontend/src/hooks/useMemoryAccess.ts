import {useEffect, useRef, useState} from "preact/hooks";
import {requestJson} from "../services/apiHttp";
import type {RemoteSessionInfo} from "../types";

export function useMemoryAccess(character:string) {
  const [access,setAccess] = useState<"local" | "full_control" | "chat_only">("chat_only");
  const [accessError,setAccessError] = useState(false);
  const [checked,setChecked] = useState(false);
  const generation = useRef(0);
  function revoke(){
    generation.current++;
    setAccess("chat_only");
    setAccessError(true);
    setChecked(true);
  }
  useEffect(() => {
    const controller = new AbortController();
    // Re-read the device's permission when the panel opens or returns to the foreground.
    function check() {
      const current = ++generation.current;
      void requestJson<RemoteSessionInfo>("/api/remote/session",{signal:controller.signal,cache:"no-store"}).then(info => {
        if (controller.signal.aborted || current !== generation.current) return;
        setAccess(info?.authenticated === true && info.remote === false && info.permission === "local" ? "local"
          : info?.authenticated === true && info.remote === true && info.permission === "full_control" ? "full_control" : "chat_only");
        setAccessError(typeof info?.remote !== "boolean");
      }).catch(() => {
        if (!controller.signal.aborted && current === generation.current) revoke();
      }).finally(()=>{if (!controller.signal.aborted && current === generation.current) setChecked(true);});
    }
    check();window.addEventListener("focus", check);
    return () => {controller.abort();window.removeEventListener("focus",check);};
  }, [character]);
  return {access,accessError,checked,canEdit:access !== "chat_only",revoke};
}
