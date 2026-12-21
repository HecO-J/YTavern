import { useLayoutEffect, useRef, useState } from "preact/hooks";
import {
  activeCharacterSignal, activeSessionSignal, captureCharacterContext, isBusySignal,
  isSpeakingSignal, streamingTurnIdSignal, switchingCharacterSignal, switchingVoiceEngine,
} from "../state/appStore";
import { uiError } from "../utils/uiError";

interface Controls {
  onPrepareAudition: () => void;
  onStopAudition: () => void;
  flashStatus: (msg: string) => void;
}

type Preview = { key: string; pending: AbortController | null };

/** The soundboard, single sentence and A/B player share one audio queue. */
export function useVoiceAudition(controls: Controls, engine: string | null | undefined) {
  const owner = useRef<Preview | null>(null);
  const [preview, setPreview] = useState<Preview | null>(null);
  const session = activeSessionSignal.value;
  const speaking = isSpeakingSignal.value;

  const select = (value: Preview | null) => {
    owner.current = value;
    setPreview(value);
  };
  const stop = () => {
    const previous = owner.current;
    if (!previous) return;
    select(null);
    if (previous.pending) previous.pending.abort();
    else controls.onStopAudition();
  };

  useLayoutEffect(() => stop, [
    session?.id, session?.active_branch_id, activeCharacterSignal.value?.id,
    engine, switchingVoiceEngine.value, switchingCharacterSignal.value,
    isBusySignal.value, streamingTurnIdSignal.value,
  ]);
  useLayoutEffect(() => {
    if (preview && !preview.pending && !speaking && owner.current === preview) select(null);
  }, [speaking, preview]);

  const begin = (key: string) => {
    const toggleOff = key === owner.current?.key;
    stop();
    if (toggleOff) controls.flashStatus("试听已取消");
    return !toggleOff && !switchingCharacterSignal.peek() && !switchingVoiceEngine.peek();
  };
  const play = (key: string, action: () => void) => {
    if (!begin(key)) return;
    select({ key, pending: null });
    action();
  };
  async function generate<T>(key: string, message: string,
    render: (id: string, signal: AbortSignal) => Promise<T>, action: (result: T) => void) {
    if (!begin(key)) return;
    const current = captureCharacterContext(session?.id ?? null);
    const id = activeCharacterSignal.peek()?.id;
    if (!id || !current()) return;
    const pending = new AbortController();
    select({ key, pending });
    try {
      controls.onPrepareAudition();
      controls.flashStatus(message);
      const result = await render(id, pending.signal);
      if (pending.signal.aborted || !current()) return;
      select({ key, pending: null });
      action(result);
    } catch (err) {
      if (pending.signal.aborted || !current()) return;
      select(null);
      controls.flashStatus(uiError("试听失败，请重试。", err, "voice"));
    } finally {
      if (owner.current?.pending === pending) select(null);
    }
  }
  const label = (key: string, fallback: string) =>
    preview?.key !== key ? fallback : preview.pending ? "取消合成" : "停止试听";
  return { generate, play, stop, label, key: preview?.key };
}

export type VoiceAudition = ReturnType<typeof useVoiceAudition>;
