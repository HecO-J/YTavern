import { uiError } from "../utils/uiError";
import { api, playbackClient, type CompanionTurn } from "../services/api";
import type { VisionFrame } from "../services/apiVision";
import { clearSentDraft, composerDraft, forgetConversationDraft, updateComposerDraft } from "../state/conversationDraft";
import { needsConversationSetup } from "../utils/modelSetup";
import type { AudioQueuePlayer } from "../services/audioQueue";
import {activeSongGame, cancelSongGame, handleSongGameInput} from "../services/songGames";
import {currentSong, handleSingingInterjection, pendingSong, songSettling, stopSinging} from "../services/singingControls";
import {
  activeCharacterSignal,
  activeSessionSignal,
  applySessionDetailToStore,
  captureCharacterContext,
  clearReplyFailure,
  configSignal,
  endStreaming,
  healthSignal,
  isBusySignal,
  loadedHistory,
  messagesSignal,
  openingSessionSignal,
  sessionsSignal,
  statusNoticeSignal,
  streamingTurnIdSignal,
  switchingCharacterSignal,
} from "../state/appStore";

interface SessionActionsOpts {
  audioPlayer: AudioQueuePlayer;
  isLiveCall?: () => boolean;
  captureVision?: () => Promise<VisionFrame[]>;
  onAuthorNoteLoaded: (note: string) => void;
  onModelSetup?: () => void;
  onVoiceSetup?: () => void;
  onAwaitingReply?: (waiting: boolean) => void;
}

// Server turns are positive. Local replay must never collide with a stopped server turn.
let replayTurnSeq = -1;
let readingSequence = 0;

