import { batch } from "@preact/signals";
import { createContext } from "preact";
import { uiError } from "../utils/uiError";
import { api, enqueueConfigWrite, playbackClient, type CompanionTurn } from "../services/api";
import type { VisionFrame } from "../services/apiVision";
import type { MessageEdit, MessageItem, SessionInfo } from "../types";
import { clearSentDraft, composerDraft, confirmSentDraft, dismissFailedSend, flushConversationDraft,
  rememberFailedSend, restoreSentDraft, updateComposerDraft, type Draft } from "../state/conversationDraft";
import { needsConversationSetup } from "../utils/modelSetup";
import { requestSessionSnapshot } from "../state/sseClient";
import type { AudioQueuePlayer } from "../services/audioQueue";
import {activeSongGame, cancelSongGame, handleSongGameInput} from "../services/songGames";
import {currentSong, handleSingingInterjection, pendingSong, songSettling, stopSinging} from "../services/singingControls";
import {
  admissionPendingSignal, appendPendingUser, draftAcceptedSignal, failedSendSignal, idleHandshakeGeneration, trackSubmission,
  messageIndex, replaceMessage, reserveReplySwipe, settlePendingUser, stoppingSignal, streamingMsgIdSignal, syncCurrentSummary,
  activeCharacterSignal,
  activeSessionSignal,
  applySessionDetailToStore,
  captureCharacterContext,
  clearReplyFailure,
  clearTurnWaiting,
  configAccessRevision,
  configSignal,
  endStreaming,
  forgetUsage,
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
  audioPlayer: AudioQueuePlayer & { bumpManualGeneration?: () => void };
  stopAllMedia?: () => void;
  isLiveCall?: () => boolean;
  captureVision?: () => Promise<VisionFrame[]>;
  onAuthorNoteLoaded: (note: string) => void;
  onModelSetup?: () => void;
  verifyModelAccess?: () => Promise<boolean>;
  onVoiceSetup?: () => void;
  onAwaitingReply?: (waiting: boolean) => void;
}

export const ModelActionsContext = createContext<Pick<ReturnType<typeof createSessionActions>,
  "setSessionModel" | "verifyModelAccess"> | null>(null);

// Server turns are positive. Local replay must never collide with a stopped server turn.
let replayTurnSeq = -1;
let readingSequence = 0;

