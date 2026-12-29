import { useContext, useImperativeHandle, useLayoutEffect, useRef, useState } from "preact/hooks";
import { ModelActionsContext } from "../../../hooks/useSessionActions";
import { api } from "../../../services/api";
import { captureCharacterContext, commitProviderSnapshot, configAccessRevision, configSignal, patchCurrentConfig } from "../../../state/appStore";
import type { ProviderModelChange, ProviderSnapshot, ProviderTemplate, ProviderUpsertPayload } from "../../../types";
import { conversationTarget, needsModelKey } from "../../../utils/modelSetup";
import { uiError } from "../../../utils/uiError";
import type { ModelTabProps } from "../ModelTab";
import { endpointChanged, isConnectionDirty, serviceOrigin, type Connection } from "./modelOptions";

interface Draft {
  id: string;
  fields: Partial<Connection>;
  keyOrigin?: string;
}

function catalogueFailure(error: unknown) {
  const detail = (error as {detail?: unknown} | null)?.detail;
  // Never reflect a gateway's raw response, address or credential.
  const code = typeof detail === "string" ? detail.match(/^HTTP (\d{3}):/)?.[1] : "";
  const guidance = code === "401" || code === "403" ? "服务商拒绝了访问，请核对密钥及模型权限。"
    : code === "429" ? "服务商限制了请求频率，请稍后再试。"
    : code === "404" ? "未找到模型列表接口，请核对服务地址和接口类型。"
    : "获取模型失败，请检查网络、服务地址和接口类型。";
  return uiError(guidance, error, "model") + "也可在下方手动添加模型 ID。";
}

