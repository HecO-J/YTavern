import { useState } from "preact/hooks";
import { configAccessRefreshing } from "../../../state/appStore";
import { needsModelKey } from "../../../utils/modelSetup";
import { AppleSelect } from "../../AppleSelect";
import { TermTip } from "../../TermTip";
import type { ModelTabProps } from "../ModelTab";
import { ConfirmDeleteButton } from "../SettingsShared";
import { keyConsoleFor, serviceOrigin, templateOptions } from "./modelOptions";
import type { ProviderEditorState } from "./useProviderEditor";
import type { ProviderProbe } from "./useProviderProbe";

export interface ModelPanelProps {
  settings: ModelTabProps;
  editor: ProviderEditorState;
  probe: ProviderProbe;
}

const protocols = new Map([
  ["openai_compat", "OpenAI 兼容"], ["openai_responses", "OpenAI Responses"],
  ["anthropic", "Anthropic"], ["gemini", "Gemini"],
]);
const testModes = [
  {value: "quick", label: "快速测连（尽可能关闭思考）"},
  {value: "configured", label: "按当前配置实测（含思考参数）"},
];

export function ProviderEditor({settings, editor, probe}: ModelPanelProps) {
  const {config, providers, templates} = settings;
  const {provider, target, template, fields, edit, saving, needsKey, replacing, addressInvalid} = editor;
  const [guideOpen, setGuideOpen] = useState(!!config.show_model_setup || needsModelKey(target.provider));
  const keyConsole = keyConsoleFor(fields.base_url, templates);
  const hasKey = provider?.has_api_key && !replacing;
  const protocolOptions = settings.protocols.length
    ? settings.protocols.filter(p => p.available !== false).map(p => ({value: p.protocol, label: protocols.get(p.protocol) || p.label}))
    : Array.from(protocols, ([value, label]) => ({value, label}));
  const dialects = template?.dialects ?? [];
  const tested = probe.result?.success;
  const usingTested = tested && provider?.enabled && config.active_provider_id === provider.id
    && config.active_model_id === tested && target.provider?.id === provider.id && target.modelId === tested;

  return <section class="settings-group model-service">
    {target.unavailable && <p class="field-hint" role="alert">原对话模型已不可用，请为这段对话重新选择模型。</p>}
    <div class="panel-heading">
      <h3 class="section-heading">模型服务</h3>
      <AppleSelect compact ariaLabel="添加服务" value="" placeholder="添加服务" disabled={saving}
        options={templateOptions(templates)} onChange={key => {
          const selected = templates.find(t => t.template === key);
          if (selected) editor.addProvider(selected);
        }} />
    </div>
    <div class="provider-list-grid" role="group" aria-label="模型服务商">
      {providers.map(p => <button key={p.id} type="button" disabled={saving}
        aria-pressed={provider?.id === p.id} onClick={() => editor.select(p.id)}>{p.name}</button>)}
    </div>

    {provider && <div class="provider-fields" key={provider.id}>
      <details class="model-setup-guide" open={guideOpen} onToggle={e => setGuideOpen(e.currentTarget.open)}>
        <summary>模型接入指引</summary>
        {needsKey && target.provider?.id === provider.id &&
          <p role="status">当前对话使用的「{provider.name}」还缺少密钥。保存后回到对话，点发送或重试回复。</p>}
        <p>{provider.requires_key === false
          ? "先启动本地服务，核对接口地址。无需密钥时可留空，修改地址后请保存。"
          : "核对接口地址，在服务商后台创建密钥，粘贴到下方「API 密钥」并保存。请勿把密钥发到聊天框。"}</p>
        {provider.requires_key !== false && keyConsole &&
          <p><a href={keyConsole} target="_blank" rel="noopener noreferrer">前往服务商创建密钥 ↗</a></p>}
        <p>聊天时，本轮内容与预设允许的资料将发往 {serviceOrigin(fields.base_url) || "下方填写的服务地址"}。使用本机模型可从「添加服务」选择 Ollama。</p>
        <p>{!probe.defaultModel ? "点「获取模型」，也可在下方手动添加模型 ID。"
          : <>点「测试连接」会发送一次简短请求，测试 <b>{probe.defaultModel.id}</b>。{provider.requires_key !== false && "服务商可能按用量收费。"}</>}</p>
      </details>
      <div class="form-grid">
        <label class="field-label"><span>厂商名称</span>
          <input type="text" disabled={saving} value={fields.name} onInput={e => edit("name", e.currentTarget.value)} />
        </label>
        <div class="field-label">
          <span><TermTip id="protocol" /></span>
          <AppleSelect ariaLabel="接口类型" disabled={saving} value={fields.protocol}
            options={protocolOptions} onChange={v => edit("protocol", v)} />
        </div>
        {dialects.length > 0 && <div class="field-label">
          <span>厂商方言</span>
          <AppleSelect ariaLabel="厂商方言" disabled={saving} value={fields.vendor_dialect ?? ""}
            placeholder={fields.vendor_dialect || "跟随网关默认值"}
            options={dialects.map(d => ({value: d.id, label: d.label}))} onChange={v => edit("vendor_dialect", v)} />
        </div>}
      </div>
      <label class="field-label">
        <span><TermTip id="base_url" /></span>
        <input type="text" inputMode="url" spellcheck={false} autoComplete="off" disabled={saving}
          value={fields.base_url} aria-invalid={addressInvalid} onInput={e => edit("base_url", e.currentTarget.value)} />
      </label>
      <label class="field-label">
        <span><TermTip id="api_key" />{hasKey ? "（已保存）" : ""}</span>
        <input type="password" autoComplete="off" spellcheck={false} disabled={saving}
          placeholder={hasKey ? "留空保留当前密钥" : provider.requires_key === false ? "可留空" : "粘贴 API 密钥"}
          value={fields.api_key ?? ""} onInput={e => edit("api_key", e.currentTarget.value)} />
      </label>
      {editor.connectionChanged && <p class="panel-note" role="status">
        {addressInvalid ? "请填写以 http 或 https 开头的完整服务地址。" :
          replacing && provider.has_api_key ? "更换服务地址后，旧密钥会被清除。请填入新密钥并保存。" :
            "先保存修改，再测试连接或获取模型。"}
      </p>}
      {!editor.connectionChanged && needsKey && <p class="panel-note">请先填写并保存密钥，再测试连接。只保存其他设置无法连通此服务。</p>}
      <div class="model-probe-mode">
        <AppleSelect ariaLabel="测试模式" value={probe.mode} disabled={!!probe.running}
          options={testModes} onChange={probe.changeMode} />
        <p class="panel-note">{probe.mode === "quick"
          ? "尽可能关闭思考（强制思考模型除外），仅验基础连通；实际聊天耗时可能随思考强度变化。"
          : "按当前思考强度与扩展参数真实测试，结果与耗时更贴近实际聊天。"}</p>
      </div>
      <div class="provider-actions">
        <button type="button" class="primary-btn" disabled={saving || !editor.dirty || editor.invalid}
          onClick={() => void editor.save()}>保存设置</button>
        {probe.running ? <button type="button" onClick={probe.cancel}>取消测试</button> :
          <button type="button" disabled={probe.disabled || !probe.defaultModel} onClick={() => void probe.test()}>测试连接</button>}
        <button type="button" disabled={saving || editor.connectionPending || editor.fetching} onClick={() => void editor.fetchModels()}>
          {editor.fetching ? "获取中…" : "获取模型"}
        </button>
        {providers.length > 1 && (config.providers_revision?.trim()
          ? <ConfirmDeleteButton targetId={provider.id + "/" + config.providers_revision} disabled={saving}
              label="移除厂商" onConfirm={editor.removeProvider} />
          : <button type="button" disabled={saving || configAccessRefreshing.value}
              onClick={() => void editor.refreshForRemoval()}>移除厂商</button>)}
      </div>
      {providers.length > 1 && !config.providers_revision?.trim() &&
        <p class="panel-note" role="status">{configAccessRefreshing.value
          ? "缺少服务列表版本，请等待刷新后重新确认移除。"
          : "缺少服务列表版本。点击「移除厂商」只会刷新列表，刷新后请重新确认。"}</p>}
      {editor.saved && <div class="model-save-result" role="status">
        {editor.saved}{target.modelId && !target.unavailable && <> · 当前会话使用模型 <b>{target.modelId}</b></>}
        {!target.unavailable && !needsModelKey(target.provider) && target.provider?.enabled !== false
          && target.provider?.models?.some(m => m.id === target.modelId && m.enabled !== false)
          ? " · 可直接返回聊天发送或重试。" : " 请先在下方选择可用的对话模型并确认密钥。"}
      </div>}
      {editor.fetchError && <div class="model-test-result" role="alert">{editor.fetchError}</div>}
      {probe.running && <div class="model-test-result" role="status">正在测试 {probe.running} · 已等待 {probe.elapsed} 秒</div>}
      {probe.result && <div class="model-test-result" role={probe.result.error ? "alert" : "status"}>
        <span>{probe.result.message}{usingTested ? "已设为对话模型，点「完成」即可聊天。" : ""}</span>
        {tested && !usingTested && <button type="button" class="primary-btn" disabled={saving}
          onClick={() => void editor.useForChat(tested)}>用此模型对话</button>}
      </div>}
    </div>}
    {editor.notice && <div class="model-test-result" role="alert">{editor.notice}</div>}
  </section>;
}
