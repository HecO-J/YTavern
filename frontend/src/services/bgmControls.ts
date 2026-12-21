import { batch, effect, signal } from "@preact/signals";
import {
  activeCharacterSignal, bgmCurrentTrackIdSignal, bgmPlayingSignal, bgmRequestedSignal, bgmTracksSignal,
  configSignal, isSingingSignal, isSpeakingSignal, statusNoticeSignal, switchingCharacterSignal,
} from "../state/appStore";
import type { BgmSettings, BgmTrackItem } from "../types";
import { uiError } from "../utils/uiError";
import { api } from "./api";
import { BgmAudioPlayer, type BgmPlaybackState } from "./bgmPlayer";
import { pendingSong, songPreparing, songSettling } from "./singingControls";

const libraryLoaded = signal(false);
export const bgmLibraryErrorSignal = signal("");
let listRequest = 0;
let playlistGeneration = 0;
let initialized = false;
let pendingRemember: { enabled: boolean } | undefined;
export let bgmPlayer: BgmAudioPlayer;

function currentCharacterId(): string | undefined {
  return activeCharacterSignal.peek()?.id || undefined;
}

function applyPlaylist(tracks: BgmTrackItem[]) {
  batch(() => {
    bgmPlayer.setPlaylist(tracks);
    bgmTracksSignal.value = tracks;
  });
}

export async function deleteBgmTrack(id: string): Promise<void> {
  const generation = playlistGeneration;
  await api.deleteBgm(id, currentCharacterId());
  if (generation !== playlistGeneration) return;
  ++listRequest;
  applyPlaylist(bgmTracksSignal.peek().filter(track => track.id !== id));
}

export async function addSongTrackToBgm(songId: string, track: "instrumental" | "full"): Promise<BgmTrackItem> {
  const generation = playlistGeneration;
  const entry = await api.addBgmFromSong(songId, track, "", currentCharacterId());
  if (generation === playlistGeneration) await refreshBgmTracks().catch(() => {});
  return entry;
}

export async function refreshBgmTracks(): Promise<void> {
  const request = ++listRequest;
  const cid = currentCharacterId();
  try {
    const tracks = await api.listBgm(cid);
    if (request === listRequest) batch(() => {
      applyPlaylist(tracks);
      bgmLibraryErrorSignal.value = "";
      libraryLoaded.value = true;
    });
  } catch (error) {
    if (request === listRequest) bgmLibraryErrorSignal.value = uiError("歌单没能打开，请重试。", error);
    throw error;
  }
}

export async function updateBgmSettings(patch: Partial<BgmSettings>): Promise<void> {
  const generation = playlistGeneration;
  const state = patch.remember_last === undefined ? patch : {
    ...patch,
    last_track_id: patch.remember_last ? bgmCurrentTrackIdSignal.peek() : "",
    enabled: patch.remember_last && bgmRequestedSignal.peek(),
  };
  const preference = patch.remember_last === undefined ? undefined : { enabled: patch.remember_last };
  if (preference) pendingRemember = preference;
  try {
    const result = await api.patchConfig({ bgm_settings: state }, currentCharacterId());
    if (generation !== playlistGeneration) return;
    const current = configSignal.peek();
    if (current && result.bgm_settings) configSignal.value = { ...current, bgm_settings: result.bgm_settings };
  } finally {
    if (preference && preference === pendingRemember) pendingRemember = undefined;
  }
}

function publishPlayback({ trackId, playing, wantsPlayback }: BgmPlaybackState) {
  const changed = bgmCurrentTrackIdSignal.peek() !== trackId || bgmRequestedSignal.peek() !== wantsPlayback;
  batch(() => {
    bgmCurrentTrackIdSignal.value = trackId;
    bgmPlayingSignal.value = playing;
    bgmRequestedSignal.value = wantsPlayback;
  });
  if (initialized && changed && (pendingRemember?.enabled ?? configSignal.peek()?.bgm_settings?.remember_last)) {
    const generation = playlistGeneration;
    void updateBgmSettings({ last_track_id: trackId, enabled: wantsPlayback }).catch(error => {
      if (generation !== playlistGeneration) return;
      statusNoticeSignal.value = uiError("背景音乐的播放状态没能保存。", error);
    });
  }
}

