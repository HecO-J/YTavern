import { useLayoutEffect, useRef, useState } from "preact/hooks";
import { api } from "../services/api";
import { captureCharacterContext, messagesSignal, openingSessionSignal, statusNoticeSignal } from "../state/appStore";
import { uiError } from "../utils/uiError";

export type AudioDownloads = Awaited<ReturnType<typeof api.exportAudioSrt>>;
interface ExportFeedback { notice: string; pending?: boolean; files?: AudioDownloads }

function exportError(err: unknown) {
  const status = (err as {status?: number} | null)?.status;
  if (status === 400 || status === 422) return "没有可用的录音，请先重新合成语音再导出。";
  if (status === 503) return "导出失败，请检查电脑的磁盘空间和写入权限。";
  return uiError("导出失败，请重试。", err);
}

export function useAudioExport(sessionId?: string, branchId?: string) {
  const [feedback, setFeedback] = useState<ExportFeedback | null>(null);
  const request = useRef<AbortController | null>(null);
  const previousNotice = useRef("");

  function clear() {
    request.current?.abort();
    request.current = null;
    setFeedback(null);
  }

  useLayoutEffect(() => {
    clear();
    return () => request.current?.abort();
  }, [sessionId, branchId]);

  async function start(messageId?: string) {
    if (!sessionId || !branchId || request.current || (messageId && openingSessionSignal.peek())) return;
    const current = captureCharacterContext(messageId ? sessionId : undefined);
    if (!current()) return;
    const activeVersion = () => {
      const message = messagesSignal.peek().find(m => m.id === messageId);
      return message?.swipes.find(s => s.swipe_index === message.active_swipe_index)?.id;
    };
    const version = messageId && activeVersion();
    const op = new AbortController();
    request.current = op;
    previousNotice.current = statusNoticeSignal.peek();
    setFeedback({ notice: "正在导出语音和字幕…", pending: true });
    try {
      const files = await api.exportAudioSrt(sessionId, branchId, messageId, op.signal);
      if (op.signal.aborted) return;
      if (!current()) {
        clear();
        return;
      }
      if (messageId && (openingSessionSignal.peek() || activeVersion() !== version)) {
        clear();
        return;
      }
      if (!/^\/api\/exports\/[\p{L}\p{N}_-]+\.wav$/u.test(files.wav_url)
          || !/^\/api\/exports\/[\p{L}\p{N}_-]+\.srt$/u.test(files.srt_url)
          || !Number.isFinite(files.duration_ms) || !Number.isInteger(files.segment_count)) {
        throw new Error("无效的导出结果");
      }
      const missing = files.missing_segments ? `，缺少 ${files.missing_segments} 段录音` : "";
      const notice = `已导出 ${files.segment_count} 段，共 ${(files.duration_ms / 1000).toFixed(1)} 秒${missing}`;
      // A browser may allow only the first automatic download. Keep both links available.
      try {
        for (const url of [files.wav_url, files.srt_url]) {
          const link = document.createElement("a");
          link.href = url;
          link.download = "";
          link.click();
        }
        setFeedback({ notice, files });
      } catch {
        setFeedback({ notice: `${notice}。请手动下载。`, files });
      }
      return files;
    } catch (err) {
      if (!op.signal.aborted) setFeedback(current() ? {notice: exportError(err)} : null);
    } finally {
      if (request.current === op) request.current = null;
    }
  }
  return { feedback, start, clear, previousNotice: previousNotice.current };
}
