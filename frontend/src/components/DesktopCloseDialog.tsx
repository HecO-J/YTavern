import { useLayoutEffect, useRef, useState } from "preact/hooks";
import { getDesktopApi, quitApp } from "../utils/desktopBridge";

export function DesktopCloseDialog({mic, screen, camera}: {mic: boolean; screen: boolean; camera: boolean}) {
  const dialog = useRef<HTMLDialogElement>(null);
  const [busy, setBusy] = useState(false);
  const [failed, setFailed] = useState(false);
  const devices = [mic && "麦克风", screen && "屏幕", camera && "摄像头"].filter(Boolean).join("、");
  useLayoutEffect(() => {
    function ask() {
      if (!dialog.current || dialog.current.open) return;
      setFailed(false);
      dialog.current.showModal();
    }
    window.addEventListener("tavern:companion-close", ask);
    return () => window.removeEventListener("tavern:companion-close", ask);
  }, []);

  async function choose(action: "stop" | "keep" | "quit") {
    if (busy) return;
    setBusy(true);
    setFailed(false);
    try {
      if (action !== "keep") window.dispatchEvent(new Event("tavern:companion-stop"));
      const result = action === "quit" ? await quitApp() : await getDesktopApi()?.confirm_hide_to_tray?.();
      if (result?.ok) dialog.current?.close();
      else setFailed(true);
    } catch {
      setFailed(true);
    } finally {
      setBusy(false);
    }
  }

  return <dialog class="modal-dialog desktop-close-dialog" ref={dialog}
    aria-labelledby="desktop-close-title" aria-describedby="desktop-close-description"
    onCancel={event => { if (busy) event.preventDefault(); }}>
    <h3 class="dialog-title" id="desktop-close-title">收起酒馆</h3>
    <p id="desktop-close-description">{devices
      ? `正在使用${devices}。保持采集后，酒馆会在后台继续使用这些设备，可从托盘菜单随时停止。`
      : "采集已停止，可以收起到托盘。"}</p>
    {failed && <p role="alert">操作未完成，请重试或使用托盘菜单。</p>}
    <button type="button" class="primary-btn" disabled={busy} onClick={() => void choose("stop")}>
      {devices ? "停止采集并收起" : "收起到托盘"}
    </button>
    {devices && <button type="button" disabled={busy} onClick={() => void choose("keep")}>保持采集并收起</button>}
    <div>
      <button type="button" disabled={busy} onClick={() => void choose("quit")}>彻底退出</button>
      <button type="button" disabled={busy} onClick={() => dialog.current?.close()}>取消</button>
    </div>
  </dialog>;
}