export function connectBgmPlayer() {
  bgmPlayer = new BgmAudioPlayer({
    audioUrl: id => api.bgmAudioUrl(id, currentCharacterId()),
    onState: publishPlayback,
    onError: message => { statusNoticeSignal.value = message; },
  });
  const syncTray = () => {
    const root = document.documentElement;
    const tray = root.dataset?.trayHidden;
    bgmPlayer.setExternalPause("tray", tray === undefined ? root.hasAttribute("data-desktop-hidden") : tray === "true");
  };
  const unlock = () => { void bgmPlayer.unlock(); };
  syncTray();
  window.addEventListener("desktopvisibilitychange", syncTray);
  window.addEventListener("click", unlock, true);
  window.addEventListener("keydown", unlock, true);

  const stopSinging = effect(() => {
    const hold = songPreparing.value || isSingingSignal.value || songSettling.value;
    // Switching from preparation to singing and from singing to its release
    // updates separate signals. Do not briefly restart BGM between the two.
    let stale = false;
    queueMicrotask(() => { if (!stale) bgmPlayer.setExternalPause("singing", hold); });
    return () => { stale = true; };
  });
  const stopDucking = effect(() => bgmPlayer.setDucking(isSpeakingSignal.value || !!pendingSong.value,
    configSignal.value?.bgm_settings?.duck_ratio));
  const stopPreferences = effect(() => {
    const settings = configSignal.value?.bgm_settings;
    if (!settings) return;
    bgmPlayer.setVolume(settings.volume);
    bgmPlayer.setLoopMode(settings.loop_mode);
  });
  const stopRestore = effect(() => {
    const settings = configSignal.value?.bgm_settings;
    if (initialized || !settings || !libraryLoaded.value) return;
    const remembered = settings.remember_last && bgmTracksSignal.peek().some(t => t.id === settings.last_track_id);
    if (remembered) bgmPlayer.select(settings.last_track_id);
    initialized = true;
    if (remembered && settings.enabled) void bgmPlayer.play(settings.last_track_id);
  });

  let previousCharacter: string | null = null;
  const stopCharSwitch = effect(() => {
    const switching = switchingCharacterSignal.value;
    const cid = switching ? "" : (activeCharacterSignal.value?.id || "");
    if (previousCharacter === null) {
      previousCharacter = cid;
      if (!switching) void refreshBgmTracks().catch(() => { /* The library provides an inline retry. */ });
      return;
    }
    if (cid === previousCharacter) return;
    previousCharacter = cid;
    ++playlistGeneration;
    ++listRequest;
    pendingRemember = undefined;
    bgmLibraryErrorSignal.value = "";
    initialized = false;
    libraryLoaded.value = false;
    bgmPlayer.pause();
    applyPlaylist([]);
    if (!switching) {
      void refreshBgmTracks().catch(() => { /* The library provides an inline retry. */ });
    }
  });

  return () => {
    ++playlistGeneration;
    ++listRequest;
    pendingRemember = undefined;
    initialized = false;
    libraryLoaded.value = false;
    stopCharSwitch();
    stopRestore();
    stopPreferences();
    stopDucking();
    stopSinging();
    window.removeEventListener("desktopvisibilitychange", syncTray);
    window.removeEventListener("click", unlock, true);
    window.removeEventListener("keydown", unlock, true);
    bgmPlayer.dispose();
    batch(() => {
      bgmTracksSignal.value = [];
      bgmCurrentTrackIdSignal.value = "";
      bgmPlayingSignal.value = false;
      bgmRequestedSignal.value = false;
    });
  };
}
