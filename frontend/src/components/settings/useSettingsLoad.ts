import { useEffect, useLayoutEffect, useMemo, useRef, useState } from "preact/hooks";
import { useAssetDraft } from "../../hooks/useAssetDraft";
import { api } from "../../services/api";
import { snapshotForProviders } from "../../services/apiAssets";
import {
  activeCharacterSignal, avatarAdaptersSignal, avatarManifestsSignal, captureCharacterContext,
  commitProviderSnapshot, configAccessRevision, configSignal, refreshAvatars, switchingCharacterSignal,
} from "../../state/appStore";
import type {
  AvatarAdapterDescriptor, AvatarManifestItem, CapsuleItem, CharacterCard, MemoryStatusInfo,
  PersonaItem, PresetDetail, PresetSummary, ProtocolSpec, ProviderItem, ProviderTemplate,
  SessionInfo, UserConfig, WorldInfoBook,
} from "../../types";
import type { SettingsPatch } from "./SettingsShared";
import { LEAF_LABELS, type SettingsTabId } from "./settingsNavigation";

interface SettingsLoadOptions {
  open: boolean;
  tab: SettingsTabId;
  config: UserConfig | null;
  session: SessionInfo | null;
  characterId?: string;
  initialCard?: CharacterCard | null;
  isRemote: boolean;
  isChatOnlyRemote: boolean;
  onSessionReload: () => void;
  updateCfg: (patch: SettingsPatch) => Promise<void>;
  flashStatus: (message: string) => void;
}

// Card updates use immutable path copies. Compare only changed subtrees, including
// when a restored draft has fresh references but identical nested data.
export function cardComparator(saved: CharacterCard | null) {
  const equal = new WeakMap<object, object>();
  function same(a: unknown, b: unknown): boolean {
    if (Object.is(a, b)) return true;
    if (!a || !b || typeof a !== "object" || typeof b !== "object" || Array.isArray(a) !== Array.isArray(b)) return false;
    if (equal.get(a) === b) return true;
    const keys = Object.keys(a);
    if (keys.length !== Object.keys(b).length || !keys.every(key => Object.hasOwn(b, key)
        && same((a as Record<string, unknown>)[key], (b as Record<string, unknown>)[key]))) return false;
    equal.set(a, b);
    return true;
  }
  return (draft: CharacterCard | null) => !!draft && !same(draft.data, saved?.data);
}

