import { batch } from "@preact/signals";
import { reportClientError } from "../utils/clientLogReporter";
import { AudioQueuePlayer } from "../services/audioQueue";
import { api, invalidatePlaybackDetail, playbackClient } from "../services/api";
import { offerSongCue, songIntro, stopSinging } from "../services/singingControls";
import type { SongCuePayload } from "../services/apiSongs";
import {
  activeCharacterSignal,
  activeSessionSignal,
  messagesSignal,
  captureCharacterContext,
  avatarStateSignal,
  clearReplyFailure,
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

function buildSpeechSegment(pkt: Record<string, any>): SpeechSegment {
  return {
    swipe_id: String(pkt.swipe_id),
    seg_idx: Number(pkt.seg_idx),
    revision: Number(pkt.revision || 0),
    display_text: String(pkt.display_text || ""),
    tts_text: String(pkt.tts_text || ""),
    emotion_id: String(pkt.emotion || activeCharacterSignal.value?.default_emotion || "neutral"),
    intent: typeof pkt.intent === "string" ? pkt.intent : "",
    speed: 1.0,
    pause_after_ms: Number(pkt.pause_after_ms ?? 300),
    duration_ms: Number(pkt.duration_ms || 0),
    synthesis_ms: typeof pkt.synthesis_ms === "number" && pkt.synthesis_ms > 0 ? pkt.synthesis_ms : undefined,
    audio_url: String(pkt.audio_url || ""),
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
  let latestTurn = 0;
  let finishedTurn = 0;
  let serverId = "";
  let asrEpoch: number | undefined;
  const cutSwipes = new Set<string>();
  let pendingCutError = "";
  let unconfirmed: (() => Promise<void>) | undefined;
  let retryTimer: number | undefined;
  const receivesVoice = (client: unknown) => !client || client === playbackClient || client === handlers.audioPlayer.readingClient;
  const stopIncomingVoice = () => {
    if (handlers.audioPlayer.pendingSpeech || handlers.audioPlayer.activeServerTurn) handlers.audioPlayer.abortAll();
  };

  function updateAsrEnabled(enabled: unknown, epoch: unknown) {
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

  function updateVoiceState(state?: Record<string, unknown>) {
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

  function startReply(pkt: Record<string, any>, snapshot = false) {
    const turn = Number(pkt.turn_id);
    if (!turn || !pkt.message_id || (branch && pkt.branch_id && branch !== pkt.branch_id)) return;
    if (turn < latestTurn || turn <= finishedTurn || turn < (streamingTurnIdSignal.peek() || 0)) return;
    const first = activeTurnId !== turn;
    if (!snapshot && !first) return;
    const ownPlayback = !pkt.playback_client || pkt.playback_client === playbackClient;
    const previous = handlers.audioPlayer.activeServerTurn;
    if (first && ((ownPlayback && activeTurnId) || (previous && previous < turn))) handlers.audioPlayer.abortAll();
    if (first && ownPlayback) {
      stopSinging();
      songIntro.begin(turn);
      if (pkt.tts_expected && pkt.swipe_id) {
        const target = {turn_id: turn, message_id: String(pkt.message_id), swipe_id: String(pkt.swipe_id)};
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
    activeSwipe = String(pkt.swipe_id || "");
    pendingCutError = "";
    batch(() => {
      isBusySignal.value = true;
      streamingTurnIdSignal.value = turn;
      streamingVoiceExpected.value = ownPlayback && !!pkt.tts_expected;
      streamingMsgIdSignal.value = String(pkt.message_id);
      streamingThoughtSignal.value = String(pkt.thought_text || "");
      streamingContentSignal.value = String(pkt.display_text || "");
      mascotStateHintSignal.value = "";
      if (first) {
        clearReplyFailure();
        statusNoticeSignal.value = "";
      }
    });
    if (first && !snapshot && (!pkt.source || pkt.source === "chat") && pkt.playback_client !== playbackClient &&
        !messagesSignal.peek().some(m => m.id === pkt.message_id && m.swipes.some(sw => sw.id === activeSwipe))) {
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

  function applyCompletedText(pkt: Record<string, any>) {
    // Avoid swapping the visible reply for its empty database placeholder
    // between the last token and the asynchronous history read.
    if (!pkt.message_id || !pkt.swipe_id || typeof pkt.display_text !== "string" || pkt.cancelled) return;
    const messages = messagesSignal.peek();
    const i = messages.findIndex(m => m.id === pkt.message_id);
    if (i < 0) return;
    const msg = messages[i];
    const swipes = msg.swipes.slice();
    const j = swipes.findIndex(sw => sw.id === pkt.swipe_id);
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
    };
    const next = messages.slice();
    next[i] = { ...msg, swipes };
    messagesSignal.value = next;
  }

  function connect() {
    const source = es = new EventSource(url);
    source.onerror = () => { if (es === source) onDisconnect(); };
    source.onmessage = ev => { if (es === source) onPacket(ev); };
  }

  function onDisconnect() {
    if (!current()) return;
    sawDisconnect = true;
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

  function onPacket(ev: MessageEvent) {
    if (!current()) return;
    try {
      const pkt = JSON.parse(ev.data) as Record<string, any>;
      const turn = Number(pkt.turn_id ?? pkt.data?.turn_id) || 0;
      const delta = pkt.type === "thought_delta" || pkt.type === "content_delta";
      if (turn && turn < Math.max(latestTurn, streamingTurnIdSignal.peek() || 0) && pkt.type !== "message_truncated") return;
      if (delta && (!activeTurnId || turn !== activeTurnId || streamingTurnIdSignal.peek() !== turn
          || (pkt.message_id && pkt.message_id !== streamingMsgIdSignal.peek())
          || (activeSwipe && pkt.swipe_id && pkt.swipe_id !== activeSwipe))) return;
      if (pkt.branch_id && branch && branch !== pkt.branch_id) {
        if (pkt.type === "turn_started") handlers.onRefreshSession(sessionId);
        return;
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
          if (pkt.session_id && pkt.session_id !== sessionId) return;
          updateAsrEnabled(pkt.asr_enabled, pkt.asr_epoch);
          updateVoiceState(pkt.voice_state);
          if (pkt.type === "stream_resync") stopIncomingVoice();
          retryDelay = 900;
          reconnectingSignal.value = false;
          if (pkt.server_id && serverId && pkt.server_id !== serverId) {
            handlers.audioPlayer.resetServer();
            finishReply(0);
            latestTurn = finishedTurn = 0;
            cutSwipes.clear();
            pendingCutError = "";
            unconfirmed = undefined;
          }
          if (pkt.server_id) serverId = String(pkt.server_id);
          // A fast text reply can finish between POST admission and the
          // first subscription. Reconcile that acknowledged turn as well.
          const missedReply = !greeted && pkt.generating === false && !pkt.reply && !!streamingTurnIdSignal.peek();
          greeted = true;
          const resync = sawDisconnect || missedReply || pkt.type === "stream_resync";
          if (resync) {
            sawDisconnect = false;
            retryReceipt();
          }
          if (pkt.reply) startReply(pkt.reply, true);
          else if (resync && pkt.generating !== true && isBusySignal.peek()) finishReply(0);
          if (pkt.memory_sleep_notice) statusNoticeSignal.value = String(pkt.memory_sleep_notice);
          if (resync || pkt.reply) {
            handlers.onRefreshSession(sessionId);
            handlers.onSyncSessions();
          }
          break;
        }
        case "memory_sleep_paused":
          statusNoticeSignal.value = String(pkt.notice);
          break;
        case "plugins_changed":
          if (pkt.active_character_id !== activeCharacterSignal.peek()?.id) handlers.onPluginsChanged?.();
          break;
        case "turn_started":
          startReply(pkt);
          break;
        case "reading_started": {
          if (!turn || !pkt.playback_client) break;
          latestTurn = turn;
          const previous = handlers.audioPlayer.activeServerTurn;
          if (previous && previous < turn) handlers.audioPlayer.abortAll();
          handlers.audioPlayer.bindReading(pkt.playback_client, turn);
          break;
        }
        case "speech_plan":
          if (Array.isArray(pkt.segments)) handlers.audioPlayer.setLivePlan(Number(pkt.turn_id), pkt.segments);
          break;
        case "thought_delta":
          streamingThoughtSignal.value += String(pkt.delta || "");
          break;
        case "content_delta":
          if (!streamingContentSignal.peek()) mascotStateHintSignal.value = "";
          streamingContentSignal.value += String(pkt.delta || "");
          break;
        case "avatar_state": {
          const data = pkt.data as AvatarStateEventData | undefined;
          if (data && receivesVoice(data.extras?.playback_client)) {
            avatarStateSignal.value = data;
            handlers.onAvatarEvent?.(data);
          }
          break;
        }
        case "plugin_voice":
          if (!isSingingSignal.peek() && (!pkt.playback_client || pkt.playback_client === playbackClient)
              && typeof pkt.audio_url === "string" && pkt.audio_url.startsWith("/api/audio/")) {
            handlers.audioPlayer.enqueue({ turn_id: activeTurnId || 0, message_id: "", swipe_id: "",
              seg_idx: -1, emotion: pkt.emotion_id, pause_after_ms: 0, audio_url: pkt.audio_url });
          }
          break;
        case "song_cue":
          if (pkt.playback_client === playbackClient && Array.isArray(pkt.intro_seg_indices))
            offerSongCue(pkt as SongCuePayload);
          break;
        case "segment_stream_chunk": {
          if (isSingingSignal.peek()) break;
          if (!receivesVoice(pkt.playback_client)) break;
          handlers.audioPlayer.enqueueStreamChunk({
            turn_id: Number(pkt.turn_id),
            message_id: String(pkt.message_id || ""),
            swipe_id: String(pkt.swipe_id || ""),
            seg_idx: Number(pkt.seg_idx),
            seq: Number(pkt.seq),
            sample_rate: Number(pkt.sample_rate),
            pcm_b64: String(pkt.pcm_b64 || ""),
            emotion: String(pkt.emotion || activeCharacterSignal.value?.default_emotion || "neutral"),
            intent: typeof pkt.intent === "string" ? pkt.intent : "",
            avatar_cue: pkt.avatar_cue || undefined,
          });
          break;
        }
        case "segment_stream_end": {
          const incomingSeg = buildSpeechSegment(pkt);
          if (!upsertSegmentInMessages(String(pkt.message_id), incomingSeg)) break;
          if (!receivesVoice(pkt.playback_client)) break;
          if (isSingingSignal.peek()) break;
          handlers.audioPlayer.finishStreamSegment({
            turn_id: Number(pkt.turn_id),
            message_id: String(pkt.message_id),
            swipe_id: incomingSeg.swipe_id,
            seg_idx: incomingSeg.seg_idx,
            emotion: incomingSeg.emotion_id,
            intent: incomingSeg.intent,
            pause_after_ms: incomingSeg.pause_after_ms,
            audio_url: incomingSeg.audio_url,
            avatar_cue: pkt.avatar_cue || undefined,
          }, songIntro.mayNeedIntroAudio(Number(pkt.turn_id), incomingSeg.seg_idx), pkt.chunk_count);
          songIntro.settled(Number(pkt.turn_id), incomingSeg.seg_idx);
          break;
        }
        case "segment_ready": {
          const incomingSeg = buildSpeechSegment(pkt);
          if (!upsertSegmentInMessages(String(pkt.message_id), incomingSeg)) break;
          if (!receivesVoice(pkt.playback_client)) break;
          if (isSingingSignal.peek()) break;
          handlers.audioPlayer.enqueue({
            turn_id: Number(pkt.turn_id),
            message_id: String(pkt.message_id),
            swipe_id: incomingSeg.swipe_id,
            seg_idx: incomingSeg.seg_idx,
            emotion: incomingSeg.emotion_id,
            intent: incomingSeg.intent,
            pause_after_ms: incomingSeg.pause_after_ms,
            audio_url: incomingSeg.audio_url,
            avatar_cue: pkt.avatar_cue || undefined,
          });
          songIntro.settled(Number(pkt.turn_id), incomingSeg.seg_idx);
          break;
        }
        case "message_truncated": {
          const lastCutTurn = Number(pkt.turn_id);
          cutSwipes.add(`${pkt.turn_id}/${pkt.swipe_id}`);
          if (cutSwipes.size > 64) cutSwipes.delete(cutSwipes.values().next().value!);
          invalidatePlaybackDetail();
          handlers.audioPlayer.abortTurn(lastCutTurn);
          messagesSignal.value = messagesSignal.peek().map(msg => msg.id !== pkt.message_id ? msg : {
            ...msg, swipes: msg.swipes.map(sw => sw.id !== pkt.swipe_id ? sw : { ...sw, thought_text: "",
              raw_content: String(pkt.raw_content), display_text: String(pkt.display_text),
              segments: (sw.segments || []).filter(seg => seg.seg_idx <= Number(pkt.last_completed_seg_idx)),
            }),
          });
          if (activeTurnId === lastCutTurn && (!streamingTurnIdSignal.peek() || streamingTurnIdSignal.peek() === lastCutTurn)) {
            pendingCutError = cutKey;
            handlers.audioPlayer.abortAll();
            finishReply(lastCutTurn);
          }
          break;
        }
        case "turn_skipped":
        case "turn_completed":
          if (turn && turn < finishedTurn) break;
          if (turn && turn === finishedTurn) {
            if (pkt.cancelled) handlers.onRefreshSession(sessionId);
            break;
          }
          if (!pkt.cancelled && pkt.singing_notice && pkt.playback_client === playbackClient) {
            statusNoticeSignal.value = String(pkt.singing_notice);
          }
          if (pkt.cancelled && turn === handlers.audioPlayer.activeServerTurn) {
            stopIncomingVoice();
          } else if (typeof pkt.last_voice_seg_idx === "number") {
            handlers.audioPlayer.finishLiveTurn(Number(pkt.turn_id), pkt.last_voice_seg_idx, pkt.speech_plan);
          }
          batch(() => {
            applyCompletedText(pkt);
            finishReply(turn);
          });
          handlers.onRefreshSession(sessionId);
          handlers.onSyncSessions();
          break;
        case "turn_aborted": {
          const abortedId = Number(pkt.turn_id) || activeTurnId;
          if (pkt.turn_id && activeTurnId && activeTurnId !== abortedId) break;
          if (abortedId && abortedId === finishedTurn && isBusySignal.peek() && !activeTurnId) break;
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
          handlers.audioPlayer.abortAll();
          // Keep the visible partial reply in place until the producer settles.
          if (!preserving) handlers.onRefreshSession(sessionId);
          break;
        }
        case "tts_error":
          if (!receivesVoice(pkt.playback_client)) break;
          streamingVoiceExpected.value = false;
          if (pkt.turn_id != null && pkt.seg_idx != null) {
            const turnId = Number(pkt.turn_id);
            const segIdx = Number(pkt.seg_idx);
            if (Number.isFinite(turnId) && Number.isFinite(segIdx)) {
              handlers.audioPlayer.failStreamSegment(turnId, segIdx);
              songIntro.settled(turnId, segIdx);
            }
          }
          statusNoticeSignal.value = pkt.code === "preset_rule"
            ? "预设中的朗读规则处理超限，本条可继续看文字。"
            : "朗读失败，可以继续看文字。";
          reportClientError("voice", statusNoticeSignal.value, pkt.error);
          break;
        case "turn_error": {
          if (turn && turn <= finishedTurn && !settledFailure) break;
          pendingCutError = "";
          const notice = typeof pkt.notice === "string" && pkt.notice ? pkt.notice : "回复中断，请重试。";
          const code = String(pkt.code || "unknown");
          const messageId = String(pkt.message_id || streamingMsgIdSignal.peek() || "");
          const swipeId = String(pkt.retry_swipe_id || pkt.swipe_id || activeSwipe);
          if (turn) handlers.audioPlayer.abortTurn(turn);
          if (activeTurnId === turn && streamingVoiceExpected.peek()) handlers.audioPlayer.abortAll();
          batch(() => {
            if (!settledFailure && pkt.display_text) applyCompletedText({
              ...pkt, thought_text:"", raw_content:pkt.display_text, reply_status: "interrupted",
            });
            finishReply(turn);
            failedReplySignal.value = {notice, code, messageId, swipeId};
            statusNoticeSignal.value = notice;
          });
          reportClientError("chat", notice, code);
          handlers.onRefreshSession(sessionId);
          handlers.onSyncSessions();
          break;
        }
      }
    } catch {
      // ignore malformed keepalive
    }
  }

  function unsubscribe() {
    if (closed) return;
    closed = true;
    reconnectingSignal.value = false;
    unconfirmed = undefined;
    globalThis.clearTimeout(retryTimer);
    globalThis.clearTimeout(reconnect);
    es.close();
  }

  connect();
  return unsubscribe;
}
