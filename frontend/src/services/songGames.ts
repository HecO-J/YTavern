import {computed, effect, signal} from "@preact/signals";
import {activeCharacterSignal, activeSessionSignal, characterGeneration, configSignal, isBusySignal,
  statusNoticeSignal, switchingCharacterSignal} from "../state/appStore";
import {apiSongs, type SongEntry} from "./apiSongs";
import {currentSong, pendingSong, playSongGame, songbook, stopSinging} from "./singingControls";

export type SongGame = "relay" | "duet" | "guess";
type Round = {kind: SongGame; song: SongEntry; phase: "waiting" | "matching" | "playing"; hint: string; relayInput?: symbol};
export const songRound = signal<Round | null>(null);
export const activeSongGame = computed(() => songRound.value?.kind || "");
export const gameNames = {relay: "接唱", duet: "合唱", guess: "猜歌"};
let idleTimer: number | undefined;
let pendingMatch: AbortController | undefined;
let lastPuzzle = "";
let gameNotice = "";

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
  songRound.value = round;
  // Never leave a user's later chat in answer mode.
  if (round && round.phase !== "playing") idleTimer = window.setTimeout(() => {
    if (songRound.peek() === round) cancelSongGame();
  }, 75000);
}

export function cancelSongGame(message = "") {
  const previous = songRound.peek();
  setRound(null);
  if (previous?.phase === "playing") stopSinging();
  if (message) notify(message);
}

export function connectSongGames() {
  let context = "";
  const detach = effect(() => {
    const session = activeSessionSignal.value;
    const key = [characterGeneration.value, activeCharacterSignal.value?.id, session?.id, session?.active_branch_id].join("/");
    const round = songRound.value;
    if (context !== key || switchingCharacterSignal.value) {
      lastPuzzle = "";
      if (gameNotice && statusNoticeSignal.peek() === gameNotice) statusNoticeSignal.value = "";
      gameNotice = "";
    }
    if (round && (key !== context || switchingCharacterSignal.value || !allowed(round.kind) ||
        isBusySignal.value || pendingSong.value || !songbook.value.some(s => s.id === round.song.id) ||
        (round.phase !== "playing" && currentSong.value))) cancelSongGame();
    context = key;
  });
  return () => {detach(); cancelSongGame();};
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
  } else setRound(null);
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
  const round: Round = {kind, song, phase: "waiting", hint: ""};
  if (kind === "relay") {
    setRound({...round, relayInput: Symbol(), hint: "《" + song.title + "》你先唱或输入一句歌词，我接下一句。"});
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
    const result = await apiSongs.relay(round.song.character_id, round.song.id, text.slice(0, 240), request.signal);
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
  if (round?.kind === "guess") cancelSongGame("答案是《" + round.song.title + "》。");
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

export function handleSongGameInput(text: string): boolean {
  const round = songRound.peek();
  const key = clean(text);
  if (round && /^(?:退出|结束|取消|停|停止|不玩了|算了|不用了|改天吧)(?:猜歌|合唱|接唱|游戏)?$/u.test(key)) {
    cancelSongGame(); return true;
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
    void replyToLine(round, text);
    return true;
  }
  if (round.kind !== "guess") return false;
  if (/^(?:揭晓|答案|公布答案|不知道|猜不到|猜不出|认输|告诉我吧)/u.test(key)) revealSong();
  else if (/^(?:再听|再来|重播|再唱一遍)/u.test(key)) {
    setRound(null); stopSinging(); playRiddle(round);
  } else if (names(round.song).some(name => {
    // Accept one complete answer, optionally wrapped in a short guess.
    // A title embedded in a denial or a list of alternatives is not an answer.
    const prefixes = /^(?:我猜|我觉得|我想|这首歌?|歌名|答案|应该|肯定|可能|就是|是){0,4}$/u;
    return [key, key.replace(/(?:吧|呀|啊|对吗|对不对|吗)$/u, "")].some(answer =>
      answer.endsWith(name) && prefixes.test(answer.slice(0, -name.length)));
  })) {
    cancelSongGame("猜对了！就是《" + round.song.title + "》。");
  } else {
    setRound(null); stopSinging();
    setRound({...round, phase: "waiting", hint: "还差一点。可以再猜一次，或发「再听一遍」。"});
  }
  return true;
}
