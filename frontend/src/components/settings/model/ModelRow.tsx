import { useState } from "preact/hooks";
import type { ProviderModelItem } from "../../../types";
import { isModelSelectable, resolveModelVisionSupport } from "../../../utils/modelSetup";
import { AppleSelect } from "../../AppleSelect";
import { UiIcon } from "../../UiIcon";
import { ConfirmDeleteButton } from "../SettingsShared";
import type { ModelPanelProps } from "./ProviderEditor";
import { modelBadges, thinkingChange, thinkingOptions } from "./modelOptions";

const visionOptions = [
  {value: "auto", label: "识图 · 自动"}, {value: "yes", label: "识图 · 支持"}, {value: "no", label: "识图 · 不支持"},
];

export function ModelRow({model, editor, probe, settings}: ModelPanelProps & {model: ProviderModelItem}) {
  const {provider, target, saving, changeModel} = editor;
  const {config, protocols, session} = settings;
  const {id} = model;
  const [capacityDraft, setCapacityDraft] = useState<string>();
  const capacity = Number(capacityDraft) || null;
  const capacityDirty = capacityDraft !== undefined && capacity !== (model.context_window_override ?? null);
  const chat = target.provider?.id === provider.id && target.modelId === id;
  const global = config.active_provider_id === provider.id && config.active_model_id === id;
  const summary = config.summarizer_provider_id === provider.id && config.summarizer_model_id === id;
  const eye = config.vision_settings?.vision_provider_id === provider.id && config.vision_settings?.vision_model_id === id;
  const references = [session && chat && "当前会话", global && "全局默认", summary && "记忆摘要", eye && "视觉辅助"].filter(Boolean);
  const badges = modelBadges(provider, model);
  const thinking = thinkingOptions(model, protocols.find(p => p.protocol === provider.protocol));
  const vision = model.vision_override == null ? "auto" : model.vision_override ? "yes" : "no";
  const selectable = isModelSelectable(provider, model);
  const canSee = resolveModelVisionSupport(provider, model) === "supported";

  return <article class={`model-row ${chat ? "is-active" : ""}`} aria-label={id}>
    <div class="model-info">
      <div class="model-name">
        <strong>{model.name || id}</strong>
        {model.name && model.name !== id && <span class="mono">{id}</span>}
      </div>
      <div class="model-meta">
        <details>
          <summary class="pill-badge">{badges.capacity}</summary>
          <form onSubmit={async event => {
            event.preventDefault();
            if (capacityDirty && await changeModel({id, context_window_override: capacity}, "模型容量已更新")) {
              setCapacityDraft(undefined);
            }
          }}>
            <label class="field-label">
              <span>模型容量</span>
              <input type="number" name="window" min="1" max="2147483647" step="1" disabled={saving}
                value={capacityDraft ?? model.context_window_override ?? ""} onInput={e => setCapacityDraft(e.currentTarget.value)} />
            </label>
            <button type="submit" disabled={saving || !capacityDirty}>保存容量</button>
            <p class="panel-note">按服务商标注的{provider.protocol === "gemini" ? "输入上限" : "上下文窗口"}填写 token 数。留空恢复自动识别。</p>
          </form>
        </details>
        <span class="pill-badge">{badges.vision}</span>
        <span class="pill-badge">{badges.thinking}</span>
        <span class="pill-badge">{badges.cache}</span>
      </div>
    </div>

    <div class="model-actions">
      <AppleSelect ariaLabel="思考强度" disabled={saving} value={thinking.value} placeholder={thinking.label}
        options={thinking.options} onChange={value => void changeModel(thinkingChange(id, value), "已更新思考设置")} />
      <AppleSelect ariaLabel="识图设置" disabled={saving} value={vision} options={visionOptions}
        onChange={value => void changeModel({id, vision_override: value === "auto" ? null : value === "yes"}, "已更新识图设置")} />
      {probe.running === id ? <button type="button" onClick={probe.cancel}>停止检测 · {probe.elapsed} 秒</button> :
        <button type="button" disabled={probe.disabled || model.enabled === false}
          onClick={() => void probe.test(model)}>测连</button>}
      <button type="button" aria-pressed={chat} disabled={saving || model.enabled === false}
        onClick={() => void editor.useForChat(id)}>
        {chat && <UiIcon name="check" />}{chat ? "对话模型" : "设为对话"}
      </button>
      <button type="button" aria-pressed={summary} disabled={saving || !selectable}
        onClick={() => void editor.assign(id, "summary")}>
        {summary && <UiIcon name="check" />}{summary ? "摘要模型" : "设为摘要"}
      </button>
      <button type="button" aria-pressed={eye} disabled={saving || (!eye && (!selectable || !canSee))}
        title="对话模型只能读文字时，由这个模型描述当前画面"
        onClick={() => void editor.assign(id, eye ? "clearVision" : "vision")}>
        {eye && <UiIcon name="check" />}{eye ? "停用视觉辅助" : "设为视觉辅助"}
      </button>
      <ConfirmDeleteButton label="删除模型" targetId={provider.id + "::" + id} disabled={saving}
        onConfirm={() => editor.removeModel(id)} />
      {!!references.length && <p class="model-delete-warning" role="alert">
        {references.join("、")}正在使用此模型。删除后需重新选择，已有对话不会自动切换。
      </p>}
    </div>
    {probe.result && probe.resultId === id && <p class="model-row-result">{probe.result.message}</p>}
  </article>;
}
