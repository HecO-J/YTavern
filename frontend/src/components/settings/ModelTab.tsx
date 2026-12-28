import { uiError } from "../../utils/uiError";
import { useImperativeHandle, useLayoutEffect, useRef, useState } from "preact/hooks";
import type { RefObject } from "preact";
import { conversationTarget, needsModelKey } from "../../utils/modelSetup";
import type { ProtocolSpec, ProviderItem, ProviderTemplate, SessionInfo } from "../../types";
import { api } from "../../services/api";
import { captureCharacterContext, configSignal } from "../../state/appStore";
import { AppleSelect } from "../AppleSelect";
import { TermTip } from "../TermTip";
import { UiIcon } from "../UiIcon";
import { ConfirmDeleteButton, type SettingsTabContextProps } from "./SettingsShared";

export type ModelEditState = "clean" | "dirty" | "saving";
export interface ModelEditor {
  save: () => Promise<boolean>;
  discard: () => void;
}

interface ModelTabProps extends SettingsTabContextProps {
  session: SessionInfo | null;
  providers: ProviderItem[];
  templates: ProviderTemplate[];
  protocols: ProtocolSpec[];
  setProviders: (next: ProviderItem[]) => void;
  onSessionReload: () => void;
  editor: RefObject<ModelEditor>;
  setEditState: (state: ModelEditState) => void;
  beforeChange: (proceed: () => void) => void;
}

function safeUuid(): string {
  const c = globalThis.crypto;
  if (c && typeof c.randomUUID === "function") {
    return c.randomUUID();
  }
  if (c && typeof c.getRandomValues === "function") {
    const buf = new Uint8Array(16);
    c.getRandomValues(buf);
    return Array.from(buf, (b) => b.toString(16).padStart(2, "0")).join("");
  }
  return `${Date.now().toString(36)}_${Math.random().toString(36).slice(2, 10)}`;
}

function serviceOrigin(raw: string) {
  try {
    const url = new URL(raw.trim());
    if (url.username || url.password || !["https:", "http:"].includes(url.protocol)) return "";
    return url.origin;
  } catch { return ""; }
}

// Only offer the official console when the actual destination is that service.
const keyConsoles = new Map([
  ["https://api.deepseek.com", "https://platform.deepseek.com/api_keys"],
  ["https://api.openai.com", "https://platform.openai.com/api-keys"],
  ["https://api.anthropic.com", "https://platform.claude.com/keys/api-keys"],
  ["https://generativelanguage.googleapis.com", "https://aistudio.google.com/api-keys"],
  ["https://openrouter.ai", "https://openrouter.ai/settings/keys"],
  ["https://api.siliconflow.cn", "https://cloud.siliconflow.cn/account/ak"],
]);

function catalogueFailure(error: unknown): string {
  const detail = (error as {detail?: unknown} | null)?.detail;
  // Never reflect a gateway's raw body, URL or credential into the page.
  const code = typeof detail === "string" ? detail.match(/^HTTP (\d{3}):/)?.[1] : "";
  const guidance = code === "401" || code === "403" ? "服务商拒绝了访问，请核对密钥及模型权限。"
    : code === "429" ? "服务商限制了请求频率，请稍后再试。"
    : code === "404" ? "未找到模型列表接口，请核对服务地址和接口类型。"
    : "获取模型失败，请检查网络、服务地址和接口类型。";
  return uiError(guidance, error, "model") + "也可在下方手动添加模型 ID。";
}

