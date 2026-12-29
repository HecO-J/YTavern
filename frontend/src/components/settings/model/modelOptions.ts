import type {
  ProviderItem, ProviderModelChange, ProviderModelItem, ProviderTemplate, ProtocolSpec, ThinkingMode, VendorGroup,
} from "../../../types";
import { resolveModelContextWindow, resolveModelVisionSupport } from "../../../utils/modelSetup.ts";

const groups: [VendorGroup, string][] = [
  ["domestic", "国内主流"], ["global", "海外主流"], ["aggregate_local", "聚合与本地"], ["custom", "自定义网关"],
];

export function templateOptions(templates: ProviderTemplate[]) {
  return groups.flatMap(([key, group]) => templates
    .filter(t => (t.group ?? (t.template === "custom" ? "custom" : "aggregate_local")) === key)
    .map(t => ({group, value: t.template, label: t.name, hint: t.description})));
}

export function serviceOrigin(raw: string) {
  try {
    const url = new URL(raw.trim());
    if (!url.username && !url.password && ["https:", "http:"].includes(url.protocol)) return url.origin;
  } catch { /* Incomplete addresses have no trusted origin. */ }
  return "";
}

// Older template responses don't include the official key console.
const keyConsoles = new Map([
  ["https://api.deepseek.com", "https://platform.deepseek.com/api_keys"],
  ["https://api.openai.com", "https://platform.openai.com/api-keys"],
  ["https://api.anthropic.com", "https://platform.claude.com/keys/api-keys"],
  ["https://generativelanguage.googleapis.com", "https://aistudio.google.com/api-keys"],
  ["https://openrouter.ai", "https://openrouter.ai/settings/keys"],
  ["https://api.siliconflow.cn", "https://cloud.siliconflow.cn/account/ak"],
]);

export function keyConsoleFor(address: string, templates: ProviderTemplate[]) {
  const origin = serviceOrigin(address);
  if (!origin.startsWith("https://")) return;
  const link = templates.find(t => t.group && t.group !== "custom" && t.template !== "custom"
    && serviceOrigin(t.base_url) === origin)?.key_console_url;
  return link && serviceOrigin(link).startsWith("https://") ? link : keyConsoles.get(origin);
}

export type Connection = Pick<ProviderItem, "name" | "base_url" | "protocol" | "vendor_dialect"> & {api_key?: string};

export function endpointChanged(saved: Connection, draft: Connection) {
  return saved.base_url.trim() !== draft.base_url.trim() || saved.protocol !== draft.protocol
    || (saved.vendor_dialect ?? "") !== (draft.vendor_dialect ?? "");
}

export function isConnectionDirty(saved: Connection, draft: Connection) {
  return saved.name.trim() !== draft.name.trim() || endpointChanged(saved, draft)
    || (saved.api_key ?? "").trim() !== (draft.api_key ?? "").trim();
}

const modes: Record<ThinkingMode, string> = {
  auto: "自动", native_on: "开启原生思考", native_off: "关闭思考", tag_fallback: "标签思考",
};
const efforts = new Map([
  ["none", "关闭思考"], ["minimal", "极低"], ["low", "低"], ["medium", "中"], ["high", "高"],
  ["xhigh", "极高"], ["max", "最高"],
]);

export function thinkingOptions(model: ProviderModelItem, protocol?: ProtocolSpec) {
  const caps = model.capabilities;
  const required = caps?.thinking === "required";
  const value = model.reasoning_effort || model.thinking_mode || "auto";
  const levels = caps?.supported_efforts ?? model.supported_efforts ?? [];
  const supported = caps?.supported_modes ?? protocol?.supported_modes ?? [];
  const choices = new Map<string, string>([["auto", modes.auto]]);
  if (caps?.thinking !== "unsupported") {
    for (const level of levels) {
      if (!level || (required && level === "none")) continue;
      choices.set(level, efforts.has(level) ? efforts.get(level) + " · " + level : level);
    }
  }
  for (const mode of supported) {
    if (required && (mode === "native_off" || mode === "tag_fallback")) continue;
    if (caps?.thinking === "unsupported" && mode !== "tag_fallback") continue;
    if (Object.hasOwn(modes, mode)) choices.set(mode, modes[mode]);
  }
  const legacy = value + "（旧配置）";
  // A required model can still carry a stale off value. Display it only on
  // the trigger so it can't be selected again after a deliberate change.
  if (!choices.has(value) && !(required && (value === "native_off" || value === "none"))) choices.set(value, legacy);
  return {value, label: choices.get(value) ?? legacy, options: Array.from(choices, ([value, label]) => ({value, label}))};
}

export function thinkingChange(id: string, value: string): ProviderModelChange {
  return Object.hasOwn(modes, value)
    ? {id, thinking_mode: value as ThinkingMode, reasoning_effort: ""}
    : {id, thinking_mode: "auto", reasoning_effort: value};
}

const sources = {user: "手动覆盖", remote: "远端拉取", catalog: "厂商规则", fallback: "自动识别"};
const visions = {supported: "支持", unsupported: "不支持", unknown: "未确认"};
const thinking = {required: "强制思考", optional: "支持思考", unsupported: "不支持思考", unknown: "思考未确认"};
const caches = {automatic: "自动缓存", explicit: "显式缓存", none: "不支持缓存", unknown: "缓存未确认"};

function thinkingSupport(model: ProviderModelItem) {
  const caps = model.capabilities;
  return caps?.thinking ?? ((caps?.supported_efforts ?? model.supported_efforts)?.length
    || caps?.supported_modes?.includes("native_on") ? "optional" : "unknown");
}

export function modelBadges(provider: ProviderItem, model: ProviderModelItem) {
  const {window, inputLimit, source} = resolveModelContextWindow(provider, model);
  const capacity = window ?? inputLimit;
  const vision = resolveModelVisionSupport(provider, model);
  const large = !!capacity && capacity >= 1_000_000;
  const limit = capacity ? (window ? "上下文 " : "输入上限 ") + capacity.toLocaleString("zh-CN") : "窗口未知";
  return {
    capacity: (large ? "1M+ · " : "") + limit + " · " + sources[source],
    vision: "识图 · " + visions[vision],
    thinking: thinking[thinkingSupport(model)],
    cache: caches[model.capabilities?.cache ?? "unknown"],
  };
}

export const modelFilters = ["全部", "1M+", "可识图", "支持思考"] as const;
export type ModelFilter = typeof modelFilters[number];
export const pageSize = 12;

export function filterModels(provider: ProviderItem, query: string, filter: ModelFilter) {
  const search = query.trim().toLowerCase();
  if (!search && filter === "全部") return provider.models;
  return provider.models.filter(model => {
    if (search && !model.id.toLowerCase().includes(search) && !model.name?.toLowerCase().includes(search)) return false;
    if (filter === "可识图") return resolveModelVisionSupport(provider, model) === "supported";
    if (filter === "支持思考") return ["optional", "required"].includes(thinkingSupport(model));
    if (filter === "1M+") {
      const {window, inputLimit} = resolveModelContextWindow(provider, model);
      return (window ?? inputLimit ?? 0) >= 1_000_000;
    }
    return true;
  });
}
