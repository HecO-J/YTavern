import { TermTip } from "../TermTip";
import { UiIcon } from "../UiIcon";
import { openDiagnostics, uiError } from "../../utils/uiError";
import { useState } from "preact/hooks";
import type { EmotionRecipeItem, HealthInfo, VoiceChoice } from "../../types";
import { useDebouncedSettings } from "../../hooks/useDebouncedSave";
import { useVoiceAudition } from "../../hooks/useVoiceAudition";
import { api } from "../../services/api";
import { activeCharacterSignal, captureCharacterContext, characterEmotionsSignal, configSignal,
  healthSignal, recipeErrorSignal, switchingVoiceEngine } from "../../state/appStore";
import { AppleSelect } from "../AppleSelect";
import type { SettingsTabContextProps } from "./SettingsShared";
import { VoiceAbAuditionCard } from "./VoiceAbAuditionCard";

export interface SoundboardClipItem {
  id: string;
  cue: string;
  label: string;
  audio_url: string;
  duration_ms: number;
}

const engineNames = { auto: "自动选择", none: "关闭（纯文字）", cosyvoice3: "CosyVoice 3", gsv: "GPT-SoVITS" } as const;
const engineChoices: VoiceChoice[] = ["auto", "none", "cosyvoice3", "gsv"];

interface VoiceTabProps extends SettingsTabContextProps {
  open?: boolean;
  emotions: EmotionRecipeItem[];
  soundboard: SoundboardClipItem[];
  health: HealthInfo | null;
  setEmotions: (next: EmotionRecipeItem[]) => void;
  saving: boolean;
  setSaving: (next: boolean) => void;
  onPlayAuditionUrl: (url: string) => void;
  onStopAudition: () => void;
  onPrepareAudition: () => void;
  onPlayAuditionSequence?: (items: Array<{ url: string; emotion?: string; pause_after_ms?: number }>) => void;
}

