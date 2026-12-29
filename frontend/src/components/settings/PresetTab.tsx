import { useRef } from "preact/hooks";
import { uiError } from "../../utils/uiError";
import { conversationTarget } from "../../utils/modelSetup";
import type { PresetDetail, PresetSummary, ProviderModelItem, SessionInfo } from "../../types";
import { api } from "../../services/api";
import { characterAssetUrl } from "../../services/apiAssets";
import { activeCharacterSignal, captureCharacterContext } from "../../state/appStore";
import { AppleSelect } from "../AppleSelect";
import { TermTip } from "../TermTip";
import { presetRevision } from "../context/useContextPreview";
import { ConfirmDeleteButton, type SettingsTabContextProps } from "./SettingsShared";

// Translate only the original marker labels, leaving saved preset data intact.
const markerLabels = new Map([
  ["常驻世界书（静态前端）", "常驻世界设定"],
  ["角色卡设定（{{char}}）", "角色档案（{{char}}）"],
  ["按需触发世界书 & 相关记忆", "按需触发的世界设定与相关记忆"],
]);

function parameterHint(protocol?: string, model?: ProviderModelItem, dialect?: string) {
  if (!protocol) return "尚未选择可用模型，连接后可查看当前协议使用的参数。";
  const caps = model?.capabilities;
  const mode = model?.thinking_mode ?? "auto";
  const required = caps?.thinking === "required";
  const unsupported = caps?.thinking === "unsupported";
  const effort = model?.reasoning_effort?.trim().toLowerCase();
  const efforts = caps?.supported_efforts ?? model?.supported_efforts;
  const useEffort = !!effort && effort !== "none" && (!efforts || efforts.includes(effort));
  const thinking = required || (!unsupported && (mode === "native_on" || (mode === "auto" && useEffort)));
  const reasoning = required ? "当前模型强制思考，无法关闭。"
    : unsupported ? "当前模型不支持原生思考。"
    : thinking ? "已开启原生思考。"
    : mode === "auto" && effort !== "none" ? "自动推理模式下，是否思考及采样限制由模型和服务端配置决定。"
    : "未启用原生思考。";
  const ignored = new Set(caps?.ignored_parameters);
  const forced = {...caps?.forced_parameters};
  const samplingKeys = ["temperature","top_p","frequency_penalty","presence_penalty"];
  const modelId = model?.id ?? "";
  const kimi = dialect === "kimi" || /(?:^|\/)kimi-/i.test(modelId);
  const fixedKimiSampling = kimi && samplingKeys.every(key => ignored.has(key) || Object.hasOwn(forced, key));
  let description: string;
  let known = true;
  switch (protocol) {
    case "openai_compat":
      description = "OpenAI 兼容协议按模型能力发送最长回复和采样参数。";
      if (thinking && (dialect === "openai" || /(?:^|\/)gpt-5(?:[.-]|$)/i.test(modelId))) {
        for (const key of samplingKeys) ignored.add(key);
        ignored.add("stop");
      } else if (thinking && dialect === "deepseek") {
        ignored.add("temperature").add("presence_penalty").add("frequency_penalty");
      } else if (thinking && dialect === "xai") {
        ignored.add("presence_penalty").add("frequency_penalty").add("stop");
      } else if (dialect === "kimi" && thinking && caps?.thinking_control === "thinking_toggle") {
        for (const key of samplingKeys) ignored.add(key);
      }
      break;
    case "openai_responses":
      description = "OpenAI Responses 使用 max_output_tokens 控制最长回复。";
      ignored.add("frequency_penalty").add("presence_penalty").add("stop");
      if (thinking) ignored.add("temperature").add("top_p");
      break;
    case "anthropic":
      description = "Anthropic 使用 max_tokens 控制最长回复。";
      ignored.add("frequency_penalty").add("presence_penalty").add("top_p");
      if (thinking) {
        forced.temperature = 1;
      } else description += "不思考时 temperature 与 top_p 互斥，默认保留 temperature，移除 top_p。";
      break;
    case "gemini":
      description = "Gemini 通过 generationConfig 发送最长回复和支持的采样参数。";
      break;
    default:
      known = false;
      description = "自定义协议的发送参数以服务端适配和模型能力为准。";
  }
  if (fixedKimiSampling) {
    description += "当前 Kimi 模型的采样与惩罚参数由厂商锁定。";
  }
  const fixed = Object.entries(forced).filter(([key]) => !ignored.has(key));
  const sampling = samplingKeys
    .filter(key => !ignored.has(key) && !Object.hasOwn(forced,key));
  return description + reasoning
    + (known && sampling.length ? "支持时按设置发送 " + sampling.join("、") + "。" : "")
    + (ignored.size ? "忽略参数 " + [...ignored].join("、") + "。" : "")
    + (fixed.length ? "固定参数 " + fixed.map(([key,value]) => key + " = " + value).join("、") + "。" : "");
}

