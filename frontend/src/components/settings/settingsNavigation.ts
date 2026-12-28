import type { RemoteSessionInfo } from "../../types";
import type { SettingsSubTab } from "./SettingsPageHeader";
import { getSettingsLeafGuide } from "./settingsGuides";

export type SettingsTabId =
  | "interface"
  | "background"
  | "avatar"
  | "stage"
  | "bgm"
  | "call"
  | "vision"
  | "sessions"
  | "model"
  | "preset"
  | "card"
  | "persona"
  | "world_info"
  | "quick"
  | "memory"
  | "context"
  | "voice"
  | "songs"
  | "remote"
  | "plugins"
  | "diagnostics"
  | "about";

export type SettingsTab = SettingsTabId;

export type SettingsCategoryId =
  | "theme"
  | "character_visual"
  | "model"
  | "voice"
  | "music_library"
  | "preset"
  | "card"
  | "world_info"
  | "persona"
  | "advanced_interaction"
  | "dialogue_management"
  | "memory"
  | "context"
  | "remote"
  | "plugins"
  | "diagnostics"
  | "about";

export interface SettingsCategoryDef {
  id: SettingsCategoryId;
  label: string;
  remoteLabel?: string;
  fallbackLabel?: string;
  leaves: readonly SettingsSubTab[];
}

export const LEAF_LABELS: Record<SettingsTabId, string> = {
  interface: "外观与阅读",
  background: "背景壁纸",
  avatar: "2D 立绘",
  stage: "3D 形象",
  model: "对话模型",
  voice: "语音朗读",
  bgm: "背景音乐",
  songs: "演唱曲库",
  call: "通话",
  vision: "视觉",
  card: "角色档案",
  persona: "用户人设",
  sessions: "对话管理",
  quick: "快捷回复",
  memory: "记忆",
  context: "上下文工作台",
  remote: "远程访问",
  preset: "预设",
  world_info: "世界设定",
  plugins: "插件管理",
  diagnostics: "日志与诊断",
  about: "关于",
};

const CATEGORY_GROUPS: ReadonlyArray<{
  group: string;
  items: readonly SettingsCategoryDef[];
}> = [
  {
    group: "常用",
    items: [
      {
        id: "theme",
        label: "主题",
        leaves: [
          { id: "interface", label: "界面样式" },
          { id: "background", label: "背景壁纸" },
        ],
      },
      {
        id: "character_visual",
        label: "人物形象",
        leaves: [
          { id: "avatar", label: "2D 立绘" },
          { id: "stage", label: "3D 形象" },
        ],
      },
      {
        id: "model",
        label: "对话模型",
        leaves: [{ id: "model", label: "对话模型" }],
      },
      {
        id: "voice",
        label: "语音朗读",
        leaves: [{ id: "voice", label: "语音朗读" }],
      },
      {
        id: "music_library",
        label: "音乐库",
        leaves: [
          { id: "bgm", label: "背景音乐" },
          { id: "songs", label: "演唱曲库" },
        ],
      },
    ],
  },
  {
    group: "设定",
    items: [
      {
        id: "preset",
        label: "预设",
        leaves: [{ id: "preset", label: "预设" }],
      },
      {
        id: "card",
        label: LEAF_LABELS.card,
        leaves: [{ id: "card", label: LEAF_LABELS.card }],
      },
      {
        id: "world_info",
        label: LEAF_LABELS.world_info,
        leaves: [{ id: "world_info", label: LEAF_LABELS.world_info }],
      },
      {
        id: "persona",
        label: "我的人设",
        leaves: [{ id: "persona", label: "我的人设" }],
      },
    ],
  },
  {
    group: "聊天",
    items: [
      {
        id: "advanced_interaction",
        label: "高级交互",
        remoteLabel: "语音通话",
        leaves: [
          { id: "call", label: "语音通话" },
          { id: "vision", label: "屏幕视觉" },
        ],
      },
      {
        id: "dialogue_management",
        label: "对话管理",
        leaves: [
          { id: "sessions", label: "历史对话" },
          { id: "quick", label: "快捷回复" },
        ],
      },
      {
        id: "memory",
        label: "记忆",
        leaves: [{ id: "memory", label: "记忆" }],
      },
      {
        id: "context",
        label: "上下文工作台",
        leaves: [{ id: "context", label: "上下文工作台" }],
      },
    ],
  },
  {
    group: "系统",
    items: [
      {
        id: "remote",
        label: "远程访问",
        leaves: [{ id: "remote", label: "远程访问" }],
      },
      {
        id: "plugins",
        label: "插件管理",
        leaves: [{ id: "plugins", label: "插件管理" }],
      },
      {
        id: "diagnostics",
        label: "诊断",
        fallbackLabel: "日志与诊断",
        leaves: [{ id: "diagnostics", label: "日志与诊断" }],
      },
      {
        id: "about",
        label: LEAF_LABELS.about,
        leaves: [{ id: "about", label: LEAF_LABELS.about }],
      },
    ],
  },
];

const ALL_CATEGORIES = CATEGORY_GROUPS.flatMap((g) => g.items);