export function VoiceTab(props: VoiceTabProps) {
  const currentPack = captureCharacterContext();
  const { config, emotions, soundboard, health, setEmotions, updateCfg, flashStatus, onPlayAuditionUrl, onPlayAuditionSequence } = props;
  const [vs, patchVs] = useDebouncedSettings(config.voice_settings, patch =>
    updateCfg({voice_settings: patch}).catch(err => {
      if (currentPack()) flashStatus(uiError("语音设置保存失败，请重试。", err));
    }), 260);
  const [auditionText, setAuditionText] = useState(activeCharacterSignal.value?.audition_sample_text || "你好，很高兴见到你。");

  const emoOpts = emotions.map((e) => ({ value: e.id, label: e.label, hint: e.id }));
  const engine = health?.tts_ready ? health.tts_engine : "none";
  const isCosyVoice3 = engine === "cosyvoice3";
  const isGsv = engine === "gsv";
  const smoothingMode = vs.smoothing_mode === "manual" ? "manual" : "auto";
  const manualSmoothing = vs.emotion_transition_smoothing ?? 0.35;
  const engineLabel = isCosyVoice3 ? engineNames.cosyvoice3 : isGsv ? engineNames.gsv : engineNames.none;
  const engines = health?.tts_engines;
  const available = { auto: true, none: true, cosyvoice3: engines?.cosyvoice3?.installed, gsv: engines?.gsv?.installed && engines.gsv.weights_available };
  const automatic = vs.tts_engine === "auto";
  const anchorOverride = typeof vs.anchor_alpha_override === "number" && Number.isFinite(vs.anchor_alpha_override)
    ? vs.anchor_alpha_override : null;
  const switching = switchingVoiceEngine.value;
  const audition = useVoiceAudition(props, engine, props.open ?? true);
  const { saving, setSaving } = props;
  const recipeError = recipeErrorSignal.value;

  const saveRecipe = async (emotion?: EmotionRecipeItem) => {
    const id = activeCharacterSignal.peek()?.id;
    if (!id || !currentPack() || saving) return;
    setSaving(true);
    try {
      if (emotion) {
        const { preset } = await api.updateEmotion(emotion.id, {
          anchor_alpha: emotion.anchor_alpha, default_speed: emotion.default_speed,
        }, id);
        if (!currentPack()) return;
        if (preset?.id === emotion.id) {
          characterEmotionsSignal.value = characterEmotionsSignal.peek().map(item => item.id === preset.id ? preset : item);
        }
        flashStatus(`已保存「${emotion.label}」的情绪参数`);
      } else {
        const result = await api.resetEmotionOverride(id);
        if (!currentPack()) return;
        characterEmotionsSignal.value = result.presets;
        recipeErrorSignal.value = result.recipe_error;
        setEmotions(result.presets);
        flashStatus(recipeError ? "已备份原文件并还原默认情绪配方" : "已还原默认情绪配方");
      }
    } catch (err) {
      if (currentPack()) flashStatus(uiError(emotion ? "情绪参数保存失败，请重试。" : "还原情绪配方失败，请重试。", err, "voice"));
    } finally {
      setSaving(false);
    }
  };

  const switchEngine = async (next: VoiceChoice) => {
    if (!currentPack() || switchingVoiceEngine.value !== null) return;
    audition.stop();
    switchingVoiceEngine.value = next;
    try {
      const result = await api.switchVoiceEngine(next);
      if (!currentPack()) return;
      healthSignal.value = result.health;
      if (result.ok && configSignal.value) {
        const cfg = configSignal.value;
        configSignal.value = { ...cfg, voice_settings: { ...cfg.voice_settings, tts_engine: next } };
      }
      flashStatus(result.ok ? `已切换至${engineNames[next]}` : uiError("语音切换失败，请检查引擎。", result.error || result.health.tts_error, "voice"));
    } catch (err) {
      if (currentPack()) flashStatus(uiError("语音切换失败，请重试。", err));
    } finally {
      if (currentPack()) switchingVoiceEngine.value = null;
    }
  };

  return (
    <>
      <section class="settings-group">
        <h3 class="section-heading" id="voice-engine-heading">语音引擎</h3>
        <div class="voice-engine-options" role="group" aria-labelledby="voice-engine-heading" aria-busy={switching !== null || !!health?.tts_loading}>
          {engineChoices.map((id) => {
            const active = (automatic ? id === "auto" : id === engine) && !!health && !health.tts_loading;
            const state = switching === id ? "切换中…" : health?.tts_loading && health.tts_requested_engine === id ? "加载中…"
              : active ? (id === "none" || id === "auto" ? "已选" : "运行中") : !health ? "检测中" : id === "none" || id === "auto" ? "可选" : available[id] ? "已就绪"
              : id === "gsv" && engines?.gsv?.installed ? "缺少权重"
              : id === "gsv" && engines?.gsv?.weights_available ? "待关联" : "未安装";
            return (
              <button key={id} type="button" aria-pressed={active}
                disabled={!health || switching !== null || !!health.tts_loading || !available[id] || (active && vs.tts_engine === id && !health.tts_error)}
                onClick={() => void switchEngine(id)}>
                {engineNames[id]} <span class={`pill-badge ${active ? "is-ok" : ""}`}>{state}</span>
              </button>
            );
          })}
        </div>
        {health?.tts_loading && !switching && <p class="voice-engine-hint" role="status">正在加载语音，已可以用文字聊天。</p>}
        {automatic && health && !health.tts_loading && !health.tts_error && <p class="voice-engine-hint" role="status">
          {health.tts_ready ? `根据启动时的显存和已安装的音色，当前使用 ${engineLabel}。`
            : "当前使用纯文字。自动选择会检查启动时的可用显存、语音引擎和角色音色。"}
        </p>}
        {engines && !available.cosyvoice3 && <p class="voice-engine-hint">安装 CosyVoice 3 可运行 <code>python tools/setup_tavern.py --install-cosyvoice3</code>。</p>}
        {engines && !available.gsv && <p class="voice-engine-hint">{engines.gsv.installed ? "请安装当前角色的 GPT-SoVITS 音色。"
          : <>{engines.gsv.weights_available ? "已找到当前角色的 GPT-SoVITS 权重。关联引擎" : "关联 GPT-SoVITS"}可运行 <code>python tools/setup_tavern.py --gsv-root "整合包目录"</code>。</>}</p>}
        {health?.tts_error && <p class="voice-engine-hint" role="status">语音启动失败，请检查音色和引擎。<button onClick={openDiagnostics}>查看日志</button></p>}
      </section>
      <section class="settings-group">
        <h3 class="section-heading">朗读偏好</h3>
        <p class="voice-engine-hint">
          {!health?.tts_ready && <span>当前无法合成新语音，已有语音仍可重听。下方偏好在引擎就绪后生效。</span>}
          {vs.auto_play_adaptive ? (vs.auto_play ? (health?.tts_ready ? "已按设备开启自动朗读。" : "已保留自动朗读偏好。") : "为减少等待，已按设备改为手动朗读。")
            : <button type="button" onClick={() => patchVs({auto_play_adaptive: true}, true)}>恢复设备推荐的朗读方式</button>}
        </p>
        <div style="display:flex;gap:14px;flex-wrap:wrap;font-size:13px;">
          <label style="display:flex;align-items:center;gap:6px;">
            <input type="checkbox" checked={vs.auto_play} onChange={(e) => patchVs({ auto_play: e.currentTarget.checked, auto_play_adaptive: false }, true)} />
            自动朗读
          </label>
          <label style="display:flex;align-items:center;gap:6px;">
            <input type="checkbox" checked={vs.strip_stage_actions} onChange={(e) => patchVs({ strip_stage_actions: e.currentTarget.checked }, true)} />
            跳过动作描写
          </label>
          <label style="display:flex;align-items:center;gap:6px;">
            <input type="checkbox" checked={vs.allow_soundboard} onChange={(e) => patchVs({ allow_soundboard: e.currentTarget.checked }, true)} />
            播放原声音效
          </label>
          {isCosyVoice3 && (
            <>
              <label style="display:flex;align-items:center;gap:6px;">
                <input
                  type="checkbox"
                  checked={vs.cosyvoice_lora_enabled !== false}
                  onChange={(e) => patchVs({ cosyvoice_lora_enabled: e.currentTarget.checked }, true)}
                />
                使用<TermTip id="voice_lora" />
                <span class={`pill-badge ${health?.tts_lora_available ? "is-ok" : "is-blue"}`}>
                  {health?.tts_lora_available ? "音色已安装" : "缺少音色"}
                </span>
              </label>
              <label style="display:flex;align-items:center;gap:6px;">
                <input
                  type="checkbox"
                  checked={vs.cosyvoice_paralinguistic_enabled !== false}
                  onChange={(e) => patchVs({ cosyvoice_paralinguistic_enabled: e.currentTarget.checked }, true)}
                />
                <TermTip id="voice_paralinguistic" />
              </label>
              <label style="display:flex;align-items:center;gap:6px;">
                <input
                  type="checkbox"
                  checked={vs.cosyvoice_instruct_enabled !== false}
                  onChange={(e) => patchVs({ cosyvoice_instruct_enabled: e.currentTarget.checked }, true)}
                />
                <TermTip id="voice_instruct_emotions" />
              </label>
            </>
          )}
          <label style="display:flex;align-items:center;gap:6px;">
            <input
              type="checkbox"
              checked={isCosyVoice3 ? Boolean(vs.cosyvoice_breath_enabled) : vs.natural_breath_enabled !== false}
              onChange={(e) =>
                patchVs(
                  isCosyVoice3
                    ? { cosyvoice_breath_enabled: e.currentTarget.checked }
                    : { natural_breath_enabled: e.currentTarget.checked },
                  true
                )
              }
            />
            <TermTip
              id="voice_breath"
              text={isCosyVoice3 ? "CosyVoice 3 自带自然换气；开启后会在部分句首额外加入轻吸气声。" : "在部分句子开头加入轻微吸气声，使朗读停顿更接近真人说话。"}
            />
          </label>
        </div>

        <div class="form-grid">
          <label class="field-label">
            <span>
              朗读速度 ({(vs.speed_multiplier ?? 1.0).toFixed(2)}x{isCosyVoice3 ? "，1 倍为原速，调速保音质不变调" : ""})
            </span>
            <input
              type="range"
              min="0.82"
              max="1.18"
              step="0.02"
              value={vs.speed_multiplier ?? 1.0}
              onInput={(e) => patchVs({ speed_multiplier: Number(e.currentTarget.value) })}
            />
          </label>
        </div>
      </section>

      {soundboard.length > 0 && (
        <section class="settings-group">
          <h3 class="section-heading">原声试听</h3>
          <div class="voice-actions">
            {soundboard.map((s) => (
              <button
                key={s.id}
                type="button"
                title={`[sfx:${s.cue}]`}
                disabled={switching !== null}
                onClick={() => audition.play("clip:" + s.id, () => {
                  onPlayAuditionUrl(s.audio_url);
                  flashStatus(`正在播放「${s.label}」`);
                })}
              >
                <UiIcon name={audition.key === "clip:" + s.id ? "pause" : "play"} />
                <span>{audition.label("clip:" + s.id, s.label)}</span>
              </button>
            ))}
          </div>
        </section>
      )}

      {recipeError && (
        <div class="voice-recovery" role="status">
          {recipeError === "override"
            ? "自定义情绪配方无法读取，原文件已保留。当前使用默认配方。"
            : "角色包的情绪配方无法读取。仍可用文字聊天，请检查角色包。"}
          {recipeError === "override" && (
            <button type="button" disabled={saving || switching !== null} onClick={() => void saveRecipe()}>
              备份并还原默认配方
            </button>
          )}
        </div>
      )}

      <details class="settings-group advanced-details">
        <summary class="advanced-summary">
          <span>高级设置（提速优化与音色试听）</span>
          <span class="panel-note">平时无需修改</span>
        </summary>
        <div class="advanced-body">
          <fieldset style="border:none;margin:0;padding:0;display:flex;gap:14px;flex-wrap:wrap;align-items:center;font-size:13px;">
            <legend style="font-size:12px;color:var(--text-muted);font-weight:600;margin-bottom:6px;">速度与节奏优化</legend>
            {isCosyVoice3 && (
              <>
                <label style="display:flex;align-items:center;gap:6px;">
                  <input
                    type="checkbox"
                    checked={vs.cosyvoice_fast_first_clause !== false}
                    onChange={(e) => patchVs({ cosyvoice_fast_first_clause: e.currentTarget.checked }, true)}
                  />
                  <TermTip id="voice_fast_first_clause" />
                </label>
                <label style="display:flex;align-items:center;gap:6px;">
                  <input
                    type="checkbox"
                    checked={vs.cosyvoice_compact_pauses !== false}
                    onChange={(e) => patchVs({ cosyvoice_compact_pauses: e.currentTarget.checked }, true)}
                  />
                  <TermTip id="voice_compact_pauses" />
                </label>
                <label style="display:flex;align-items:center;gap:6px;">
                  <input
                    type="checkbox"
                    checked={vs.cosyvoice_hw_accel ?? true}
                    onChange={(e) => patchVs({ cosyvoice_hw_accel: e.currentTarget.checked }, true)}
                  />
                  <TermTip id="voice_hw_accel" />
                </label>
                <label style="display:flex;align-items:center;gap:6px;">
                  <input
                    type="checkbox"
                    checked={Boolean(vs.cosyvoice_stream_first_sentence)}
                    onChange={(e) => patchVs({ cosyvoice_stream_first_sentence: e.currentTarget.checked }, true)}
                  />
                  <TermTip id="voice_stream_first" />
                </label>
              </>
            )}
            <label style="display:flex;align-items:center;gap:6px;">
              <input
                type="checkbox"
                checked={vs.tts_yield_stage_gpu ?? true}
                onChange={(e) => patchVs({ tts_yield_stage_gpu: e.currentTarget.checked }, true)}
              />
              <TermTip id="voice_yield_gpu" />
            </label>
          </fieldset>

          {!isCosyVoice3 && (
            <div class="form-grid">
              <div class="field-label">
                <span>情绪过渡</span>
                <AppleSelect
                  ariaLabel="情绪过渡"
                  value={smoothingMode}
                  options={[
                    { value: "auto", label: "自动", hint: "跟随前后句的语气" },
                    { value: "manual", label: "手动", hint: "每句话使用相同强度" },
                  ]}
                  onChange={(val) => patchVs({ smoothing_mode: val === "manual" ? "manual" : "auto" }, true)}
                />
              </div>
              <label class="field-label">
                <span>
                  过渡强度 ({Math.round(manualSmoothing * 100)}%)
                  {smoothingMode === "auto" ? "（自动）" : ""}
                </span>
                <input
                  type="range"
                  min="0"
                  max="0.80"
                  step="0.05"
                  disabled={smoothingMode === "auto"}
                  value={manualSmoothing}
                  onInput={(e) => patchVs({ emotion_transition_smoothing: Number(e.currentTarget.value) })}
                />
              </label>
              <div class="field-label">
                <label class="voice-timbre">
                  <input
                    type="checkbox"
                    title="启用全局覆盖"
                    aria-label="统一原声音色占比"
                    checked={anchorOverride !== null}
                    onChange={(e) => patchVs({ anchor_alpha_override: e.currentTarget.checked ? 0.5 : null }, true)}
                  />
                  统一原声音色占比
                  <span>{anchorOverride === null ? "跟随配方" : anchorOverride.toFixed(2)}</span>
                </label>
                <input
                  type="range"
                  aria-label="统一原声音色占比"
                  min="0"
                  max="1"
                  step="0.05"
                  disabled={anchorOverride === null}
                  value={anchorOverride ?? 0.5}
                  onInput={(e) => patchVs({ anchor_alpha_override: Number(e.currentTarget.value) })}
                />
              </div>
            </div>
          )}

          {isGsv && emotions.length > 0 && (
            <VoiceAbAuditionCard
              audition={audition}
              disabled={switching !== null}
              emoOpts={emoOpts}
              smoothingMode={smoothingMode}
              manualSmoothing={manualSmoothing}
              flashStatus={flashStatus}
              onPlayAuditionUrl={onPlayAuditionUrl}
              onPlayAuditionSequence={onPlayAuditionSequence}
            />
          )}

          <section class="voice-recipes" aria-label="情绪音色">
            <div class="setting-row-between">
              <h3 class="section-heading">情绪音色 ({emotions.length})</h3>
              {!isCosyVoice3 && !recipeError && (
                <button type="button" disabled={saving || switching !== null} onClick={() => void saveRecipe()}>
                  还原默认配方
                </button>
              )}
            </div>
            <label class="field-label">
              <span>单句试听台词</span>
              <textarea rows={2} value={auditionText} onInput={(e) => setAuditionText(e.currentTarget.value)} />
            </label>
            <div aria-busy={saving}>
              {emotions.map((emo) => {
                const key = "recipe:" + emo.id;
                return (
                  <div key={emo.id} class="voice-recipe">
                    <div class="setting-row-between">
                      <div class="voice-recipe-name">
                        <strong>{emo.label}</strong>
                        {isCosyVoice3 && emo.instruct_text && <span class="pill-badge is-blue">指令情绪</span>}
                        <span class="mono" title={emo.id}>{emo.id}</span>
                      </div>
                      <div class="voice-actions">
                        <button
                          type="button"
                          class="soft-btn"
                          disabled={!health?.tts_ready || switching !== null ||
                            (audition.key !== key && !auditionText.trim())}
                          onClick={() => void audition.generate(key, `正在合成「${emo.label}」试听…`, (id, signal) =>
                            api.auditionEmotion({
                              emotion_id: emo.id, text: auditionText,
                              ...(!isCosyVoice3 && { anchor_alpha: emo.anchor_alpha, speed: emo.default_speed }),
                            }, id, signal), result => {
                              onPlayAuditionUrl(result.audio_url);
                              flashStatus(`正在试听「${emo.label}」 · ${(result.duration_ms / 1000).toFixed(2)} 秒`);
                            })}
                        >
                          {audition.label(key, "试听")}
                        </button>
                        {!isCosyVoice3 && (
                          <button type="button" class="primary-btn" disabled={!!recipeError || saving || switching !== null}
                            onClick={() => void saveRecipe(emo)}>保存</button>
                        )}
                      </div>
                    </div>
                    {isCosyVoice3 && emo.description && <p class="panel-note">{emo.description}</p>}
                    {!isCosyVoice3 && (
                      <div class="form-grid">
                        <label class="field-label">
                          <span>原声音色占比 ({emo.anchor_alpha.toFixed(2)})</span>
                          <input type="range" min="0" max="1" step="0.05" value={emo.anchor_alpha} disabled={saving || !!recipeError}
                            onInput={(e) => setEmotions(emotions.map((x) =>
                              x.id === emo.id ? { ...x, anchor_alpha: Number(e.currentTarget.value) } : x))} />
                        </label>
                        <label class="field-label">
                          <span>语速 ({emo.default_speed.toFixed(2)}x)</span>
                          <input type="range" min="0.75" max="1.25" step="0.02" value={emo.default_speed} disabled={saving || !!recipeError}
                            onInput={(e) => setEmotions(emotions.map((x) =>
                              x.id === emo.id ? { ...x, default_speed: Number(e.currentTarget.value) } : x))} />
                        </label>
                      </div>
                    )}
                  </div>
                );
              })}
            </div>
          </section>

          {health && (
            <div class="mono" style="font-size:12px;color:var(--text-muted);padding-top:8px;border-top:1px solid var(--border-hairline);">
              服务状态：{engineLabel}，朗读{health.tts_ready ? "已就绪" : "未就绪"}。
              {health.cuda_available ? ` 显存可用 ${health.vram_free_mb} / ${health.vram_total_mb} MiB` : " 使用 CPU"}
            </div>
          )}
        </div>
      </details>
    </>
  );
}
