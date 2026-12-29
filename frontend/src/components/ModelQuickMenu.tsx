import type { RefObject } from "preact";
import { useContext, useRef, useState } from "preact/hooks";
import { closePopoverMenu, usePopoverMenu } from "../hooks/usePopoverMenu";
import { ModelActionsContext } from "../hooks/useSessionActions";
import {
  activeSessionSignal, captureCharacterContext, configAccessRevision, configSignal,
  isBusySignal, openingSessionSignal, patchCurrentConfig,
} from "../state/appStore";
import type { ProviderItem, ProviderModelItem } from "../types";
import { conversationTarget, isModelSelectable, needsModelKey, resolveModelContextWindow,
  resolveModelVisionSupport } from "../utils/modelSetup";
import { uiError } from "../utils/uiError";

interface Props {
  trigger: RefObject<HTMLButtonElement>;
  dismiss: () => void;
  onSetSessionModel?: (id: string, profileId: string) => Promise<void>;
  onManage: () => void;
}

function capabilityLabels(provider: ProviderItem, model: ProviderModelItem) {
  const {window, inputLimit} = resolveModelContextWindow(provider, model);
  const capacity = window ?? inputLimit;
  const labels: string[] = [];
  if (capacity) {
    const base = capacity % 1024 === 0 ? 1024 : 1000;
    if (capacity >= base * base) labels.push(Number((capacity / (base * base)).toFixed(1)) + "M");
    else if (capacity >= base) labels.push(Number((capacity / base).toFixed(1)) + "K");
    else labels.push(String(capacity));
  }
  if (resolveModelVisionSupport(provider, model) === "supported") labels.push("识图");
  const thinking = model.capabilities?.thinking;
  if (thinking === "optional" || thinking === "required") labels.push("思考");
  return labels;
}

export function ModelQuickMenu({trigger, dismiss, onSetSessionModel, onManage}: Props) {
  const menu = useRef<HTMLDivElement>(null);
  const list = useRef<HTMLDivElement>(null);
  usePopoverMenu(trigger, menu, list, dismiss);
  const config = configSignal.value;
  const session = activeSessionSignal.value;
  const current = captureCharacterContext(session?.id ?? null);
  const [access] = useState(configAccessRevision);
  const actions = useContext(ModelActionsContext);
  const editable = !!actions && !!onSetSessionModel && access === configAccessRevision;
  const target = conversationTarget(config, session);
  const global = conversationTarget(config, null);
  const override = session?.profile_id?.includes("::");
  const [selection, select] = useState(`${target.provider?.id}::${target.modelId}`);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");
  const choices = editable ? (config?.providers ?? []).flatMap(provider =>
    (provider.models ?? []).filter(model => isModelSelectable(provider, model)).map(model => ({
      provider, model, profile: provider.id + "::" + model.id, missing: needsModelKey(provider),
      isDefault: provider === global.provider && model.id === global.modelId,
      isCurrent: provider === target.provider && model.id === target.modelId,
    }))) : [];
  const choice = choices.find(item => item.profile === selection && !item.missing);
  const disabled = saving || !!openingSessionSignal.value;

  function close() {
    closePopoverMenu(menu.current, trigger.current);
    dismiss();
  }

  async function apply(scope: "session" | "global" | "follow") {
    if (!actions || !onSetSessionModel || disabled || access !== configAccessRevision || !current() ||
        (scope !== "follow" && !choice) || (scope !== "global" && !session)) return;
    setError("");
    setSaving(true);
    try {
      if (scope === "global" && choice) {
        // The initiating session must still be current at dispatch. Once sent,
        // the new default applies to the whole character, even after a switch.
        const patch = {active_provider_id: choice.provider.id, active_model_id: choice.model.id};
        await patchCurrentConfig(patch, captureCharacterContext(), async () => {
          await actions.verifyModelAccess();
          if (!menu.current || !current()) throw new DOMException("对话已变更", "AbortError");
        });
      } else if (session) {
        await onSetSessionModel(session.id, scope === "follow" ? "" : selection);
      }
      if (menu.current && current() && access === configAccessRevision) close();
    } catch (err) {
      if (menu.current && (access !== configAccessRevision || (err instanceof DOMException && err.name === "NotAllowedError"))) {
        close();
      } else if (menu.current && current()) {
        setError(uiError("模型切换失败，请重试。", err, "model"));
      }
    } finally {
      setSaving(false);
    }
  }

  return <div ref={menu} popover="auto" role="dialog" aria-label="对话模型" class="composer-popover-menu model-quick-menu">
    <div class="model-quick-head">
      <strong>{editable ? "切换对话模型" : "当前对话模型"}</strong>
      <button type="button" autofocus onClick={close} aria-label="关闭模型菜单">关闭</button>
    </div>
    {!editable ? <>
      <div class="model-quick-current mono">{target.modelId || "暂未选择模型"}</div>
      <p>当前设备只能查看模型。请在电脑端或有完整控制权限的设备上切换。</p>
    </> : <>
      <p>{override ? "本会话已单独指定模型，更改默认值不会覆盖它。" : "本会话跟随全局默认。"}
        {isBusySignal.value && "切换从下一轮生效。"}</p>
      <div class="model-quick-list" ref={list} role="menu" aria-label="已启用的模型"
        {...({focusgroup:"menu nomemory"} as Record<string, unknown>)}>
        {choices.map(({provider, model, profile, missing, isCurrent, isDefault}) =>
          <button type="button" key={profile} role="menuitemradio" aria-checked={profile === selection}
            disabled={saving || missing} title={(provider.name || provider.id) + " / " + model.id}
            onClick={() => { select(profile); setError(""); }}>
            <span class="model-quick-info">
              <span class="mono">{model.name || model.id}</span>
              <small>{provider.name || provider.id}{model.name && model.name !== model.id && " · " + model.id}</small>
              <span class="model-quick-labels">
                {isCurrent && <span>当前</span>}{isDefault && <span>全局默认</span>}{missing && <span>未连接</span>}
                {capabilityLabels(provider, model).map(label => <span key={label}>{label}</span>)}
              </span>
            </span>
          </button>)}
        {!choices.length && <p>暂无已启用的模型。</p>}
      </div>
      {error && <p role="alert">{error}</p>}
      <div class="model-quick-actions" aria-busy={saving}>
        <button type="button" disabled={disabled || !session || !choice || (override && choice.isCurrent)}
          onClick={() => void apply("session")}>仅本会话切换</button>
        <button type="button" disabled={disabled || !choice || choice.isDefault}
          onClick={() => void apply("global")}>设为全局默认</button>
      </div>
      {override && <button type="button" disabled={disabled} onClick={() => void apply("follow")}>恢复跟随全局默认</button>}
      <button type="button" class="model-quick-manage" disabled={saving} onClick={() => {
        if (access !== configAccessRevision || !current()) return;
        close();
        onManage();
      }}>管理全部模型与密钥 →</button>
    </>}
  </div>;
}
