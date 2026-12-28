import {batch, computed, effect, signal} from "@preact/signals";
import {activeCharacterSignal, activeSessionSignal, characterGeneration, configSignal, isBusySignal,
  statusNoticeSignal, switchingCharacterSignal} from "../state/appStore";
import {composerDraft, peekConversationDraft, updateComposerDraft} from "../state/conversationDraft";
import {apiSongs, type SongEntry, type SongMode} from "./apiSongs";
import {currentSong, pendingSong, playSongGame, previewTrack, requestSong, songbook, songGameMode, stopSinging} from "./singingControls";

export type SongGame = "relay" | "duet" | "guess";
let nextRoundId = 0;
type Round = {roundId: number; kind: SongGame; song: SongEntry; phase: "waiting" | "matching" | "playing"; hint: string; relayInput?: symbol};
export const songRound = signal<Round | null>(null);
// Between rounds the composer belongs to chat again.
export const songEncore = signal<Round | null>(null);
export const gameEndingSoon = signal(false);
export const recoverableAnswer = signal("");
export const songRoundId = computed(() => songRound.value?.roundId ?? null);
export const relayLimit = 240;
export const gameDraft = signal("");
let sendingAsChat = false;
// The composer belongs to the current conversation. Keep text that predates
// a panel-started game separate from answers, even across session switches.
const parkedChat = new Map<string, string>();
function chatKey() {
  return JSON.stringify([activeCharacterSignal.peek()?.id, activeSessionSignal.peek()?.id]);
}

function reserveGameInput() {
  const draft = composerDraft.peek();
  if (!draft.text || draft.attachments.length || parkedChat.has(chatKey()) || /^(下一题|继续接唱)$/u.test(clean(draft.text))) return;
  parkedChat.set(chatKey(), draft.text);
  // Leave the stored chat intact until the user actually edits the input.
  composerDraft.value = {...draft, text: ""};
}
let warningTimer: number | undefined;
let encoreTimer: number | undefined;
export const activeSongGame = computed(() => songRound.value?.kind || "");
export const gameNames = {relay: "接唱", duet: "合唱", guess: "猜歌"};
let idleTimer: number | undefined;
let pendingMatch: AbortController | undefined;
let lastPuzzle = "";
let gameNotice = "";

type SongPick = {id: string; mode: SongMode};
export const songQueue = signal<SongPick[]>([]);
export const recentSongIds = signal<string[]>([]);
export const queueLimit = 5;
export const modeNames = {full:"正式唱", acapella:"清唱片段", hum:"哼唱"};

export function songModes(song: SongEntry): SongMode[] {
  if (song.kind === "hum_clip") return ["hum"];
  return song.vocal_audio ? ["full", "acapella", "hum"] : ["full"];
}

function contextKey() {
  const session = activeSessionSignal.value;
  return [characterGeneration.value, activeCharacterSignal.value?.id, session?.id, session?.active_branch_id].join("/");
}

export function queueSong(song: SongEntry, mode: SongMode) {
  if (!activeSessionSignal.peek() || switchingCharacterSignal.peek() || song.character_id !== activeCharacterSignal.peek()?.id ||
      songQueue.peek().length >= queueLimit || !songModes(song).includes(mode)) return;
  songQueue.value = [...songQueue.peek(), {id: song.id, mode}];
}

export interface QueueAdvance {
  automatic: boolean;
  valid: () => boolean;
}

export async function playRequest(song: SongEntry, mode: SongMode, advance?: QueueAdvance) {
  const key = contextKey();
  if (!activeSessionSignal.peek() || isBusySignal.peek() || switchingCharacterSignal.peek() ||
      song.character_id !== activeCharacterSignal.peek()?.id || !songModes(song).includes(mode)) return false;
  const previous = currentSong.peek();
  if (!await requestSong(song, mode, advance) || contextKey() !== key) return false;
  const started = currentSong.peek();
  if (!started?.cue_id || started === previous || started.song_id !== song.id ||
      started.character_id !== song.character_id) return false;
  recentSongIds.value = [song.id, ...recentSongIds.peek().filter(id => id !== song.id)].slice(0, 3);
  return true;
}

