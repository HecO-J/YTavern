import { batch } from "@preact/signals";
import { reportClientError } from "../utils/clientLogReporter";
import { AudioQueuePlayer } from "../services/audioQueue";
import { api, invalidatePlaybackDetail, playbackClient } from "../services/api";
import { offerSongCue, songIntro, stopSinging } from "../services/singingControls";
import type { ReplyStart, ReplyText, SegmentEvent, VoiceState } from "../types/sessionEvents";
import { decodeSessionEvent, eventErrorContext, terminalEnvelope, type SessionEvent } from "./sessionEventDecoder";
import {
  activeCharacterSignal,
  activeSessionSignal,
  messagesSignal,
  messageIndex, rememberUsage, replaceMessage, reserveReplySwipe, takeReplySwipe, usageReceipts,
  admissionPendingSignal, idleHandshakeGeneration, stoppingSignal, syncCurrentSummary,
  captureCharacterContext, confirmSubmission,
  avatarStateSignal,
  clearReplyFailure, clearTurnWaiting, turnWaitingSignal,
  configSignal,
  endStreaming,
  failedReplySignal,
  healthSignal,
  isBusySignal,
  isSingingSignal,
  mascotStateHintSignal,
  reconnectingSignal,
  statusNoticeSignal,
  streamingContentSignal,
  streamingMsgIdSignal,
  streamingTurnIdSignal,
  streamingVoiceExpected,
  switchingVoiceEngine,
  streamingThoughtSignal,
  upsertSegmentInMessages,
} from "./appStore";
import type { AvatarStateEventData, SpeechSegment } from "../types";

export interface SseSubscriptionHandlers {
  audioPlayer: AudioQueuePlayer;
  onRefreshSession: (sid: string) => void;
  onSyncSessions: () => void;
  onPluginsChanged?: () => void;
  onAvatarEvent?: (evt: AvatarStateEventData) => void;
  onAccessRevoked?: () => void;
  onStreamClosed?: () => void;
  onAsrStopped?: () => void;
}

// A history read cannot distinguish a withdrawn turn from an uncommitted
// regeneration. Ask the current stream for a new generating/reply snapshot.
const snapshotRequests = new Map<string, () => void>();

export function requestSessionSnapshot(sessionId: string) {
  snapshotRequests.get(sessionId)?.();
}

function buildSpeechSegment(pkt: SegmentEvent): SpeechSegment {
  return {
    swipe_id: pkt.swipe_id ?? "",
    seg_idx: pkt.seg_idx,
    revision: pkt.revision ?? 0,
    display_text: pkt.display_text ?? "",
    tts_text: pkt.tts_text ?? "",
    emotion_id: pkt.emotion || activeCharacterSignal.value?.default_emotion || "neutral",
    intent: pkt.intent ?? "",
    speed: 1.0,
    pause_after_ms: pkt.pause_after_ms ?? 300,
    duration_ms: pkt.duration_ms ?? 0,
    synthesis_ms: typeof pkt.synthesis_ms === "number" && pkt.synthesis_ms > 0 ? pkt.synthesis_ms : undefined,
    audio_url: pkt.audio_url,
  };
}