export function useSettingsLoad({
  open, tab, config, session, characterId, initialCard, isRemote, isChatOnlyRemote,
  onSessionReload, updateCfg, flashStatus,
}: SettingsLoadOptions) {
  const currentPack = captureCharacterContext();
  const accessRevision = configAccessRevision;
  const providers = isChatOnlyRemote ? [] : configSignal.value?.providers ?? [];
  const providerReads = useRef(0);
  const [templates, setTemplates] = useState<ProviderTemplate[]>();
  const [protocols, setProtocols] = useState<ProtocolSpec[]>();
  function setProviders(next: ProviderItem[]) {
    // Stop the old editor before its subsequent direct spread into configSignal.
    if (isChatOnlyRemote || accessRevision !== configAccessRevision || !currentPack()) {
      throw new DOMException("模型服务权限已变更", "AbortError");
    }
    ++providerReads.current;
    const snapshot = snapshotForProviders(next);
    commitProviderSnapshot(snapshot, {accessRevision});
    // Keep that spread consistent with same-origin credential inheritance.
    snapshot.providers = configSignal.peek()?.providers ?? [];
  }
  const [presets, setPresets] = useState<PresetSummary[]>([]);
  const [activePreset, setActivePreset] = useState<PresetDetail | null>(null);
  const presetRead = useRef<AbortController | null>(null);
  const presetChoice = useRef(0);
  const presetEdits = useRef(0);
  const presetWrites = useRef(Promise.resolve());
  const [card, editCard, writeCard, cardBusy, loadCard, savedCard, replacingCard] = useAssetDraft<CharacterCard>(
    initialCard || null, flashStatus, (latest, result) => {
      const next = {...latest, _meta: result._meta};
      storeCardDraft(next);
      return next;
    });
  const draftKey = !isRemote && characterId ? "yt:card-draft:" + characterId : "";
  const isDirty = useMemo(() => cardComparator(savedCard), [savedCard]);
  const dirtyCard = useMemo(() => isDirty(card), [card, isDirty]);
  const [conflict, setConflict] = useState<CharacterCard | null>(null);
  const pendingDraft = useRef<{timer: number; flush: () => void}>();
  function forgetDraft() {
    window.clearTimeout(pendingDraft.current?.timer);
    pendingDraft.current = undefined;
    try { if (draftKey) sessionStorage.removeItem(draftKey); } catch { /* Browser storage disabled */ }
  }
  function discardDraft() {
    forgetDraft();
    setConflict(null);
    if (savedCard) loadCard(savedCard);
  }
  function setCard(next: CharacterCard) {
    editCard(next);
    storeCardDraft(next);
  }
  function storeCardDraft(next: CharacterCard) {
    if (!draftKey) return;
    window.clearTimeout(pendingDraft.current?.timer);
    const flush = () => {
      window.clearTimeout(pendingDraft.current?.timer);
      pendingDraft.current = undefined;
      try { sessionStorage.setItem(draftKey, JSON.stringify(next)); }
      catch { flashStatus("浏览器无法暂存草稿，请在刷新前保存角色档案。"); }
    };
    pendingDraft.current = {timer: window.setTimeout(flush, 300), flush};
  }
  useLayoutEffect(() => {
    const flush = () => pendingDraft.current?.flush();
    window.addEventListener("pagehide", flush);
    return () => { window.removeEventListener("pagehide", flush); flush(); };
  }, [draftKey]);
  useLayoutEffect(() => {
    if (savedCard && !dirtyCard) { forgetDraft(); setConflict(null); }
  }, [savedCard, dirtyCard]);
  function saveCardDraft() {
    if (!card) return Promise.resolve(true);
    return writeCard(async () => {
      try {
        const saved = await api.saveCharacter(card, characterId);
        if (currentPack()) setConflict(null);
        return saved;
      } catch (error) {
        if (currentPack() && (error as {status?: number})?.status === 409) {
          const server = await api.getCharacter(undefined, characterId).catch(() => null);
          if (currentPack()) setConflict(server);
        }
        throw error;
      }
    }, "角色档案已保存", "保存角色档案失败，请重试。");
  }
  function resolveConflict(keepLocal: boolean) {
    if (!conflict || !card || cardBusy) return;
    loadCard(conflict);
    if (keepLocal) setCard({...card, _meta: conflict._meta});
    else forgetDraft();
    setConflict(null);
    flashStatus(keepLocal ? "已保留本地草稿，请核对后保存。" : "已载入服务器档案。");
  }
  const [personas, setPersonas] = useState<PersonaItem[]>([]);
  const personaId = session?.persona_id || "default_user";
  const identity = useMemo(() => ({characterId, session: session?.id, personaId}), [characterId, session?.id, personaId]);
  const [selected, select] = useState<{identity: typeof identity; id: string}>();
  const [drafts, setDrafts] = useState(() => new Map<string, PersonaItem>());
  const editorId = selected?.identity === identity ? selected.id : personaId;
  const editingPersona = drafts.get(editorId) ?? personas.find(row => row.id === editorId) ?? null;
  function selectPersona(id: string) { select({identity, id}); }
  function setEditingPersona(next: PersonaItem) { setDrafts(prev => new Map(prev).set(next.id, next)); }
  function clearPersonaDraft(id: string, submitted?: PersonaItem) {
    setDrafts(prev => {
      if (submitted && prev.get(id) !== submitted) return prev;
      const next = new Map(prev);
      next.delete(id);
      return next;
    });
  }
  const [worldInfo, setWorldInfo, writeBook, bookBusy] = useAssetDraft<WorldInfoBook>(null, flashStatus);
  const [avatars, setAvatars] = useState<AvatarAdapterDescriptor[]>([]);
  const [avatarManifests, setAvatarManifests] = useState<AvatarManifestItem[]>([]);
  const [tabLoad, setTabLoad] = useState<{ tab: SettingsTabId; state: "pending" | "slow" | "error"; label: string } | null>(null);
  const [tabReloadTick, setTabReloadTick] = useState(0);

  // A new read gets a distinct token even on A → B → A or a retry after failure.
  const memoryScope = useMemo(() => ({characterId, sessionId: session?.id, branchId: session?.active_branch_id}),
    [characterId, session?.id, session?.active_branch_id, open, tab, tabReloadTick,
      config?.memory_settings?.engine_version, switchingCharacterSignal.value, isChatOnlyRemote, accessRevision]);
  const [legacy, setLegacy] = useState<{scope: typeof memoryScope; capsules: CapsuleItem[]; status: MemoryStatusInfo}>();
  const capsules = legacy?.scope === memoryScope ? legacy.capsules : [];
  const memStatus = legacy?.scope === memoryScope ? legacy.status : null;
  function setCapsules(next: CapsuleItem[] | ((prev: CapsuleItem[]) => CapsuleItem[])) {
    setLegacy(prev => prev?.scope !== memoryScope ? prev : {...prev,
      capsules: typeof next === "function" ? next(prev.capsules) : next});
  }
  function setMemStatus(status: MemoryStatusInfo) {
    setLegacy(prev => prev?.scope !== memoryScope ? prev : {...prev, status});
  }

  function cancelPresetRead() {
    if (presetRead.current) {
      presetRead.current.abort();
      presetRead.current = null;
      setTabLoad(null);
    }
  }

  function editPreset(next: PresetDetail | null) {
    cancelPresetRead();
    presetEdits.current++;
    setActivePreset(next);
  }

  function capturePresetChoice() {
    // Starting another write also supersedes an older operation against
    // the same edit, even when neither operation has returned yet.
    const edit = ++presetEdits.current;
    const revision = presetChoice.current;
    const current = captureCharacterContext(session?.id ?? null);
    return () => presetChoice.current === revision && presetEdits.current === edit && current();
  }

  function beginPresetChoice() {
    cancelPresetRead();
    presetChoice.current++;
    return capturePresetChoice();
  }

  function activatePreset(detail: PresetDetail, current: () => boolean) {
    if (!current()) return Promise.resolve();
    const write = presetWrites.current.then(async () => {
      if (!current()) return;
      if (session) {
        await api.patchSession(session.id, { preset_id: detail.id });
        if (!current()) return;
      }
      try {
        await updateCfg({ active_preset_id: detail.id });
      } catch (error) {
        if (session && current() && session.preset_id !== detail.id) {
          await api.patchSession(session.id, {preset_id: session.preset_id}).catch(() => onSessionReload());
        }
        throw error;
      }
      if (!current()) return;
      setActivePreset(detail);
      if (session) onSessionReload();
    });
    presetWrites.current = write.catch(() => {});
    return write;
  }

  useEffect(() => {
    if (isChatOnlyRemote) {
      setLegacy(undefined);
      setTemplates(undefined);
      setProtocols(undefined);
    }
    if (!open || !currentPack()) {
      setTabLoad(null);
      return;
    }
    const controller = new AbortController();
    const { signal } = controller;
    const current = () => !signal.aborted && currentPack() && accessRevision === configAccessRevision;
    setTabLoad(null);

    async function runTabLoad(label: string, task: () => Promise<void>) {
      setTabLoad({ tab, state: "pending", label });
      const delay = window.setTimeout(() => {
        if (current()) setTabLoad({ tab, state: "slow", label });
      }, 200);
      const cancelDelay = () => window.clearTimeout(delay);
      signal.addEventListener("abort", cancelDelay, { once: true });
      try {
        await task();
        if (current()) setTabLoad(null);
      } catch (error) {
        if (current()) setTabLoad(error instanceof DOMException && error.name === "AbortError"
          ? null : { tab, state: "error", label });
      } finally {
        cancelDelay();
        signal.removeEventListener("abort", cancelDelay);
      }
    }

    if (tab === "avatar" || tab === "stage") {
      void runTabLoad("形象与衣装", async () => {
        const r = await refreshAvatars({ signal, throwOnError: true });
        if (!r || !current()) return;
        setAvatars(r.adapters);
        setAvatarManifests(r.manifests);
      });
    } else if (tab === "model" && !isChatOnlyRemote) {
      const request = ++providerReads.current;
      const baseline = configSignal.peek()?.providers;
      void runTabLoad("模型服务", async () => {
        await Promise.all([
          api.listProviders(signal).then(snapshot => {
            if (current() && request === providerReads.current && baseline === configSignal.peek()?.providers) {
              commitProviderSnapshot(snapshot, {accessRevision});
            }
          }),
          templates ?? api.getProviderTemplates(signal).then(t => {
            if (current()) setTemplates(t.templates ?? []);
          }),
          protocols ?? api.getLlmProtocols(signal).then(pr => {
            if (current()) setProtocols(pr.protocols ?? []);
          }),
        ]);
      });
    } else if (tab === "preset") {
      const revision = presetChoice.current;
      presetRead.current = controller;
      void runTabLoad("预设", async () => {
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
      void runTabLoad(LEAF_LABELS.card, async () => {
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
      void runTabLoad("用户人设", async () => {
        const r = await api.listPersonas(signal);
        if (!current()) return;
        const list = r.personas || [];
        setPersonas(list);
      });
    } else if (tab === "world_info" && !worldInfo) {
      void runTabLoad(LEAF_LABELS.world_info, async () => {
        const w = await api.getWorldInfo(signal, characterId);
        if (current()) setWorldInfo(w);
      });
    } else if (tab === "memory" && session && config?.memory_settings?.engine_version === "legacy") {
      void runTabLoad("对话记忆", async () => {
        const [c, st] = await Promise.all([
          api.listCapsules(session.id, session.active_branch_id, signal),
          api.getMemoryStatus(session.id, session.active_branch_id, signal),
        ]);
        if (!current()) return;
        if (!Array.isArray(c.capsules) || !st) throw new Error("记忆数据不完整");
        setLegacy({scope: memoryScope, capsules: c.capsules, status: st});
      });
    }
    return () => {
      controller.abort();
      if (presetRead.current === controller) presetRead.current = null;
    };
  }, [memoryScope]);

  const effectiveAvatars = avatarAdaptersSignal.value.length > 0 ? avatarAdaptersSignal.value : avatars;
  const effectiveManifests = avatarManifestsSignal.value.length > 0 ? avatarManifestsSignal.value : avatarManifests;

  async function onRefreshAvatars() {
    const r = await refreshAvatars();
    if (r && currentPack()) {
      setAvatars(r.adapters);
      setAvatarManifests(r.manifests);
    }
  }

  const reloadTab = () => setTabReloadTick(value => value + 1);
  return {
    tabLoad, reloadTab, effectiveAvatars, effectiveManifests, onRefreshAvatars,
    providers, setProviders, templates: templates ?? [], protocols: protocols ?? [],
    presets, setPresets, activePreset, editPreset, beginPresetChoice, capturePresetChoice, activatePreset,
    card, savedCard, setCard, writeCard, cardBusy, replacingCard, dirtyCard, saveCardDraft, discardDraft, conflict, resolveConflict,
    personas, setPersonas, editingPersona, setEditingPersona, selectPersona, clearPersonaDraft, worldInfo, setWorldInfo, writeBook, bookBusy,
    capsules, setCapsules, memStatus, setMemStatus,
  };
}
