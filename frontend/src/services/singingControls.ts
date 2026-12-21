import {effect,signal} from "@preact/signals";
import {activeCharacterSignal,activeSessionSignal,characterGeneration,configSignal,isBusySignal,isSingingSignal,
  isSpeakingSignal,pendingSpeechSignal,statusNoticeSignal,switchingCharacterSignal} from "../state/appStore";
import {composerDraft} from "../state/conversationDraft";
import type {AvatarAudioSink} from "../hooks/useTavernAudio";
import {apiSongs,type SongCuePayload,type SongEntry,type SongMode,type SongTrackKind,type LrcLine,type SongOutcome} from "./apiSongs";
import {playbackClient} from "./api";
import {findActiveLrcState, SongIntroQueue,SongPlayer} from "./songPlayer";
import {classifySongRemark, previousLyricStart, songPreparationMs} from "./singingInteraction";
import {prepareSongAside} from "./songAside";

interface SongGameOptions {
  mode: "guess" | "relay" | "duet";
  start_s: number;
  end_s: number;
  track?: "full" | "vocal" | "instrumental";
  title?: string;
  onEnd?: (outcome: SongOutcome) => void;
}

export const songbook = signal<SongEntry[]>([]);
export const songbookError = signal("");
export const currentSong = signal<SongCuePayload | null>(null);
export const pendingSong = signal<SongCuePayload | null>(null);
export const songPreparing = signal(false);
export const songSettling = signal(false);
export const songGameMode = signal<SongGameOptions["mode"] | "">("");
export const songTime = signal(0);
export const songPaused = signal(false);
export const songBuffering = signal(false);
export const previewTrackKind = signal<SongTrackKind | "">("");
export const songLyrics = signal<LrcLine[]>([]);
let bookRequest = 0, manualRequest = 0;
let player: SongPlayer | undefined;
let stopSpeech: (()=>void) | undefined;
let avatar: (() => AvatarAudioSink | null) | undefined;
let cancelOutro: (() => void) | undefined;
let game: {cue: SongCuePayload; options: SongGameOptions} | undefined;

function songEmotion(cue?: SongCuePayload | null) {
  return cue?.emotion || activeCharacterSignal.peek()?.default_emotion || "neutral";
}

function pose(cue: SongCuePayload | null, action: "prepare" | "gap" | "sing" | "idle" | "nod") {
  if (isSpeakingSignal.peek()) return;
  avatar?.()?.onStateEvent({
    state: action === "prepare" ? "thinking" : action === "sing" || action === "nod" ? "speaking" : "idle",
    turn_id: cue?.turn_id ?? 0, seg_idx: 0, emotion: songEmotion(cue),
    motion_cue: action === "gap" || action === "nod" ? "nod" : "idle_breath",
    gaze_target: action === "gap" ? "shy_down" : "user",
    blink_suppress: false, mouth_form: action === "nod" ? .55 : .2,
  });
}

export async function refreshSongbook() {
  const character = activeCharacterSignal.peek()?.id;
  const revision = ++bookRequest;
  if (!character || switchingCharacterSignal.peek()) return;
  try {
    const result = await apiSongs.list(character);
    if (revision === bookRequest) {
      songbook.value = result.songs || [];
      songbookError.value = "";
    }
  } catch {
    if (revision === bookRequest) songbookError.value = "未能读取这个角色的演唱曲库，请重试。";
  }
}
function belongs(cue: SongCuePayload) {
  const session = activeSessionSignal.peek();
  return !switchingCharacterSignal.peek() && activeCharacterSignal.peek()?.id === cue.character_id
    && session?.id === cue.session_id && session?.active_branch_id === cue.branch_id
    && cue.playback_client === playbackClient;
}
export const songIntro = new SongIntroQueue(()=>isSpeakingSignal.peek(), cue=>{
  if (belongs(cue)) void player?.playCue(cue);
  else player?.cancelPreload();
}, cue => {
  pendingSong.value = cue;
  if (cue) player?.preload(cue);
}, {
  duration: songPreparationMs,
  waiting: cue => {
    if (!!cue === songPreparing.peek()) return;
    songPreparing.value = !!cue;
    pose(cue, cue ? "prepare" : "idle");
  },
  cancel: () => { player?.cancelPreload(); songPaused.value = false; },
});

export function offerSongCue(cue: SongCuePayload) {
  if (belongs(cue)) songIntro.offer(cue);
}

export function getLiveSongTime(): number {
  return player?.currentTime ?? songTime.peek();
}