export function createSessionActions(opts: SessionActionsOpts) {
  const { audioPlayer, onAuthorNoteLoaded } = opts;
  const stopMedia = opts.stopAllMedia ?? (() => audioPlayer.abortAll());
  const forkQueue = new Map<string, Promise<void>>();
  let creating = false;
  let selection = 0;
  let pendingSend = 0;
  let refresh = 0;
  let modelRevision = 0;
  const modelRevisions = new Map<string, number>();
  const modelWrites = new Map<string, {sequence: number; confirmed?: string}>();
  let opening: AbortController | undefined;
  let refreshing: AbortController | undefined;
  let listRequest = 0;
  let admitting: {
    current: () => boolean;
    cancelCapture?: () => void;
    result?: Promise<{ turn_id: number; skipped?: boolean }>;
  } | undefined;

  function prepareReplyAudio() {
    const health = healthSignal.peek();
    const voice = configSignal.peek()?.voice_settings;
    if ((health?.tts_ready || health?.tts_loading || (!health && voice?.auto_play && voice.tts_engine !== "none"))
        && voice?.auto_play !== false) {
      audioPlayer.unlock();
    }
    audioPlayer.abortAll();
  }

  function cancelOpening() {
    ++selection;
    opening?.abort();
    opening = undefined;
    openingSessionSignal.value = null;
  }

  function cancelSessionReads() {
    ++refresh;
    ++listRequest;
    cancelOpening();
    creating = false;
    refreshing?.abort();
    refreshing = undefined;
  }

  // Keep history and branch changes from late snapshots, but never borrow
  // the active model of a different session when switching back.
  function preserveSessionModel(session: SessionInfo, atRead: number) {
    if ((modelRevisions.get(session.id) ?? 0) <= atRead && !modelWrites.has(session.id)) return;
    const active = activeSessionSignal.peek();
    const latest = active?.id === session.id ? active : sessionsSignal.peek().find(item => item.id === session.id);
    if (latest) session.profile_id = latest.profile_id;
  }

  // True = opened, false = read failed, undefined = superseded.
  async function selectSession(sessionId: string, characterId?: string): Promise<boolean | undefined> {
    const current = captureCharacterContext();
    if (!current() || creating) return;
    if (characterId && characterId !== activeCharacterSignal.peek()?.id) return false;
    const returning = !!opening && sessionId === activeSessionSignal.peek()?.id;
    cancelOpening();
    if (returning) return true;
    flushConversationDraft();
    stopMedia();
    const request = new AbortController();
    opening = request;
    openingSessionSignal.value = sessionId;
    const modelAtRead = modelRevision;
    try {
      const detail = await api.getSession(sessionId, undefined, undefined, request.signal);
      if (!current() || request !== opening) return;
      preserveSessionModel(detail.session, modelAtRead);
      if (detail.session.id !== sessionId || !applySessionDetailToStore(detail)) {
        statusNoticeSignal.value = "对话不属于当前角色，请重新选择。";
        return false;
      }
      ++refresh;
      refreshing?.abort();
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
    const modelAtRead = modelRevision;
    const latest = () => current() && request === refresh;
    refreshing?.abort();
    const read = new AbortController();
    refreshing = read;
    try {
      const detail = await api.getSession(sessionId, undefined, loadedHistory(sessionId), read.signal);
      if (!latest()) return;
      preserveSessionModel(detail.session, modelAtRead);
      const previousNote = activeSessionSignal.peek()?.author_note || "";
      if (detail.session.id !== sessionId || !applySessionDetailToStore(detail)) return;
      if (previousNote !== (detail.session.author_note || "")) onAuthorNoteLoaded(detail.session.author_note || "");
      return detail;
    } catch (e) {
      if (latest()) statusNoticeSignal.value = uiError("刷新对话失败，请重试。", e);
    } finally {
      if (refreshing === read) refreshing = undefined;
    }
  }

  async function verifyModelAccess() {
    if (opts.verifyModelAccess && !await opts.verifyModelAccess()) {
      throw new DOMException("未确认完整控制权限，无法更改模型。", "NotAllowedError");
    }
  }

  async function setSessionModel(sessionId: string, profileId: string) {
    const current = captureCharacterContext(sessionId);
    const sameCharacter = captureCharacterContext();
    const access = configAccessRevision;
    if (!current() || openingSessionSignal.peek()) return;
    const queue = modelWrites.get(sessionId) ?? {sequence: 0};
    modelWrites.set(sessionId, queue);
    const request = ++queue.sequence;
    const valid = () => sameCharacter() && access === configAccessRevision;
    const write = enqueueConfigWrite(async () => {
      if (!current() || !valid()) return;
      const detail = await api.patchSession(sessionId, {profile_id: profileId});
      if (!valid()) return;
      if (detail.session?.id !== sessionId) throw new Error("切换模型时对话已变更");
      queue.confirmed = profileId;
    }, verifyModelAccess);
    try {
      await write;
    } finally {
      if (request === queue.sequence) {
        modelWrites.delete(sessionId);
        // Only publish when the newest request settles. If it failed, show
        // the last successful write, never a PATCH's stale history snapshot.
        const confirmed = queue.confirmed;
        if (valid() && confirmed !== undefined) {
          modelRevisions.set(sessionId, ++modelRevision);
          const active = activeSessionSignal.peek();
          if (active?.id === sessionId) {
            batch(() => {
              activeSessionSignal.value = {...active, profile_id: confirmed};
              syncCurrentSummary();
            });
          } else {
            sessionsSignal.value = sessionsSignal.peek().map(item =>
              item.id === sessionId ? {...item, profile_id: confirmed} : item);
          }
        }
      }
    }
  }

  async function createSession(title: string) {
    const current = captureCharacterContext();
    const character_id = activeCharacterSignal.peek()?.id;
    if (!character_id || !current() || creating || openingSessionSignal.peek()) return;
    creating = true;
    const request = ++selection;
    openingSessionSignal.value = "creating";
    flushConversationDraft();
    stopMedia();
    try {
      const detail = await api.createSession({ title, character_id });
      if (!current() || request !== selection) return;
      if (!applySessionDetailToStore(detail)) throw new Error("角色与对话不匹配");
      refreshing?.abort();
      void syncSessionsList(false);
      // The new timeline is already installed. Recheck its owner after
      // synchronous selection observers and before changing the editor.
      await Promise.resolve();
      if (!current() || request !== selection || activeSessionSignal.peek()?.id !== detail.session.id) return;
      onAuthorNoteLoaded(detail.session.author_note || "");
      if (typeof document === "undefined" || typeof window === "undefined") return;
      const focused = document.activeElement;
      window.requestAnimationFrame?.(() => {
        if (current() && request === selection && (document.activeElement === focused || document.activeElement === document.body)) {
          document.getElementById("chat-composer-input")?.focus();
        }
      });
    } catch (e) {
      if (current() && request === selection) statusNoticeSignal.value = uiError("新建对话失败，请重试。", e);
    } finally {
      if (request === selection) {
        creating = false;
        openingSessionSignal.value = null;
      }
    }
  }

  async function syncSessionsList(switchIfDeleted = true) {
    const current = captureCharacterContext();
    if (!current()) return;
    const request = ++listRequest;
    const modelAtRead = modelRevision;
    const selected = selection;
    try {
      const sl = await api.listSessions();
      if (!current() || request !== listRequest) return;
      // Recycled sessions are absent too. Only a confirmed permanent deletion clears a draft.
      if (sl.sessions.some(item => item.character_id && item.character_id !== activeCharacterSignal.peek()?.id)) return;
      const cur = activeSessionSignal.peek();
      for (const item of sl.sessions) preserveSessionModel(item, modelAtRead);
      const activeSummary = !switchIfDeleted && cur ? sessionsSignal.peek().find(item => item.id === cur.id) : undefined;
      sessionsSignal.value = activeSummary && !sl.sessions.some(s => s.id === activeSummary.id)
        ? [activeSummary, ...sl.sessions] : sl.sessions;
      if (switchIfDeleted && !openingSessionSignal.peek() && selected === selection && sl.sessions.length > 0 && (!cur || !sl.sessions.some((s) => s.id === cur.id))) {
        await selectSession(sl.sessions[0].id);
      }
    } catch (e) {
      if (current() && request === listRequest) statusNoticeSignal.value = uiError("同步对话列表失败，请重试。", e);
    }
  }

  function blocked() {
    return isBusySignal.peek() || admissionPendingSignal.peek() || stoppingSignal.peek() || !!openingSessionSignal.peek();
  }

  // Only the first idle handshake *during* admission is ambiguous. The POST
  // may still be compiling a reply or may already have completed off-stream.
  async function reconcileAdmission(sessionId: string, result: { turn_id: number; assistant_message_id?: string; swipe_id?: string },
      handshake: number, current: () => boolean) {
    if (isBusySignal.peek() && !streamingTurnIdSignal.peek() && result.turn_id) streamingTurnIdSignal.value = result.turn_id;
    const detail = await refreshSession(sessionId);
    if (!current() || idleHandshakeGeneration.peek() === handshake || streamingMsgIdSignal.peek() ||
        streamingTurnIdSignal.peek() !== result.turn_id || stoppingSignal.peek()) return;
    const reply = detail?.messages.find(m => m.id === result.assistant_message_id);
    const swipe = reply?.swipes.find(sw => sw.id === result.swipe_id);
    if (swipe?.display_text || swipe?.raw_content || swipe?.reply_status || (detail && !result.assistant_message_id)) {
      endStreaming();
      opts.onAwaitingReply?.(false);
      void syncSessionsList(false);
    } else requestSessionSnapshot(sessionId);
  }

  function retrySend() {
    const failed = failedSendSignal.peek();
    if (!failed || blocked()) return;
    return handleSend(undefined, undefined, undefined, failed.draft);
  }

  function restoreFailedSend() {
    const failed = failedSendSignal.peek();
    if (!failed) return;
    const latest = composerDraft.peek();
    if (latest !== failed.draft) {
      const attachments = [...latest.attachments, ...failed.draft.attachments.filter(a => !latest.attachments.some(b => b.id === a.id))];
      if (attachments.length > 6) {
        statusNoticeSignal.value = "合并后附件超过 6 个，请先移除部分附件。";
        return;
      }
      updateComposerDraft({text: [latest.text, failed.draft.text].filter(Boolean).join("\n"), attachments});
      flushConversationDraft();
    }
    dismissFailedSend();
    document.getElementById?.("chat-composer-input")?.focus();
  }

  async function handleSend(textOverride?: string, companion?: CompanionTurn, signal?: AbortSignal, retry?: Draft) {
    const curSess = activeSessionSignal.value;
    if (!curSess || switchingCharacterSignal.value || signal?.aborted) return;
    const sessionId = curSess.id;
    const current = captureCharacterContext(sessionId);
    const draft = retry ?? composerDraft.peek();
    const characterId = curSess.character_id || activeCharacterSignal.peek()?.id || "";
    const text = (textOverride ?? draft.text).trim();
    const automatic = companion?.turn_source === "proactive" || companion?.turn_source === "screen_watch";
    const voiceInput = !automatic && companion?.live_voice_call === true;
    const usingDraft = !automatic && textOverride === undefined;
    const atts = usingDraft ? draft.attachments : [];
    if (!automatic && !text && atts.length === 0) return;
    // Push-to-talk is already persisted by the recorder. Live calls submit a
    // separate utterance, so append it to the latest edits only on rejection.
    const retainVoiceInput = () => {
      if (!voiceInput || usingDraft || !text || !current()) return;
      const latest = composerDraft.peek().text;
      updateComposerDraft({ text: latest ? `${latest} ${text}` : text });
      statusNoticeSignal.value = "转写已保留在草稿，稍后可发送。";
    };
    if (blocked()) {
      retainVoiceInput();
      return;
    }
    if (!automatic && text && !atts.length && (handleSingingInterjection(text) || handleSongGameInput(text))) {
      if (usingDraft && draft === composerDraft.peek()) {
        clearSentDraft(characterId, curSess.id, draft);
        draftAcceptedSignal.value++;
      }
      return;
    }
    // Plugins may answer slash commands entirely offline.
    if (!text.startsWith("/") && needsConversationSetup(configSignal.peek(), curSess)) {
      if (!automatic) {
        if (voiceInput) retainVoiceInput();
        else if (!usingDraft && !draft.text && !draft.attachments.length) updateComposerDraft({text});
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

    const handshake = idleHandshakeGeneration.peek();
    const sent = usingDraft ? draft : { text, attachments: atts };
    let pending: MessageItem | undefined;
    let submission: ReturnType<typeof trackSubmission> | undefined;
    const detach = usingDraft && draft === composerDraft.peek();
    batch(() => {
      admissionPendingSignal.value = true;
      clearTurnWaiting();
      prepareReplyAudio();
      clearReplyFailure();
      streamingTurnIdSignal.value = null;
      isBusySignal.value = true;
      statusNoticeSignal.value = "";
      if (!automatic) pending = appendPendingUser(curSess, sent);
      if (detach) clearSentDraft(characterId, curSess.id, draft);
      else flushConversationDraft();
    });
    function rejectSend(error?: unknown) {
      settlePendingUser(pending);
      if (automatic) return;
      if (voiceInput && !usingDraft) { retainVoiceInput(); return; }
      const restored = detach && restoreSentDraft(characterId, sessionId, sent);
      if (restored && !error) return;
      rememberFailedSend(characterId, sessionId, {
        draft: sent, restored, notice: error ? uiError("发送失败。", error) : "消息未发送。",
      });
    }
    opts.onAwaitingReply?.(true);
    // Hanging up revokes only this unsent utterance. A screenshot can still
    // be pending, so unlock the composer without waiting for it to return.
    const cancelCapture = () => {
      if (admitting !== admission || admission.result || !current() || request !== pendingSend
          || streamingTurnIdSignal.peek() !== null) return;
      ++pendingSend;
      admitting = undefined;
      admissionPendingSignal.value = false;
      rejectSend();
      opts.onAwaitingReply?.(false);
      endStreaming();
    };
    admission.cancelCapture = cancelCapture;
    if (voiceInput) signal?.addEventListener("abort", cancelCapture, {once:true});
    try {
      const frames = companion?.vision_frames ?? await opts.captureVision?.();
      if (!current() || request !== pendingSend) {
        if (!current() && detach) rejectSend();
        return;
      }
      if (voiceInput && signal?.aborted) { cancelCapture(); return; }
      if (pending) submission = trackSubmission(pending);
      const result = await (admission.result = api.sendMessage(
        curSess.id, curSess.active_branch_id, text, atts, undefined,
        {...companion, live_voice_call: !!opts.isLiveCall?.(), vision_frames: frames}, voiceInput ? undefined : signal));
      if (result?.skipped) {
        rejectSend();
        if (!current() || streamingTurnIdSignal.peek() !== null) return;
        endStreaming();
        opts.onAwaitingReply?.(false);
        return;
      }
      confirmSentDraft(characterId, sessionId, sent);
      if (!current()) return;
      settlePendingUser(pending, result.user_message_id);
      if (detach) draftAcceptedSignal.value++;
      if (request !== pendingSend) return;
      void reconcileAdmission(curSess.id, result, handshake, current);
    } catch (e) {
      if (submission?.accepted) {
        confirmSentDraft(characterId, sessionId, sent);
        settlePendingUser(pending);
        if (current()) void refreshSession(curSess.id);
        return;
      }
      rejectSend(e);
      if (!current() || streamingTurnIdSignal.peek() !== null) return;
      opts.onAwaitingReply?.(false);
      endStreaming();
      if (voiceInput && (!signal?.aborted || admission.result)) {
        statusNoticeSignal.value = uiError("发送失败，转写已保留在草稿。", e);
      }
    } finally {
      if (voiceInput) signal?.removeEventListener("abort", cancelCapture);
      if (admitting === admission) {
        admitting = undefined;
        if (current()) admissionPendingSignal.value = false;
      }
    }
  }

  async function handleAbort(liveBargeIn = false) {
    if (stoppingSignal.peek()) return;
    clearTurnWaiting();
    if (admitting?.cancelCapture && !admitting.result && admitting.current() && streamingTurnIdSignal.peek() === null) {
      stopMedia();
      admitting.cancelCapture();
      return;
    }
    stoppingSignal.value = true;
    const request = ++pendingSend;
    const curSess = activeSessionSignal.value;
    const cut = liveBargeIn ? audioPlayer.getPlaybackCutState() : null;
    let turn = cut?.turn_id ?? streamingTurnIdSignal.peek() ?? audioPlayer.activeServerTurn;
    if (turn) audioPlayer.abortTurn(turn);
    stopMedia();
    opts.onAwaitingReply?.(false);
    if (!curSess || switchingCharacterSignal.value) {
      stoppingSignal.value = false;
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
        if (!accepted?.turn_id || accepted.skipped || !current()) return;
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
        if (turn && streamingMsgIdSignal.peek()) await refreshSession(curSess.id);
        else if (turn && isBusySignal.peek()) void refreshSession(curSess.id);
        if (stillStopping()) endStreaming();
      }
      if (current() && request === pendingSend) stoppingSignal.value = false;
    }
  }

  async function handleRegenerate(msgId: string) {
    const activeSession = activeSessionSignal.value;
    if (!activeSession || blocked() || switchingCharacterSignal.value) return;
    if (needsConversationSetup(configSignal.peek(), activeSession)) {
      opts.onModelSetup?.();
      return;
    }
    const current = captureCharacterContext(activeSession.id);
    const request = ++pendingSend;
    prepareReplyAudio();
    clearReplyFailure();
    clearTurnWaiting();
    streamingTurnIdSignal.value = null;
    isBusySignal.value = true;
    admissionPendingSignal.value = true;
    const handshake = idleHandshakeGeneration.peek();
    const admission: NonNullable<typeof admitting> = {current};
    admitting = admission;
    try {
      const result = await (admission.result = api.regenerateMessage(
        activeSession.id, activeSession.active_branch_id, msgId, undefined, opts.isLiveCall?.()));
      if (!current() || request !== pendingSend) return;
      if (isBusySignal.peek()) reserveReplySwipe(msgId, result.swipe_id, result.swipe_index);
      void reconcileAdmission(activeSession.id, result, handshake, current);
    } catch (e) {
      if (!current() || request !== pendingSend || streamingTurnIdSignal.peek() !== null) return;
      endStreaming();
      statusNoticeSignal.value = uiError("重新生成失败，请重试。", e);
    } finally {
      if (admitting === admission) {
        admitting = undefined;
        if (current()) admissionPendingSignal.value = false;
      }
    }
  }

  async function handleSynthesize(msgId: string, swipeId: string, segIdx?: number) {
    const activeSession = activeSessionSignal.value;
    if (!activeSession || switchingCharacterSignal.value) return;
    if (blocked()) {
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
    if (switchingCharacterSignal.peek() || stoppingSignal.peek() || openingSessionSignal.peek()) return;
    const msg = messagesSignal.peek()[messageIndex(msgId)];
    const swipe = msg?.swipes.find((sw) => sw.id === swipeId);
    const playable = (swipe?.segments || [])
      .filter((s) => Boolean(s.audio_url))
      .slice()
      .sort((a, b) => a.seg_idx - b.seg_idx);

    if (segIdx !== undefined) {
      const target = playable.find((s) => s.seg_idx === segIdx);
      if (target) {
        audioPlayer.bumpManualGeneration?.();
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
      audioPlayer.bumpManualGeneration?.();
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
    const active = activeSessionSignal.peek();
    if (!active || switchingCharacterSignal.peek() || openingSessionSignal.peek()) return;
    const {id, active_branch_id: source_branch_id} = active;
    const current = captureCharacterContext();
    const previous = forkQueue.get(id);
    const name = `${isCheckpoint ? "检查点" : "新分支"} ${new Date().toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })}`;
    const run = async () => {
      if (previous) await previous;
      if (!current()) return;
      try {
        const sameTimeline = captureCharacterContext(id);
        const modelAtRead = modelRevision;
        const result = await api.createBranch(id, {
          name, source_branch_id, fork_from_message_id: msgId, is_checkpoint: isCheckpoint, switch_to: !isCheckpoint,
        });
        if (!current() || activeSessionSignal.peek()?.id !== id || result.session.id !== id) return;
        // Never install an older snapshot after leaving and re-entering the
        // session. A queued checkpoint may also have a different source.
        if (!sameTimeline()) {
          await refreshSession(id);
          return;
        }
        preserveSessionModel(result.session, modelAtRead);
        if (!applySessionDetailToStore(result)) return;
        ++refresh;
        refreshing?.abort();
        statusNoticeSignal.value = `已创建${isCheckpoint ? "检查点" : "分支"}「${name}」`;
        void syncSessionsList(false);
      } catch (e) {
        if (current() && activeSessionSignal.peek()?.id === id) {
          statusNoticeSignal.value = uiError("创建分支失败，请重试。", e);
          void refreshSession(id);
        }
      }
    };
    const task = run();
    forkQueue.set(id, task);
    try { await task; } finally { if (forkQueue.get(id) === task) forkQueue.delete(id); }
  }

  // Bind both layouts to the timeline that rendered their message rows.
  function messageActions(sessionId: string | null) {
    const current = captureCharacterContext(sessionId);
    async function mutate<T>(id: string, change: () => Promise<T>, apply: (row: MessageItem, result: T, index: number) => void,
        error: string, refreshConflict = false) {
      if (!sessionId || !current() || openingSessionSignal.peek()) return false;
      try {
        const result = await change();
        if (!current()) return false;
        const index = messageIndex(id);
        if (index >= 0) batch(() => {
          apply(messagesSignal.peek()[index], result, index);
          syncCurrentSummary();
        });
        void refreshSession(sessionId);
        void syncSessionsList(false);
        return true;
      } catch (err) {
        if (refreshConflict && (err as { status?: number })?.status === 409 && current()) {
          await refreshSession(sessionId);
        }
        if (current()) statusNoticeSignal.value = uiError(error, err);
        return false;
      }
    }
    return {
      onSwipe: (id: string, delta: number) => mutate(id, () => {
        audioPlayer.abortAll();
        return api.swipeMessage(id, { delta });
      }, (row, result, index) => {
        if (row.swipes.some(sw => sw.swipe_index === result.active_swipe_index)) {
          replaceMessage(index, {...row, active_swipe_index: result.active_swipe_index});
        }
      }, "切换回复版本失败，请重试。"),
      onEditSave: (id: string, edit: MessageEdit) =>
        mutate(id, () => api.editMessage(id, edit), (row, _, index) => {
          const swipes = row.swipes.map(sw => sw.id !== edit.expected_swipe_id ? sw : {
            ...sw, raw_content: edit.raw_content, thought_text: edit.thought_text,
            ...(sw.raw_content === edit.raw_content ? {} : {display_text: edit.raw_content, segments: []}),
          });
          replaceMessage(index, {...row, swipes});
        }, "保存修改失败，请重试。", true),
      onToggleHide: (id: string, hide: boolean) =>
        mutate(id, () => api.editMessage(id, { is_hidden: hide }), (row, _, index) => {
          replaceMessage(index, {...row, is_hidden: Number(hide)});
        }, "更新消息可见性失败，请重试。"),
      onDelete: (id: string, truncate: boolean) =>
        mutate(id, () => api.deleteMessage(id, truncate), (_, __, index) => {
          const rows = messagesSignal.peek().slice();
          forgetUsage(rows.splice(index, truncate ? rows.length - index : 1));
          messagesSignal.value = rows;
        }, "删除消息失败，请重试。"),
      onRegenerate: handleRegenerate,
      onSynthesize: handleSynthesize,
      onReplayAudio: handleReplayAudio,
      onBranchFrom: handleBranchFrom,
    };
  }

  return {
    createSession, selectSession, refreshSession, setSessionModel, verifyModelAccess, cancelSessionReads, syncSessionsList, messageActions,
    handleSend, retrySend, restoreFailedSend, handleAbort, handleRegenerate, handleSynthesize, handleReplayAudio, handleBranchFrom,
  };
}