export function subscribeSessionEvents(sessionId: string, handlers: SseSubscriptionHandlers): () => void {
  const url = `/api/events/${encodeURIComponent(sessionId)}?playback_client=${encodeURIComponent(playbackClient)}`;
  let es: EventSource;
  let reconnect: ReturnType<typeof setTimeout> | undefined;
  let retryDelay = 900;
  let greeted = false;
  const inTimeline = captureCharacterContext(sessionId);
  const branch = activeSessionSignal.peek()?.active_branch_id;
  let closed = false;
  const current = () => !closed && inTimeline();
  let sawDisconnect = false;
  let activeTurnId: number | null = null;
  let activeSwipe = "";
  let receivedToken = false;
  let latestTurn = 0;
  let latestEpoch = 0;
  let finishedTurn = 0;
  let serverId = "";
  let asrEpoch: number | undefined;
  const notifiedAudio = new Set<string>();
  const cutSwipes = new Set<string>();
  let pendingCutError = "";
  let unconfirmed: (() => Promise<void>) | undefined;
  let retryTimer: number | undefined;
  const receivesVoice = (client: unknown) => !client || client === playbackClient || client === handlers.audioPlayer.readingClient;
  const stopIncomingVoice = () => {
    if (handlers.audioPlayer.pendingSpeech || handlers.audioPlayer.activeServerTurn) handlers.audioPlayer.abortAll();
  };

  function updateAsrEnabled(enabled?: boolean, epoch?: number) {
    if (typeof enabled !== "boolean") return;
    // A reconnect can miss an entire off/on cycle. Stop capture before UI
    // updates are batched, but leave ordinary short reconnects alone.
    const next = typeof epoch === "number" ? epoch : asrEpoch;
    if (!enabled || (asrEpoch !== undefined && next !== asrEpoch)) handlers.onAsrStopped?.();
    asrEpoch = next;
    const cfg = configSignal.peek();
    if (!cfg || (cfg.voice_settings?.asr_enabled !== false) === enabled) return;
    configSignal.value = {...cfg, voice_settings: {...cfg.voice_settings, asr_enabled: enabled}};
  }

  function updateVoiceState(state?: VoiceState) {
    const health = healthSignal.peek();
    if (!health || !state || typeof state.ready !== "boolean" || switchingVoiceEngine.peek()) return;
    if (state.character && state.character !== activeCharacterSignal.peek()?.id) return;
    const engine = typeof state.engine === "string" ? state.engine : null;
    if (state.ready === health.tts_ready && engine === (health.tts_engine ?? null)
      && !!state.loading === !!health.tts_loading && !!state.failed === !!health.tts_error
      && !!state.lora_available === !!health.tts_lora_available) return;
    healthSignal.value = {
      ...health, tts_ready: state.ready, tts_engine: engine, tts_loading: !!state.loading,
      tts_lora_available: !!state.lora_available,
      tts_error: state.failed ? health.tts_error || "语音启动失败，请检查引擎与音色。" : "",
    };
  }

  function retryReceipt() {
    globalThis.clearTimeout(retryTimer);
    const send = unconfirmed;
    if (send && current()) void send().catch(() => {
      if (unconfirmed === send && current()) retryTimer = window.setTimeout(retryReceipt, 3000);
    });
  }

  function startReply(pkt: ReplyStart, snapshot = false) {
    const turn = pkt.turn_id;
    if ("session_id" in pkt && pkt.session_id !== sessionId) return;
    if (!turn || !pkt.message_id || (branch && pkt.branch_id && branch !== pkt.branch_id)) return;
    if (turn < latestTurn || turn <= finishedTurn || turn < (streamingTurnIdSignal.peek() || 0)) return;
    if (pkt.epoch !== undefined && pkt.epoch < latestEpoch) return;
    const first = activeTurnId !== turn;
    if (!first && (!snapshot || (receivedToken && pkt.waiting_phase) || pkt.message_id !== streamingMsgIdSignal.peek()
        || (activeSwipe && pkt.swipe_id && pkt.swipe_id !== activeSwipe)
        || (pkt.epoch !== undefined && pkt.epoch !== latestEpoch))) return;
    latestEpoch = pkt.epoch ?? latestEpoch;
    const ownPlayback = !pkt.playback_client || pkt.playback_client === playbackClient;
    if (pkt.playback_client === playbackClient && (!pkt.source || pkt.source === "chat")) confirmSubmission();
    const previous = handlers.audioPlayer.activeServerTurn;
    if (first && ((ownPlayback && activeTurnId) || (previous && previous < turn))) handlers.audioPlayer.abortAll();
    if (first && ownPlayback && !stoppingSignal.peek()) {
      stopSinging();
      songIntro.begin(turn);
      if (pkt.tts_expected && pkt.swipe_id) {
        const target = {turn_id: turn, message_id: pkt.message_id, swipe_id: pkt.swipe_id};
        handlers.audioPlayer.beginLivePlayback(target, pkt.track_playback ? (completed) => {
          const send = async () => {
            await api.reportPlayback(sessionId, target.turn_id, target.message_id, target.swipe_id, completed);
            if (unconfirmed === send) unconfirmed = undefined;
          };
          unconfirmed = send;
          retryReceipt();
        } : undefined);
      }
    }
    activeTurnId = latestTurn = turn;
    activeSwipe = pkt.swipe_id ?? "";
    receivedToken = !!(pkt.thought_text?.trim() || pkt.display_text?.trim()) || (!first && receivedToken);
    const index = "swipe_index" in pkt ? pkt.swipe_index : undefined;
    reserveReplySwipe(pkt.message_id, activeSwipe, typeof index === "number" && Number.isSafeInteger(index) && index >= 0 ? index : undefined);
    pendingCutError = "";
    batch(() => {
      isBusySignal.value = true;
      streamingTurnIdSignal.value = turn;
      streamingVoiceExpected.value = ownPlayback && !!pkt.tts_expected;
      streamingMsgIdSignal.value = pkt.message_id;
      clearTurnWaiting();
      if (!stoppingSignal.peek()) {
        streamingThoughtSignal.value = pkt.thought_text ?? "";
        streamingContentSignal.value = pkt.display_text ?? "";
        if (!receivedToken && pkt.waiting_phase) {
          turnWaitingSignal.value = {turnId: turn, phase: pkt.waiting_phase, elapsedMs: pkt.waiting_elapsed_ms ?? 0};
        }
      }
      mascotStateHintSignal.value = "";
      if (first) {
        clearReplyFailure();
        statusNoticeSignal.value = "";
      }
    });
    if (first && !snapshot && (!pkt.source || pkt.source === "chat") && pkt.playback_client !== playbackClient &&
        !messagesSignal.peek()[messageIndex(pkt.message_id)]?.swipes.some(sw => sw.id === activeSwipe)) {
      // Only the submitting window receives the HTTP acknowledgement. Other
      // windows also need the newly reserved row before the next token arrives.
      handlers.onRefreshSession(sessionId);
    }
  }

  function finishReply(turn: number) {
    finishedTurn = Math.max(finishedTurn, turn || activeTurnId || 0);
    activeTurnId = null;
    activeSwipe = "";
    endStreaming();
  }

  function applyCompletedText(pkt: ReplyText) {
    // Avoid swapping the visible reply for its empty database placeholder
    // between the last token and the asynchronous history read.
    if (!pkt.message_id || !pkt.swipe_id || typeof pkt.display_text !== "string" || pkt.cancelled) return;
    const messages = messagesSignal.peek();
    const i = messageIndex(pkt.message_id);
    if (i < 0) return;
    const msg = messages[i];
    const swipes = msg.swipes.slice();
    let j = swipes.findIndex(sw => sw.id === pkt.swipe_id);
    const reserved = takeReplySwipe(pkt.message_id, pkt.swipe_id);
    if (j < 0 && reserved) j = swipes.push(reserved) - 1;
    if (j < 0) return;
    const sw = swipes[j];
    swipes[j] = {
      ...sw,
      display_text: pkt.display_text,
      reply_status: pkt.reply_status,
      thought_text: pkt.thought_text ?? streamingThoughtSignal.peek(),
      raw_content: pkt.raw_content ?? sw.raw_content,
      prompt_tokens: pkt.usage?.prompt_tokens ?? sw.prompt_tokens,
      cached_tokens: pkt.usage?.cached_tokens ?? sw.cached_tokens,
      completion_tokens: pkt.usage?.completion_tokens ?? sw.completion_tokens,
      ...usageReceipts.peek().get(sw.id),
    };
    replaceMessage(i, { ...msg, swipes, active_swipe_index: sw.swipe_index ?? msg.active_swipe_index });
    syncCurrentSummary();
  }

  function connect() {
    const source = es = new EventSource(url);
    source.onerror = () => { if (es === source) onDisconnect(); };
    source.onmessage = ev => { if (es === source) onPacket(ev); };
  }

  function requestSnapshot() {
    if (!current() || reconnect !== undefined) return;
    sawDisconnect = true;
    clearTurnWaiting();
    es.close();
    connect();
  }

  function onDisconnect() {
    if (!current()) return;
    sawDisconnect = true;
    clearTurnWaiting();
    if (greeted || isBusySignal.peek()) reconnectingSignal.value = true;
    // CONNECTING belongs to the browser. A non-200 response, wrong MIME
    // type or fatal network error leaves EventSource permanently CLOSED.
    if (es.readyState === 2 && reconnect === undefined) {
      es.close();
      handlers.onStreamClosed?.();
      reconnect = globalThis.setTimeout(() => {
        reconnect = undefined;
        if (current()) connect();
      }, retryDelay);
      retryDelay = Math.min(30000, retryDelay * 2);
    }
    if (songIntro.waitingForIntro) statusNoticeSignal.value = "导语播放连接中断，可重新点歌。";
    songIntro.clear();
    if (handlers.audioPlayer.pendingSpeech || handlers.audioPlayer.getPlaybackCutState()) handlers.audioPlayer.abortAll();
    handlers.audioPlayer.finishInterruptedStream();
  }

  function reportFailure(packet: unknown, error: unknown) {
    reportClientError("sse", "会话事件处理失败", JSON.stringify(eventErrorContext(packet, error)));
  }

  function onPacket(ev: MessageEvent<string>) {
    if (!current()) return;
    let raw: unknown;
    try {
      raw = JSON.parse(ev.data);
    } catch (error) {
      reportFailure(null, error);
      return;
    }
    // Events without an explicit session inherit this subscription's URL.
    if (raw && typeof raw === "object") {
      if ("session_id" in raw && raw.session_id !== sessionId) return;
      if ("type" in raw && raw.type === "turn_stopped") {
        if (!("turn_id" in raw) || !activeTurnId || raw.turn_id !== activeTurnId) return;
        raw = {...raw, type: "turn_aborted"};
      }
    }
    const pkt = decodeSessionEvent(raw);
    if (!pkt) {
      reportFailure(raw, new TypeError());
      const terminal = terminalEnvelope(raw, branch);
      if (terminal && terminal.turn_id === (streamingTurnIdSignal.peek() || activeTurnId)) {
        recoverTerminal(terminal, terminal.turn_id);
      }
      return;
    }
    const turn = pkt.turn_id ?? (pkt.type === "avatar_state" ? pkt.data.turn_id : 0);
    try {
      dispatch(pkt, turn);
    } catch (error) {
      reportFailure(pkt, error);
      if (pkt.type === "turn_aborted" || terminalEnvelope(pkt, branch)) recoverTerminal(pkt, turn);
    }
  }

  function recoverTerminal(pkt: {type: string; epoch?: number}, turn: number) {
    if (!current() || (pkt.epoch !== undefined && pkt.epoch < latestEpoch)) return;
    // Never tear down a new admission, or a newer turn on a late cut.
    if (turn && (turn < latestTurn || (activeTurnId && activeTurnId !== turn) ||
        (streamingTurnIdSignal.peek() && streamingTurnIdSignal.peek() !== turn))) return;
    latestEpoch = pkt.epoch ?? latestEpoch;
    const attempt = (action: () => void) => {
      try { action(); } catch (failure) { reportFailure(pkt, failure); }
    };
    if (activeTurnId || (isBusySignal.peek() && turn > finishedTurn)) {
      attempt(() => finishReply(turn));
      attempt(() => songIntro.clear());
      if (turn) attempt(() => handlers.audioPlayer.abortTurn(turn));
      attempt(() => handlers.audioPlayer.abortAll());
      attempt(() => { statusNoticeSignal.value = "回复处理出错，正在重新载入对话。"; });
    } else if (pkt.type === "turn_aborted" && !isBusySignal.peek()) {
      // Abort closes the text turn before touching the audio queue.
      attempt(() => handlers.audioPlayer.abortAll());
    }
    attempt(() => handlers.onRefreshSession(sessionId));
    attempt(() => handlers.onSyncSessions());
  }

  function dispatch(pkt: SessionEvent, turn: number) {
    const delta = pkt.type === "thought_delta" || pkt.type === "content_delta";
    if (turn && turn < Math.max(latestTurn, streamingTurnIdSignal.peek() || 0) && pkt.type !== "message_truncated") return;
    if (pkt.type === "turn_status" && (receivedToken || sawDisconnect ||
        pkt.branch_id !== branch || (pkt.epoch ?? 0) !== latestEpoch)) return;
    if ((delta || pkt.type === "turn_status" || pkt.type === "usage") && (stoppingSignal.peek() || !activeTurnId
        || turn !== activeTurnId || streamingTurnIdSignal.peek() !== turn
        || (pkt.epoch !== undefined && pkt.epoch !== latestEpoch)
        || (pkt.message_id !== undefined && pkt.message_id !== streamingMsgIdSignal.peek())
        || (activeSwipe && pkt.swipe_id !== undefined && pkt.swipe_id !== activeSwipe))) return;
    if (pkt.branch_id && branch && branch !== pkt.branch_id) {
      if (pkt.type === "turn_started") handlers.onRefreshSession(sessionId);
      return;
    }
    // Snapshots may reset the server clock. Their nested reply is checked
    // in startReply after processing the server identity.
    if (pkt.type !== "connected" && pkt.type !== "stream_resync" && pkt.epoch !== undefined) {
      if (pkt.epoch < latestEpoch) return;
      if (pkt.type !== "turn_started" && pkt.type !== "turn_aborted" && turn &&
          turn >= latestTurn && (!activeTurnId || turn === activeTurnId)) latestEpoch = pkt.epoch;
    }
    // A committed cut supersedes packets already queued by the producer or TTS worker.
    const cutKey = `${pkt.turn_id}/${pkt.swipe_id}`;
    const cut = pkt.swipe_id && cutSwipes.has(cutKey);
    const settledFailure = pkt.type === "turn_error" && cut && cutKey === pendingCutError && !isBusySignal.peek();
    if (cut && pkt.type !== "turn_aborted" && !settledFailure) return;
    switch (pkt.type) {
      case "access_revoked":
        unsubscribe();
        handlers.onAccessRevoked?.();
        return;
      case "voice_state":
        updateVoiceState(pkt);
        break;
      case "asr_state":
        updateAsrEnabled(pkt.asr_enabled, pkt.asr_epoch);
        break;
      case "speech_stopped":
        stopIncomingVoice();
        streamingVoiceExpected.value = false;
        break;
      case "stream_resync":
      case "connected": {
        updateAsrEnabled(pkt.asr_enabled, pkt.asr_epoch);
        updateVoiceState(pkt.voice_state);
        if (pkt.type === "stream_resync") stopIncomingVoice();
        retryDelay = 900;
        reconnectingSignal.value = false;
        if (pkt.server_id && serverId && pkt.server_id !== serverId) {
          handlers.audioPlayer.resetServer();
          finishReply(0);
          latestEpoch = latestTurn = finishedTurn = 0;
          cutSwipes.clear();
          notifiedAudio.clear();
          pendingCutError = "";
          unconfirmed = undefined;
        }
        if (pkt.server_id) serverId = pkt.server_id;
        // A fast text reply can finish between POST admission and the
        // first subscription. Reconcile that acknowledged turn as well.
        if (pkt.generating === false && !pkt.reply) idleHandshakeGeneration.value++;
        const missedReply = !greeted && pkt.generating === false && !pkt.reply && !!streamingTurnIdSignal.peek();
        greeted = true;
        const resync = sawDisconnect || missedReply || pkt.type === "stream_resync";
        if (resync) {
          sawDisconnect = false;
          retryReceipt();
        }
        if (pkt.reply) startReply(pkt.reply, true);
        else if (resync && pkt.generating !== true && isBusySignal.peek() &&
            (!admissionPendingSignal.peek() || !!streamingTurnIdSignal.peek())) finishReply(0);
        if (pkt.memory_sleep_notice) statusNoticeSignal.value = pkt.memory_sleep_notice;
        if (resync || pkt.reply) {
          handlers.onRefreshSession(sessionId);
          handlers.onSyncSessions();
        }
        break;
      }
      case "memory_sleep_paused":
        statusNoticeSignal.value = pkt.notice;
        break;
      case "plugins_changed":
        if (pkt.active_character_id !== activeCharacterSignal.peek()?.id) handlers.onPluginsChanged?.();
        break;
      case "turn_started":
        startReply(pkt);
        break;
      case "turn_status": {
        const previous = turnWaitingSignal.peek();
        const elapsedMs = pkt.elapsed_ms ?? previous?.elapsedMs ?? 0;
        if (previous && elapsedMs < previous.elapsedMs) break;
        turnWaitingSignal.value = {turnId: turn, phase: pkt.phase, elapsedMs};
        break;
      }
      case "reading_started": {
        if (!turn || !pkt.playback_client) break;
        latestTurn = turn;
        const previous = handlers.audioPlayer.activeServerTurn;
        if (previous && previous < turn) handlers.audioPlayer.abortAll();
        handlers.audioPlayer.bindReading(pkt.playback_client, turn);
        break;
      }
      case "speech_plan":
        handlers.audioPlayer.setLivePlan(pkt.turn_id, pkt.segments);
        break;
      case "thought_delta":
      case "content_delta":
        if (!receivedToken && pkt.delta.trim()) {
          receivedToken = true;
          clearTurnWaiting();
        }
        if (pkt.type === "thought_delta") streamingThoughtSignal.value += pkt.delta;
        else {
          if (!streamingContentSignal.peek()) mascotStateHintSignal.value = "";
          streamingContentSignal.value += pkt.delta;
        }
        break;
      case "avatar_state": {
        const data = pkt.data;
        if (receivesVoice(data.extras?.playback_client)) {
          avatarStateSignal.value = data;
          handlers.onAvatarEvent?.(data);
        }
        break;
      }
      case "plugin_voice":
        if (!isSingingSignal.peek() && (!pkt.playback_client || pkt.playback_client === playbackClient)) {
          handlers.audioPlayer.enqueue({ turn_id: activeTurnId || 0, message_id: "", swipe_id: "",
            seg_idx: -1, emotion: pkt.emotion_id || activeCharacterSignal.peek()?.default_emotion || "neutral", pause_after_ms: 0, audio_url: pkt.audio_url });
        }
        break;
      case "song_cue":
        if (pkt.playback_client === playbackClient) offerSongCue(pkt);
        break;
      case "segment_stream_chunk": {
        if (isSingingSignal.peek() || stoppingSignal.peek()) break;
        if (!receivesVoice(pkt.playback_client)) break;
        handlers.audioPlayer.enqueueStreamChunk({
          turn_id: pkt.turn_id,
          message_id: pkt.message_id,
          swipe_id: pkt.swipe_id,
          seg_idx: pkt.seg_idx,
          seq: pkt.seq,
          sample_rate: pkt.sample_rate,
          pcm_b64: pkt.pcm_b64,
          emotion: pkt.emotion || activeCharacterSignal.value?.default_emotion || "neutral",
          intent: pkt.intent ?? "",
          avatar_cue: pkt.avatar_cue,
        });
        break;
      }
      case "segment_stream_end":
      case "segment_ready": {
        const seg = buildSpeechSegment(pkt);
        if (!upsertSegmentInMessages(pkt.message_id, seg)) break;
        if (!receivesVoice(pkt.playback_client) || isSingingSignal.peek() || stoppingSignal.peek()) break;
        const key = JSON.stringify([pkt.type, turn, pkt.playback_client, pkt.message_id, seg.swipe_id, seg.seg_idx, seg.revision]);
        if (notifiedAudio.has(key)) break;
        notifiedAudio.add(key);
        if (notifiedAudio.size > 512) notifiedAudio.delete(notifiedAudio.values().next().value!);
        const target = {
          turn_id: turn, message_id: pkt.message_id, swipe_id: seg.swipe_id, seg_idx: seg.seg_idx,
          emotion: seg.emotion_id, intent: seg.intent, pause_after_ms: seg.pause_after_ms,
          audio_url: seg.audio_url, avatar_cue: pkt.avatar_cue,
        };
        if (pkt.type === "segment_stream_end") {
          handlers.audioPlayer.finishStreamSegment(target, songIntro.mayNeedIntroAudio(turn, seg.seg_idx), pkt.chunk_count);
        } else {
          handlers.audioPlayer.enqueue(target);
        }
        songIntro.settled(turn, seg.seg_idx);
        break;
      }
      case "message_truncated": {
        const lastCutTurn = pkt.turn_id;
        cutSwipes.add(`${pkt.turn_id}/${pkt.swipe_id}`);
        if (cutSwipes.size > 64) cutSwipes.delete(cutSwipes.values().next().value!);
        invalidatePlaybackDetail();
        handlers.audioPlayer.abortTurn(lastCutTurn);
        const index = messageIndex(pkt.message_id);
        const msg = messagesSignal.peek()[index];
        if (msg) replaceMessage(index, {
          ...msg, swipes: msg.swipes.map(sw => sw.id !== pkt.swipe_id ? sw : { ...sw, thought_text: "",
            raw_content: pkt.raw_content, display_text: pkt.display_text,
            segments: (sw.segments || []).filter(seg => seg.seg_idx <= pkt.last_completed_seg_idx),
          }),
        });
        if (activeTurnId === lastCutTurn && (!streamingTurnIdSignal.peek() || streamingTurnIdSignal.peek() === lastCutTurn)) {
          pendingCutError = cutKey;
          handlers.audioPlayer.abortAll();
          finishReply(lastCutTurn);
        }
        break;
      }
      case "usage":
        rememberUsage(pkt.swipe_id, pkt);
        break;
      case "turn_skipped":
      case "turn_completed":
        if (turn && turn < finishedTurn) break;
        if (turn && turn === finishedTurn) {
          if (pkt.cancelled) handlers.onRefreshSession(sessionId);
          break;
        }
        if (!pkt.cancelled && pkt.singing_notice && pkt.playback_client === playbackClient) {
          statusNoticeSignal.value = pkt.singing_notice;
        }
        if (pkt.cancelled && turn === handlers.audioPlayer.activeServerTurn) {
          stopIncomingVoice();
        } else if (typeof pkt.last_voice_seg_idx === "number") {
          handlers.audioPlayer.finishLiveTurn(pkt.turn_id, pkt.last_voice_seg_idx, pkt.speech_plan);
        }
        batch(() => {
          if (!pkt.cancelled && pkt.type === "turn_completed" && (!activeTurnId || turn === activeTurnId)
              && (!activeSwipe || !pkt.swipe_id || activeSwipe === pkt.swipe_id)
              && (!activeTurnId || !pkt.message_id || pkt.message_id === streamingMsgIdSignal.peek())) {
            rememberUsage(pkt.swipe_id || activeSwipe, pkt);
          }
          applyCompletedText(pkt);
          finishReply(turn);
        });
        handlers.onRefreshSession(sessionId);
        handlers.onSyncSessions();
        break;
      case "turn_aborted": {
        const abortedId = pkt.turn_id || activeTurnId;
        if (pkt.turn_id && activeTurnId && activeTurnId !== abortedId) break;
        if (abortedId && abortedId === finishedTurn && isBusySignal.peek() && !activeTurnId) break;
        latestEpoch = pkt.epoch ?? latestEpoch;
        const preserving = pkt.keep_generated && activeTurnId === abortedId && streamingContentSignal.peek();
        batch(() => {
          if (preserving) applyCompletedText({
            message_id: streamingMsgIdSignal.peek(), swipe_id: activeSwipe, display_text: preserving,
            raw_content: preserving, thought_text: streamingThoughtSignal.peek(), reply_status: "stopped",
          });
          finishReply(turn);
        });
        pendingCutError = "";
        if (abortedId) handlers.audioPlayer.abortTurn(abortedId);
        if (!abortedId || handlers.audioPlayer.activeServerTurn === abortedId) handlers.audioPlayer.abortAll();
        // Keep the visible partial reply in place until the producer settles.
        if (!preserving) handlers.onRefreshSession(sessionId);
        break;
      }
      case "tts_error":
        if (!receivesVoice(pkt.playback_client)) break;
        streamingVoiceExpected.value = false;
        if (pkt.turn_id != null && pkt.seg_idx != null) {
          handlers.audioPlayer.failStreamSegment(pkt.turn_id, pkt.seg_idx);
          songIntro.settled(pkt.turn_id, pkt.seg_idx);
        }
        statusNoticeSignal.value = pkt.code === "preset_rule"
          ? "预设中的朗读规则处理超限，本条可继续看文字。"
          : "朗读失败，可以继续看文字。";
        reportClientError("voice", "朗读失败", JSON.stringify(eventErrorContext(pkt, null)));
        break;
      case "turn_error": {
        if (turn && turn <= finishedTurn && !settledFailure) break;
        pendingCutError = "";
        const notice = pkt.notice || "回复中断，请重试。";
        const code = pkt.code || "unknown";
        const messageId = pkt.message_id || streamingMsgIdSignal.peek() || "";
        const swipeId = pkt.retry_swipe_id || pkt.swipe_id || activeSwipe;
        const failedTurn = turn || activeTurnId;
        if (failedTurn) handlers.audioPlayer.abortTurn(failedTurn);
        if (failedTurn && handlers.audioPlayer.activeServerTurn === failedTurn) handlers.audioPlayer.abortAll();
        batch(() => {
          if (!settledFailure && pkt.display_text) applyCompletedText({
            ...pkt, thought_text:"", raw_content:pkt.display_text, reply_status: "interrupted",
          });
          finishReply(turn);
          failedReplySignal.value = {notice, code, messageId, swipeId};
          statusNoticeSignal.value = notice;
        });
        reportClientError("chat", "回复中断", JSON.stringify(eventErrorContext(pkt, null)));
        handlers.onRefreshSession(sessionId);
        handlers.onSyncSessions();
        break;
      }
    }
  }

  function unsubscribe() {
    if (closed) return;
    if (current() && snapshotRequests.get(sessionId) === requestSnapshot) clearTurnWaiting();
    closed = true;
    if (snapshotRequests.get(sessionId) === requestSnapshot) snapshotRequests.delete(sessionId);
    reconnectingSignal.value = false;
    unconfirmed = undefined;
    globalThis.clearTimeout(retryTimer);
    globalThis.clearTimeout(reconnect);
    es.close();
  }

  connect();
  snapshotRequests.set(sessionId, requestSnapshot);
  return unsubscribe;
}
