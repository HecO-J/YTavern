import { signal } from "@preact/signals";
import { requestJson } from "./apiHttp";

export const preparingAsr = signal(false);
let pending: Promise<void> | undefined;
let standbyOnly = false;
let lastReady = -Infinity;

// No device access or audio upload. A failed speculative load must never
// prevent the recorder from taking the normal lazy-load path.
export function prepareAsr(standby = false) {
  if (pending) {
    // A real call supersedes speculative loading, including when it was
    // skipped for low memory. Promote the worker to the normal idle timeout.
    if (standbyOnly && !standby) {
      standbyOnly = false;
      void pending.then(() => prepareAsr());
    }
    return;
  }
  if (performance.now() - lastReady < 5000) return;
  standbyOnly = standby;
  const hint = window.setTimeout(() => { preparingAsr.value = true; }, 450);
  const cancel = new AbortController();
  const timer = window.setTimeout(() => cancel.abort(), 185000);
  pending = requestJson<{ready:boolean}>("/api/voice/prepare-asr" + (standby ? "?standby=true" : ""), {
    method:"POST", signal:cancel.signal,
  }).then(result => {
    if (result.ready && !standby) lastReady = performance.now();
  }).catch(() => {}).finally(() => {
    pending = undefined;
    window.clearTimeout(timer);
    window.clearTimeout(hint);
    preparingAsr.value = false;
  });
}
