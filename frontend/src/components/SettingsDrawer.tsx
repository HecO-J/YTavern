import { useEffect, useLayoutEffect, useRef, useState } from "preact/hooks";
import { UiIcon } from "./UiIcon";
import { useAssetDraft } from "../hooks/useAssetDraft";
import type {
  AvatarAdapterDescriptor,
  AvatarManifestItem,
  AvatarMotionClip,
  BranchItem,
  CapsuleItem,
  CharacterCard,
  EmotionRecipeItem,
  HealthInfo,
  MemoryStatusInfo,
  PersonaItem,
  PresetDetail,
  PresetSummary,
  ProtocolSpec,
  ProviderItem,
  ProviderTemplate,
  RemoteSessionInfo,
  SessionInfo,
  ThemePack,
  ThemesManifest,
  UserConfig,
  WorldInfoBook,
} from "../types";
import { api } from "../services/api";
import { LOCAL_REMOTE_SESSION } from "../services/apiRemote";
import { soundboardUrl } from "../services/apiAssets";
import { activeCharacterSignal, avatarAdaptersSignal, avatarManifestsSignal, captureCharacterContext, characterEmotionsSignal, characterSoundsSignal, refreshAvatars, switchingCharacterSignal } from "../state/appStore";
import type { AvatarStageStatus } from "../avatar/AvatarAdapter";
import type { SettingsPatch } from "./settings/SettingsShared";
import type { LiveCompanionProps } from "./LiveCompanionPopover";
import { CallSettingsTab, VisionSettingsTab } from "./settings/CompanionSettingsTabs";
import { AvatarTab } from "./settings/AvatarTab";
import { BgmSettingsSection } from "./settings/BgmSettingsSection";
import { SongbookSection } from "./settings/SongbookSection";
import { CardTab } from "./settings/CardTab";
import { DiagnosticsTab } from "./settings/DiagnosticsTab";
import { AboutTab } from "./settings/AboutTab";
import { InterfaceTab } from "./settings/InterfaceTab";
import { MemoryTab } from "./settings/MemoryTab";
import { ContextWorkbench, type WorkbenchLeaveGuard } from "./context/ContextWorkbench";
import { ModelTab, type ModelEditor, type ModelEditState } from "./settings/ModelTab";
import { UnsavedChanges, type PendingChange } from "./settings/UnsavedChanges";
import { PersonaTab } from "./settings/PersonaTab";
import { PresetTab } from "./settings/PresetTab";
import { QuickRepliesTab } from "./settings/QuickRepliesTab";
import { SessionsTab } from "./settings/SessionsTab";
import { type SoundboardClipItem, VoiceTab } from "./settings/VoiceTab";
import { WorldInfoTab } from "./settings/WorldInfoTab";
import { RemoteTab } from "./settings/RemoteTab";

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

import { PluginsTab } from "./settings/PluginsTab";
import { SettingsPageHeader, type SettingsSubTab } from "./settings/SettingsPageHeader";
import { getSettingsLeafGuide } from "./settings/settingsGuides";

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

interface SettingsCategoryDef {
  id: SettingsCategoryId;
  label: string;
  remoteLabel?: string;
  fallbackLabel?: string;
  leaves: readonly SettingsSubTab[];
}

