import {computed,effect,signal} from "@preact/signals";
import {activeCharacterSignal,activeSessionSignal,characterGeneration,configSignal,isBusySignal,isSingingSignal,
  isSpeakingSignal,speechActiveSignal,statusNoticeSignal,switchingCharacterSignal} from "../state/appStore";
import {composerDraft} from "../state/conversationDraft";
import type {AvatarAudioSink} from "../hooks/useTavernAudio";
import {apiSongs,type SongCuePayload,type SongEntry,type SongMode,type SongTrackKind,type LrcLine,type SongOutcome,type VocalMouth} from "./apiSongs";
import {playbackClient} from "./api";
import {findActiveLrcState, SongIntroQueue,SongPlayer, vocalFrameAt} from "./songPlayer";
import {classifySongRemark, previousLyricStart, songPreparationMs} from "./singingInteraction";
import {playNextQueuedSong, songQueue, songRound, type QueueAdvance} from "./songGames";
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
export const singingStatus = computed(() => {
  if (songPaused.value) return "已暂停";
  if (pendingSong.value) return songPreparing.value ? "准备开唱" : "等待报幕";
  if (currentSong.value) return songBuffering.value ? "缓冲中" : "播放中";
  return songSettling.value && songQueue.value.length ? "等待下一首" : "";
});

export interface SingingHooks {
  stopSpeech?: (options: {stopSpeechOnly: true}) => void;
  hasVoiceInput?: () => boolean;
}