// Call on explicit next, or after a completed song once its outro has settled.
let advancing: QueueAdvance | undefined;
export async function playNextQueuedSong(automatic?: QueueAdvance) {
  const next = songQueue.peek()[0];
  if (!next || advancing?.valid() || songRound.peek() || pendingSong.peek()) return false;
  const song = songbook.peek().find(row => row.id === next.id);
  if (!song) return false;
  const key = contextKey();
  const advance: QueueAdvance = {
    automatic: !!automatic,
    valid: () => advancing === advance && contextKey() === key && songQueue.peek()[0] === next &&
      !songRound.peek() && !pendingSong.peek() && (!automatic || automatic.valid()),
  };
  advancing = advance;
  try {
    if (!await playRequest(song, next.mode, advance) || advancing !== advance || songQueue.peek()[0] !== next) return false;
    songQueue.value = songQueue.peek().slice(1);
    return true;
  } finally {
    if (advancing === advance) advancing = undefined;
  }
}

function notify(message: string) {
  gameNotice = message;
  statusNoticeSignal.value = message;
}

function allowed(kind: SongGame) {
  const prefs = configSignal.value?.singing_settings;
  return kind === "guess" || (kind === "relay" ? prefs?.relay_enabled : prefs?.duet_enabled) === true;
}
function eligible(row: SongEntry, kind: SongGame) {
  return row.kind === "song" && (kind === "relay" ? !!row.lrc_file : !!row.full_audio || (kind === "guess" && !!row.vocal_audio));
}

function setRound(round: Round | null) {
  pendingMatch?.abort();
  pendingMatch = undefined;
  window.clearTimeout(idleTimer);
  window.clearTimeout(warningTimer);
  gameEndingSoon.value = false;
  songRound.value = round;
  // Never leave a user's later chat in answer mode.
  if (round && round.phase !== "playing") {
    warningTimer = window.setTimeout(() => {
      if (songRound.peek() === round) gameEndingSoon.value = true;
    }, 60000);
    idleTimer = window.setTimeout(() => {
      if (songRound.peek() === round) cancelSongGame("游戏已结束，可以继续聊天了。");
    }, 75000);
  }
}

export function cancelSongGame(message = "") {
  const previous = songRound.peek();
  window.clearTimeout(encoreTimer);
  songEncore.value = null;
  if (gameDraft.peek()) recoverableAnswer.value = gameDraft.peek();
  gameDraft.value = "";
  setRound(null);
  // onEnd has already detached the clip. Stopping again would cancel its replacement.
  if (previous?.phase === "playing" && songGameMode.peek() === previous.kind) stopSinging();
  if (message) notify(message);
}

export function restoreGameInput() {
  const text = recoverableAnswer.peek();
  if (!text || songRound.peek() || switchingCharacterSignal.peek()) return;
  const current = composerDraft.peek().text;
  updateComposerDraft({text: current ? current + "\n" + text : text});
  recoverableAnswer.value = "";
}

function rememberAnswer(text: string) {
  const draft = composerDraft.peek().text;
  if (draft.trim() === text) gameDraft.value = draft;
}

export function exitGameKeepingInput() {
  const answer = gameDraft.peek();
  cancelSongGame();
  if (answer && !composerDraft.peek().text.trim()) restoreGameInput();
}

// Use the normal composer submission path, including its permission, pending
// upload and draft guards. Only this synchronous submission bypasses commands.
export function sendGameInputAsChat() {
  const draft = composerDraft.peek();
  if (!songRound.peek() || isBusySignal.peek() || switchingCharacterSignal.peek() || draft.attachments.length) return;
  const form = document.querySelector<HTMLTextAreaElement>("#chat-composer-input")?.form;
  if (!form) return;
  const text = draft.text.trim() ? draft.text : gameDraft.peek();
  if (!text) return;
  const key = contextKey();
  const submit = () => {
    const latest = composerDraft.peek();
    if (key !== contextKey() || switchingCharacterSignal.peek() || isBusySignal.peek() ||
        !form.isConnected || latest.text !== text || latest.attachments.length || songRound.peek()) return;
    sendingAsChat = true;
    try { form.requestSubmit(); }
    finally { sendingAsChat = false; }
  };
  if (text === gameDraft.peek()) gameDraft.value = "";
  if (draft.text !== text) updateComposerDraft({text});
  cancelSongGame();
  if (draft.text === text) submit();
  else requestAnimationFrame(submit);
}

