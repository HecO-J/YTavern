import { useState } from "preact/hooks";
import { CallDeviceControls, VisionDeviceControls, type LiveCompanionProps } from "../LiveCompanionPopover";
import { TermTip } from "../TermTip";
import { LiveVoiceSettingsSection } from "./LiveVoiceSettingsSection";
import type { SettingsTabContextProps } from "./SettingsShared";
import { uiError } from "../../utils/uiError";
import { modelCanSee } from "../../services/apiVision";

export function CallSettingsTab({companion, config, updateCfg, flashStatus}: SettingsTabContextProps & {
  companion: LiveCompanionProps;
}) {
  const [pending, setPending] = useState<Partial<typeof config.voice_settings> | null>(null);
  const saving = pending !== null;
  const settings = {...config.voice_settings, ...pending};
  async function save(patch: Partial<typeof config.voice_settings>) {
    if (patch.asr_enabled === false) companion.voice.stopLiveCall();
    setPending(patch);
    try { await updateCfg({voice_settings: patch}); }
    catch (err) { flashStatus(uiError("语音识别设置未能保存，请重试。", err)); }
    finally { setPending(null); }
  }
  return <>
    <section class="settings-group">
      <h3 class="section-heading">麦克风</h3>
      <CallDeviceControls {...companion} />
    </section>
    <section class="settings-group">
      <h3 class="section-heading">语音识别</h3>
      <label class="live-switch"><span>启用语音识别</span><input type="checkbox" checked={settings.asr_enabled !== false}
        disabled={saving} onChange={e => void save({asr_enabled: e.currentTarget.checked})} /></label>
      <label class="live-switch"><span>桌面端提前准备语音识别</span><input type="checkbox" checked={settings.asr_preload !== false}
        disabled={saving || settings.asr_enabled === false} onChange={e => void save({asr_preload: e.currentTarget.checked})} /></label>
      <p class="bgm-caption">进入聊天后，内存充足时提前加载本地模型。不会打开麦克风，未使用时约两分钟后释放。</p>
      <label class="live-switch"><span>按住说话时，松手后发送</span><input type="checkbox" checked={!!settings.asr_auto_send}
        disabled={saving || settings.asr_enabled === false} onChange={e => void save({asr_auto_send: e.currentTarget.checked})} /></label>
      {companion.asrMissing && <details class="device-setup"><summary>安装本地语音识别组件</summary>
        <p>在酒馆目录运行以下命令，安装后重新启动酒馆。</p>
        <code>{".\\.venv\\Scripts\\python.exe tools/setup_tavern.py --install-asr"}</code>
      </details>}
    </section>
    <LiveVoiceSettingsSection config={config} updateCfg={updateCfg} flashStatus={flashStatus} />
  </>;
}

export function VisionSettingsTab({companion, onOpenModel}: {companion: LiveCompanionProps; onOpenModel: () => void}) {
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");
  const groups = companion.providers.filter(provider => provider.enabled !== false).map(provider => ({
    provider, models: (provider.models || []).filter(model => model.enabled !== false && modelCanSee(provider, model.id)),
  })).filter(group => group.models.length);
  const prefs = companion.settings;
  const selected = prefs?.vision_provider_id && prefs?.vision_model_id
    ? JSON.stringify([prefs.vision_provider_id, prefs.vision_model_id]) : "";
  const available = groups.some(({provider, models}) => provider.id === prefs?.vision_provider_id &&
    models.some(model => model.id === prefs?.vision_model_id));
  async function choose(value: string) {
    const [providerId, modelId] = value ? JSON.parse(value) as [string, string] : ["", ""];
    setSaving(true); setError("");
    try { await companion.updateVision({vision_provider_id: providerId, vision_model_id: modelId}); }
    catch (err) { setError(uiError("视觉辅助模型未能保存，请重试。", err)); }
    finally { setSaving(false); }
  }
  return <>
    <section class="settings-group">
      <h3 class="section-heading">画面来源</h3>
      <VisionDeviceControls {...companion} />
    </section>
    <section class="settings-group">
      <h3 class="section-heading">画面理解</h3>
      <p class="bgm-caption">{companion.visionModel ? "当前使用" + companion.visionModel : "对话模型无法看图时，可用视觉辅助模型将画面转成文字。"}</p>
      <label class="field-label"><span><TermTip id="vision_helper" /></span>
        <select value={selected} disabled={saving || (!groups.length && !selected)} onChange={e => void choose(e.currentTarget.value)}>
          <option value="">{groups.length ? "不使用辅助模型" : "暂无可用的视觉模型"}</option>
          {selected && !available && <option value={selected}>{prefs?.vision_model_id}（不可用）</option>}
          {groups.map(({provider, models}) => <optgroup key={provider.id} label={provider.name || provider.id}>
            {models.map(model => <option key={model.id} value={JSON.stringify([provider.id, model.id])}>{model.name || model.id}</option>)}
          </optgroup>)}
        </select>
      </label>
      <button type="button" class="device-settings-link" onClick={onOpenModel}>管理模型服务</button>
      {error && <p class="bgm-error" role="alert">{error}</p>}
    </section>
  </>;
}