export function useProviderEditor(props: ModelTabProps, createId: () => string) {
  const {config, session, providers, templates, updateCfg, flashStatus, setEditState} = props;
  const actions = useContext(ModelActionsContext);
  const target = conversationTarget(config, session);
  const [selectedId, setSelectedId] = useState(target.provider?.id ?? config.active_provider_id);
  const selected = providers.find(p => p.id === selectedId) ?? providers[0];
  const provider = selected && !Array.isArray(selected.models) ? {...selected, models: []} : selected;
  const template = templates.find(t => t.template === provider?.template)
    ?? templates.find(t => t.template === provider?.vendor);
  const [draft, setDraft] = useState<Draft>();
  const [saving, setSaving] = useState(false);
  const [notice, setNotice] = useState("");
  const [saved, setSaved] = useState("");
  const [retry, setRetry] = useState<{sessionId: string; provider: string; model: string}>();
  const [fetching, setFetching] = useState(false);
  const [fetchError, setFetchError] = useState("");
  const catalog = useRef<AbortController>();
  const busy = useRef(false);
  const mounted = useRef(true);
  const current = captureCharacterContext(session?.id ?? null);
  const accessRevision = configAccessRevision;
  const here = () => mounted.current && current() && accessRevision === configAccessRevision;
  useLayoutEffect(() => () => {
    mounted.current = false;
    catalog.current?.abort();
    setEditState("clean");
  }, []);

  const baseline: Connection = {
    name: provider?.name ?? "", base_url: provider?.base_url ?? "", protocol: provider?.protocol ?? "",
    vendor_dialect: provider?.vendor_dialect || provider?.dialect || template?.dialect || "",
  };
  const activeDraft = draft && draft.id === provider?.id ? draft : undefined;
  const fields = {...baseline, ...activeDraft?.fields};
  const origin = serviceOrigin(fields.base_url);
  // Bind a new key to the destination at input time, even across a 409 refresh.
  const lostKey = !!activeDraft?.fields.api_key && activeDraft.keyOrigin !== origin;
  if (lostKey) fields.api_key = "";
  useLayoutEffect(() => {
    if (draft && !activeDraft) setDraft(undefined);
    if (lostKey && activeDraft) {
      setDraft({...activeDraft, fields: {...activeDraft.fields, api_key: ""}});
      setNotice("服务地址已在其他页面更换，已清除密钥草稿。请核对目标地址并重新填写密钥。");
    }
  }, [provider?.id, lostKey]);

  const dirty = !!provider && isConnectionDirty(baseline, fields);
  const connectionChanged = endpointChanged(baseline, fields) || !!fields.api_key?.trim();
  const replacing = origin !== serviceOrigin(baseline.base_url);
  const addressInvalid = !!fields.base_url.trim() && !origin;
  const invalid = addressInvalid || (!!fields.api_key?.trim() && !origin) || !fields.name.trim();
  const needsKey = needsModelKey(provider);
  const connectionPending = !origin || connectionChanged || needsKey;

  function edit(key: keyof Connection, value: string) {
    if (!provider || busy.current) return;
    const changes = {...activeDraft?.fields, [key]: value};
    if (value === baseline[key]) delete changes[key];
    if (key === "base_url" && serviceOrigin(value) !== origin) delete changes.api_key;
    setDraft({id: provider.id, fields: changes, keyOrigin: key === "api_key" ? origin : activeDraft?.keyOrigin});
    setSaved("");
    setNotice("");
    if (key !== "name") setFetchError("");
  }

  function discard() {
    setDraft(undefined);
    setNotice("");
  }

  function choose(id: string) {
    catalog.current?.abort();
    catalog.current = undefined;
    setFetching(false);
    setFetchError("");
    setSelectedId(id);
    setSaved("");
    discard();
  }

  function accept(snapshot: ProviderSnapshot) {
    if (here()) commitProviderSnapshot(snapshot, {accessRevision});
  }

  async function refreshConflict() {
    let message: string;
    try {
      const snapshot = await api.listProviders();
      if (!here()) return;
      accept(snapshot);
      const latest = snapshot.providers.find(p => p.id === provider?.id);
      // An input may contain harmless padding while the user is typing. It
      // mustn't turn into a local override of a newly refreshed value.
      if (latest) setDraft(previous => {
        if (!previous || previous.id !== latest.id) return previous;
        const fields = {...previous.fields};
        for (const key of ["name", "base_url"] as const) {
          if (fields[key]?.trim() === baseline[key].trim()) delete fields[key];
        }
        return {...previous, fields};
      });
      message = latest ? "设置冲突，已刷新最新服务配置。请核对保留的草稿后再保存，模型操作请重试。"
        : "设置冲突，原服务已被移除。已刷新服务列表并清除该服务的密钥草稿。";
    } catch {
      message = "设置冲突，刷新失败。本地草稿已保留，请检查网络后重试。";
    }
    if (here()) { setNotice(message); flashStatus(message); }
  }

  async function write(task: () => Promise<void>, failure: string) {
    if (busy.current || !here()) return false;
    busy.current = true;
    setSaving(true);
    setNotice("");
    try {
      await task();
      return here();
    } catch (error) {
      if (here()) {
        if ((error as {status?: number})?.status === 409) await refreshConflict();
        else flashStatus(uiError(failure, error, "model"));
      }
      return false;
    } finally {
      busy.current = false;
      if (mounted.current) setSaving(false);
    }
  }

  // Model actions always use the confirmed connection, never the pending URL or key.
  async function persist(change: Partial<ProviderUpsertPayload>, verify?: () => Promise<void>) {
    const {id, template, vendor, vendor_dialect, name, base_url, protocol, enabled, requires_key, revision} = provider;
    const snapshot = await api.saveProvider({
      id, template, vendor, vendor_dialect, name, base_url, protocol, enabled, requires_key,
      expected_revision: config.providers_revision ?? revision, ...change,
    }, verify);
    // Older servers omit the marker even on a confirmed last-row deletion.
    if (change.remove_model_ids?.length) {
      const updated = snapshot.providers.find(p => p.id === id);
      if (updated?.models?.length === 0) updated.catalog_emptied = true;
    }
    accept(snapshot);
  }

  async function save() {
    if (busy.current || !here()) return false;
    if (!dirty) return true;
    if (invalid) {
      flashStatus("请核对厂商名称和服务地址，填写以 http 或 https 开头的完整地址。");
      return false;
    }
    return write(async () => {
      const key = fields.api_key?.trim();
      await persist({
        name: fields.name.trim(), base_url: fields.base_url.trim(), protocol: fields.protocol,
        vendor_dialect: fields.vendor_dialect || undefined, ...(key && {api_key: key}),
      });
      if (!here()) return;
      discard();
      const confirmed = configSignal.peek()?.providers?.find(p => p.id === provider.id);
      const message = needsModelKey(confirmed) ? "设置已保存，仍需填写 API 密钥才能使用此服务。"
        : key ? "密钥已保存" : "设置已保存";
      setSaved(message);
      flashStatus(message);
    }, "保存模型设置失败，请检查地址后重试。");
  }

  useImperativeHandle(props.editor, () => ({save, discard}));
  useLayoutEffect(() => {
    setEditState(saving ? "saving" : dirty ? "dirty" : "clean");
  }, [saving, dirty]);

  function addProvider(t: ProviderTemplate) {
    props.beforeChange(() => void write(async () => {
      const latest = configSignal.peek();
      let name = t.name;
      for (let i = 2; latest?.providers?.some(p => p.name === name); i++) name = t.name + " " + i;
      const id = t.template + "_" + createId();
      const snapshot = await api.saveProvider({
        id, name, template: t.template, vendor: t.vendor, vendor_dialect: t.dialect, protocol: t.protocol,
        base_url: t.base_url, enabled: true, requires_key: t.requires_key, expected_revision: latest?.providers_revision,
        model_changes: (t.default_models ?? []).map(({id, name, enabled, thinking_mode, reasoning_effort}) =>
          ({id, name, enabled, thinking_mode, reasoning_effort})),
      });
      accept(snapshot);
      if (here()) { choose(id); flashStatus("已添加厂商「" + t.name + "」"); }
    }, "添加模型服务失败，请重试。"));
  }

  function removeProvider() {
    props.beforeChange(() => void write(async () => {
      const revision = config.providers_revision;
      if (!revision?.trim() || configSignal.peek()?.providers_revision !== revision) {
        setNotice("请等待服务列表刷新后重新确认移除。");
        return;
      }
      const snapshot = await api.deleteProvider(provider.id, revision);
      accept(snapshot);
      if (here()) { choose(snapshot.providers[0]?.id ?? ""); flashStatus("已移除厂商"); }
    }, "移除厂商失败，请重试。"));
  }

  // A legacy snapshot may have no revision. Refreshing can never authorize
  // deletion by itself, even if the new response includes a revision.
  function refreshForRemoval() {
    return write(async () => {
      const snapshot = await api.listProviders();
      accept(snapshot);
      if (here()) setNotice(snapshot.revision?.trim()
        ? "请核对刷新后的服务列表，重新确认移除。"
        : "服务未返回列表版本，无法移除厂商。请更新服务后重试。");
    }, "刷新服务列表失败，请重试。");
  }

  function changeModel(change: ProviderModelChange, message: string) {
    return write(async () => {
      await persist({model_changes: [change]});
      if (here()) flashStatus(message);
    }, "保存模型设置失败，请重试。");
  }

  async function removeModel(id: string) {
    await write(async () => {
      await persist({remove_model_ids: [id]});
      if (here()) flashStatus("已删除模型 " + id);
    }, "删除模型失败，请重试。");
  }

  async function switchSessionModel(id: string, model: string) {
    if (!session || !actions || !here()) return;
    try {
      await actions.setSessionModel(session.id, id + "::" + model);
      if (!here()) return;
      setRetry(undefined);
      flashStatus("已切换对话模型为 " + model);
    } catch (error) {
      if (!here()) return;
      setRetry({sessionId: session.id, provider: id, model});
      flashStatus(uiError("默认模型已保存，当前会话切换失败。", error));
    }
  }

  function useForChat(model: string) {
    return write(async () => {
      if (!actions) return;
      const verify = async () => {
        await actions.verifyModelAccess();
        if (!here()) throw new DOMException("对话已变更", "AbortError");
      };
      if (provider.enabled === false) await persist({enabled: true}, verify);
      if (!here()) return;
      await patchCurrentConfig({active_provider_id: provider.id, active_model_id: model}, captureCharacterContext(), verify);
      if (!here()) return;
      setRetry(undefined);
      if (session) await switchSessionModel(provider.id, model);
      else flashStatus("已设置默认模型为 " + model);
    }, "默认模型保存失败，尚未切换当前会话。");
  }

  function assign(model: string, role: "summary" | "vision" | "clearVision") {
    const summary = role === "summary";
    return write(async () => {
      const clear = role === "clearVision";
      await updateCfg(summary ? {summarizer_provider_id: provider.id, summarizer_model_id: model} :
        {vision_settings: {vision_provider_id: clear ? "" : provider.id, vision_model_id: clear ? "" : model}});
      if (here()) flashStatus(summary ? "已设为记忆摘要模型 " + model : clear ? "已停用视觉辅助模型" : "已设置视觉辅助模型");
    }, summary ? "摘要模型保存失败，请重试。" : "模型选择保存失败，请重试。");
  }

  async function fetchModels() {
    if (!here() || catalog.current || connectionPending || busy.current) return;
    const controller = new AbortController();
    catalog.current = controller;
    setFetching(true);
    setFetchError("");
    try {
      const result = await api.fetchProviderModels(provider.id, controller.signal);
      if (!here() || controller.signal.aborted) return;
      accept({providers: result.providers, revision: result.revision});
      flashStatus("已读取 " + result.fetched_count + " 个模型");
    } catch (error) {
      if (!here() || controller.signal.aborted) return;
      if ((error as {status?: number})?.status === 409) await refreshConflict();
      else setFetchError(error instanceof DOMException && error.name === "AbortError"
        ? "读取期间服务已更新，请重新获取模型。" : catalogueFailure(error));
    } finally {
      if (catalog.current === controller) {
        catalog.current = undefined;
        setFetching(false);
      }
    }
  }

  return {
    provider, template, target, fields, dirty, saving, saved, notice, invalid, addressInvalid, replacing, needsKey,
    connectionPending, connectionChanged, fetching, fetchError, fetchModels, edit, save, addProvider, removeProvider, refreshForRemoval,
    select: (id: string) => { if (provider.id !== id) props.beforeChange(() => choose(id)); },
    changeModel, removeModel, useForChat, assign, retry,
    retrySwitch: () => retry && write(() => switchSessionModel(retry.provider, retry.model), "切换会话失败，请重试。"),
  };
}

export type ProviderEditorState = ReturnType<typeof useProviderEditor>;