export function setSingingVolumes(fullVolume?: number, acapellaVolume?: number) {
  const ss = configSignal.peek()?.singing_settings;
  const full = fullVolume ?? ss?.volume ?? 0.72;
  const acapella = acapellaVolume ?? ss?.acapella_volume ?? 0.55;
  player?.setVolumes(full, acapella);
}

export function toggleSongPause() {
  clearPauseNotice();
  player?.togglePause();
}

function clearPauseNotice() {
  if (["已暂停演唱", "继续演唱"].includes(statusNoticeSignal.peek())) statusNoticeSignal.value = "";
}

export function seekSong(timeS: number) {
  player?.seek(timeS);
}

export function stopSinging(reason: "stopped"|"barge_in"|"switch" = "stopped") {
  clearPauseNotice();
  ++manualRequest;
  cancelOutro?.();
  songIntro.clear();
  previewTrackKind.value = "";
  songPaused.value = false;
  songBuffering.value = false;
  player?.stop(reason);
}

export function handleSingingInterjection(text: string): boolean {
  const cue = currentSong.peek() || pendingSong.peek();
  if (!cue || !player || (!cue.cue_id && !songGameMode.peek())) return false;
  const remark = classifySongRemark(text);
  if (!remark) return false;
  const pending = pendingSong.peek() === cue;
  switch (remark) {
    case "stop":
      stopSinging();
      statusNoticeSignal.value = "已停止演唱";
      break;
    case "pause":
    case "resume": {
      const pause = remark === "pause";
      if (pending) {
        songPaused.value = pause;
        songIntro.hold(pause);
      } else if (player.paused !== pause) player.togglePause();
      statusNoticeSignal.value = pause ? "已暂停演唱" : "继续演唱";
      break;
    }
    case "praise":
      if (!pending && !player.paused) pose(cue, "nod");
      statusNoticeSignal.value = "♪ 收到你的掌声了";
      break;
    case "softer":
    case "louder": {
      const level = player.adjustVolume(remark === "louder" ? .1 : -.1);
      statusNoticeSignal.value = `本次演唱音量 ${level}%`;
      break;
    }
    case "replay":
      if (!pending) {
        clearPauseNotice();
        player.seek(previousLyricStart(songLyrics.peek(), player.currentTime, cue.start_s));
        if (player.paused) player.togglePause();
      }
      break;
  }
  return true;
}

export async function requestSong(song: SongEntry,mode: SongMode) {
  const session = activeSessionSignal.peek();
  if (!session || isBusySignal.peek() || switchingCharacterSignal.peek() || activeCharacterSignal.peek()?.id !== song.character_id) return;
  stopSpeech?.();
  previewTrackKind.value = "";
  const revision = ++manualRequest;
  const cue = await apiSongs.cue(song.character_id,song.id,mode,session.id,session.active_branch_id,playbackClient);
  if (revision === manualRequest && belongs(cue)) await player?.playCue(cue);
}

/** Game clips are local previews. They cannot generate a completion turn or write performance history. */
export async function playSongGame(song: SongEntry, options: SongGameOptions) {
  if (!player || song.character_id !== activeCharacterSignal.peek()?.id || switchingCharacterSignal.peek() || isBusySignal.peek()) {
    throw new Error("请等当前回复结束后再开始。");
  }
  const track = options.track ?? "full";
  if ((track === "vocal" && !song.vocal_audio) || (track === "instrumental" && !song.instrumental_audio)) {
    throw new Error("这首歌缺少需要的音轨。");
  }
  const duration = (track === "vocal" ? song.vocal_duration_s : track === "instrumental" ? song.instrumental_duration_s : 0) || song.duration_s;
  const start = Math.max(0, options.start_s);
  const end = Math.min(duration, options.end_s);
  if (!Number.isFinite(start) || !Number.isFinite(end) || end <= start) throw new Error("歌曲片段不可用。");
  const duet = options.mode === "duet";
  const cue: SongCuePayload = {
    cue_id: "", session_id: "", branch_id: "", playback_client: playbackClient, turn_id: 0,
    song_id: song.id, character_id: song.character_id, title: options.title ?? (options.mode === "guess" ? "猜猜是哪首歌" : song.title),
    mode: track === "vocal" ? "acapella" : "full", start_s: start, end_s: end,
    audio_url: apiSongs.audio(song.character_id, song.id, track),
    gain_db: track === "vocal" ? song.vocal_gain_db : undefined,
    vocal_clip_key: track === "instrumental" ? "" : `song:${song.character_id}:${song.id}:${song.vocal_audio ? "vocal" : "full"}`,
    intro_seg_indices: [], has_lrc: options.mode !== "guess" && !!song.lrc_file,
  };
  stopSpeech?.();
  stopSinging();
  game = {cue, options};
  songGameMode.value = options.mode;
  const instrumental = song.instrumental_audio ? apiSongs.audio(song.character_id, song.id, "instrumental") : undefined;
  await player.playCue(cue, duet && track === "full" ? {instrumental} : undefined);
}