export function connectSongGames() {
  // Wait until a consumed answer has been cleared by the normal send path.
  // Never replace newly typed input or write into a different session.
  const restoreChat = effect(() => {
    const character = activeCharacterSignal.value?.id;
    const session = activeSessionSignal.value?.id;
    if (switchingCharacterSignal.value || !character || !session || songRound.value) return;
    const key = chatKey();
    const parked = parkedChat.get(key);
    if (!parked) return;
    const draft = composerDraft.value;
    if (peekConversationDraft(character, session) !== draft || (draft.text && draft.text !== parked)) return;
    parkedChat.delete(key);
    if (!draft.text) updateComposerDraft({text: parked});
  });
  let context = "";
  const detach = effect(() => {
    const key = contextKey();
    const round = songRound.value;
    const changed = context !== key || switchingCharacterSignal.value;
    context = key;
    const entries = songbook.value;
    const queue = songQueue.value;
    if (changed) {
      lastPuzzle = "";
      gameDraft.value = recoverableAnswer.value = "";
      songEncore.value = null;
      if (queue.length) songQueue.value = [];
      recentSongIds.value = [];
      if (gameNotice && statusNoticeSignal.peek() === gameNotice) statusNoticeSignal.value = "";
      gameNotice = "";
    } else {
      const valid = queue.filter(item => entries.some(s => s.id === item.id && songModes(s).includes(item.mode)));
      if (valid.length !== queue.length) songQueue.value = valid;
    }
    const encore = songEncore.value;
    if (encore && (isBusySignal.value || currentSong.value || pendingSong.value || !allowed(encore.kind) ||
        !entries.some(s => s.id === encore.song.id))) songEncore.value = null;
    if (round && (changed || !allowed(round.kind) ||
        isBusySignal.value || pendingSong.value || !songbook.value.some(s => s.id === round.song.id) ||
        (round.phase !== "playing" && currentSong.value))) cancelSongGame();
  });
  return () => {detach(); cancelSongGame(); restoreChat(); recoverableAnswer.value = ""; songQueue.value = []; recentSongIds.value = [];};
}

function names(song: SongEntry) {
  return [song.title, ...song.aliases].map(clean).filter(Boolean);
}
function clean(s: string) {
  return s.normalize("NFKC").toLowerCase().replace(/[\s\p{P}\p{S}]+/gu, "");
}
function selectGameSong(kind: SongGame, text: string) {
  const songs = songbook.peek().filter(s => eligible(s, kind));
  if (kind === "guess") {
    const pool = songs.length > 1 ? songs.filter(s => s.id !== lastPuzzle) : songs;
    return pool[Math.floor(Math.random() * pool.length)];
  }
  const quoted = text.match(/《([^》]+)》/u)?.[1];
  const target = clean(quoted || text);
  const ranked = songs.map(song => ({song, length: Math.max(0, ...names(song).map(name =>
    (quoted ? name === target : name.length >= 2 && target.includes(name)) ? name.length : 0))}))
    .sort((a,b) => b.length - a.length);
  if (ranked[0]?.length && ranked[0].length !== ranked[1]?.length) return ranked[0].song;
  if (!quoted && /^(?:我们|咱们|来|一起|玩|玩个|来个|我唱你接|接唱|合唱|吧|呀|啊|一首|一段)+$/u.test(target)) {
    return songs.find(s => s.id === currentSong.peek()?.song_id) ?? (songs.length === 1 ? songs[0] : undefined);
  }
}

function finished(round: Round, completed: boolean) {
  if (songRound.peek() !== round) return;
  if (completed && round.kind === "guess") {
    setRound({...round, phase: "waiting", hint: "猜到了吗？发歌名试试。"});
  } else if (completed && round.kind === "relay") {
    offerEncore(round, "接上了！再来一句？");
  } else cancelSongGame();
}

function offerEncore(round: Round, hint: string, preserveAnswer = false) {
  if (!preserveAnswer) gameDraft.value = "";
  cancelSongGame();
  songEncore.value = {...round, hint};
  encoreTimer = window.setTimeout(() => { songEncore.value = null; }, 20000);
}

export function continueGame() {
  const encore = songEncore.peek();
  if (encore) startSongGame(encore.kind, encore.kind === "relay"
    ? songbook.peek().find(s => s.id === encore.song.id) : undefined);
}

export function hearFullSong() {
  const encore = songEncore.peek();
  if (encore?.kind !== "guess") return;
  const song = songbook.peek().find(s => s.id === encore.song.id);
  if (!song?.full_audio) return;
  cancelSongGame();
  previewTrack(song, "full");
}