interface PresetTabProps extends Pick<SettingsTabContextProps, "config" | "updateCfg" | "flashStatus"> {
  session: SessionInfo | null;
  presets: PresetSummary[];
  activePreset: PresetDetail | null;
  setPresets: (next: PresetSummary[]) => void;
  setActivePreset: (next: PresetDetail | null) => void;
  beginPresetChoice: () => () => boolean;
  capturePresetChoice: () => () => boolean;
  activatePreset: (detail: PresetDetail, current: () => boolean) => Promise<void>;
}

export function PresetTab(props: PresetTabProps) {
  const { config, updateCfg, session, presets, activePreset, setPresets, setActivePreset, beginPresetChoice, capturePresetChoice, activatePreset, flashStatus } = props;
  const current = captureCharacterContext(session?.id ?? null);
  const characterId = activeCharacterSignal.value?.id || config.active_character_id;
  const listRevision = useRef(0);
  const activeSummary = presets.find((p) => p.id === activePreset?.id);

  async function refreshPresets() {
    const revision = ++listRevision.current;
    const {presets} = await api.listPresets(undefined, characterId);
    if (current() && listRevision.current === revision) setPresets(presets);
    return presets;
  }

  const moveOrder = (idx: number, delta: -1 | 1) => {
    if (!activePreset) return;
    const list = [...(activePreset.prompt_order?.[0]?.order || [])];
    const target = idx + delta;
    if (target < 0 || target >= list.length) return;
    [list[idx], list[target]] = [list[target], list[idx]];
    setActivePreset({ ...activePreset, prompt_order: [{ character_id: 100001, order: list }] });
  };

  const slotOrder = activePreset?.prompt_order?.[0]?.order || [];
  const hasCacheWarnings = Boolean(activePreset?.cache_lint_warnings?.length);
  const {provider, modelId, unavailable} = conversationTarget(config, session);
  const model = provider?.models?.find(model => model.id === modelId);
  const protocol = unavailable ? undefined : provider?.protocol;
  const retained = ["seed", "top_k", "min_p", "top_a", "repetition_penalty"]
    .filter(key => Object.hasOwn(activePreset?.raw_st_extras ?? {}, key));

  type Rule = NonNullable<PresetDetail["regex_rules"]>[number];
  function editRule(index: number, update: Partial<Rule>) {
    if (!activePreset?.regex_rules) return;
    const rules = activePreset.regex_rules.slice();
    rules[index] = {...rules[index], ...update};
    setActivePreset({...activePreset, regex_rules:rules});
  }

  async function saveCurrentPreset() {
    if (!activePreset) return;
    const latest = capturePresetChoice();
    try {
      const saved = await api.savePreset(activePreset.id, activePreset, characterId);
      presetRevision.value++;
      if (!current()) return;
      if (latest()) { setActivePreset(saved); flashStatus("预设已保存"); }
      await refreshPresets();
    } catch (err) {
      if (latest()) flashStatus(uiError("保存预设失败，请重试。", err));
    }
  }

  return (
    <>
    <section class="settings-group">
      <div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:8px;">
        <h3 class="section-heading"><TermTip id="preset" /></h3>
        <div style="display:flex;gap:6px;flex-wrap:wrap;align-items:center;">
          <label class="file-btn">
            导入酒馆预设
            <input
              type="file"
              accept=".json"
              class="visually-hidden"
              onChange={async (e) => {
                const input = e.currentTarget;
                const file = input.files?.[0];
                if (!file) return;
                const latest = beginPresetChoice();
                try {
                  const imported = await api.importStPresetFile(file, characterId);
                  presetRevision.value++;
                  if (!current()) return;
                  await Promise.all([refreshPresets(), activatePreset(imported, latest)]);
                  if (latest()) flashStatus(`已导入「${imported.name}」`);
                } catch (err) {
                  if (latest()) flashStatus(uiError("导入失败，请重试。", err));
                } finally {
                  input.value = "";
                }
              }}
            />
          </label>
          {activePreset && (
            <a
              class="btn-like"
              href={characterAssetUrl(`/api/presets/${encodeURIComponent(activePreset.id)}/export_st`, characterId)}
              download={`${activePreset.id}_preset.json`}
            >
              导出预设
            </a>
          )}
          {activePreset && activeSummary?.has_override && activeSummary?.has_base && (
            <button
              type="button"
              onClick={async () => {
                const latest = capturePresetChoice();
                try {
                  const reset = await api.resetPresetOverride(activePreset.id, characterId);
                  presetRevision.value++;
                  if (!current()) return;
                  if (latest()) { setActivePreset(reset); flashStatus("已恢复默认预设"); }
                  await refreshPresets();
                } catch (err) {
                  if (latest()) flashStatus(uiError("恢复默认预设失败，请重试。", err));
                }
              }}
            >
              还原默认
            </button>
          )}
          {activePreset && !activeSummary?.has_base && presets.length > 1 && (
            <ConfirmDeleteButton targetId={activePreset.id}
              onConfirm={async () => {
                const latest = beginPresetChoice();
                try {
                  await api.deletePreset(activePreset.id, characterId);
                  presetRevision.value++;
                  if (!current()) return;
                  const list = await refreshPresets();
                  if (!latest()) return;
                  const fallbackId = list[0]?.id;
                  if (!fallbackId) { setActivePreset(null); return; }
                  const detail = await api.getPreset(fallbackId, undefined, characterId);
                  await activatePreset(detail, latest);
                  if (latest()) flashStatus("已删除自定义预设");
                } catch (err) {
                  if (latest()) flashStatus(uiError("删除预设失败，请重试。", err));
                }
              }}
            />
          )}
        </div>
      </div>

      <label class="field-label">
        <span>当前启用预设</span>
        <AppleSelect
          ariaLabel="当前启用预设"
          value={activePreset?.id || config.active_preset_id}
          options={presets.map((p) => ({ value: p.id, label: p.name, hint: `${p.prompt_count} 槽位${p.has_override ? " · 已自定义" : ""}` }))}
          onChange={async (pid) => {
            const latest = beginPresetChoice();
            try {
              const detail = await api.getPreset(pid, undefined, characterId);
              await activatePreset(detail, latest);
              if (latest()) flashStatus(`已切换至「${detail.name}」`);
            } catch (err) {
              if (latest()) flashStatus(uiError("切换预设失败，请重试。", err));
            }
          }}
        />
      </label>

      {activePreset && (
        <>
          {activePreset.cache_lint_warnings && activePreset.cache_lint_warnings.length > 0 && (
            <div class="badge-warn">
              {activePreset.cache_lint_warnings.map((w, i) => (
                <div key={i}>⚠ {w}</div>
              ))}
              <button
                type="button"
                style="margin-top:6px;"
                onClick={async () => {
                  const latest = capturePresetChoice();
                  try {
                    const opt = await api.autoOptimizePresetCache(activePreset.id, characterId);
                    presetRevision.value++;
                    if (!latest()) return;
                    setActivePreset(opt);
                    flashStatus("已重排至缓存友好顺序");
                  } catch (err) {
                    if (latest()) flashStatus(uiError("整理预设顺序失败，请重试。", err));
                  }
                }}
              >
                整理顺序
              </button>
            </div>
          )}

          <div class="form-grid">
            <label class="field-label">
              <span><TermTip id="temperature" /></span>
              <input
                type="number"
                step="0.05"
                min="0"
                max="2"
                value={activePreset.temperature}
                onInput={(e) => setActivePreset({ ...activePreset, temperature: Number(e.currentTarget.value) })}
              />
            </label>
            <label class="field-label">
              <span><TermTip id="top_p" /></span>
              <input
                type="number"
                step="0.05"
                min="0"
                max="1"
                value={activePreset.top_p}
                onInput={(e) => setActivePreset({ ...activePreset, top_p: Number(e.currentTarget.value) })}
              />
            </label>
            <label class="field-label">
              <span>最长回复（<TermTip id="tokens" />）</span>
              <input
                type="number"
                step="128"
                min="256"
                max="16384"
                value={activePreset.max_tokens}
                onInput={(e) => setActivePreset({ ...activePreset, max_tokens: Number(e.currentTarget.value) })}
              />
            </label>
            <label class="field-label">
              <span>口语字数上限（0 表示不限）</span>
              <input
                type="number"
                step="20"
                min="0"
                max="1200"
                value={activePreset.soft_content_char_limit ?? 340}
                onInput={(e) => setActivePreset({ ...activePreset, soft_content_char_limit: Number(e.currentTarget.value) })}
              />
            </label>
          </div>

          <details class="advanced-details">
            <summary class="advanced-summary">哪些参数会发送给模型？</summary>
            <p class="panel-note">
              {parameterHint(protocol, model, provider?.vendor_dialect || provider?.dialect || provider?.vendor || provider?.template)}
              口语字数上限由本地控制。服务商可能另有限制。
            </p>
            {retained.length > 0 && <p class="panel-note">仅保留供导出，不随预设发送的参数有 {retained.join("、")}。</p>}
          </details>

          <label style="display:flex;align-items:center;gap:6px;font-size:13px;">
            <input
              type="checkbox"
              checked={Boolean(activePreset.squash_system_messages)}
              onChange={(e) => setActivePreset({ ...activePreset, squash_system_messages: e.currentTarget.checked })}
            />
            <TermTip id="squash_system" />
          </label>

          {Array.isArray(activePreset.regex_rules) && activePreset.regex_rules.length > 0 && (
            <details class="advanced-details preset-regex">
              <summary class="advanced-summary"><span>正则替换规则（{activePreset.regex_rules.length}）</span></summary>
              <p class="panel-note">如果回复或朗读提示规则超时，可以先关闭对应规则，保存后重试。</p>
              {activePreset.regex_rules.map((rule, index) => rule && typeof rule === "object" && (
                <div key={index} class="preset-regex-rule">
                  <label>
                    <input type="checkbox" checked={!rule.disabled && rule.enabled !== false}
                      onChange={e => {
                        const enabled = e.currentTarget.checked;
                        editRule(index, {
                          ...("disabled" in rule || !("enabled" in rule) ? {disabled: !enabled} : {}),
                          ...("enabled" in rule ? {enabled} : {}),
                        });
                      }} />
                    {String(rule.name || rule.scriptName || "规则 " + (index + 1))}
                  </label>
                  <label class="field-label">
                    <span>查找</span>
                    <textarea class="mono" rows={2} spellcheck={false} value={rule.pattern || rule.findRegex || ""}
                      onInput={e => {
                        const pattern = e.currentTarget.value;
                        editRule(index, {
                          ...("pattern" in rule || !("findRegex" in rule) ? {pattern} : {}),
                          ...("findRegex" in rule ? {findRegex:pattern} : {}),
                        });
                      }} />
                  </label>
                  <label class="field-label">
                    <span>替换为</span>
                    <textarea rows={2} spellcheck={false} value={rule.replacement ?? rule.replaceString ?? ""}
                      onInput={e => {
                        const replacement = e.currentTarget.value;
                        editRule(index, {
                          ...("replacement" in rule || !("replaceString" in rule) ? {replacement} : {}),
                          ...("replaceString" in rule ? {replaceString:replacement} : {}),
                        });
                      }} />
                  </label>
                </div>
              ))}
            </details>
          )}

          <div style="display:flex;justify-content:flex-end;">
            <button type="button" class="primary-btn" onClick={() => void saveCurrentPreset()}>
              保存预设
            </button>
          </div>
        </>
      )}
    </section>

    {activePreset && slotOrder.length > 0 && (
      <details class="settings-group advanced-details" open={hasCacheWarnings}>
        <summary class="advanced-summary">
          <span><span>高级提示词编排（{slotOrder.length} 个<TermTip id="prompt_slots" />）</span></span>
          <span class="panel-note">平时无需修改</span>
        </summary>
        <div class="advanced-body">
          <p class="panel-note">保存后对当前预设生效。关闭近期对话后，仍发送本轮问题及附件，重抽会重发对应问题。旧对话、摘要和记忆召回不再参与，后台记忆整理暂停。重新打开后可再次使用原记录。</p>
          <p class="panel-note">已启用的人设、角色、示例、世界设定和插件仍会参与。关闭角色档案也会排除卡内世界设定与附加指令。可在「功能 → 预览发送内容」中核对。</p>
          <div style="display:flex;flex-direction:column;gap:8px;">
            {slotOrder.map((ord, idx, arr) => {
              const blk = activePreset.prompts.find((p) => p.identifier === ord.identifier);
              if (!blk) return null;
              return (
                <div
                  key={ord.identifier}
                  style="padding:10px;border:1px solid var(--border-hairline);border-radius:10px;display:flex;flex-direction:column;gap:6px;"
                >
                  <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap;">
                    <label class="preset-slot-name">
                      <input
                        type="checkbox"
                        checked={ord.enabled}
                        onChange={(e) => {
                          const nextOrd = activePreset.prompt_order[0].order.map((x) =>
                            x.identifier === ord.identifier ? { ...x, enabled: e.currentTarget.checked } : x
                          );
                          setActivePreset({ ...activePreset, prompt_order: [{ character_id: 100001, order: nextOrd }] });
                        }}
                      />
                      <span>{blk.marker ? markerLabels.get(blk.name) ?? blk.name : blk.name}</span>
                    </label>
                    <div class="preset-slot-tools">
                      <span class="mono" style="font-size:11.5px;color:var(--text-muted);">
                        {blk.identifier} · {blk.injection_position === 1 ? `depth@${blk.injection_depth}` : "relative"}
                      </span>
                      <button type="button" disabled={idx === 0} title="上移槽位" onClick={() => moveOrder(idx, -1)}>
                        ↑
                      </button>
                      <button type="button" disabled={idx === arr.length - 1} title="下移槽位" onClick={() => moveOrder(idx, 1)}>
                        ↓
                      </button>
                    </div>
                  </div>
                  {!blk.marker && (
                    <textarea
                      rows={2}
                      value={blk.content}
                      onInput={(e) => {
                        const val = e.currentTarget.value;
                        setActivePreset({
                          ...activePreset,
                          prompts: activePreset.prompts.map((p) => (p.identifier === blk.identifier ? { ...p, content: val } : p)),
                        });
                      }}
                    />
                  )}
                </div>
              );
            })}
          </div>
          <div style="display:flex;justify-content:flex-end;">
            <button type="button" class="primary-btn" onClick={() => void saveCurrentPreset()}>
              保存预设
            </button>
          </div>
        </div>
      </details>
    )}

    <details class="settings-group advanced-details">
      <summary class="advanced-summary">
        <span>高级显示选项</span>
        <span class="panel-note">默认隐藏思考过程</span>
      </summary>
      <div class="advanced-body">
        <label style="display:flex;align-items:center;gap:8px;font-size:13px;">
          <input
            type="checkbox"
            checked={Boolean(config.theme_settings.show_thought_inline)}
            onChange={(e) => void updateCfg({
              theme_settings: { show_thought_inline: e.currentTarget.checked },
            }).catch((err) => flashStatus(uiError("保存显示选项失败，请重试。", err)))}
          />
          <span>在消息内显示模型思考过程</span>
        </label>
        <p class="panel-note">
          关闭后，气泡内不显示思考折叠条；有记录的消息仍可在楼层“···”菜单中查看思考记录。
        </p>
        {Boolean(config.theme_settings.show_thought_inline) && (
          <label style="display:flex;align-items:center;gap:8px;font-size:13px;padding-left:22px;">
            <input
              type="checkbox"
              checked={config.theme_settings.auto_collapse_thought}
              onChange={(e) => void updateCfg({
                theme_settings: { auto_collapse_thought: e.currentTarget.checked },
              }).catch((err) => flashStatus(uiError("保存显示选项失败，请重试。", err)))}
            />
            <span>正文开始输出后自动收起思考过程</span>
          </label>
        )}
      </div>
    </details>
    </>
  );
}