export function previewTrack(song: SongEntry, track: SongTrackKind, start = 0, end?: number) {
  if (song.character_id !== activeCharacterSignal.peek()?.id || switchingCharacterSignal.peek() || isBusySignal.peek()) return;
  stopSpeech?.();
  const isVocalTrack = track === "vocal" || track === "vocal_raw";
  const maxDur = isVocalTrack ? (song.vocal_duration_s || song.duration_s)
    : track === "instrumental" ? (song.instrumental_duration_s || song.duration_s)
    : song.duration_s;
  const clipEnd = end !== undefined ? Math.min(end, maxDur) : maxDur;
  const mouthTrack = track === "instrumental" ? "full" : (song.vocal_audio ? "vocal" : "full");
  previewTrackKind.value = track;
  void player?.playCue({
    cue_id: "", session_id: "", branch_id: "", playback_client: playbackClient, turn_id: 0,
    song_id: song.id, character_id: song.character_id, title: song.title,
    mode: isVocalTrack ? "acapella" : "full",
    start_s: Math.max(0, start), end_s: Math.max(0.1, clipEnd),
    audio_url: apiSongs.audio(song.character_id, song.id, track),
    vocal_clip_key: track === "instrumental" ? "" : `song:${song.character_id}:${song.id}:${mouthTrack}`,
    intro_seg_indices: [], has_lrc: false,
  });
}

export function previewHighlight(
  song: SongEntry,
  start: number,
  end: number,
  track?: "vocal" | "vocal_raw" | "full",
) {
  const resolved: SongTrackKind = track ?? (song.vocal_audio ? "vocal" : "full");
  previewTrack(song, resolved, start, end);
}

function acknowledge(cue: SongCuePayload, outcome: SongOutcome, played: number, hasInput: () => boolean) {
  const send = (allowOutro: boolean) => {
    void apiSongs.event(cue,outcome,played,allowOutro).catch(()=>{
      if (belongs(cue)) statusNoticeSignal.value = "未能记录本次演唱的结束状态。";
    });
  };
  // The event must still be acknowledged exactly once if a new turn starts
  // during the breath after a song. Only its optional follow-up is suppressed.
  if (outcome !== "completed" || cue.mode === "hum" || cue.spontaneous || hasInput()) {
    send(false);
    return;
  }
  songSettling.value = true;
  const finish = (allow: boolean) => {
    clearTimeout(timer);
    cancelOutro = undefined;
    songSettling.value = false;
    send(allow && belongs(cue) && !hasInput() && !pendingSong.peek() && !currentSong.peek());
  };
  const timer = setTimeout(() => finish(true), 850);
  cancelOutro = () => finish(false);
}

// Search by end time rather than advancing a cursor: replay, seek and resume
// can jump in either direction. A missing analysis falls back to timed lyrics.
export function songVocalWindow(cue: SongCuePayload | null, time: number, lyrics: LrcLine[]) {
  if (!cue?.vocal_clip_key) return {active: false, longRest: false};
  if (cue.mode !== "full") return {active: true, longRest: false};
  const phrases = cue.vocal_phrases;
  if (phrases) {
    let lo = 0, hi = phrases.length;
    while (lo < hi) {
      const mid = (lo + hi) >>> 1;
      if (phrases[mid][1] <= time) lo = mid + 1;
      else hi = mid;
    }
    const next = phrases[lo];
    return {active: !!next && next[0] <= time, longRest: (next?.[0] ?? cue.end_s) - time > 1};
  }
  const {current, next} = findActiveLrcState(lyrics, time);
  const active = !!current && !current.is_meta && time < (current.end_s ?? current.time_s + 4);
  return {active, longRest: !active && !!lyrics.length && (next?.time_s ?? cue.end_s) - time > 1};
}