export function ModelTab(props: ModelTabProps) {
  const { config, session, providers, templates, protocols, setProviders, updateCfg, onSessionReload, flashStatus } = props;
  const current = captureCharacterContext(session?.id ?? null);
  const {provider: activeProvider, modelId: activeModelId, unavailable} = conversationTarget(config, session);
  const [selectedId, setSelectedId] = useState(activeProvider?.id || config.active_provider_id || providers[0]?.id || "deepseek");
  const [apiKeyDraft, setApiKeyDraft] = useState("");
  const [newModelId, setNewModelId] = useState("");
  const [testing, setTesting] = useState<"test" | "fetch" | null>(null);
  const [guideOpen, setGuideOpen] = useState(!!config.show_model_setup || needsModelKey(activeProvider));
  const [testResult, setTestResult] = useState<{model?: string; message: string} | null>(null);
  const [saving, setSaving] = useState(false);
  const [retry, setRetry] = useState<{sessionId: string; provider: string; model: string}>();
  const [edits, setEdits] = useState<Record<string, {name?: string; base_url?: string}>>({});
  const query = useRef<AbortController>();
  const generation = useRef(0);
  const version = generation.current;
  const here = () => current() && version === generation.current;
  useLayoutEffect(() => () => {
    generation.current++;
    query.current?.abort();
    props.setEditState("clean");
  }, []);

  function chooseProvider(id: string) {
    query.current?.abort();
    generation.current++;
    setTesting(null);
    setTestResult(null);
    setSelectedId(id);
    setApiKeyDraft("");
    setNewModelId("");
  }

  const selProvider = providers.find((p) => p.id === selectedId) || providers[0] || null;
  const edited = selProvider ? edits[selProvider.id] : undefined;
  const address = edited?.base_url ?? selProvider?.base_url ?? "";
  const keyConsole = keyConsoles.get(serviceOrigin(address));
  const endpointChanged = address.trim() !== (selProvider?.base_url || "").trim();
  const replacing = endpointChanged && serviceOrigin(address) !== serviceOrigin(selProvider?.base_url || "");
  const connectionDirty = endpointChanged || !!apiKeyDraft.trim();
  const dirty = connectionDirty || (edited?.name !== undefined && edited.name !== selProvider?.name);
  const addressInvalid = !!address.trim() && !serviceOrigin(address);
  const needsKey = needsModelKey(selProvider ?? undefined);
  const connectionPending = !address.trim() || addressInvalid || connectionDirty || needsKey;
  const testModel = selProvider?.models.find(m => m.enabled !== false && selProvider.id === activeProvider?.id
    && m.id === activeModelId) ?? selProvider?.models.find(m => m.enabled !== false);
  const usingTestedModel = testResult?.model && selProvider?.enabled && config.active_provider_id === selProvider.id
    && config.active_model_id === testResult.model && (!session?.profile_id?.includes("::")
      || session.profile_id === `${selProvider.id}::${testResult.model}`);

  function clearTest() {
    setTestResult(null);
    if (testing === "test") query.current?.abort();
  }
  function editFields(change: {base_url?: string; name?: string}) {
    if (!selProvider) return;
    if (change.base_url !== undefined) clearTest();
    if (change.base_url !== undefined && serviceOrigin(change.base_url) !== serviceOrigin(address)) setApiKeyDraft("");
    setEdits(prev => ({ ...prev, [selProvider.id]: {...prev[selProvider.id], ...change} }));
  }
  const names: Record<string, string> = {openai_compat: "OpenAI 兼容", anthropic: "Anthropic", gemini: "Gemini"};
  const protoOpts = (
    protocols.length > 0
      ? protocols
      : [
          { protocol: "openai_compat", label: "OpenAI 兼容" },
          { protocol: "anthropic", label: "Anthropic" },
          { protocol: "gemini", label: "Gemini" },
        ]
  ).map((p) => ({
    value: p.protocol,
    label: names[p.protocol] || p.label,
  }));

  function applySavedProviders(saved: {providers: ProviderItem[]; active_provider_id?: string; active_model_id?: string}) {
    if (!current()) return;
    setProviders(saved.providers);
    const latest = configSignal.peek();
    if (latest) configSignal.value = {...latest, ...saved};
  }

  const saveProviderPatch = async (patch: Partial<ProviderItem> & {api_key?: string}, statusText: string) => {
    if (!selProvider || saving) return false;
    if (patch.protocol || patch.models || patch.base_url !== undefined) clearTest();
    setSaving(true);
    try {
      const nextProv = { ...selProvider, ...patch };
      const res = await api.upsertProvider(nextProv);
      applySavedProviders(res);
      if (!here()) return false;
      if (statusText) flashStatus(statusText);
      return true;
    } catch (err) {
      if (here()) flashStatus(uiError("保存模型设置失败，请检查地址后重试。", err));
      return false;
    } finally { setSaving(false); }
  };

  function discardEdits() {
    setEdits({});
    setApiKeyDraft("");
  }

  const invalidEdit = addressInvalid || (!!apiKeyDraft.trim() && !address.trim());
  async function saveEdits() {
    if (invalidEdit) {
      flashStatus("请检查服务地址，填写以 http 或 https 开头的完整地址。");
      return false;
    }
    const saved = await saveProviderPatch({
      ...edited, base_url:address.trim(),
      ...(apiKeyDraft.trim() ? { api_key: apiKeyDraft.trim() } : {}),
    }, needsKey && !apiKeyDraft.trim() ? "设置已保存，仍需填写 API 密钥才能使用此服务。" : "设置已保存");
    if (saved) discardEdits();
    return saved;
  }
  useImperativeHandle(props.editor, () => ({save: saveEdits, discard: discardEdits}));
  useLayoutEffect(() => {
    props.setEditState(saving ? "saving" : dirty ? "dirty" : "clean");
  }, [saving, dirty]);

  async function switchSessionModel(provider: string, model: string) {
    if (!session || !here()) return;
    try {
      await api.patchSession(session.id, {profile_id: provider + "::" + model});
      if (!here()) return;
      setRetry(undefined);
      onSessionReload();
      flashStatus("已切换对话模型为 " + model);
    } catch (error) {
      if (!here()) return;
      setRetry({sessionId: session.id, provider, model});
      flashStatus(uiError("默认模型已保存，当前会话切换失败。", error));
    }
  }

  async function useForChat(modelId: string) {
    if (!selProvider || saving || !here()) return;
    if (selProvider.enabled === false && !await saveProviderPatch({enabled: true}, "")) return;
    setSaving(true);
    try {
      await updateCfg({active_provider_id: selProvider.id, active_model_id: modelId});
      if (!here()) return;
      setRetry(undefined);
      if (session) await switchSessionModel(selProvider.id, modelId);
      else flashStatus("已设置默认模型为 " + modelId);
    } catch (error) {
      if (here()) flashStatus(uiError("默认模型保存失败，尚未切换当前会话。", error));
    } finally { setSaving(false); }
  }

  async function checkService(action: "test" | "fetch") {
    if (!selProvider || testing || connectionPending || saving || (action === "test" && !testModel)) return;
    const controller = new AbortController();
    query.current = controller;
    setTesting(action);
    setTestResult(null);
    try {
      if (action === "test") {
        const result = await api.testProvider(selProvider.id, testModel?.id, controller.signal);
        if (!here() || controller.signal.aborted) return;
        if (result.ok && result.model_id === testModel?.id) {
          setTestResult({model: result.model_id, message: `${result.model_id} 连接成功（${result.latency_ms} ms）。`});
        } else {
          setTestResult({message: uiError(result.notice || "连接失败，请检查接口地址、密钥和模型 ID。", result.error, "model")});
        }
      } else {
        const result = await api.fetchProviderModels(selProvider.id, controller.signal);
        // The server has already merged model flags in one transaction. A second
        // POST here would overwrite edits made while the network was busy.
        const latest = await api.listProviders(controller.signal);
        if (!here()) return;
        applySavedProviders(latest);
        flashStatus(`已读取 ${result.fetched_count} 个模型`);
      }
    } catch (error) {
      if (here() && !controller.signal.aborted) {
        if (action === "test") setTestResult({message: uiError("检测异常，请检查连接后重试。", error)});
        else setTestResult({message: catalogueFailure(error)});
      }
    } finally {
      if (query.current === controller) {
        query.current = undefined;
        setTesting(null);
      }
    }
  }

  return (
    <>
      <fieldset class="provider-editor" disabled={saving} aria-busy={saving}>
      <section class="settings-group">
        {unavailable && <p class="field-hint" role="alert">原对话模型已不可用，请为这段对话重新选择模型。</p>}
        <div class="panel-heading">
          <h3 class="section-heading">模型服务</h3>
          <AppleSelect
            compact
            ariaLabel="添加服务"
            value=""
            placeholder="添加服务"
            options={templates.map((t) => ({ value: t.template, label: t.name }))}
            onChange={(tplKey) => props.beforeChange(async () => {
              const tpl = templates.find((t) => t.template === tplKey);
              if (!tpl || saving) return;
              let name = tpl.name;
              for (let i = 2; providers.some(p => p.name === name); i++) name = tpl.name + " " + i;
              const newId = tpl.template + "_" + safeUuid();
              setSaving(true);
              try {
                const res = await api.upsertProvider({
                  id: newId,
                  template: tpl.template,
                  name,
                  protocol: tpl.protocol,
                  base_url: tpl.base_url,
                  enabled: true,
                  requires_key: tpl.requires_key,
                  models: tpl.default_models,
                });
                applySavedProviders(res);
                if (!here()) return;
                chooseProvider(newId);
                flashStatus(`已添加厂商「${tpl.name}」`);
              } catch (err) {
                if (here()) flashStatus(uiError("添加模型服务失败，请重试。", err));
              } finally { setSaving(false); }
            })}
          />
        </div>

        <div class="provider-list-grid" role="group" aria-label="模型服务商">
          {providers.map((p) => (
            <button
              key={p.id}
              type="button"
              aria-pressed={selProvider?.id === p.id}
              onClick={() => { if (p.id !== selProvider?.id) props.beforeChange(() => chooseProvider(p.id)); }}
            >
              {p.name}
            </button>
          ))}
        </div>

        {selProvider && (
          <div class="provider-fields" key={selProvider.id}>
            <details class="model-setup-guide" open={guideOpen} onToggle={e => setGuideOpen(e.currentTarget.open)}>
              <summary>模型接入指引</summary>
              {needsKey && activeProvider?.id === selProvider.id &&
                <p role="status">当前对话使用的「{selProvider.name}」还缺少密钥。保存后回到对话，点发送或重试回复。</p>}
              <p>{selProvider.requires_key === false
                ? "先启动本地服务，核对接口地址。无需密钥时可留空，修改地址后请保存。"
                : "选择你的服务商，核对接口地址。在服务商后台创建密钥，粘贴到下方「API 密钥」并保存。请勿把密钥发到聊天框。"}</p>
              {selProvider.requires_key !== false && keyConsole &&
                <p><a href={keyConsole} target="_blank" rel="noopener noreferrer">前往服务商创建密钥 ↗</a></p>}
              <p>聊天时，本轮内容与预设允许的资料将发往 {serviceOrigin(address) || "下方填写的服务地址"}。使用本机模型可从「添加服务」选择 Ollama。</p>
              <p>{!testModel ? "点「获取模型」，也可在下方手动添加模型 ID。"
                : <>点「测试连接」会向服务商发送一次简短请求，测试 <b>{testModel.id}</b>。{selProvider.requires_key !== false && "服务商可能按用量收费。"}</>}</p>
            </details>
            <div class="form-grid">
              <label class="field-label">
                <span>厂商名称</span>
                <input
                  type="text"
                  value={edited?.name ?? selProvider.name}
                  onInput={e => editFields({name:e.currentTarget.value})}
                />
              </label>
              <label class="field-label">
                <span><TermTip id="protocol" /></span>
                <AppleSelect
                  ariaLabel="接口类型"
                  value={selProvider.protocol}
                  options={protoOpts}
                  onChange={(v) => void saveProviderPatch({ protocol: v as ProviderItem["protocol"] }, "已更新协议")}
                />
              </label>
            </div>

            <label class="field-label">
              <span><TermTip id="base_url" /></span>
              <input
                type="text"
                inputMode="url" spellcheck={false} autoComplete="off"
                value={address}
                aria-invalid={addressInvalid}
                onInput={e => editFields({base_url:e.currentTarget.value})}
              />
            </label>

            <label class="field-label">
              <span><TermTip id="api_key" />{selProvider.has_api_key && !replacing ? "（已保存）" : ""}</span>
              <input
                type="password"
                autoComplete="off" spellcheck={false}
                placeholder={selProvider.has_api_key && !replacing ? "留空保留当前密钥"
                  : selProvider.requires_key === false ? "可留空" : "粘贴 API 密钥"}
                value={apiKeyDraft}
                onInput={(e) => { clearTest(); setApiKeyDraft(e.currentTarget.value); }}
              />
            </label>
            {connectionDirty && <p class="panel-note" role="status">
              {addressInvalid ? "请填写以 http 或 https 开头的完整服务地址。" :
                replacing && selProvider.has_api_key ? "更换服务地址后，旧密钥会被清除。请填入新密钥并保存。" :
                  "先保存修改，再测试连接或获取模型。"}
            </p>}
            {!connectionDirty && needsKey && <p class="panel-note">请先填写并保存密钥，再测试连接。只保存其他设置无法连通此服务。</p>}
            <div class="provider-actions">
              <button
                type="button"
                class="primary-btn"
                disabled={invalidEdit || (needsKey && !dirty)}
                onClick={() => void saveEdits()}
              >
                保存设置
              </button>
              <button type="button" disabled={!!testing || connectionPending || !testModel} onClick={() => void checkService("test")}>
                {testing === "test" ? "检测中…" : "测试连接"}
              </button>
              <button type="button" disabled={!!testing || connectionPending} onClick={() => void checkService("fetch")}>
                {testing === "fetch" ? "获取中…" : "获取模型"}
              </button>
              {providers.length > 1 && (
                <ConfirmDeleteButton
                  label="移除厂商"
                  onConfirm={async () => {
                    setSaving(true);
                    try {
                      const res = await api.deleteProvider(selProvider.id);
                      applySavedProviders(res);
                      if (!here()) return;
                      chooseProvider(res.providers[0]?.id || "");
                      flashStatus("已移除厂商");
                    } catch (err) {
                      if (here()) flashStatus(uiError("移除厂商失败，请重试。", err));
                    } finally { setSaving(false); }
                  }}
                />
              )}
            </div>
            {testResult && <div class="model-test-result" role={testResult.model ? "status" : "alert"}>
              <span>{testResult.message}{usingTestedModel ? "已设为对话模型，点「完成」即可聊天。" : ""}</span>
              {testResult.model && !usingTestedModel && <button type="button" class="primary-btn"
                onClick={() => void useForChat(testResult.model!)}>用此模型对话</button>}
            </div>}
          </div>
        )}
      </section>

      {selProvider && (
        <section class="settings-group model-library">
          <header class="model-list-heading">
            <h3 class="section-heading">已添加模型（{selProvider.models.length}）</h3>
            <span>默认模型 <b>{config.active_provider_id} / {config.active_model_id}</b></span>
            {session && <span>当前会话模型 <b>{activeProvider?.id ?? session.profile_id?.split("::")[0]} / {activeModelId}</b></span>}
          </header>

          {retry && retry.sessionId === session?.id && retry.model === config.active_model_id &&
            retry.provider === config.active_provider_id && <div class="bgm-error" role="alert">
              默认模型已保存为 {retry.provider} / {retry.model}，当前会话切换失败。
              <button type="button" disabled={saving} onClick={async () => {
                setSaving(true);
                try { await switchSessionModel(retry.provider, retry.model); }
                finally { setSaving(false); }
              }}>重试切换当前会话</button>
            </div>}
          <div class="model-list">
            {selProvider.models.map((mod) => {
              const capacity = mod.context_window_override || mod.context_window;
              const isActiveChat = activeProvider?.id === selProvider.id && activeModelId === mod.id;
              const isActiveSum = config.summarizer_provider_id === selProvider.id && config.summarizer_model_id === mod.id;
              const isEye = config.vision_settings?.vision_provider_id === selProvider.id && config.vision_settings?.vision_model_id === mod.id;
              return (
                <div key={selProvider.id + ":" + mod.id} class={`model-row ${isActiveChat ? "is-active" : ""}`}>
                  <div class="model-info">
                    <div class="model-name">
                      <strong>{mod.name || mod.id}</strong>
                      {mod.name && mod.name !== mod.id && <span class="mono">{mod.id}</span>}
                    </div>
                    <div class="model-meta">
                      <details>
                        <summary style="cursor:pointer">
                          {capacity ? `上下文 ${capacity.toLocaleString()} tokens` : "窗口未知，按 32K 估算"}
                        </summary>
                        <form onSubmit={event => {
                          event.preventDefault();
                          const value = Number(new FormData(event.currentTarget).get("window"));
                          const models = selProvider.models.map(item => item.id !== mod.id ? item :
                            {...item, context_window_override:value || undefined});
                          void saveProviderPatch({models}, "模型容量已更新");
                        }}>
                          <label class="field-label">
                            <span>模型容量</span>
                            <input key={mod.context_window_override || 0} type="number" name="window" min="1"
                              max="2147483647" step="1" style="width:9em" disabled={saving}
                              defaultValue={mod.context_window_override || ""}/>
                          </label>
                          <p class="field-hint">按服务商标注的{selProvider.protocol === "gemini" ? "输入上限" : "上下文窗口"}填写 token 数。留空恢复自动识别。</p>
                          <button type="submit" disabled={saving}>保存容量</button>
                        </form>
                      </details>
                      <label>
                        <input
                          type="checkbox"
                          checked={mod.supports_vision !== false}
                          onChange={(e) => {
                            const updatedModels = selProvider.models.map((x) =>
                              x.id === mod.id ? { ...x, supports_vision: e.currentTarget.checked } : x
                            );
                            void saveProviderPatch({ models: updatedModels }, `已更新 ${mod.id} 看图识图支持`);
                          }}
                        />
                        支持识图
                      </label>
                    </div>
                  </div>

                  <div class="model-actions">
                    <AppleSelect
                      compact
                      ariaLabel="思考强度"
                      value={mod.reasoning_effort || mod.thinking_mode || "auto"}
                      options={[
                        { value: "low", label: "快速" },
                        { value: "high", label: "标准" },
                        { value: "max", label: "深入" },
                        { value: "native_off", label: "关闭原生思考" },
                        { value: "auto", label: "自动" },
                      ]}
                      onChange={(val) => {
                        const updatedModels = selProvider.models.map((x) => {
                          if (x.id !== mod.id) return x;
                          if (val === "low" || val === "high" || val === "max") {
                            return { ...x, thinking_mode: "auto" as const, reasoning_effort: val };
                          }
                          return { ...x, thinking_mode: val as "auto" | "native_off", reasoning_effort: "" };
                        });
                        void saveProviderPatch({ models: updatedModels }, `已更新 ${mod.id} 思考模式`);
                      }}
                    />
                    <button
                      type="button"
                      aria-pressed={isActiveChat}
                      onClick={() => void useForChat(mod.id)}
                    >
                      {isActiveChat && <UiIcon name="check" />}{isActiveChat ? "对话模型" : "设为对话"}
                    </button>
                    <button
                      type="button"
                      aria-pressed={isActiveSum}
                      onClick={async () => {
                        try {
                          await updateCfg({ summarizer_provider_id: selProvider.id, summarizer_model_id: mod.id });
                          if (here()) flashStatus("已设为记忆摘要模型 " + mod.id);
                        } catch (error) {
                          if (here()) flashStatus(uiError("摘要模型保存失败，请重试。", error));
                        }
                      }}
                    >
                      {isActiveSum && <UiIcon name="check" />}{isActiveSum ? "摘要模型" : "设为摘要"}
                    </button>
                    <button type="button" aria-pressed={isEye}
                      disabled={!isEye && (!selProvider.enabled || !mod.enabled || mod.supports_vision === false)}
                      title="对话模型只能读文字时，由这个模型描述当前画面" onClick={async () => {
                        try {
                          await updateCfg({vision_settings: {vision_provider_id: isEye ? "" : selProvider.id, vision_model_id: isEye ? "" : mod.id}});
                          flashStatus(isEye ? "已停用视觉辅助模型" : "已设置视觉辅助模型");
                        } catch (err) { flashStatus(uiError("视觉模型未能保存，请重试。", err)); }
                      }}>{isEye && <UiIcon name="check" />}{isEye ? "停用视觉辅助" : "设为视觉辅助"}</button>
                  </div>
                </div>
              );
            })}
          </div>

          <div class="add-model">
            <input
              type="text"
              placeholder="输入服务商提供的模型 ID"
              aria-label="模型 ID"
              value={newModelId}
              onInput={(e) => setNewModelId(e.currentTarget.value)}
            />
            <button
              type="button"
              disabled={!newModelId.trim() || selProvider.models.some(item => item.id === newModelId.trim())}
              onClick={async () => {
                const mid = newModelId.trim();
                if (!mid || selProvider.models.some((m) => m.id === mid)) return;
                const added = await saveProviderPatch(
                  { models: [...selProvider.models, { id: mid, name: mid, thinking_mode: "auto", supports_vision: true, enabled: true }] },
                  `已添加模型 ${mid}`
                );
                if (added) setNewModelId("");
              }}
            >
              添加模型
            </button>
          </div>
        </section>
      )}
      </fieldset>
    </>
  );
}