function perform(round: Round, start_s: number, end_s: number, track: "vocal" | "full") {
  const playing: Round = {...round, phase: "playing", hint: ""};
  setRound(playing);
  void playSongGame(round.song, {
    mode: round.kind, start_s, end_s, track,
    title: round.kind === "guess" ? "猜猜是哪首歌" : round.song.title,
    onEnd: outcome => finished(playing, outcome === "completed"),
  }).catch(() => {
    if (songRound.peek() === playing) cancelSongGame("没有成功播放，请检查这首歌的音轨。");
  });
}

function playRiddle(round: Round) {
  const song = round.song;
  const track = song.vocal_audio ? "vocal" : "full";
  const offset = track === "full" ? (song.vocal_offset_ms || 0) / 1000 : 0;
  const duration = track === "vocal" ? song.vocal_duration_s || song.duration_s : song.duration_s;
  const start = Math.max(0, Math.min(song.highlight_start_s - offset, duration - 1));
  perform(round, start, Math.min(duration, Math.max(start + 1, song.highlight_end_s - offset)), track);
}

export function startSongGame(kind: SongGame, selected?: SongEntry, text = "") {
  if (isBusySignal.peek() || switchingCharacterSignal.peek() || !activeSessionSignal.peek()) return false;
  const notice = (msg: string) => {notify(msg); return false;};
  if (!allowed(kind)) return notice(gameNames[kind] + "默认关闭，可在「设置 → 音乐库 → 演唱曲库 → 演唱与处理偏好」开启。");
  const song = selected ?? selectGameSong(kind, text);
  if (!song || !eligible(song, kind) || song.character_id !== activeCharacterSignal.peek()?.id) {
    if (kind === "relay") return notice("请在点歌台选择带同步歌词的歌曲，再点「接唱」。");
    return notice(kind === "guess" ? "曲库还没有可猜的歌曲。" : "请在点歌台选好歌曲，再点「合唱」。");
  }
  cancelSongGame();
  stopSinging();
  notify("");
  if (kind !== "duet" && !text) reserveGameInput();
  // relayInput also gives existing live-call clients an identity for Guess
  // while they migrate to roundId. Replay and hints retain both identities.
  const round: Round = {roundId: ++nextRoundId, kind, song, phase: "waiting", hint: "", relayInput: Symbol()};
  if (kind === "relay") {
    setRound({...round, hint: "《" + song.title + "》你先唱或输入一句歌词，我接下一句。"});
  } else if (kind === "duet") {
    perform(round, 0, song.duration_s, "full");
  } else {
    lastPuzzle = song.id;
    playRiddle(round);
  }
  return true;
}

async function replyToLine(round: Round, text: string) {
  const replacing = round.phase === "matching";
  const waiting: Round = {...round, phase: "matching", relayInput: Symbol(),
    hint: replacing ? "已用新歌词替换上一句，正在找下一句…" : "在找下一句…"};
  setRound(waiting);
  const request = pendingMatch = new AbortController();
  try {
    const result = await apiSongs.relay(round.song.character_id, round.song.id, text, request.signal);
    // Some transports can still deliver a result after abort.
    if (songRound.peek() !== waiting) return;
    if (replacing) notify("已用新歌词替换上一句。");
    perform(waiting, result.start_s, result.end_s, result.track);
  } catch (e) {
    if (songRound.peek() !== waiting) return;
    if ((e as {status?: number}).status === 422) {
      setRound({...waiting, phase: "waiting", hint: (replacing ? "已换用新歌词，" : "") + "没对上下一句。换一句稍长的歌词试试？"});
    } else cancelSongGame("接唱不可用，请检查接唱开关和歌曲的同步歌词。");
  }
}

export function revealSong() {
  const round = songRound.peek();
  if (round?.kind === "guess") offerEncore(round, "答案是《" + round.song.title + "》。", true);
}

export function replayGuess() {
  const round = songRound.peek();
  if (round?.kind !== "guess") return;
  batch(() => { setRound(null); stopSinging(); playRiddle(round); });
}

export function hintGuess() {
  const round = songRound.peek();
  if (round?.kind !== "guess") return;
  const chars = Array.from(round.song.title.replace(/\s/gu, ""));
  const clue = chars.length > 1 ? `，开头是「${chars[0]}」` : "";
  batch(() => {
    setRound(null);
    stopSinging();
    setRound({...round, phase:"waiting", hint:`歌名有 ${chars.length} 个字${clue}。`});
  });
}

