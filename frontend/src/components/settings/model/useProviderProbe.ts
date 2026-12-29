import { useLayoutEffect, useRef, useState } from "preact/hooks";
import { api } from "../../../services/api";
import { captureCharacterContext, configAccessRevision } from "../../../state/appStore";
import type { ProviderModelItem, ProviderTestPayload } from "../../../types";
import { uiError } from "../../../utils/uiError";
import type { ProviderEditorState } from "./useProviderEditor";

type ProbeMode = NonNullable<ProviderTestPayload["mode"]>;
type Result = {message: string; success?: string; error?: boolean};

function modelSettings(model?: ProviderModelItem) {
  if (!model) return "";
  return JSON.stringify([model.id, model.enabled !== false, model.thinking_mode || "auto", model.reasoning_effort || "",
    model.vision_override ?? null, model.context_window_override ?? null]);
}

export function useProviderProbe(editor: ProviderEditorState) {
  const {provider, fields, target, connectionPending, saving} = editor;
  const [mode, setMode] = useState<ProbeMode>("quick");
  const [result, setResult] = useState<Result>();
  const [running, setRunning] = useState<string>();
  const [elapsed, setElapsed] = useState(0);
  const request = useRef<AbortController>();
  const sequence = useRef(0);
  const current = captureCharacterContext();
  const access = configAccessRevision;
  const defaultModel = provider?.models.find(m => m.enabled !== false && provider.id === target.provider?.id
    && m.id === target.modelId) ?? provider?.models.find(m => m.enabled !== false);

  function invalidate() {
    sequence.current++;
    request.current?.abort();
    request.current = undefined;
  }

  function cancel(message = "已取消测试。") {
    invalidate();
    setRunning(undefined);
    setResult({message});
  }

  // Compare only the request's own target. Replacing the catalog array,
  // changing a display name or filtering rows cannot invalidate a probe.
  const watched = useRef<{connection: string; rowId?: string; model: string}>();
  const connection = JSON.stringify([provider?.id, fields.base_url.trim(), fields.protocol, fields.vendor_dialect,
    !!fields.api_key?.trim()]);
  // The top action follows the conversation. A row action stays pinned to
  // that row, even when a different model becomes the conversation default.
  const rowId = watched.current?.rowId;
  const watchedModel = watched.current && modelSettings(rowId
    ? provider?.models.find(m => m.id === rowId) : defaultModel);
  useLayoutEffect(() => {
    const check = watched.current;
    if (!check || (check.connection === connection && check.model === watchedModel)) return;
    watched.current = undefined;
    if (request.current) cancel(check.connection !== connection
      ? "连接设置已更改，已取消上一次测试。" : "测试模型已更改，已取消上一次测试。");
    else setResult(undefined);
  }, [connection, watchedModel]);

  useLayoutEffect(() => () => invalidate(), []);
  useLayoutEffect(() => {
    if (!running) return;
    const start = Date.now();
    const timer = window.setInterval(() => setElapsed(Math.floor((Date.now() - start) / 1000)), 1000);
    return () => window.clearInterval(timer);
  }, [running]);

  async function test(row?: ProviderModelItem) {
    const model = row ?? defaultModel;
    if (!provider || !model || model.enabled === false || request.current || connectionPending || saving || !current()) return;
    const controller = new AbortController();
    const serial = ++sequence.current;
    request.current = controller;
    watched.current = {connection, rowId: row?.id, model: modelSettings(model)};
    setRunning(model.id);
    setResult(undefined);
    setElapsed(0);
    const valid = () => serial === sequence.current && !controller.signal.aborted && current() && access === configAccessRevision;
    try {
      const response = await api.testProvider(provider.id, {model_id: model.id, mode}, controller.signal);
      if (!valid()) return;
      if (response.ok && response.model_id === model.id) {
        const latency = response.latency_ms == null ? "" : "（" + response.latency_ms + " ms）";
        setResult({success: model.id, message: model.id + " 连接成功" + latency + "。"});
      } else {
        setResult({error: true, message: uiError(response.notice || "连接失败，请检查接口地址、密钥和模型 ID。",
          response.error, "model")});
      }
    } catch (error) {
      if (valid()) setResult({error: true, message: uiError("检测异常，请检查连接后重试。", error, "model")});
    } finally {
      if (valid()) {
        request.current = undefined;
        setRunning(undefined);
      }
    }
  }

  return {
    defaultModel, mode, elapsed, result, resultId: rowId, running, test,
    disabled: !!running || connectionPending || saving,
    cancel: () => cancel(),
    changeMode: (next: string) => {
      if (!request.current && (next === "quick" || next === "configured")) {
        setMode(next);
        setResult(undefined);
      }
    },
  };
}

export type ProviderProbe = ReturnType<typeof useProviderProbe>;