const LEAF_LABELS: Record<SettingsTabId, string> = {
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

const NAV_PATHS: Record<SettingsCategoryId | "search", string> = {
  search: "M17 17l4 4M19 11a8 8 0 1 1-16 0 8 8 0 1 1 16 0Z",
  theme: "M12 3a9 9 0 0 0 0 18c4 0-2-6 3-6h2a4 4 0 0 0 4-4c0-4-4-8-9-8ZM7 12h.5M10 8h.5M15 8h.5",
  character_visual: "M5 21v-1a7 5 0 0 1 14 0v1M17 8a5 5 0 1 1-10 0 5 5 0 1 1 10 0Z",
  model: "M4 18a2 2 0 0 1-1-2V6a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2v10a2 2 0 0 1-2 2h-9l-6 3ZM8 9h8M8 13h5",
  voice: "M3 10v4m4.5-8v12M12 3v18m4.5-13v8M21 10v4",
  music_library: "M9 17V6l11-3v12M9 17a3.5 3 0 1 1-7 0 3.5 3 0 1 1 7 0ZM20 15a3.5 3 0 1 1-7 0 3.5 3 0 1 1 7 0Z",
  preset: "M3 6h4m4 0h10M3 12h10m4 0h4M3 18h4m4 0h10M7 4h4v4H7ZM13 10h4v4h-4ZM7 16h4v4H7Z",
  card: "M3 4h18v16H3ZM15 9h3m-3 5h3M6 16a3 3 0 0 1 6 0M11 9a2 2 0 1 1-4 0 2 2 0 1 1 4 0Z",
  world_info: "M12 6Q8 3 2 5v14q6-2 10 1 4-3 10-1V5Q16 3 12 6v14",
  persona: "M5 21l1-5L18 4a2 2 0 0 1 3 3L9 19ZM15 7l3 3m-5 10h8",
  advanced_interaction: "M3 14v-3a9 9 0 1 1 18 0v6q0 4-6 4M3 11h4v7H3Zm14 0h4v7h-4Z",
  dialogue_management: "M3 4v6h6M3 10a9 9 0 1 1 1 7m8-10v6l4 2",
  memory: "M3 7l9-4 9 4-9 4ZM3 12l9 4 9-4M3 17l9 4 9-4",
  context: "M3 3h7v7H3zM14 14h7v7h-7zM6.5 10v5a2.5 2.5 0 0 0 2.5 2.5h5M17.5 3v7M14 6.5h7",
  remote: "M7 2h10a1 1 0 0 1 1 1v18a1 1 0 0 1-1 1H7a1 1 0 0 1-1-1V3a1 1 0 0 1 1-1ZM11 18h2",
  plugins: "M8 3v5m8-5v5M5 8h14v3a7 7 0 1 1-14 0ZM12 18v4",
  diagnostics: "M2 12h5l3-9 4 18 3-9h5",
  about: "M21 12a9 9 0 1 1-18 0 9 9 0 1 1 18 0ZM12 8h.01M11 11h1v5h1",
};

function NavIcon({ name }: { name: keyof typeof NAV_PATHS }) {
  return <svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.7"
    strokeLinecap="round" strokeLinejoin="round" aria-hidden="true"><path d={NAV_PATHS[name]} /></svg>;
}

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

function SettingsFinder({ categories, remote, memoryEngine, choose, close }: {
  categories: SettingsCategoryDef[];
  remote: boolean;
  memoryEngine?: string;
  choose: (id: SettingsTabId) => void;
  close: () => void;
}) {
  const ref = useRef<HTMLDialogElement>(null);
  const [query, setQuery] = useState("");
  const [index, setIndex] = useState(0);
  const normalize = (value: string) => value.toLowerCase().replace(/\s+/g, "");
  const needle = normalize(query);
  const results = categories.flatMap(cat => cat.leaves.flatMap(leaf => {
    const { id, label } = leaf;
    const direct = [label, cat.label, LEAF_LABELS[id]].some(name => normalize(name).includes(needle));
    const match = !direct && (normalize(SEARCH_TERMS[id] || "").includes(needle) ||
      getSettingsLeafGuide(id, remote, memoryEngine).some(item => [item, ...(item.sub || [])].some(
        row => normalize(row.lead + row.body).includes(needle))));
    return direct || match ? [{ id, label, cat, direct }] : [];
  })).sort((a, b) => Number(b.direct) - Number(a.direct));
  const active = results[index] ?? results[0];

  useLayoutEffect(() => {
    const dialog = ref.current!;
    dialog.showModal();
    return () => dialog.close();
  }, []);
  useLayoutEffect(() => {
    ref.current?.querySelector('[aria-selected="true"]')?.scrollIntoView({ block: "nearest" });
  }, [active?.id, query]);

  return (
    <dialog ref={ref} class="modal-dialog settings-finder" aria-label="搜索设置"
      onCancel={e => { e.preventDefault(); close(); }} onClick={e => { if (e.target === ref.current) close(); }}>
      <div class="settings-finder-head">
        <NavIcon name="search" />
        <input autoFocus role="combobox" aria-label="搜索设置" placeholder="搜索设置，如壁纸、语速、唱歌"
          autoComplete="off" aria-autocomplete="list" aria-expanded="true" aria-controls="settings-results"
          aria-activedescendant={active && `settings-result-${active.id}`} value={query}
          onInput={e => { setQuery(e.currentTarget.value); setIndex(0); }}
          onKeyDown={e => {
            if (e.isComposing || !active || !["ArrowUp", "ArrowDown", "Enter"].includes(e.key)) return;
            e.preventDefault();
            if (e.key === "Enter") choose(active.id);
            else setIndex((index + (e.key === "ArrowDown" ? 1 : -1) + results.length) % results.length);
          }} />
        <button class="ghost-btn" type="button" aria-label="关闭搜索" onClick={close}><UiIcon name="close" /></button>
      </div>
      <div class="settings-finder-results scroller" id="settings-results" role="listbox" aria-label="匹配的设置">
        {results.map(({id, label, cat}) => (
          <button key={id} type="button" tabIndex={-1} role="option" aria-selected={id === active?.id}
            id={`settings-result-${id}`} onMouseDown={e => e.preventDefault()} onClick={() => choose(id)}>
            <NavIcon name={cat.id} />{label}
            {label !== cat.label && <span>{cat.label}</span>}
          </button>
        ))}
      </div>
      {!results.length && <p role="status">没找到相关设置，换个关键词试试。</p>}
    </dialog>
  );
}

function categoryIdForLeaf(leafId: SettingsTabId): SettingsCategoryId {
  return ALL_CATEGORIES.find((cat) => cat.leaves.some((l) => l.id === leafId))?.id || "theme";
}

interface SettingsDrawerProps {
  onPluginsChanged: () => Promise<void>;
  open: boolean;
  initialTab: SettingsTabId;
  config: UserConfig | null;
  themes: ThemesManifest | null;
  themePack?: ThemePack;
  session: SessionInfo | null;
  sessions: SessionInfo[];
  branches: BranchItem[];
  health: HealthInfo | null;
  liveCompanion?: LiveCompanionProps;
  onClose: () => void;
  onSwitchCharacter: (characterId: string, draftCard: CharacterCard | null) => Promise<void>;
  switchNotice?: string;
  switchTarget?: string;
  initialCard?: CharacterCard | null;
  onConfigUpdated: (cfg: UserConfig) => void;
  onThemesUpdated: (th: ThemesManifest) => void;
  onSessionReload: () => void;
  onSelectSession: (id: string) => Promise<boolean | undefined>;
  onSessionsChanged: () => void;
  onPlayAuditionUrl: (url: string) => void;
  onPrepareAudition: () => void;
  onStopAudition: () => void;
  onPlayAuditionSequence?: (items: Array<{ url: string; emotion?: string; pause_after_ms?: number }>) => void;
  avatarStageStatus?: AvatarStageStatus;
  onPlayAvatarMotion?: (m: AvatarMotionClip) => void;
  onStopAvatarMotion?: () => void;
  onResetAvatarPose?: () => void;
  onTriggerAvatarCue?: (cueKey: string) => void;
  remoteSession?: RemoteSessionInfo;
  onRemoteStatusChanged?: () => void;
  onRemoteLogout?: () => Promise<void> | void;
}

export function SettingsDrawer(props: SettingsDrawerProps) {
  const currentPack = captureCharacterContext();
  const {
    open, initialTab, config, themes, session, sessions, branches, health,
    onClose, onConfigUpdated, onThemesUpdated, onSessionReload, onSelectSession, onSessionsChanged,
    onPlayAuditionUrl, onPlayAuditionSequence,
    avatarStageStatus, onPlayAvatarMotion, onStopAvatarMotion, onResetAvatarPose, onTriggerAvatarCue,
    remoteSession, onRemoteStatusChanged, onRemoteLogout,
  } = props;
  const effectiveRemoteSession = remoteSession ?? LOCAL_REMOTE_SESSION;
  const isRemote = Boolean(effectiveRemoteSession.remote);
  const isChatOnlyRemote = isRemote && effectiveRemoteSession.permission === "chat_only";
  const characterId = activeCharacterSignal.value?.id || config?.active_character_id;

  const dialogRef = useRef<HTMLDialogElement>(null);
  const backdropPressRef = useRef(false);
  const contentRef = useRef<HTMLDivElement>(null);
  const [tab, setTab] = useState<SettingsTabId>(initialTab);
  const [finding, setFinding] = useState(false);
  const [navDir, setNavDir] = useState<"none" | "down" | "up" | "left" | "right">("none");
  const [isCoarseTouch] = useState<boolean>(() =>
    typeof window !== "undefined" && typeof window.matchMedia === "function"
      ? window.matchMedia("(hover: none) and (pointer: coarse)").matches
      : false,
  );
  const mobileStripRef = useRef<HTMLDivElement>(null);
  const statusTimer = useRef<number>();
  const focusFrame = useRef<number>();
  const lastSelection = useRef<HTMLElement[]>([]);
  const [statusMsg, setStatusMsg] = useState("");
  const [providers, setProviders] = useState<ProviderItem[]>([]);
  const modelEditor = useRef<ModelEditor>(null);
  const workbenchLeave = useRef<WorkbenchLeaveGuard | null>(null);
  const [modelEdit, setModelEdit] = useState<ModelEditState>("clean");
  const [pendingChange, setPendingChange] = useState<PendingChange | null>(null);
  const [templates, setTemplates] = useState<ProviderTemplate[]>([]);
  const [protocols, setProtocols] = useState<ProtocolSpec[]>([]);
  const [presets, setPresets] = useState<PresetSummary[]>([]);
  const [activePreset, setActivePreset] = useState<PresetDetail | null>(null);
  const presetRead = useRef<AbortController | null>(null);
  const presetChoice = useRef(0);
  const presetWrites = useRef(Promise.resolve());
  const [card, editCard, writeCard, cardBusy, loadCard, savedCard, replacingCard] = useAssetDraft<CharacterCard>(
    props.initialCard || null, flashStatus, (latest, result) => {
      const next = {...latest, _meta: result._meta};
      storeCardDraft(next);
      return next;
    });
  const draftKey = !isRemote && characterId ? "yt:card-draft:" + characterId : "";
  const dirtyCard = !!card && card !== savedCard && JSON.stringify(card.data) !== JSON.stringify(savedCard?.data);
  function forgetDraft() {
    try { if (draftKey) sessionStorage.removeItem(draftKey); } catch { /* Browser storage disabled */ }
  }
  function setCard(next: CharacterCard) {
    editCard(next);
    storeCardDraft(next);
  }
  function storeCardDraft(next: CharacterCard) {
    if (!draftKey) return;
    try { sessionStorage.setItem(draftKey, JSON.stringify(next)); }
    catch { flashStatus("浏览器无法暂存草稿，请在刷新前保存角色档案。"); }
  }
  useEffect(() => {
    if (savedCard && !dirtyCard) forgetDraft();
  }, [savedCard, dirtyCard]);
  function saveCardDraft() {
    if (!card || !dirtyCard) return Promise.resolve(true);
    return writeCard(() => api.saveCharacter(card, characterId), "角色档案已保存", "保存角色档案失败，请重试。");
  }
  const [personas, setPersonas] = useState<PersonaItem[]>([]);
  const [editingPersona, setEditingPersona] = useState<PersonaItem | null>(null);
  const [worldInfo, setWorldInfo, writeBook, bookBusy] = useAssetDraft<WorldInfoBook>(null, flashStatus);
  const [capsules, setCapsules] = useState<CapsuleItem[]>([]);
  const [memStatus, setMemStatus] = useState<MemoryStatusInfo | null>(null);
  const [editedEmotions, setEmotions] = useState<EmotionRecipeItem[] | null>(null);
  const emotions = editedEmotions ?? characterEmotionsSignal.value;
  const [savingRecipe, setSavingRecipe] = useState(false);
  const soundboard: SoundboardClipItem[] = Object.entries(characterSoundsSignal.value).flatMap(([id, urls]) => {
    const name = activeCharacterSignal.value?.soundboard_labels?.[id];
    const label = typeof name === "string" && name.trim() ? name.trim() : id;
    return urls.map((raw, idx) => ({
      id: `${id}#${idx + 1}`,
      cue: id,
      label: urls.length > 1 ? `${label} #${idx + 1}` : label,
      audio_url: soundboardUrl(raw, activeCharacterSignal.value?.id),
      duration_ms: 0,
    }));
  });
  const [avatars, setAvatars] = useState<AvatarAdapterDescriptor[]>([]);
  const [avatarManifests, setAvatarManifests] = useState<AvatarManifestItem[]>([]);
  const [tabLoad, setTabLoad] = useState<{ tab: SettingsTabId; state: "pending" | "slow" | "error"; label: string } | null>(null);
  const [tabReloadTick, setTabReloadTick] = useState(0);

  function cancelPresetRead() {
    if (presetRead.current) {
      presetRead.current.abort();
      presetRead.current = null;
      setTabLoad(null);
    }
  }

  function editPreset(next: PresetDetail | null) {
    cancelPresetRead();
    setActivePreset(next);
  }

  function capturePresetChoice() {
    const revision = presetChoice.current;
    const current = captureCharacterContext(session?.id ?? null);
    return () => presetChoice.current === revision && current();
  }

  function beginPresetChoice() {
    cancelPresetRead();
    presetChoice.current++;
    return capturePresetChoice();
  }

  function activatePreset(detail: PresetDetail, current: () => boolean) {
    if (!current()) return Promise.resolve();
    editPreset(detail);
    const write = presetWrites.current.then(async () => {
      if (!current()) return;
      if (session) {
        await api.patchSession(session.id, { preset_id: detail.id });
        if (!current()) return;
        onSessionReload();
      }
      await updateCfg({ active_preset_id: detail.id });
    });
    presetWrites.current = write.catch(() => {});
    return write;
  }

  const resetAllTextareaSizes = () => {
    contentRef.current?.querySelectorAll("textarea").forEach((el) => {
      el.style.height = "";
      el.style.width = "";
    });
  };

  useLayoutEffect(() => {
    setFinding(false);
    setNavDir("none");
    setTab(isRemote && initialTab === "vision" ? "interface" : initialTab);
    setStatusMsg("");
    return () => {
      window.clearTimeout(statusTimer.current);
      if (focusFrame.current !== undefined) cancelAnimationFrame(focusFrame.current);
    };
  }, [initialTab, open, isRemote]);

  function focusNavigation(id: SettingsTabId | SettingsCategoryId) {
    const dialog = dialogRef.current;
    if (!dialog?.open) return;
    const catId = ALL_CATEGORIES.some((c) => c.id === id) ? (id as SettingsCategoryId) : categoryIdForLeaf(id as SettingsTabId);
    const desktopTab = dialog.querySelector<HTMLElement>(`#settings-cat-${catId}`);
    const control = desktopTab?.offsetWidth ? desktopTab :
      dialog.querySelector<HTMLElement>(`#settings-touch-${catId}, .settings-mobile-nav select`);
    control?.focus({preventScroll: true});
    if (control === desktopTab) control?.scrollIntoView({block: "nearest"});
  }

  useEffect(() => {
    const dialog = dialogRef.current;
    const chooser = dialog?.querySelector<HTMLElement>(".settings-mobile-nav");
    if (!open || !dialog || !chooser) return;
    const inNavigation = (target: EventTarget | null) =>
      target instanceof Element && !!target.closest(".settings-nav-rail, .settings-mobile-nav");
    let navFocused = inNavigation(document.activeElement);
    let compact = !!chooser.offsetWidth;
    const rememberFocus = (event: FocusEvent) => { navFocused = inNavigation(event.target); };
    const observer = new ResizeObserver(() => {
      const nowCompact = !!chooser.offsetWidth;
      if (compact === nowCompact) return;
      compact = nowCompact;
      const selected = dialog.querySelector<HTMLElement>('.settings-nav-item[aria-selected="true"]')?.id;
      if (navFocused && selected) focusNavigation(selected.replace("settings-cat-", "") as SettingsCategoryId);
    });
    dialog.addEventListener("focusin", rememberFocus);
    observer.observe(chooser);
    return () => {
      observer.disconnect();
      dialog.removeEventListener("focusin", rememberFocus);
    };
  }, [open]);

  function beforeModelChange(proceed: () => void) {
    if (switchingCharacterSignal.peek() || modelEdit === "saving") return;
    if (modelEdit !== "dirty" || !modelEditor.current) return proceed();
    setPendingChange({
      message: "对话模型设置尚未保存。放弃修改会清除刚输入的密钥。",
      saveLabel: "保存并继续",
      ...modelEditor.current,
      proceed,
    });
  }

  function closeSettings() {
    resetAllTextareaSizes();
    onClose();
  }

  function requestClose() {
    if (workbenchLeave.current) return workbenchLeave.current(confirmClose);
    confirmClose();
  }

  function confirmClose() {
    if (cardBusy) return;
    beforeModelChange(() => {
      if (!dirtyCard) return closeSettings();
      setPendingChange({
        message: "角色档案尚未保存，放弃修改会清除本次草稿。",
        saveLabel: "保存并完成", save: saveCardDraft,
        discard: () => { forgetDraft(); if (savedCard) loadCard(savedCard); },
        proceed: closeSettings,
      });
    });
  }

  async function finishSettings(confirmed = false) {
    if (!confirmed && workbenchLeave.current) return workbenchLeave.current(() => void finishSettings(true));
    if (cardBusy || modelEdit === "saving" || switchingCharacterSignal.peek()) return;
    if (modelEdit === "dirty" && !await modelEditor.current?.save()) return;
    if (dirtyCard && !await saveCardDraft()) return;
    closeSettings();
  }

  useEffect(() => {
    if ((modelEdit === "clean" && !dirtyCard) || !open) return;
    const warn = (event: BeforeUnloadEvent) => {
      event.preventDefault();
      event.returnValue = true;
    };
    window.addEventListener("beforeunload", warn);
    return () => window.removeEventListener("beforeunload", warn);
  }, [modelEdit, open, dirtyCard]);

  function navigate(id: SettingsTabId, focus = false, confirmed = false) {
    if (switchingCharacterSignal.peek()) return;
    if (!confirmed && id !== tab && workbenchLeave.current) {
      workbenchLeave.current(() => navigate(id, focus, true));
      return;
    }
    if (!confirmed && id !== tab && modelEdit !== "clean") {
      beforeModelChange(() => navigate(id, focus, true));
      return;
    }
    if (id !== tab) {
      const prevCatIdx = ALL_CATEGORIES.findIndex((c) => c.leaves.some((l) => l.id === tab));
      const nextCatIdx = ALL_CATEGORIES.findIndex((c) => c.leaves.some((l) => l.id === id));
      if (prevCatIdx >= 0 && prevCatIdx === nextCatIdx) {
        const leaves = ALL_CATEGORIES[prevCatIdx].leaves;
        const prevLeafIdx = leaves.findIndex((l) => l.id === tab);
        const nextLeafIdx = leaves.findIndex((l) => l.id === id);
        setNavDir(nextLeafIdx >= prevLeafIdx ? "right" : "left");
      } else if (prevCatIdx >= 0 && nextCatIdx >= 0) {
        setNavDir(nextCatIdx > prevCatIdx ? "down" : "up");
      } else {
        setNavDir("none");
      }
    }
    setTab(id);
    setStatusMsg("");
    if (focus) {
      if (focusFrame.current !== undefined) cancelAnimationFrame(focusFrame.current);
      focusFrame.current = requestAnimationFrame(() => focusNavigation(id));
    }
  }

  useEffect(() => {
    const show = () => navigate("diagnostics", true);
    window.addEventListener("tavern:diagnostics", show);
    return () => window.removeEventListener("tavern:diagnostics", show);
  }, [tab, modelEdit]);

  useLayoutEffect(() => {
    const dlg = dialogRef.current;
    if (!dlg) return;
    if (open && !dlg.open) {
      dlg.showModal();
      focusNavigation(initialTab);
    }
    else if (!open && dlg.open) dlg.close();
  }, [open]);

  useLayoutEffect(() => {
    if (!open) return;
    if (contentRef.current) contentRef.current.scrollTop = 0;
    resetAllTextareaSizes();
  }, [open, tab]);

  function flashStatus(msg: string) {
    if (!currentPack()) return;
    setStatusMsg(msg);
    window.clearTimeout(statusTimer.current);
    statusTimer.current = window.setTimeout(() => setStatusMsg((cur) => (cur === msg ? "" : cur)), 3200);
  }

  useEffect(() => {
    if (!open || !currentPack()) {
      setTabLoad(null);
      return;
    }
    let mounted = true;
    const controller = new AbortController();
    const { signal } = controller;
    const current = () => mounted && !signal.aborted && currentPack();
    setTabLoad(null);

    const runTabLoad = (label: string, task: () => Promise<void>) => {
      setTabLoad({ tab, state: "pending", label });
      const delay = window.setTimeout(() => {
        if (current()) setTabLoad((prev) => (prev && prev.tab === tab && prev.state === "pending" ? { ...prev, state: "slow" } : prev));
      }, 200);
      void task()
        .then(() => {
          if (current()) setTabLoad(null);
        })
        .catch(() => {
          if (current()) setTabLoad({ tab, state: "error", label });
        })
        .finally(() => {
          window.clearTimeout(delay);
        });
      return () => {
        window.clearTimeout(delay);
      };
    };

    let cancelDelay: (() => void) | undefined;
    if (tab === "avatar" || tab === "stage") {
      cancelDelay = runTabLoad("形象与衣装", async () => {
        const r = await refreshAvatars({ signal, throwOnError: true });
        if (!r || !current()) return;
        setAvatars(r.adapters);
        setAvatarManifests(r.manifests);
      });
    } else if (tab === "model" && !isChatOnlyRemote && providers.length === 0) {
      cancelDelay = runTabLoad("模型服务", async () => {
        const [p, t, pr] = await Promise.all([
          api.listProviders(signal),
          api.getProviderTemplates(signal),
          api.getLlmProtocols(signal),
        ]);
        if (!current()) return;
        setProviders(p.providers || []);
        setTemplates(t.templates || []);
        setProtocols(pr.protocols || []);
      });
    } else if (tab === "preset") {
      const revision = presetChoice.current;
      presetRead.current = controller;
      cancelDelay = runTabLoad("预设", async () => {
        const r = await api.listPresets(signal, characterId);
        if (!current() || presetChoice.current !== revision) return;
        setPresets(r.presets || []);
        const targetId = session?.preset_id || config?.active_preset_id || activeCharacterSignal.value?.default_preset_id;
        if (targetId && activePreset?.id !== targetId) {
          const detail = await api.getPreset(targetId, signal, characterId);
          if (current() && presetChoice.current === revision) setActivePreset(detail);
        }
      });
    } else if (tab === "card" && !card && !isChatOnlyRemote) {
      cancelDelay = runTabLoad(LEAF_LABELS.card, async () => {
        const c = await api.getCharacter(signal, characterId);
        if (!current()) return;
        loadCard(c);
        try {
          const draft: CharacterCard | null = draftKey ? JSON.parse(sessionStorage.getItem(draftKey) || "null") : null;
          if (draft?.data && typeof draft.data === "object" && !Array.isArray(draft.data)
              && (!draft.data.alternate_greetings || Array.isArray(draft.data.alternate_greetings))) {
            editCard(draft);
            flashStatus("已恢复此标签页的角色档案草稿，尚未保存。");
          }
        } catch { /* Open the saved copy if session storage is unavailable. */ }
      });
    } else if (tab === "persona" && personas.length === 0) {
      cancelDelay = runTabLoad("用户人设", async () => {
        const r = await api.listPersonas(signal);
        if (!current()) return;
        const list = r.personas || [];
        setPersonas(list);
        const cur = list.find((x) => x.id === (session?.persona_id || "default_user")) || list[0];
        if (cur) setEditingPersona(cur);
      });
    } else if (tab === "world_info" && !worldInfo) {
      cancelDelay = runTabLoad(LEAF_LABELS.world_info, async () => {
        const w = await api.getWorldInfo(signal, characterId);
        if (current()) setWorldInfo(w);
      });
    } else if (tab === "memory" && session && config?.memory_settings?.engine_version === "legacy") {
      cancelDelay = runTabLoad("对话记忆", async () => {
        const [c, st] = await Promise.all([
          api.listCapsules(session.id, session.active_branch_id, signal),
          api.getMemoryStatus(session.id, session.active_branch_id, signal),
        ]);
        if (!current()) return;
        setCapsules(c.capsules || []);
        setMemStatus(st);
      });
    }
    return () => {
      mounted = false;
      cancelDelay?.();
      controller.abort();
      if (presetRead.current === controller) presetRead.current = null;
    };
  }, [open, tab, isChatOnlyRemote, session?.id, session?.active_branch_id, config?.memory_settings?.engine_version, switchingCharacterSignal.value, tabReloadTick]);


  const updateCfg = async (patch: SettingsPatch) => {
    if (!currentPack()) return;
    const updated = await api.patchConfig(patch, characterId);
    if (currentPack()) onConfigUpdated(updated);
  };

  const effectiveAvatars = avatarAdaptersSignal.value.length > 0 ? avatarAdaptersSignal.value : avatars;
  const effectiveManifests = avatarManifestsSignal.value.length > 0 ? avatarManifestsSignal.value : avatarManifests;

  const isLeafVisible = (leafId: SettingsTabId) => {
    if (leafId === "context" && config?.memory_settings?.engine_version === "legacy") return false;
    if (isRemote && leafId === "vision") return false;
    if (leafId === "diagnostics") return true;
    return Boolean(config && (props.liveCompanion || (leafId !== "call" && leafId !== "vision")));
  };

  const availableGroups = CATEGORY_GROUPS.map((group) => ({
    group: group.group,
    items: group.items
      .map((cat) => {
        const visibleLeaves = cat.leaves.filter((l) => isLeafVisible(l.id));
        if (!visibleLeaves.length) return null;
        const label =
          !config && cat.fallbackLabel
            ? cat.fallbackLabel
            : isRemote && cat.remoteLabel
              ? cat.remoteLabel
              : cat.label;
        return { ...cat, label, leaves: visibleLeaves };
      })
      .filter((item): item is NonNullable<typeof item> => item !== null),
  })).filter((group) => group.items.length > 0);

  const flatCategories = availableGroups.flatMap((g) => g.items);
  const activeCategory =
    flatCategories.find((cat) => cat.leaves.some((l) => l.id === tab)) || flatCategories[0];
  const activeGroupLabel =
    availableGroups.find((g) => g.items.some((cat) => cat.id === activeCategory?.id))?.group;

  function selectCategory(catId: SettingsCategoryId) {
    const target = flatCategories.find((c) => c.id === catId);
    if (!target) return;
    if (target.leaves.some((l) => l.id === tab)) return;
    navigate(target.leaves[0].id);
  }

  useLayoutEffect(() => {
    const dlg = dialogRef.current;
    if (!open || !dlg || typeof KeyframeEffect === "undefined" || !("pseudoElement" in KeyframeEffect.prototype)
        || !CSS.supports("position-anchor", "--settings-nav-active") || matchMedia("(prefers-reduced-motion: reduce)").matches) {
      lastSelection.current = [];
      return;
    }
    // The anchor jumps to the correct final geometry. Animate the highlight
    // from its previous position without moving/reflowing the actual buttons.
    const selected = Array.from(dlg.querySelectorAll<HTMLElement>(".settings-nav-item.is-active, .settings-subtab-btn.is-active"));
    const animations: Animation[] = [];
    for (const next of selected) {
      const parent = next.parentElement?.closest<HTMLElement>('[role="tablist"]');
      const old = lastSelection.current.find(item => parent?.contains(item));
      if (!parent || !old || old === next || !next.offsetWidth) continue;
      const dx = old.offsetLeft - next.offsetLeft;
      const dy = old.offsetTop - next.offsetTop;
      animations.push(parent.animate([
        { transform: `translate(${dx}px, ${dy}px)`, opacity: .72 },
        { transform: "translate(0, 0)", opacity: 1 },
      ], { duration: 180, easing: "cubic-bezier(.22, 1, .36, 1)", pseudoElement: "::before" }));
    }
    lastSelection.current = selected;
    return () => animations.forEach(animation => animation.cancel());
  }, [open, tab]);

  useLayoutEffect(() => {
    if (!open || !isCoarseTouch) return;
    const strip = mobileStripRef.current;
    const activeBtn = strip?.querySelector<HTMLButtonElement>('button[aria-selected="true"]');
    if (!strip || !activeBtn) return;
    const motion = window.matchMedia("(prefers-reduced-motion: no-preference)").matches;
    const reveal = (behavior: ScrollBehavior) => {
      activeBtn.scrollIntoView({behavior, inline: "center", block: "nearest"});
    };
    reveal(motion ? "smooth" : "instant");
    // A different number of whole tabs fits after rotation. Native re-snapping
    // keeps the old first tab, which can hide the selected one off the right edge.
    let width = strip.clientWidth;
    const observer = new ResizeObserver(() => {
      if (width === strip.clientWidth) return;
      width = strip.clientWidth;
      reveal("instant");
    });
    observer.observe(strip);
    return () => observer.disconnect();
  }, [open, activeCategory?.id, isCoarseTouch]);

  function moveFocus(el: HTMLElement, key: string, activate: boolean) {
    const items = Array.from(el.querySelectorAll<HTMLButtonElement>("button"));
    const i = items.indexOf(document.activeElement as HTMLButtonElement);
    if (i < 0) return;
    const next = key === "Home" ? 0 : key === "End" ? items.length - 1 :
      (i + (key === "ArrowRight" || key === "ArrowDown" ? 1 : -1) + items.length) % items.length;
    items[next].focus();
    if (activate) items[next].click();
  }

  const panelAriaLabel = LEAF_LABELS[tab] || activeCategory?.label || "设置";
  const readOnlyAsset = isChatOnlyRemote && (tab === "preset" || tab === "persona" || tab === "world_info");

  return (
    <dialog
      ref={dialogRef}
      class="apple-settings-dialog"
      aria-label="设置"
      onKeyDown={e => {
        if ((e.ctrlKey || e.metaKey) && !e.altKey && !e.shiftKey && !e.isComposing && e.key.toLowerCase() === "k"
          && (e.target as Element).closest("dialog") === dialogRef.current && config && !switchingCharacterSignal.value) {
          e.preventDefault();
          setFinding(true);
        }
      }}
      onCancel={(e) => {
        // Ignore bubbling `cancel` events from nested <input type="file"> pickers when the user clicks X/Cancel.
        if (e.target !== dialogRef.current) return;
        e.preventDefault();
        requestClose();
      }}
      onPointerDown={(e) => {
        backdropPressRef.current = e.target === dialogRef.current;
      }}
      onClick={(e) => {
        const startedOnBackdrop = backdropPressRef.current;
        backdropPressRef.current = false;
        if (startedOnBackdrop && e.target === dialogRef.current) {
          requestClose();
        }
      }}
    >
      <div class="dialog-head">
        <h2 class="dialog-title">设置</h2>
        {config && <button type="button" class="settings-find-button" aria-label="搜索设置" aria-haspopup="dialog"
          aria-keyshortcuts="Control+k Meta+k" disabled={switchingCharacterSignal.value} onClick={() => setFinding(true)}>
          <NavIcon name="search" /><span>搜索设置</span><kbd>Ctrl K</kbd>
        </button>}
        <div class="settings-status-actions">
          {props.switchTarget ? <span role="status">正在切换到「{props.switchTarget}」…</span>
            : statusMsg && <span role="status">{statusMsg}</span>}
          {statusMsg && /失败|没能|无法|请检查|请稍后/.test(statusMsg) && tab !== "diagnostics" && <button onClick={() => navigate("diagnostics", true)}>查看日志</button>}
          {(modelEdit === "dirty" || dirtyCard) && <button type="button" onClick={requestClose}>取消</button>}
          <button type="button" disabled={cardBusy || switchingCharacterSignal.value || modelEdit === "saving"} onClick={() => void finishSettings()}>
            {modelEdit === "saving" || cardBusy ? "正在保存…" : modelEdit === "dirty" || dirtyCard ? "保存并完成" : "完成"}
          </button>
        </div>
      </div>

      <div class="settings-split-shell">
        {isCoarseTouch ? (
          <div class="settings-mobile-nav is-touch-strip is-v2-grouped">
            <div
              ref={mobileStripRef}
              class="settings-mobile-v2-groups"
              role="tablist"
              aria-label="设置分区"
              onKeyDown={e => {
                if (!["ArrowLeft", "ArrowRight", "ArrowUp", "ArrowDown", "Home", "End"].includes(e.key)) return;
                e.preventDefault();
                moveFocus(e.currentTarget, e.key, true);
              }}
            >
              {availableGroups.map((g) => (
                <div key={g.group} class="settings-mobile-v2-row">
                  <span class="settings-mobile-v2-group-label">{g.group}</span>
                  <div class="settings-mobile-v2-tabs">
                    {g.items.map((cat) => (
                      <button
                        key={cat.id}
                        id={`settings-touch-${cat.id}`}
                        type="button"
                        role="tab"
                        tabIndex={activeCategory?.id === cat.id ? 0 : -1}
                        aria-controls="settings-panel"
                        aria-selected={activeCategory?.id === cat.id}
                        class={`settings-mobile-v2-tab ${activeCategory?.id === cat.id ? "is-active" : ""}`}
                        onClick={() => selectCategory(cat.id)}
                      >
                        {cat.label}
                      </button>
                    ))}
                  </div>
                </div>
              ))}
            </div>
          </div>
        ) : (
          <label class="settings-mobile-nav"><span>设置分区</span><select value={activeCategory?.id || ""}
            onChange={e => {
              const next = e.currentTarget.value as SettingsCategoryId;
              if (activeCategory) e.currentTarget.value = activeCategory.id;
              selectCategory(next);
            }}>
            {availableGroups.map(g => <optgroup key={g.group} label={g.group}>
              {g.items.map(cat => <option key={cat.id} value={cat.id}>{cat.label}</option>)}
            </optgroup>)}
          </select></label>
        )}
        <nav class="settings-nav-rail" aria-label="设置分区" role="tablist" aria-orientation="vertical"
          onKeyDown={e => {
            if (!["ArrowDown", "ArrowUp", "Home", "End"].includes(e.key)) return;
            e.preventDefault();
            moveFocus(e.currentTarget, e.key, true);
          }}>
          {availableGroups.map((g) => (
            <div class="settings-nav-group" key={g.group}>
              <div class="settings-nav-group-label">{g.group}</div>
              {g.items.map((cat) => (
                <button
                  key={cat.id}
                  id={`settings-cat-${cat.id}`}
                  type="button"
                  role="tab"
                  tabIndex={activeCategory?.id === cat.id ? 0 : -1}
                  aria-controls="settings-panel"
                  aria-selected={activeCategory?.id === cat.id}
                  class={`settings-nav-item ${activeCategory?.id === cat.id ? "is-active" : ""}`}
                  onClick={() => selectCategory(cat.id)}
                >
                  <NavIcon name={cat.id} />
                  {cat.label}
                </button>
              ))}
            </div>
          ))}
        </nav>

        <div ref={contentRef} class="settings-content-pane scroller" id="settings-panel" role="tabpanel" tabIndex={0} aria-label={panelAriaLabel} inert={switchingCharacterSignal.value}>
          {activeCategory && (
            <SettingsPageHeader
              categoryId={activeCategory.id}
              groupLabel={activeGroupLabel}
              title={activeCategory.label}
              guide={getSettingsLeafGuide(tab, isRemote, config?.memory_settings?.engine_version)}
              guideLabel={activeCategory.leaves.find((l) => l.id === tab)?.label || activeCategory.label}
              subTabs={activeCategory.leaves}
              activeSubTab={tab}
              onSelectSubTab={(leafId) => navigate(leafId)}
            />
          )}
          <div key={tab} class="settings-tab-stage" data-nav-dir={navDir}>
          {tabLoad?.tab === tab && tabLoad.state === "slow" && (
            <p class="panel-note" role="status">正在读取{tabLoad.label}…</p>
          )}
          {tabLoad?.tab === tab && tabLoad.state === "error" && (
            <div class="bgm-error" role="alert">
              未能读取{tabLoad.label}。
              <button type="button" onClick={() => setTabReloadTick((v) => v + 1)}>重新读取{tabLoad.label}</button>
            </div>
          )}
          {config && (tab === "interface" || tab === "background") && (
            <InterfaceTab key={tab} page={tab} config={config} themes={themes} activePack={props.themePack} updateCfg={updateCfg} flashStatus={flashStatus} onThemesUpdated={onThemesUpdated} />
          )}
          {open && config && (tab === "avatar" || tab === "stage") && (
            <AvatarTab key={tab} page={tab} activePack={props.themePack}
              config={config}
              themes={themes}
              avatars={effectiveAvatars}
              avatarManifests={effectiveManifests}
              stageStatus={avatarStageStatus || { loading: false, loadedName: "", fps: 0, motionName: null, error: "" }}
              updateCfg={updateCfg}
              flashStatus={flashStatus}
              onThemesUpdated={onThemesUpdated}
              onRefreshAvatars={async () => {
                const r = await refreshAvatars();
                if (r) {
                  setAvatars(r.adapters);
                  setAvatarManifests(r.manifests);
                }
              }}
              onPlayMotion={(m) => onPlayAvatarMotion?.(m)}
              onStopMotion={() => onStopAvatarMotion?.()}
              onResetPose={() => onResetAvatarPose?.()}
              onTriggerCue={(k) => onTriggerAvatarCue?.(k)}
            />
          )}
          {tab === "sessions" && (
            <SessionsTab key={characterId} character={characterId || ""} canManage={!isChatOnlyRemote}
              session={session} sessions={sessions} branches={branches} onSelectSession={onSelectSession} onSessionReload={onSessionReload} onSessionsChanged={onSessionsChanged} flashStatus={flashStatus} />
          )}
          {open && config && tab === "model" && (
            isChatOnlyRemote ? (
              <section class="settings-group" aria-label="对话模型">
                <div class="setting-row-between">
                  <h3 class="section-heading">对话模型</h3>
                  <span class="pill-badge">畅聊安全模式</span>
                </div>
                <p class="panel-note">
                  当前使用默认模型：<code class="mono">{config.active_provider_id} / {config.active_model_id}</code>
                </p>
                <div class="remote-locked-notice" role="status">
                  当前处于「畅聊安全」模式，模型服务商列表、接口地址与 API 密钥配置已锁定。请在电脑端「设置 → 远程访问」为该设备开启「允许完整管理」后操作。
                </div>
              </section>
            ) : (
              <ModelTab config={config} session={session} providers={providers} templates={templates} protocols={protocols} setProviders={setProviders} updateCfg={updateCfg} onSessionReload={onSessionReload} flashStatus={flashStatus}
                editor={modelEditor} setEditState={setModelEdit} beforeChange={beforeModelChange} />
            )
          )}
          {readOnlyAsset && (
            <section class="settings-group" aria-label={panelAriaLabel}>
              <h3 class="section-heading">{panelAriaLabel}</h3>
              {tab === "preset" && activePreset && <p>当前预设 · {activePreset.name}</p>}
              {tab === "persona" && editingPersona && <p>{editingPersona.name}　{editingPersona.description}</p>}
              {tab === "world_info" && worldInfo && <p>{worldInfo.name} · 共 {worldInfo.entries.length} 条设定</p>}
              <div class="remote-locked-notice" role="status">
                当前设备仅可查看{panelAriaLabel}摘要。如需更改，请在电脑端操作。
              </div>
            </section>
          )}
          {config && tab === "preset" && !readOnlyAsset && (
            <PresetTab config={config} updateCfg={updateCfg} session={session} presets={presets} activePreset={activePreset} setPresets={setPresets} setActivePreset={editPreset}
              beginPresetChoice={beginPresetChoice} capturePresetChoice={capturePresetChoice} activatePreset={activatePreset} flashStatus={flashStatus} />
          )}
          {tab === "card" && <CardTab readOnly={isChatOnlyRemote} card={card} savedCard={savedCard} setCard={setCard} writeCard={writeCard} cardBusy={cardBusy} replacing={replacingCard}
            discardDraft={() => { forgetDraft(); if (savedCard) loadCard(savedCard); }}
            voiceLoading={health?.tts_loading}
            flashStatus={flashStatus} switchNotice={props.switchNotice}
            onSwitchCharacter={(id) => props.onSwitchCharacter(id, null)} />}
          {tab === "persona" && !readOnlyAsset && (
            <PersonaTab session={session} personas={personas} editingPersona={editingPersona} setPersonas={setPersonas}
              setEditingPersona={setEditingPersona} onSessionReload={onSessionReload} flashStatus={flashStatus}
              onSessionsChanged={onSessionsChanged} onSelectSession={onSelectSession} onClose={onClose} />
          )}
          {tab === "world_info" && !readOnlyAsset && <WorldInfoTab worldInfo={worldInfo} setWorldInfo={setWorldInfo} writeBook={writeBook} busy={bookBusy} />}
          {config && tab === "quick" && <QuickRepliesTab config={config} updateCfg={updateCfg} flashStatus={flashStatus} />}
          {open && config && tab === "memory" && (
            <MemoryTab config={config} health={health} session={session} memStatus={memStatus} capsules={capsules} setMemStatus={setMemStatus} setCapsules={setCapsules} updateCfg={updateCfg} flashStatus={flashStatus}
              onSelectSession={onSelectSession}
              onOpenSource={target=>target==="chat"?requestClose():navigate(target,true)}
              character={characterId || ""} sessions={sessions} legacyReadOnly={isChatOnlyRemote} reloadSession={() => {onSessionReload();onSessionsChanged();}} />
          )}
          {open && config && tab === "context" && (characterId ?
            <ContextWorkbench key={JSON.stringify([characterId,session?.id,session?.active_branch_id])}
              character={characterId} sessionId={session?.id ?? null} config={config} updateCfg={updateCfg}
              leaveGuard={workbenchLeave} /> : <p>正在读取角色…</p>)}
          {open && config && tab === "remote" && (
            <RemoteTab
              config={config}
              updateCfg={updateCfg}
              flashStatus={flashStatus}
              remoteSession={effectiveRemoteSession}
              onRemoteStatusChanged={onRemoteStatusChanged}
              onRemoteLogout={onRemoteLogout}
              onOpenCallSettings={() => navigate("call", true)}
            />
          )}
          {open && tab === "plugins" && (
            isChatOnlyRemote ? (
              <section class="settings-group" aria-label="插件管理">
                <div class="setting-row-between">
                  <h3 class="section-heading">插件管理</h3>
                  <span class="pill-badge">畅聊安全模式</span>
                </div>
                <div class="remote-locked-notice" role="status">
                  当前处于「畅聊安全」模式，插件导入、启停与卸载已锁定。请在电脑端「设置 → 远程访问」为该设备开启「允许完整管理」后使用。
                </div>
              </section>
            ) : (
              <PluginsTab onChanged={props.onPluginsChanged} onPlay={onPlayAuditionUrl} />
            )
          )}
          {open && tab === "diagnostics" && (
            isChatOnlyRemote ? (
              <section class="settings-group" aria-label="日志与诊断">
                <div class="setting-row-between">
                  <h3 class="section-heading">日志与诊断</h3>
                  <span class="pill-badge">畅聊安全模式</span>
                </div>
                <div class="remote-locked-notice" role="status">
                  当前处于「畅聊安全」模式，运行日志与系统性能诊断已锁定。请在电脑端「设置 → 远程访问」为该设备开启「允许完整管理」后查看。
                </div>
              </section>
            ) : (
              <DiagnosticsTab />
            )
          )}
          {open && config && tab === "about" &&
            <AboutTab key={characterId} remote={isRemote} updateCfg={updateCfg} />}
          {open && config && activeCharacterSignal.value && tab === "songs" &&
            <SongbookSection key={activeCharacterSignal.value.id} character={activeCharacterSignal.value.id} settings={config.singing_settings} />}
          {open && config && props.liveCompanion && tab === "call" && (
            <CallSettingsTab companion={props.liveCompanion} config={config} updateCfg={updateCfg} flashStatus={flashStatus} />
          )}
          {open && config && props.liveCompanion && tab === "vision" && (
            <VisionSettingsTab companion={props.liveCompanion} onOpenModel={() => navigate("model", true)} />
          )}
          {config && tab === "bgm" && <BgmSettingsSection settings={config.bgm_settings} />}
          {open && config && tab === "voice" && (
            <VoiceTab config={config} emotions={emotions} soundboard={soundboard} health={health} setEmotions={setEmotions}
              saving={savingRecipe} setSaving={setSavingRecipe}
              updateCfg={updateCfg} flashStatus={flashStatus} onPlayAuditionUrl={onPlayAuditionUrl}
              onPlayAuditionSequence={onPlayAuditionSequence} onStopAudition={props.onStopAudition}
              onPrepareAudition={props.onPrepareAudition} />
          )}
          </div>
        </div>
      </div>
      {open && finding && <SettingsFinder categories={flatCategories} remote={isRemote}
        memoryEngine={config?.memory_settings?.engine_version} close={() => setFinding(false)}
        choose={id => {
          setFinding(false);
          if (id === tab && contentRef.current) contentRef.current.scrollTop = 0;
          navigate(id, true);
        }} />}
      {open && pendingChange && <UnsavedChanges change={pendingChange} close={() => setPendingChange(null)} />}
    </dialog>
  );
}