// Synonyms for settings people often look up by feature rather than by page title.
const SEARCH_TERMS: Partial<Record<SettingsTabId, string>> = {
  interface: "字体 皮肤 颜色 夜间 亮度", background: "背景图 墙纸", avatar: "动态立绘",
  stage: "衣服 服饰 视角", model: "key 接口地址 密钥 未连接 连不上 聊不了 没有回复 不能聊天 获取模型",
  voice: "tts 音色 语速 没声音 没有声音 听不见 不说话 不朗读 朗读失败 纯文字 纯文本",
  card: "角色卡", world_info: "世界书",
  context: "工作流 画布 记忆图谱 召回 输入预算 token context",
  songs: "唱歌 点歌 合唱 接唱 歌库", bgm: "bgm", call: "麦克风 asr",
  sessions: "聊天记录 会话", vision: "看屏幕 截图", remote: "手机连接",
  about: "版本 更新 升级 开源 协议 授权 仓库 GitHub Stable Beta",
};

function normalize(value: string) {
  return value.toLowerCase().replace(/\s+/g, "");
}

// Prefer the visible field label. Aliases also cover searches whose wording
// differs from the label (for example 字体 → 正文字号).
const FIELD_LABELS: Partial<Record<SettingsTabId, string[]>> = {
  interface: ["正文字号|字体|字号", "聊天列宽", "气泡圆角", "气泡底色浓度", "对话形式", "顶栏", "歌曲播放器位置|演唱条", "角落小人", "主题配色|颜色"],
  background: ["壁纸浓度", "壁纸虚化", "壁纸"],
  model: ["接口地址|服务地址|baseurl", "API 密钥|apikey|key", "获取模型", "设为摘要|整理模型|摘要模型"],
  voice: ["朗读速度|语速", "音色", "朗读"], songs: ["去混响", "歌词", "伴奏"], bgm: ["音量"],
  card: ["昵称", "性格", "对话场景", "开场白", "对话示例", "角色设定与说话习惯", "档案内的世界书"],
  persona: ["背景介绍", "称呼"], preset: ["温度", "采样", "当前启用预设"],
  world_info: ["新增词条", "导入世界设定"], quick: ["批量编辑", "按钮名称", "发送模式"],
  memory: ["回忆方式", "归纳提示词", "记忆库", "备份", "召回"], sessions: ["回收站", "临时对话"],
  remote: ["远程访问端口", "EasyTier 中继节点|中继节点", "添加手机|配对", "已配对设备", "静默时段|勿扰"], about: ["更新", "版本"],
};

export function findSettings(categories: readonly SettingsCategoryDef[], query: string, remote: boolean, memoryEngine?: string) {
  const needle = normalize(query);
  return categories.flatMap(cat => cat.leaves.flatMap(leaf => {
    const { id, label } = leaf;
    const direct = [label, cat.label, LEAF_LABELS[id]].some(name => normalize(name).includes(needle));
    const alias = !!needle && (SEARCH_TERMS[id] || "").split(" ").some(term => normalize(term) === needle);
    const field = needle && !direct ? FIELD_LABELS[id]?.find(row => row.split("|").some(name => normalize(name).includes(needle)))?.split("|")[0] : undefined;
    const match = !direct && (normalize(SEARCH_TERMS[id] || "").includes(needle) ||
      getSettingsLeafGuide(id, remote, memoryEngine).some(item => [item, ...(item.sub || [])].some(
        row => normalize(row.lead + row.body).includes(needle))));
    return direct || match || field ? [{ id, label, cat, direct, alias, field, anchor: field || (!direct ? query.trim() : "") }] : [];
  })).sort((a, b) => Number(b.direct) - Number(a.direct) || Number(b.alias) - Number(a.alias));
}

export function settingsAccess(session: RemoteSessionInfo, tab: SettingsTabId) {
  const isRemote = Boolean(session.remote);
  const isChatOnlyRemote = isRemote && session.permission === "chat_only";
  const readOnlyAsset = isChatOnlyRemote && (tab === "preset" || tab === "persona" || tab === "world_info");
  return { isRemote, isChatOnlyRemote, readOnlyAsset };
}

export function settingsGroups({ configured, isRemote, hasCompanion, memoryEngine }: {
  configured: boolean;
  isRemote: boolean;
  hasCompanion: boolean;
  memoryEngine?: string;
}) {
  function visible({ id }: SettingsSubTab) {
    if (id === "diagnostics") return true;
    if (!configured || (id === "context" && memoryEngine === "legacy")) return false;
    if (id === "vision") return hasCompanion && !isRemote;
    return id !== "call" || hasCompanion;
  }

  return CATEGORY_GROUPS.map(({ group, items }) => ({
    group,
    items: items.flatMap(cat => {
      const leaves = cat.leaves.filter(visible);
      if (!leaves.length) return [];
      const label = !configured && cat.fallbackLabel ? cat.fallbackLabel
        : isRemote && cat.remoteLabel ? cat.remoteLabel : cat.label;
      return [{ ...cat, label, leaves }];
    }),
  })).filter(group => group.items.length > 0);
}

function categoryIndex(id: SettingsTabId | SettingsCategoryId) {
  return ALL_CATEGORIES.findIndex(cat => cat.id === id || cat.leaves.some(leaf => leaf.id === id));
}

export function categoryFor(id: SettingsTabId | SettingsCategoryId): SettingsCategoryId {
  return ALL_CATEGORIES[categoryIndex(id)]?.id ?? "theme";
}

export type NavigationDirection = "none" | "down" | "up" | "left" | "right";

export function navigationDirection(from: SettingsTabId, to: SettingsTabId): NavigationDirection {
  const prev = categoryIndex(from);
  const next = categoryIndex(to);
  if (prev < 0 || next < 0 || from === to) return "none";
  if (prev !== next) return next > prev ? "down" : "up";
  const { leaves } = ALL_CATEGORIES[prev];
  return leaves.findIndex(leaf => leaf.id === to) > leaves.findIndex(leaf => leaf.id === from) ? "right" : "left";
}