// Only direct invitations participate. A mention, anecdote or refusal is normal conversation.
function gameInvitation(text: string): SongGame | undefined {
  if (!/猜歌|合唱|接唱|一起唱|你接/u.test(text)) return;
  let command = clean(text.replace(/《[^》]+》/gu, ""));
  if (!text.includes("《")) {
    const songName = songbook.peek().flatMap(names)
      .filter(name => name.length >= 2 && command.includes(name))
      .sort((a,b) => b.length - a.length)[0];
    if (songName) command = command.replace(songName, "");
  }
  const match = /^(?:(?:我们|咱们|请你?|来|想|跟我|和我|陪我|一起玩?|玩个?|来个|可以|能不能|我想|要不要|你能)){0,5}(猜歌|接唱|合唱|我唱(?:一句)?你接(?:下一句)?|一起唱)(?:一首歌?|这首歌?|一段|一下|一句|游戏|吗|吧|呀|啊|好吗|可以吗){0,3}$/u.exec(command);
  if (match) return match[1] === "猜歌" ? "guess" : /合唱|一起唱/.test(match[1]) ? "duet" : "relay";
}

export function handleSongGameInput(text: string, capturedRoundId?: number): boolean {
  if (sendingAsChat) return false;
  if (capturedRoundId !== undefined && capturedRoundId !== songRoundId.peek()) return true;
  const round = songRound.peek();
  const key = clean(text);
  const encore = songEncore.peek();
  if ((round || encore) && /^(?:退出|结束|取消|停|停止|不玩了|算了|不用了|改天吧)(?:猜歌|合唱|接唱|游戏)?$/u.test(key)) {
    cancelSongGame(); return true;
  }
  if (encore) {
    if (key === (encore.kind === "guess" ? "下一题" : "继续接唱")) { continueGame(); return true; }
    if (encore.kind === "guess" && key === "听完整首") { hearFullSong(); return true; }
    cancelSongGame();
  }
  const kind = gameInvitation(text);
  if (kind) {
    startSongGame(kind, undefined, text);
    return true;
  }
  if (!round) return false;
  if (/^(?:换个话题|聊点别的|先不玩|不玩了|别唱|换一首|唱一首|我想听)/u.test(key)) {
    cancelSongGame(); return false;
  }
  if (round.kind === "relay" && round.phase !== "playing") {
    if (Array.from(text).length > relayLimit) {
      // Direct (e.g. voice) submissions need not have passed through the composer.
      const draft = composerDraft.peek().text;
      const saved = draft.trim() === text ? draft : text;
      gameDraft.value = saved;
      const waiting: Round = {...round, phase: "waiting", relayInput: Symbol(),
        hint: "接唱每句最多 240 字。输入已保留，请缩短后重试。"};
      setRound(waiting);
      // The normal send handler clears consumed commands synchronously.
      const key = contextKey();
      queueMicrotask(() => {
        if (key === contextKey() && songRound.peek() === waiting && !composerDraft.peek().text) {
          updateComposerDraft({text: saved});
          if (composerDraft.peek().text === saved) gameDraft.value = "";
        }
      });
      return true;
    }
    rememberAnswer(text);
    void replyToLine(round, text);
    return true;
  }
  if (round.kind !== "guess") return false;
  if (/^(?:揭晓(?:答案)?|答案(?:是什么|呢)?|公布答案|不知道|猜不到|猜不出|认输|告诉我(?:答案)?)(?:吧|呀|啊|了|啦)?$/u.test(key)) revealSong();
  else if (/^(?:给(?:个|点)?提示|提示)$/u.test(key)) hintGuess();
  else if (/^(?:再听|再来|重播|重听|再放|再唱)(?:一遍|一次)?(?:吧|呀|啊)?$/u.test(key)) replayGuess();
  else if (names(round.song).some(name => {
    // Accept one complete answer, optionally wrapped in a short guess.
    // A title embedded in a denial or a list of alternatives is not an answer.
    const prefixes = /^(?:我猜|我觉得|我想|这首歌?|歌名|答案|应该|肯定|可能|就是|是){0,4}$/u;
    return [key, key.replace(/(?:吧|呀|啊|对吗|对不对|吗)$/u, "")].some(answer =>
      answer.endsWith(name) && prefixes.test(answer.slice(0, -name.length)));
  })) {
    offerEncore(round, "猜对了！就是《" + round.song.title + "》。");
  } else {
    rememberAnswer(text);
    batch(() => {
      setRound(null);
      stopSinging();
      setRound({...round, phase: "waiting", hint: "还差一点。可以再猜一次，或发「再听一遍」。"});
    });
  }
  return true;
}