export function createSessionActions(opts: SessionActionsOpts) {
  const { audioPlayer, onAuthorNoteLoaded } = opts;
  let selection = 0;
  let pendingSend = 0;
  let refresh = 0;
  let opening: AbortController | undefined;
  let refreshing: AbortController | undefined;
  let listRequest = 0;
  let admitting: { current: () => boolean; result?: Promise<{ turn_id: number; skipped?: boolean }> } | undefined;

  function prepareReplyAudio() {
    const health = healthSignal.peek();
    const voice = configSignal.peek()?.voice_settings;
    if ((health?.tts_ready || health?.tts_loading || (!health && voice?.auto_play && voice.tts_engine !== "none"))
        && voice?.auto_play !== false) {
      audioPlayer.unlock();
    }
    audioPlayer.abortAll();
  }

  function cancelSessionReads() {
    ++selection;
    opening?.abort();
    refreshing?.abort();
    opening = refreshing = undefined;
    openingSessionSignal.value = null;
  }

  // True = opened, false = read failed, undefined = superseded.
  async function selectSession(sessionId: string): Promise<boolean | undefined> {
    const current = captureCharacterContext();
    if (!current()) return;
    const returning = !!opening && sessionId === activeSessionSignal.peek()?.id;
    cancelSessionReads();
    if (returning) return true;
    const request = new AbortController();
    opening = request;
    openingSessionSignal.value = sessionId;
    try {
      const detail = await api.getSession(sessionId, undefined, undefined, request.signal);
      if (!current() || request !== opening) return;
      applySessionDetailToStore(detail);
      onAuthorNoteLoaded(detail.session.author_note || "");
      return true;
    } catch (e) {
      if (current() && request === opening) {
        statusNoticeSignal.value = uiError("切换对话失败，请重试。", e);
        return false;
      }
    } finally {
      if (opening === request) {
        opening = undefined;
        openingSessionSignal.value = null;
      }
    }
  }

  async function refreshSession(sessionId: string) {
    const current = captureCharacterContext(sessionId);
    if (!current()) return;
    const request = ++refresh;
    const selected = selection;
    const latest = () => current() && selected === selection && request === refresh;
    refreshing?.abort();
    const read = new AbortController();
    refreshing = read;
    try {
      const detail = await api.getSession(sessionId, undefined, loadedHistory(sessionId), read.signal);
      if (!latest()) return;
      const previousNote = activeSessionSignal.peek()?.author_note || "";
      applySessionDetailToStore(detail);
      if (previousNote !== (detail.session.author_note || "")) onAuthorNoteLoaded(detail.session.author_note || "");
    } catch (e) {
      if (latest()) statusNoticeSignal.value = uiError("刷新对话失败，请重试。", e);
    } finally {
      if (refreshing === read) refreshing = undefined;
    }
  }

  async function createSession(title: string) {
    const current = captureCharacterContext();
    if (!current()) return;
    cancelSessionReads();
    const request = selection;
    audioPlayer.abortAll();
    try {
      const detail = await api.createSession({ title });
      if (!current() || request !== selection) return;
      const listId = ++listRequest;
      const list = await api.listSessions();
      if (!current() || request !== selection) return;
      if (listId === listRequest) sessionsSignal.value = list.sessions;
      applySessionDetailToStore(detail);
      onAuthorNoteLoaded(detail.session.author_note || "");
    } catch (e) {
      if (current() && request === selection) statusNoticeSignal.value = uiError("新建对话失败，请重试。", e);
    }
  }

  async function syncSessionsList(switchIfDeleted = true) {
    const current = captureCharacterContext();
    if (!current()) return;
    const previous = sessionsSignal.peek();
    const request = ++listRequest;
    const selected = selection;
    try {
      const sl = await api.listSessions();
      if (!current() || request !== listRequest) return;
      const survivingIds = new Set(sl.sessions.map(session => session.id));
      for (const session of previous) {
        if (!survivingIds.has(session.id)) forgetConversationDraft(session.character_id || activeCharacterSignal.peek()?.id || "", session.id);
      }
      sessionsSignal.value = sl.sessions;
      const cur = activeSessionSignal.value;
      if (switchIfDeleted && selected === selection && sl.sessions.length > 0 && (!cur || !sl.sessions.some((s) => s.id === cur.id))) {
        await selectSession(sl.sessions[0].id);
      }
    } catch (e) {
      if (current() && request === listRequest) statusNoticeSignal.value = uiError("同步对话列表失败，请重试。", e);
    }
  }

  async function handleSend(textOverride?: string, companion?: CompanionTurn, signal?: AbortSignal) {
    const curSess = activeSessionSignal.value;
    if (!curSess || isBusySignal.value || openingSessionSignal.value || switchingCharacterSignal.value || signal?.aborted) return;
    const current = captureCharacterContext(curSess.id);
    const draft = composerDraft.peek();
    const characterId = curSess.character_id || activeCharacterSignal.peek()?.id || "";
    const text = (textOverride ?? draft.text).trim();
    const automatic = companion?.turn_source === "proactive" || companion?.turn_source === "screen_watch";
    const voiceInput = !automatic && companion?.live_voice_call === true;
    const usingDraft = !automatic && textOverride === undefined;
    const atts = usingDraft ? draft.attachments : [];
    if (!automatic && !text && atts.length === 0) return;
    if (!automatic && text && !atts.length && (handleSingingInterjection(text) || handleSongGameInput(text))) {
      if (usingDraft) clearSentDraft(characterId, curSess.id, draft);
      return;
    }
    // Plugins may answer slash commands entirely offline.
    if (!text.startsWith("/") && needsConversationSetup(configSignal.peek(), curSess)) {
      if (!automatic) {
        if (!usingDraft && !draft.text && !draft.attachments.length) updateComposerDraft({text});
        opts.onModelSetup?.();
      }
      return;
    }
    if (!automatic) {
      if (activeSongGame.peek()) cancelSongGame();
      if (currentSong.peek() || pendingSong.peek() || songSettling.peek()) stopSinging("barge_in");
    }
    const request = ++pendingSend;
    const admission: NonNullable<typeof admitting> = { current };
    admitting = admission;

    prepareReplyAudio();
    clearReplyFailure();
    streamingTurnIdSignal.value = null;
    isBusySignal.value = true;
    statusNoticeSignal.value = "";
    opts.onAwaitingReply?.(true);
    // Hanging up revokes only this unsent utterance. A screenshot can still
    // be pending, so unlock the composer without waiting for it to return.
    const cancelCapture = () => {
      if (admitting !== admission || admission.result || !current() || request !== pendingSend
          || streamingTurnIdSignal.peek() !== null) return;
      ++pendingSend;
      admitting = undefined;
      opts.onAwaitingReply?.(false);
      endStreaming();
    };
    if (voiceInput) signal?.addEventListener("abort", cancelCapture, {once:true});
    try {
      const frames = companion?.vision_frames ?? await opts.captureVision?.();
      if (!current() || request !== pendingSend) return;
      if (voiceInput && signal?.aborted) { cancelCapture(); return; }
      const result = await (admission.result = api.sendMessage(
        curSess.id, curSess.active_branch_id, text, atts, undefined,
        {...companion, live_voice_call: !!opts.isLiveCall?.(), vision_frames: frames}, voiceInput ? undefined : signal));
      if (usingDraft && !result?.skipped) clearSentDraft(characterId, curSess.id, draft);
      if (!current() || request !== pendingSend) return;
      if (result?.skipped) {
        if (streamingTurnIdSignal.peek() !== null) return;
        endStreaming();
        opts.onAwaitingReply?.(false);
        return;
      }
      if (isBusySignal.peek() && !streamingTurnIdSignal.peek() && result.turn_id) streamingTurnIdSignal.value = result.turn_id;
      // Once admitted, a background history refresh must not block the next
      // transcription. refreshSession owns cancellation and stale-read checks.
      if (voiceInput) void refreshSession(curSess.id);
      else await refreshSession(curSess.id);
    } catch (e) {
      if (!current() || request !== pendingSend || streamingTurnIdSignal.peek() !== null) return;
      opts.onAwaitingReply?.(false);
      endStreaming();
      if (!signal?.aborted || (voiceInput && admission.result)) statusNoticeSignal.value = uiError("操作失败，请重试。", e);
    } finally {
      if (voiceInput) signal?.removeEventListener("abort", cancelCapture);
      if (admitting === admission) admitting = undefined;
    }
  }

  async function handleAbort(liveBargeIn = false) {
    const request = ++pendingSend;
    const curSess = activeSessionSignal.value;
    const cut = liveBargeIn ? audioPlayer.getPlaybackCutState() : null;
    let turn = cut?.turn_id ?? streamingTurnIdSignal.peek() ?? audioPlayer.activeServerTurn;
    if (turn) audioPlayer.abortTurn(turn);
    audioPlayer.abortAll();
    opts.onAwaitingReply?.(false);
    if (!curSess || switchingCharacterSignal.value) {
      endStreaming();
      return;
    }
    const current = captureCharacterContext(curSess.id);
    const stillStopping = () => current() && request === pendingSend
      && (streamingTurnIdSignal.peek() === null || streamingTurnIdSignal.peek() === turn);
    try {
      if (!turn && admitting?.current()) {
        // During capture there is nothing to stop. During admission, target only
        // that request, even if the SSE start and the HTTP response race.
        const accepted = await admitting.result;
        if (!accepted?.turn_id || accepted.skipped) return;
        turn = accepted.turn_id;
        if (stillStopping()) audioPlayer.abortTurn(turn);
      }
      // Local replay has no server turn. An untargeted abort could stop a
      // different tab that just started a reply in the same conversation.
      if (!turn && !isBusySignal.peek()) return;
      try {
        await api.abortGeneration(curSess.id, cut, turn);
      } catch (err) {
        if (!cut || !stillStopping()) throw err;
        await api.abortGeneration(curSess.id, cut, turn);
      }
    } catch (err) {
      if (!stillStopping()) return;
      if (cut) throw err;
      statusNoticeSignal.value = uiError("本机已停止播放，未能确认服务器已停止回复。", err);
    } finally {
      if (stillStopping()) {
        opts.onAwaitingReply?.(false);
        endStreaming();
      }
    }
  }

  async function handleRegenerate(msgId: string) {
    const activeSession = activeSessionSignal.value;
    if (!activeSession || isBusySignal.value || switchingCharacterSignal.value) return;
    if (needsConversationSetup(configSignal.peek(), activeSession)) {
      opts.onModelSetup?.();
      return;
    }
    const current = captureCharacterContext(activeSession.id);
    const request = ++pendingSend;
    prepareReplyAudio();
    clearReplyFailure();
    streamingTurnIdSignal.value = null;
    isBusySignal.value = true;
    const admission = { current, result: api.regenerateMessage(activeSession.id, activeSession.active_branch_id, msgId, undefined, opts.isLiveCall?.()) };
    admitting = admission;
    try {
      const result = await admission.result;
      if (!current() || request !== pendingSend) return;
      if (isBusySignal.peek() && !streamingTurnIdSignal.peek() && result.turn_id) streamingTurnIdSignal.value = result.turn_id;
      await refreshSession(activeSession.id);
    } catch (e) {
      if (!current() || request !== pendingSend || streamingTurnIdSignal.peek() !== null) return;
      endStreaming();
      statusNoticeSignal.value = uiError("重新生成失败，请重试。", e);
    } finally {
      if (admitting === admission) admitting = undefined;
    }
  }

  async function handleSynthesize(msgId: string, swipeId: string, segIdx?: number) {
    const activeSession = activeSessionSignal.value;
    if (!activeSession || switchingCharacterSignal.value) return;
    if (isBusySignal.peek()) {
      statusNoticeSignal.value = "正在生成回复，请等回复完成后再朗读。";
      return;
    }
    if (healthSignal.peek()?.tts_ready === false && opts.onVoiceSetup) {
      opts.onVoiceSetup();
      return;
    }
    const current = captureCharacterContext(activeSession.id);
    audioPlayer.unlock();
    audioPlayer.abortAll();
    // Manual clips can arrive before the HTTP response identifies the turn.
    // Give each read its own playback address, even for the same line.
    const client = playbackClient + "-r" + (++readingSequence).toString(36);
    ++pendingSend;
    const admission: NonNullable<typeof admitting> = { current };
    admitting = admission;
    try {
      const result = api.synthesizeVoice({ session_id: activeSession.id, message_id: msgId, swipe_id: swipeId, seg_idx: segIdx }, client);
      admission.result = result;
      const queued = await audioPlayer.trackReading(result, client);
      if (queued === 0 && current() && audioPlayer.readingClient === client) {
        statusNoticeSignal.value = "这条消息没有可朗读的内容。";
      }
    } catch (e) {
      if (current() && admitting === admission) statusNoticeSignal.value = uiError("朗读失败，请检查语音引擎后重试。", e, "voice");
    } finally {
      if (admitting === admission) admitting = undefined;
    }
  }

  async function handleReplayAudio(msgId: string, swipeId: string, segIdx?: number) {
    if (switchingCharacterSignal.value) return;
    const msg = messagesSignal.value.find((m) => m.id === msgId);
    const swipe = msg?.swipes.find((sw) => sw.id === swipeId);
    const playable = (swipe?.segments || [])
      .filter((s) => Boolean(s.audio_url))
      .slice()
      .sort((a, b) => a.seg_idx - b.seg_idx);

    if (segIdx !== undefined) {
      const target = playable.find((s) => s.seg_idx === segIdx);
      if (target) {
        audioPlayer.unlock();
        audioPlayer.abortAll();
        audioPlayer.enqueue({
          turn_id: 0,
          message_id: msgId,
          swipe_id: swipeId,
          seg_idx: target.seg_idx,
          emotion: target.emotion_id || activeCharacterSignal.value?.default_emotion || "neutral",
          intent: target.intent || "",
          pause_after_ms: 0,
          audio_url: target.audio_url,
        });
        return;
      }
      await handleSynthesize(msgId, swipeId, segIdx);
      return;
    }

    if (playable.length > 0) {
      const tid = replayTurnSeq--;
      audioPlayer.unlock();
      audioPlayer.abortAll();
      for (const seg of playable) {
        audioPlayer.enqueue({
          turn_id: tid,
          message_id: msgId,
          swipe_id: swipeId,
          seg_idx: seg.seg_idx,
          emotion: seg.emotion_id || activeCharacterSignal.value?.default_emotion || "neutral",
          intent: seg.intent || "",
          pause_after_ms: seg.pause_after_ms ?? 260,
          audio_url: seg.audio_url,
        });
      }
      return;
    }

    await handleSynthesize(msgId, swipeId);
  }

  async function handleBranchFrom(msgId: string | undefined, isCheckpoint: boolean) {
    const activeSession = activeSessionSignal.value;
    if (!activeSession || switchingCharacterSignal.value) return;
    const current = captureCharacterContext(activeSession.id);
    const name = `${isCheckpoint ? "检查点" : "新分支"} ${new Date().toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })}`;
    try {
      const res = await api.createBranch(activeSession.id, {
        name,
        fork_from_message_id: msgId,
        is_checkpoint: isCheckpoint,
        switch_to: !isCheckpoint,
      });
      if (!current()) return;
      applySessionDetailToStore(res);
      statusNoticeSignal.value = `已创建${isCheckpoint ? "检查点" : "分支"}「${name}」`;
    } catch (e) {
      if (current()) statusNoticeSignal.value = uiError("创建分支失败，请重试。", e);
    }
  }

  return { createSession, selectSession, refreshSession, cancelSessionReads, syncSessionsList, handleSend, handleAbort, handleRegenerate, handleSynthesize, handleReplayAudio, handleBranchFrom };
}