let stopSpeech: SingingHooks["stopSpeech"];
let stoppingSpeech = false;
let requesting: {song: SongEntry; mode: SongMode} | undefined;
let avatar: (() => AvatarAudioSink | null) | undefined;
let cancelOutro: (() => void) | undefined;
let autoAdvance: QueueAdvance | undefined;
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
export const songIntro = new SongIntroQueue(()=>speechActiveSignal.peek(), cue=>{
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

type StopReason = "stopped" | "barge_in" | "switch";

export function stopSpeechOnly() {
  // Legacy abortAll synchronously calls onAbort -> stopSinging(). Suppress
  // only that echo. Explicit interruptions and session switches still win.
  if (stoppingSpeech) return;
  stoppingSpeech = true;
  try { stopSpeech?.({stopSpeechOnly: true}); }
  finally { stoppingSpeech = false; }
}

export function stopSinging(reason: StopReason = "stopped") {
  if (!stoppingSpeech || reason !== "stopped") stopSingingOnly(reason);
}

export function stopDeletedSongs(character: string, removed: ReadonlySet<string>, track?: "vocal" | "instrumental") {
  const matches = (id: string, mode: SongMode) => removed.has(id) &&
    (!track || (track === "vocal" && mode !== "full"));
  const playing = currentSong.peek(), pending = pendingSong.peek();
  if ((playing?.character_id === character && (matches(playing.song_id, playing.mode) ||
        (removed.has(playing.song_id) && track === "instrumental" && previewTrackKind.peek() === track))) ||
      (pending?.character_id === character && matches(pending.song_id, pending.mode))) {
    stopSinging();
  } else if (requesting?.song.character_id === character && matches(requesting.song.id, requesting.mode)) {
    ++manualRequest;
    requesting = undefined;
    cancelOutro?.();
  }
}

export function stopSingingOnly(reason: StopReason = "stopped") {
  requesting = undefined;
  clearPauseNotice();
  ++manualRequest;
  if (reason === "switch" && songQueue.peek().length) songQueue.value = [];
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

export async function requestSong(song: SongEntry, mode: SongMode, advance?: QueueAdvance) {
  const session = activeSessionSignal.peek();
  const owner = player;
  if (!owner || !session || isBusySignal.peek() || switchingCharacterSignal.peek() ||
      activeCharacterSignal.peek()?.id !== song.character_id || (advance && !advance.valid())) return false;
  if (!advance?.automatic) cancelOutro?.();
  const revision = ++manualRequest;
  const request = requesting = {song, mode};
  try {
    const cue = await apiSongs.cue(song.character_id, song.id, mode, session.id, session.active_branch_id, playbackClient);
    const valid = () => owner === player && revision === manualRequest && belongs(cue) && !isBusySignal.peek()
      && (!advance || advance.valid());
    // The backend resolves a request to hum a full recording to its vocal clip.
    const resolved = mode === "hum" && song.kind === "song" ? "acapella" : mode;
    if (!cue || !valid() || !cue.cue_id || cue.song_id !== song.id || (cue.mode !== resolved && cue.mode !== mode)
        || typeof cue.audio_url !== "string" || !cue.audio_url.trim() || typeof cue.vocal_clip_key !== "string"
        || !Number.isFinite(cue.start_s) || !Number.isFinite(cue.end_s) || cue.start_s < 0 || cue.end_s <= cue.start_s) {
      return false;
    }
    const commit = () => {
      if (!advance?.automatic) stopSpeechOnly();
      if (!valid()) return;
      songIntro.clear();
      previewTrackKind.value = "";
    };
    if (currentSong.peek() || pendingSong.peek() || advance) {
      await owner.switchCue(cue, valid, commit);
    } else {
      commit();
      if (!valid()) return false;
      await owner.playCue(cue);
    }
    return revision === manualRequest && belongs(cue) && currentSong.peek() === cue;
  } finally {
    if (requesting === request) requesting = undefined;
  }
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
    vocal_audio:song.vocal_audio, vocal_revision:song.vocal_revision, vocal_offset_ms:song.vocal_offset_ms,
    intro_seg_indices: [], has_lrc: options.mode !== "guess" && !!song.lrc_file,
  };
  stopSpeechOnly();
  stopSingingOnly();
  game = {cue, options};
  songGameMode.value = options.mode;
  const instrumental = song.instrumental_audio ? apiSongs.audio(song.character_id, song.id, "instrumental") : undefined;
  await player.playCue(cue, duet && track === "full" ? {instrumental} : undefined);
}

export function previewTrack(song: SongEntry, track: SongTrackKind, start = 0, end?: number) {
  if (song.character_id !== activeCharacterSignal.peek()?.id || switchingCharacterSignal.peek() || isBusySignal.peek()) return;
  stopSpeechOnly();
  stopSingingOnly();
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
    vocal_audio:song.vocal_audio, vocal_revision:song.vocal_revision, vocal_offset_ms:song.vocal_offset_ms,
    intro_seg_indices: [], has_lrc: track === "full" && !!song.lrc_file,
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
  const revision = manualRequest;
  if (outcome !== "completed" || cue.spontaneous || requesting || hasInput()
      || (cue.mode === "hum" && !songQueue.peek().length)) {
    send(false);
    return;
  }
  const head = songQueue.peek()[0];
  songSettling.value = true;
  const finish = (allow: boolean) => {
    clearTimeout(timer);
    cancelOutro = undefined;
    const free = allow && revision === manualRequest && belongs(cue) && !hasInput()
      && !pendingSong.peek() && !currentSong.peek();
    // Keep the end acknowledgement, but never start an outro over the next request.
    const next = free && songQueue.peek()[0] === head ? head : undefined;
    send(free && !head && !songQueue.peek().length && cue.mode !== "hum");
    if (!next) {
      songSettling.value = false;
      return;
    }
    const advance: QueueAdvance = {
      automatic: true,
      valid: () => autoAdvance === advance && belongs(cue) && songQueue.peek()[0] === next &&
        !hasInput() && !songRound.peek() && !pendingSong.peek() && !currentSong.peek(),
    };
    autoAdvance = advance;
    const release = () => {
      if (autoAdvance !== advance) return;
      autoAdvance = undefined;
      cancelOutro = undefined;
      songSettling.value = false;
    };
    cancelOutro = release;
    void playNextQueuedSong(advance).then(started => {
      if (!started && advance.valid()) statusNoticeSignal.value = "下一首未能播放，已保留在点歌队列中。";
    }).catch(() => {
      if (advance === autoAdvance && advance.valid() && belongs(cue)) {
        statusNoticeSignal.value = "下一首未能播放，已保留在点歌队列中。";
      }
    }).finally(release);
  };
  const timer = setTimeout(() => finish(true), 850);
  cancelOutro = () => finish(false);
}

// Older servers may omit is_meta. Keep these rows as boundaries so the
// previous lyric cannot extend into a timestamped rest.
function isLyricRest(line: LrcLine) {
  const text = line.text?.trim();
  return !text || /^(前奏|间奏|尾奏|纯音乐|伴奏|纯伴奏|过门|音乐|intro|interlude|outro|instrumental(?:break)?|music|solo|主歌|副歌|verse|chorus|refrain|bridge)$/i
    .test(text.replace(/[^\p{L}\p{N}]/gu, ""));
}

// Search by end time rather than advancing a cursor: replay, seek and resume
// can jump in either direction. A missing analysis falls back to timed lyrics.
export function songVocalWindow(cue: SongCuePayload | null, time: number, lyrics: LrcLine[],
    phrases: VocalMouth["vocal_phrases"] = cue?.vocal_phrases) {
  if (!cue?.vocal_clip_key) return {active: false, longRest: false};
  if (cue.mode !== "full") return {active: true, longRest: false};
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
  if (!lyrics.length && cue.has_lrc === false) return {active:true, longRest:false};
  const {current, next} = findActiveLrcState(lyrics, time);
  const active = !!current && !current.is_meta && !isLyricRest(current) && time < (current.end_s ?? current.time_s + 4);
  return {active, longRest: !active && !!lyrics.length && (next?.time_s ?? cue.end_s) - time > 1};
}

const silentVocal = {rms:0, peak:0, vocalLevel:0};

function validPhrases(phrases: VocalMouth["vocal_phrases"]) {
  return phrases == null || (Array.isArray(phrases) && phrases.every(p =>
    Array.isArray(p) && p.length === 2 && p.every(Number.isFinite) && p[0] <= p[1]));
}

// Keep the original cue immutable. Only the playback clock moves when an
// offset is saved. Preview timing is raw stem time, cue/curve spans are mix time.
function prepareVocalMouth(cue: SongCuePayload, introEdit?: SongEntry) {
  const baseline = cue.vocal_offset_ms;
  let offset = baseline;
  let savedOffset = false;
  let file = cue.vocal_audio;
  let revision = cue.vocal_revision;
  let hasStem = cue.vocal_clip_key.endsWith(":vocal");
  let cuePhrases = cue.vocal_phrases;
  let controller: AbortController | undefined;
  let data: VocalMouth | undefined;
  let rawPhrases: VocalMouth["vocal_phrases"];
  let curvePending = false, timingPending = false, timingRetryNeeded = false;

  function loadTiming(signal: AbortSignal) {
    if (rawPhrases) return;
    if (timingPending) {
      timingRetryNeeded = true;
      return;
    }
    timingPending = true;
    timingRetryNeeded = false;
    void apiSongs.vocalTiming(cue.character_id, cue.song_id, signal).then(result => {
      if (signal.aborted || !validPhrases(result.stem_phrases) || !Number.isFinite(result.offset_ms)) return;
      if (timingRetryNeeded && result.offset_ms !== offset) return;
      rawPhrases = result.stem_phrases;
      if (!savedOffset && !data) offset = result.offset_ms;
    }).catch(()=>{ /* Only a saved edit can request another attempt. */ })
      .finally(()=>{
        if (signal.aborted) return;
        timingPending = false;
        if (timingRetryNeeded && !rawPhrases) loadTiming(signal);
      });
  }

  function load(target: AvatarAudioSink | null) {
    if (!hasStem || controller || target?.id !== "live2d_web") return;
    controller = new AbortController();
    const {signal} = controller;
    curvePending = true;
    // A nonzero cue offset may have clipped a boundary phrase out of the
    // server's mix-time spans. Keep its original endpoints for later tuning.
    if (!cuePhrases || baseline || offset !== baseline) loadTiming(signal);
    void apiSongs.vocalMouth(cue.character_id, cue.song_id, signal).then(result => {
      if (signal.aborted || !Number.isFinite(result.offset_ms) ||
          !Number.isFinite(result.fps) || result.fps <= 0 || !Array.isArray(result.levels) ||
          !result.levels.every(v => Number.isFinite(v) && v >= 0 && v <= 255) ||
          !validPhrases(result.vocal_phrases)) return;
      data = result;
      if (!savedOffset) offset = result.offset_ms;
    }).catch(()=>{ /* Timed Web Audio fallback on failure or timeout. */ })
      .finally(()=>{ if (!signal.aborted) curvePending = false; });
  }

  function refresh(next: SongEntry, target: AvatarAudioSink | null) {
    const replaced = !!next.vocal_audio !== hasStem || (file != null && file !== next.vocal_audio)
      || (revision != null && next.vocal_revision != null && revision !== next.vocal_revision);
    const changedOffset = offset !== next.vocal_offset_ms && next.vocal_offset_ms != null;
    file = next.vocal_audio;
    revision = next.vocal_revision;
    hasStem = !!file;
    if (changedOffset) savedOffset = true;
    offset = next.vocal_offset_ms ?? offset;
    if (replaced || (changedOffset && curvePending)) {
      controller?.abort();
      controller = undefined;
      curvePending = timingPending = false;
      data = undefined;
      if (replaced) cuePhrases = rawPhrases = undefined;
      load(target);
    } else if (changedOffset && controller) {
      loadTiming(controller.signal);
    }
  }

  function windowAt(time: number, lyrics: LrcLine[]) {
    const curveSpans = !cuePhrases || data?.offset_ms === offset ? data?.vocal_phrases : null;
    const phrases = rawPhrases ?? curveSpans ?? cuePhrases ?? null;
    const alignedAt = rawPhrases ? 0 : curveSpans ? data?.offset_ms : baseline ?? data?.offset_ms;
    // Mix-time spans may have lost the beginning or end of a phrase at
    // the previous offset. The stem still contains the original samples.
    if (!rawPhrases && phrases && alignedAt !== offset && data?.levels.length) {
      return {active:!!vocalFrameAt(data, time, offset)?.vocalLevel, longRest:false, indexed:true};
    }
    const delta = phrases ? ((offset ?? 0) - (alignedAt ?? offset ?? 0)) / 1000 : 0;
    return {...songVocalWindow(cue, time + delta, lyrics, phrases), indexed:!!phrases};
  }

  if (introEdit) refresh(introEdit, null);
  return {
    load, refresh, windowAt,
    get unityClip() { return cue.vocal_clip_key.replace(/:(full|vocal)$/, hasStem ? ":vocal" : ":full"); },
    sample(time: number, lyrics: LrcLine[], useLyricTiming: boolean) {
      // A failed curve must not release the mix before the timing deadline.
      if (curvePending || (timingPending && !data?.levels.length)) return silentVocal;
      const frame = vocalFrameAt(data, time, offset);
      const {active, indexed} = windowAt(time, lyrics);
      if (!active && (indexed || (!frame && useLyricTiming))) return silentVocal;
      return frame;
    },
    dispose() { controller?.abort(); },
  };
}

export function connectSinging(sink: () => AvatarAudioSink | null, hooks?: SingingHooks | SingingHooks["stopSpeech"],
    voiceInput?: () => boolean) {
  stopSpeech = typeof hooks === "function" ? hooks : hooks?.stopSpeech;
  const hasVoiceInput = typeof hooks === "function" ? voiceInput : hooks?.hasVoiceInput ?? voiceInput;
  avatar = sink;
  const hasInput = () => {
    const draft = composerDraft.peek();
    return !!(draft.text.trim() || draft.attachments.length || hasVoiceInput?.() || isBusySignal.peek()
      || speechActiveSignal.peek() || isSpeakingSignal.peek());
  };
  let gesture: "gap" | "sing" | "idle" = "idle";
  let gestureTarget: AvatarAudioSink | null = null;
  let gestureAdapterId: string | undefined;
  let mouth: ReturnType<typeof prepareVocalMouth> | undefined;
  let lyricsRequest: AbortController | undefined;
  let useLyricTiming = false;
  let aside: ReturnType<typeof prepareSongAside>;
  function activeEntry(cue: SongCuePayload, entries: SongEntry[]) {
    return entries.find(s => s.id === cue.song_id && s.character_id === cue.character_id);
  }
  const introEdits = new WeakMap<SongCuePayload, SongEntry>();
  let previousBook = songbook.peek();
  const unbindBook = songbook.subscribe(entries => {
    const previous = previousBook;
    previousBook = entries;
    // A cue may already know about a newly separated stem. A list reload
    // with unchanged vocal metadata is not an edit to that cue.
    function vocalEdit(cue: SongCuePayload) {
      const before = activeEntry(cue, previous), after = activeEntry(cue, entries);
      if (!after || (!before?.vocal_audio && !after.vocal_audio)) return;
      if (!before || before.vocal_audio !== after.vocal_audio || before.vocal_revision !== after.vocal_revision
          || before.vocal_offset_ms !== after.vocal_offset_ms) return after;
    }
    const pending = pendingSong.peek();
    if (pending) {
      const edit = vocalEdit(pending);
      if (edit?.vocal_audio) introEdits.set(pending, edit);
      else if (edit) introEdits.delete(pending);
    }
    const cue = currentSong.peek();
    const entry = cue && vocalEdit(cue);
    if (entry) mouth?.refresh(entry, sink());
  });
  function sampleSong() {
    const cue = currentSong.peek();
    if (!cue || !player?.isActivelyPlaying || isSpeakingSignal.peek()) return null;
    const time = player.currentTime;
    if (time >= cue.end_s) return null;
    // Null releases control on transport stops. A vocal rest is a real zero
    // target so the adapter eases down from the preceding vowel or live frame.
    return mouth?.sample(time, songLyrics.peek(), useLyricTiming) ?? player.sampleAudio();
  }
  player = new SongPlayer({
    onClock(cue,time) {
      songTime.value = time;
      const target = sink();
      if (cue) mouth?.load(target);
      const {active: vocal, longRest: gap} = cue && mouth ? mouth.windowAt(time, songLyrics.peek())
        : songVocalWindow(cue, time, songLyrics.peek());
      if (gestureTarget !== target) gestureTarget?.onPlaybackClock?.(null, 0, 0);
      const nextGesture = !cue || !cue.vocal_clip_key ? "idle" : gap ? "gap" : "sing";
      if (nextGesture !== gesture || target !== gestureTarget || target?.id !== gestureAdapterId) {
        gestureTarget = target;
        gestureAdapterId = target?.id;
        gesture = nextGesture;
        pose(cue, gesture);
      }
      if (!cue || !player?.isActivelyPlaying) {
        aside?.stop();
        if (cue && target?.id === "unity_stage") return;
      } else if (aside?.tick(time, vocal || hasInput(), player.playbackGain, target)) return;
      const clip = cue && mouth && target?.id === "unity_stage" ? mouth.unityClip : cue?.vocal_clip_key;
      target?.onPlaybackClock?.(clip || null,time,0,cue ? {
        performance_mode:cue.mode === "full" ? "sing_full":"sing_soft",
        emotion:songEmotion(cue),duration:cue.end_s,songAudio:sampleSong,
      } : undefined);
    },
    onState(cue) {
      mouth?.dispose();
      mouth = cue?.mode === "full" && cue.vocal_clip_key ? prepareVocalMouth(cue, introEdits.get(cue)) : undefined;
      mouth?.load(sink());
      lyricsRequest?.abort();
      lyricsRequest = undefined;
      useLyricTiming = !!cue?.has_lrc;
      aside?.dispose();
      aside = cue?.aside ? prepareSongAside(cue) : undefined;
      if (cue) cancelOutro?.();
      isSingingSignal.value = !!cue;
      if (cue) songTime.value = cue.start_s;
      currentSong.value = cue;
      if (!cue) {
        clearPauseNotice();
        previewTrackKind.value = "";
        songPaused.value = false;
        songBuffering.value = false;
      }
      songLyrics.value = [];
      if (cue?.has_lrc) {
        lyricsRequest = new AbortController();
        const {signal} = lyricsRequest;
        void apiSongs.lyrics(cue.character_id,cue.song_id,signal).then(result=>{
          if (signal.aborted || currentSong.peek() !== cue) return;
          const song = activeEntry(cue, songbook.peek());
          const offset = cue.mode === "acapella" && song?.vocal_source === "manual" ? (song.vocal_offset_ms || 0) / 1000 : 0;
          const lines = !offset ? result.lyrics ?? [] : result.lyrics.map(line => ({
            ...line, time_s: line.time_s + offset, end_s: line.end_s !== undefined ? line.end_s + offset : undefined,
            words: line.words?.map(w => ({...w, start_s: w.start_s + offset, end_s: w.end_s + offset})),
          }));
          songLyrics.value = game?.cue === cue && game.options.mode === "relay"
            ? lines.filter(line => !line.is_meta && line.text.trim() && line.time_s >= cue.start_s && line.time_s < cue.end_s)
            : lines;
        }).catch(()=>{ if (!signal.aborted && currentSong.peek() === cue) statusNoticeSignal.value = "歌词未能读取，演唱将继续。"; })
          .finally(()=>{
            if (!signal.aborted && currentSong.peek() === cue) {
              useLyricTiming = songLyrics.peek().some(line => !line.is_meta || isLyricRest(line));
            }
          });
      }
    },
    onPauseChange(paused) {
      songPaused.value = paused;
    },
    onBufferingChange(buffering) {
      if (buffering) {
        aside?.stop();
        // Unity extrapolates each playback clock until an explicit stop.
        const target = sink();
        if (!songBuffering.peek() && currentSong.peek() && target?.id === "unity_stage") {
          target.onPlaybackClock?.(null, 0, 0);
        }
      }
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
  const stopOnSpeech = isSpeakingSignal.subscribe(speaking => {
    if (speaking && (currentSong.peek() || songSettling.peek())) stopSinging("barge_in");
  });
  // The first edit cancels both the outro timer and an in-flight advance.
  // Clearing the composer later must not revive that request.
  const cancelOnInput = composerDraft.subscribe(draft => {
    if (draft.text || draft.attachments.length) cancelOutro?.();
  });
  const unbindIntro = speechActiveSignal.subscribe(active => songIntro.speechChanged(active));
  return ()=>{
    cancelOnInput();
    unbindIntro(); stopOnSpeech(); unbind(); unbindVolume(); unbindBook(); stopSinging("switch"); player?.dispose(); player = undefined; stopSpeech = undefined;
    avatar = undefined;
    ++bookRequest; songbook.value = [];
  };
}
