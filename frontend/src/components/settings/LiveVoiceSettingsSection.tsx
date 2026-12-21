import { useEffect, useState } from "preact/hooks";
import type { LiveVoiceSettings } from "../../types";
import { uiError } from "../../utils/uiError";
import type { SettingsTabContextProps } from "./SettingsShared";
import { TermTip } from "../TermTip";

const sliders = [
  {key: "vad_silence_ms", label: "停顿多久后发送", fallback: 900, min: 300, max: 2000, step: 50, unit: "毫秒"},
  {key: "barge_in_min_ms", label: "外放时持续说多久才打断", fallback: 350, min: 350, max: 1200, step: 50, unit: "毫秒"},
  {key: "proactive_interval_min", engine: "legacy", label: "空闲多久后主动搭话", fallback: 5, min: 1, max: 30, step: 1, unit: "分钟"},
  {key: "proactive_max_unanswered", engine: "legacy", label: "未回复时最多搭话", fallback: 2, min: 1, max: 5, step: 1, unit: "次"},
  {key: "proactive_daily_limit", engine: "v2", label: "每天最多提醒", fallback: 2, min: 1, max: 2, step: 1, unit: "次"},
] as const;

export function LiveVoiceSettingsSection({config, updateCfg, flashStatus}: SettingsTabContextProps) {
  const persisted = config.live_voice_settings;
  const [settings, setSettings] = useState<Partial<LiveVoiceSettings>>(persisted || {});
  useEffect(() => setSettings(persisted || {}), [persisted]);
  function save(patch: Partial<LiveVoiceSettings>) {
    setSettings(prev => ({...prev, ...patch}));
    void updateCfg({live_voice_settings: patch}).catch(err => {
      setSettings(persisted || {});
      flashStatus(uiError("通话设置未能保存，请重试。", err));
    });
  }
  const mode = settings.barge_in_enabled === false ? "off" : settings.barge_in_mode || "speaker_safe";
  const engine = config.memory_settings?.engine_version ?? "v2";
  return <section class="settings-group" aria-label="自由通话与主动搭话">
    <h3 class="section-heading"><TermTip id="live_voice_call" />与主动搭话</h3>
    <label class="field-label"><span><TermTip id="barge_in_mode" /></span>
      <select value={mode} onChange={e => {
        const next = e.currentTarget.value as LiveVoiceSettings["barge_in_mode"];
        save({barge_in_enabled: next !== "off", barge_in_mode: next});
      }}>
        <option value="speaker_safe">外放保护</option><option value="headset">耳机模式</option><option value="off">仅手动打断</option>
      </select>
    </label>
    <label class="live-switch"><span>{engine === "v2" ? "挂念到期时主动提醒" : "空闲时主动搭话"}</span><input type="checkbox" checked={settings.proactive_enabled || false}
      onChange={e => save({proactive_enabled: e.currentTarget.checked})} /></label>
    <div class="form-grid">{sliders.map(spec => {
      if (spec.key === "barge_in_min_ms" && mode !== "speaker_safe") return null;
      if (spec.key.startsWith("proactive_") && !settings.proactive_enabled) return null;
      if ("engine" in spec && spec.engine !== engine) return null;
      const value = settings[spec.key] ?? spec.fallback;
      return <label class="field-label reading-slider" key={spec.key}>
        <span>{spec.label}<output>{value} {spec.unit}</output></span>
        <input type="range" min={spec.min} max={spec.max} step={spec.step} value={value}
          aria-label={spec.label} aria-valuetext={value + spec.unit}
          onInput={e => { const n = Number(e.currentTarget.value); setSettings(prev => ({...prev, [spec.key]: n})); }}
          onChange={e => save({[spec.key]: Number(e.currentTarget.value)})} />
      </label>;
    })}</div>
  </section>;
}
