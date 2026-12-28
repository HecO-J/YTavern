import { useCallback, useLayoutEffect, useRef, useState } from "preact/hooks";
import type { SettingsTab } from "../components/SettingsDrawer";
import { api } from "../services/api";
import { soundboardUrl } from "../services/apiAssets";
import type { AudioQueuePlayer } from "../services/audioQueue";
import { stopSinging } from "../services/singingControls";
import {
  activeCharacterSignal, activeSessionSignal, beginCharacterSwitch, captureCharacterContext,
  characterGeneration, characterSoundsSignal, charactersSignal, configSignal, speechActiveSignal,
  patchCurrentConfig, statusNoticeSignal, switchingCharacterSignal,
} from "../state/appStore";
import type { CharacterCard } from "../types";
import { uiError } from "../utils/uiError";
import type { SwitchRecovery, useWorkspaceBootstrap } from "./useWorkspaceBootstrap";

interface SwitchOptions {
  workspace: ReturnType<typeof useWorkspaceBootstrap>;
  audioPlayer: AudioQueuePlayer;
  authorNoteDraft: string;
  authorNoteOpen: boolean;
  setSettingsTab: (tab: SettingsTab) => void;
  remoteLocked: boolean;
}

export function useCharacterSwitch({
  workspace: { invalidateWorkspace, resetWorkspace, retryLoad, loadCharacter },
  audioPlayer, authorNoteDraft, authorNoteOpen, setSettingsTab, remoteLocked,
}: SwitchOptions) {
  const [switchTarget, setSwitchTarget] = useState("");
  const note = useRef({ authorNoteDraft, authorNoteOpen });
  note.current = { authorNoteDraft, authorNoteOpen };
  const pluginRefresh = useRef(0);
  useLayoutEffect(() => {
    if (remoteLocked) setSwitchTarget("");
    return () => { ++pluginRefresh.current; };
  }, [remoteLocked]);

  const switchCharacter = useCallback(async (id: string, card: CharacterCard | null = null,
      observed?: Awaited<ReturnType<typeof api.getActiveCharacter>>) => {
    const previousId = activeCharacterSignal.peek()?.id;
    if (remoteLocked || switchingCharacterSignal.peek() || id === previousId) return;
    const previousChatId = activeSessionSignal.peek()?.id;
    const { authorNoteDraft: draft, authorNoteOpen: noteOpen } = note.current;
    setSwitchTarget(observed?.display_name || charactersSignal.peek().find(pack => pack.id === id)?.display_name || id);
    beginCharacterSwitch();
    const generation = characterGeneration.peek();
    invalidateWorkspace();
    window.dispatchEvent(new Event("tavern:companion-stop"));
    stopSinging("switch");
    if (audioPlayer.stopAllMedia) audioPlayer.stopAllMedia();
    else audioPlayer.abortAll();
    try {
      let recovery: SwitchRecovery | null = null;
      let switched: Awaited<ReturnType<typeof api.switchActiveCharacter>> | null = null;
      try {
        switched = observed ? {character: observed, health: await api.health(), ok: true} : await api.switchActiveCharacter(id);
      } catch (error) {
        // A lost HTTP response does not tell us whether the server applied the switch.
        if (generation !== characterGeneration.peek()) return;
        recovery = { previousId, requestedId: id, reason: uiError("请重新选择角色。", error),
          sessionId: previousChatId, note: draft, noteOpen, card };
      }
      if (generation !== characterGeneration.peek()) return;
      resetWorkspace(switched, recovery);
      setSettingsTab(observed ? "plugins" : "card");
      await retryLoad();
    } finally {
      if (generation === characterGeneration.peek()) {
        setSwitchTarget("");
        switchingCharacterSignal.value = false;
      }
    }
  }, [remoteLocked, invalidateWorkspace, audioPlayer, resetWorkspace, setSettingsTab, retryLoad]);

  const refreshAfterPluginChange = useCallback(async () => {
    const current = captureCharacterContext();
    if (remoteLocked || !current()) return;
    const request = ++pluginRefresh.current;
    const observed = await api.getActiveCharacter();
    if (request !== pluginRefresh.current || !current()) return;
    if (observed.id !== activeCharacterSignal.peek()?.id) await switchCharacter(observed.id, null, observed);
    else await loadCharacter(activeSessionSignal.peek()?.id);
  }, [remoteLocked, switchCharacter, loadCharacter]);

  return { switchTarget, switchCharacter, refreshAfterPluginChange };
}

export function useCornerPet() {
  const mascotAudio = useRef<HTMLAudioElement | null>(null);
  const [mascotPlaying, setMascotPlaying] = useState(false);
  const currentPack = captureCharacterContext();
  const characterId = activeCharacterSignal.value?.id;
  const stop = useCallback(() => {
    const audio = mascotAudio.current;
    mascotAudio.current = null;
    if (audio) {
      audio.onpause = audio.onended = audio.onerror = null;
      audio.pause();
      setMascotPlaying(false);
    }
  }, []);
  useLayoutEffect(() => stop, [characterGeneration.value, characterId, stop]);

  const onTapSfx = () => {
    if (!currentPack() || !characterId || speechActiveSignal.peek() ||
        configSignal.peek()?.voice_settings?.allow_soundboard === false) return;
    const clip = Object.values(characterSoundsSignal.peek()).flat()[0];
    if (!clip) return;
    stop();
    const audio = new Audio(soundboardUrl(clip, characterId));
    mascotAudio.current = audio;
    audio.volume = 0.4;
    const finish = () => {
      if (mascotAudio.current === audio) {
        mascotAudio.current = null;
        setMascotPlaying(false);
      }
    };
    audio.onpause = audio.onended = audio.onerror = finish;
    setMascotPlaying(true);
    void audio.play().catch(finish);
  };

  const update = async (hide: boolean) => {
    const config = configSignal.peek();
    if (!config || !currentPack()) return;
    try {
      const theme_settings = hide ? { show_corner_mascot: false }
        : { corner_mascot_stroll: !(config.theme_settings?.corner_mascot_stroll ?? true) };
      await patchCurrentConfig({ theme_settings }, currentPack);
    } catch (err) {
      if (currentPack()) statusNoticeSignal.value = uiError(hide ? "隐藏挂件失败，请重试。" : "更新挂件设置失败，请重试。", err);
    }
  };
  return { mascotPlaying, onTapSfx, onToggleStroll: () => update(false), onHide: () => update(true) };
}