export function connectSinging(sink:()=>AvatarAudioSink|null,abortSpeech:()=>void,hasVoiceInput?:()=>boolean) {
  stopSpeech = abortSpeech;
  avatar = sink;
  const hasInput = () => {
    const draft = composerDraft.peek();
    return !!(draft.text.trim() || draft.attachments.length || hasVoiceInput?.() || isBusySignal.peek()
      || isSpeakingSignal.peek() || pendingSpeechSignal.peek());
  };
  let gesture: "gap" | "sing" | "idle" = "idle";
  let mouthActive = false;
  let aside: ReturnType<typeof prepareSongAside>;
  player = new SongPlayer({
    onClock(cue,time) {
      songTime.value = time;
      const target = sink();
      const {active: vocal, longRest: gap} = songVocalWindow(cue, time, songLyrics.peek());
      if (aside && cue && aside.tick(time, vocal || hasInput(), player?.playbackGain ?? 0, target)) {
        mouthActive = false;
        return;
      }
      if (!cue) aside?.stop();
      const nextGesture = !cue || !cue.vocal_clip_key ? "idle" : gap ? "gap" : "sing";
      if (nextGesture !== gesture) {
        gesture = nextGesture;
        pose(cue, gesture);
      }
      // Unity has a dedicated vocal mouth cache. For Live2D, only feed a
      // mixed track during timed vocals so the intro does not move the mouth.
      if (!vocal && mouthActive) target?.onAudioTick(0, 0);
      mouthActive = vocal;
      target?.onPlaybackClock?.(cue?.vocal_clip_key || null,time,0,cue ? {
        performance_mode:cue.mode === "full" ? "sing_full":"sing_soft",
        emotion:songEmotion(cue),duration:cue.end_s,
      } : undefined);
    },
    onAudio(rms, peak, bins, rate) {
      if (mouthActive) sink()?.onAudioTick(rms, peak, bins, rate);
    },
    onState(cue) {
      aside?.dispose();
      aside = cue?.aside ? prepareSongAside(cue) : undefined;
      if (cue) cancelOutro?.();
      isSingingSignal.value = !!cue;
      currentSong.value = cue;
      if (!cue) {
        clearPauseNotice();
        previewTrackKind.value = "";
        songPaused.value = false;
        songBuffering.value = false;
      }
      songLyrics.value = [];
      if (cue?.has_lrc) {
        void apiSongs.lyrics(cue.character_id,cue.song_id).then(result=>{
          if (currentSong.peek() !== cue) return;
          const song = songbook.peek().find(song => song.id === cue.song_id);
          const offset = cue.mode === "acapella" && song?.vocal_source === "manual" ? (song.vocal_offset_ms || 0) / 1000 : 0;
          const lines = !offset ? result.lyrics : result.lyrics.map(line => ({
            ...line, time_s: line.time_s + offset, end_s: line.end_s !== undefined ? line.end_s + offset : undefined,
            words: line.words?.map(w => ({...w, start_s: w.start_s + offset, end_s: w.end_s + offset})),
          }));
          songLyrics.value = game?.cue === cue && game.options.mode === "relay"
            ? lines.filter(line => !line.is_meta && line.text.trim() && line.time_s >= cue.start_s && line.time_s < cue.end_s)
            : lines;
        }).catch(()=>{ if (currentSong.peek() === cue) statusNoticeSignal.value = "歌词未能读取，演唱将继续。"; });
      }
    },
    onPauseChange(paused) {
      songPaused.value = paused;
    },
    onBufferingChange(buffering) {
      if (buffering) aside?.stop();
      songBuffering.value = buffering;
    },
    onEnd(cue,outcome,played) {
      if (game?.cue === cue) {
        const done = game.options.onEnd;
        game = undefined;
        songGameMode.value = "";
        done?.(outcome);
      } else if (cue.cue_id) acknowledge(cue, outcome, played, hasInput);
    },
    onError:message=>{statusNoticeSignal.value = message;},
  });
  let previousCharacter = "", previousSession = "";
  const unbind = effect(()=>{
    const character = switchingCharacterSignal.value ? "" : activeCharacterSignal.value?.id || "";
    const session = activeSessionSignal.value;
    const context = [characterGeneration.value,session?.id,session?.active_branch_id].join("/");
    if (previousCharacter !== character || context !== previousSession) stopSinging("switch");
    previousSession = context;
    if (character !== previousCharacter) {
      previousCharacter = character;
      songbook.value = []; songbookError.value = ""; ++bookRequest;
      if (character) void refreshSongbook();
    }
  });
  const unbindVolume = effect(()=>{
    const ss = configSignal.value?.singing_settings;
    player?.setVolumes(ss?.volume ?? 0.72, ss?.acapella_volume ?? 0.55);
  });
  const idle = isSpeakingSignal.subscribe(speaking => songIntro.speechChanged(speaking));
  return ()=>{
    idle(); unbind(); unbindVolume(); stopSinging("switch"); player?.dispose(); player = undefined; stopSpeech = undefined;
    avatar = undefined;
    ++bookRequest; songbook.value = [];
  };
}
