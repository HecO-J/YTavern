import { useEffect, useRef, useState } from "preact/hooks";
import { apiRemote } from "../services/apiRemote";
import { uiError } from "../utils/uiError";

interface RemoteLockOverlayProps {
  open: boolean;
  onUnlocked: () => Promise<void> | void;
  verificationError?: string;
}

function defaultDeviceName(): string {
  if (typeof navigator === "undefined") return "移动设备";
  const ua = navigator.userAgent || "";
  if (/android/i.test(ua)) return "Android 手机";
  if (/iphone/i.test(ua)) return "iPhone";
  if (/ipad/i.test(ua)) return "iPad";
  return "手机浏览器";
}

function detectPlatform(): string {
  if (typeof navigator === "undefined") return "mobile_web";
  const ua = navigator.userAgent || "";
  if (/android/i.test(ua)) return window.__TAVERN_MOBILE_BRIDGE__ ? "android" : "android_web";
  if (/iphone|ipad/i.test(ua)) return "ios_web";
  return "mobile_web";
}

export function RemoteLockOverlay({ open, onUnlocked, verificationError }: RemoteLockOverlayProps) {
  const dialogRef = useRef<HTMLDialogElement>(null);
  const codeInputRef = useRef<HTMLInputElement>(null);
  const [pairCode, setPairCode] = useState("");
  const [deviceName, setDeviceName] = useState(defaultDeviceName);
  const [submitting, setSubmitting] = useState(false);
  const [claimed, setClaimed] = useState(false);
  const [error, setError] = useState("");

  useEffect(() => {
    const dlg = dialogRef.current;
    if (!dlg) return;
    if (open && !dlg.open) {
      setError("");
      dlg.showModal();
      requestAnimationFrame(() => codeInputRef.current?.focus());
    } else if (!open && dlg.open) {
      dlg.close();
    }
  }, [open]);

  if (!open) {
    return <dialog ref={dialogRef} class="modal-dialog remote-lock-dialog" aria-labelledby="remote-lock-title" />;
  }

  const bridge = typeof window !== "undefined" ? window.__TAVERN_MOBILE_BRIDGE__ : undefined;

  async function handleSubmit(e: Event) {
    e.preventDefault();
    if (submitting) return;
    if (claimed && verificationError) {
      setSubmitting(true);
      try { await onUnlocked(); }
      catch { setError("暂时无法验证设备，请重试。"); }
      finally { setSubmitting(false); }
      return;
    }
    const cleanCode = pairCode.trim();
    if (!/^\d{6}$/.test(cleanCode)) {
      setError("请输入电脑端显示的 6 位数字配对码");
      codeInputRef.current?.focus();
      return;
    }
    setSubmitting(true);
    setError("");
    try {
      await apiRemote.claimPair({
        pair_code: cleanCode,
        device_name: deviceName.trim() || defaultDeviceName(),
        platform: detectPlatform(),
      });
      setPairCode("");
      setClaimed(true);
      await onUnlocked();
    } catch (err) {
      const apiErr = err as { status?: number; message?: string } | null;
      if ((apiErr?.status === 400 || apiErr?.status === 429) && apiErr.message) {
        setError(apiErr.message);
      } else {
        setError(uiError("配对失败，请核对配对码后重试。", err));
      }
      codeInputRef.current?.focus();
    } finally {
      setSubmitting(false);
    }
  }

  return (
    <dialog
      ref={dialogRef}
      class="modal-dialog remote-lock-dialog"
      aria-labelledby="remote-lock-title"
      {...({ closedby: "none" } as Record<string, unknown>)}
      onCancel={(e) => e.preventDefault()}
    >
      <div class="dialog-head">
        <h1 id="remote-lock-title" class="dialog-title">连接本机酒馆</h1>
      </div>
      <form class="remote-lock-body" onSubmit={(e) => void handleSubmit(e)} noValidate>
        {claimed && (verificationError || submitting) ? <>
          {submitting ? <p role="status">正在验证设备…</p> :
            <p class="bgm-error" role="alert">配对码已接受，暂时无法验证设备。请重试，无需重新输入配对码。</p>}
          <div class="remote-lock-actions">
            <button type="submit" class="primary-btn" disabled={submitting}>重试验证</button>
            <button type="button" disabled={submitting} onClick={() => setClaimed(false)}>重新配对</button>
          </div>
        </> : <>
          <p class="panel-note">
            在电脑端打开「设置 → 远程访问」，点「添加手机」。在这里输入电脑显示的配对码。
          </p>

          <div class="remote-lock-fields">
            <label class="field-label" for="remote-pair-code">
              <span>6 位配对码</span>
              <input
                ref={codeInputRef}
                id="remote-pair-code"
                name="pair_code"
                type="text"
                inputMode="numeric"
                autoComplete="one-time-code"
                maxLength={6}
                pattern="[0-9]{6}"
                autoCorrect="off"
                autoCapitalize="none"
                spellcheck={false}
                enterKeyHint="done"
                placeholder="······"
                class="remote-pair-input mono"
                value={pairCode}
                required
                autoFocus
                aria-invalid={error ? "true" : undefined}
                onPaste={e => {
                  const pasted = e.clipboardData?.getData("text/plain").normalize("NFKC").trim();
                  if (!pasted || !/^\d(?:[\s-]*\d){5}$/.test(pasted)) return;
                  e.preventDefault();
                  setPairCode(pasted.replace(/\D/g, ""));
                  setError("");
                }}
                onInput={(e) => {
                  setPairCode(e.currentTarget.value.normalize("NFKC").replace(/\D+/g, "").slice(0, 6));
                  if (error) setError("");
                }}
              />
            </label>

            <label class="field-label" for="remote-device-name">
              <span>设备名称</span>
              <input
                id="remote-device-name"
                name="device_name"
                type="text"
                maxLength={64}
                placeholder="例如 我的手机"
                value={deviceName}
                onInput={(e) => setDeviceName(e.currentTarget.value)}
              />
            </label>
          </div>

          {error && <p class="bgm-error" role="alert" aria-live="polite">{error}</p>}

          <div class="remote-lock-actions">
            <button type="submit" class="primary-btn" disabled={submitting}>
              {submitting ? "正在配对…" : "连接并解锁"}
            </button>
            {typeof bridge?.openPairingScanner === "function" && (
              <button type="button" onClick={() => bridge.openPairingScanner?.()}>
                扫码配对
              </button>
            )}
            {typeof bridge?.openAppSettings === "function" && (
              <button type="button" onClick={() => bridge.openAppSettings?.()}>
                连接设置
              </button>
            )}
          </div>
        </>}
      </form>
    </dialog>
  );
}
