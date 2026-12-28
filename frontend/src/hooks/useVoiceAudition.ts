import { useLayoutEffect, useRef, useState } from "preact/hooks";
import {
  activeCharacterSignal, activeSessionSignal, captureCharacterContext, isBusySignal,
  isSingingSignal, pendingSpeechSignal, speechActiveSignal, streamingTurnIdSignal, switchingCharacterSignal, switchingVoiceEngine,
} from "../state/appStore";
import { currentSong, pendingSong, songSettling } from "../services/singingControls";
import { uiError } from "../utils/uiError";

interface Controls {
  onPrepareAudition: () => void;
  onStopAudition: () => void;
  flashStatus: (msg: string) => void;
}

type Preview = { key: string; pending: AbortController | null };

function auditionBlocked(): string {
  if (isSingingSignal.peek() || currentSong.peek() || pendingSong.peek() || songSettling.peek()) {
    return "正在演唱或准备下一首，请先停止演唱再试听。";
  }
  if (isBusySignal.peek() || streamingTurnIdSignal.peek() !== null || pendingSpeechSignal.peek() || speechActiveSignal.peek()) {
    return "正在回复或朗读，请等结束后再试听。";
  }
  return "";
}

/** The soundboard, single sentence and A/B player share one audio queue. */
export function useVoiceAudition(controls: Controls, engine: string | null | undefined, active = true) {
  const owner = useRef<Preview | null>(null);
  const [preview, setPreview] = useState<Preview | null>(null);
  const session = activeSessionSignal.value;
  const speechActive = speechActiveSignal.value;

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
    active, session?.id, session?.active_branch_id, activeCharacterSignal.value?.id,
    engine, switchingVoiceEngine.value, switchingCharacterSignal.value,
    isBusySignal.value, streamingTurnIdSignal.value,
    isSingingSignal.value, currentSong.value, pendingSong.value, songSettling.value,
  ]);
  useLayoutEffect(() => {
    // Pending synthesis is ours only until play() takes over the queue.
    // Once playing, the queue's own pending/active signals must not cancel it.
    if (owner.current?.pending && speechActive) stop();
    if (preview && !preview.pending && !speechActive && owner.current === preview) select(null);
  }, [speechActive, preview]);

  const begin = (key: string) => {
    const toggleOff = key === owner.current?.key;
    stop();
    if (!active) return false;
    if (toggleOff) { controls.flashStatus("试听已取消"); return false; }
    if (switchingCharacterSignal.peek() || switchingVoiceEngine.peek()) return false;
    const blocked = auditionBlocked();
    if (blocked) controls.flashStatus(blocked);
    return !blocked;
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
      if (pending.signal.aborted || !current() || owner.current?.pending !== pending) return;
      const blocked = auditionBlocked();
      if (blocked) { controls.flashStatus(blocked); return; }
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
