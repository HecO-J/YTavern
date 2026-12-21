import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { pathToFileURL } from "node:url";

const ROOT = path.resolve(import.meta.dirname, "..", "..");

async function loadBuiltModules() {
  const { build } = await import(pathToFileURL(path.join(ROOT, "frontend/node_modules/esbuild/lib/main.js")).href);
  const out = await build({
    stdin: {
      contents: `
        export { AudioQueuePlayer } from "./frontend/src/services/audioQueue.ts";
        export { subscribeSessionEvents } from "./frontend/src/state/sseClient.ts";
        export * as store from "./frontend/src/state/appStore.ts";
      `,
      resolveDir: ROOT,
      loader: "ts",
    },
    bundle: true,
    write: false,
    format: "esm",
    platform: "browser",
    target: "es2022",
    jsx: "automatic",
    jsxImportSource: "preact",
  });
  const code = out.outputFiles[0].text;
  const modUrl = "data:text/javascript;base64," + Buffer.from(code, "utf8").toString("base64");
  return await import(modUrl);
}

test("AudioQueuePlayer ignores late non-streaming segments from an aborted turn", async () => {
  const prevWindow = globalThis.window;
  globalThis.window = {
    setTimeout: globalThis.setTimeout.bind(globalThis),
    clearTimeout: globalThis.clearTimeout.bind(globalThis),
    setInterval: globalThis.setInterval.bind(globalThis),
    clearInterval: globalThis.clearInterval.bind(globalThis),
    requestAnimationFrame: () => 0,
    cancelAnimationFrame: () => {},
  };
  try {
    const { AudioQueuePlayer } = await loadBuiltModules();
    let played = 0;
    const player = new AudioQueuePlayer({
      onSpeakingStateChange: () => {},
      onSegmentActive: () => {},
      onAudioRmsTick: () => {},
    });
    player.playNext = async () => { played += 1; };

    player.enqueue({
      turn_id: 77,
      message_id: "m1",
      swipe_id: "sw1",
      seg_idx: 1,
      emotion: "neutral",
      pause_after_ms: 0,
      audio_url: "/api/audio/1.wav",
    });
    assert.equal(played, 1);

    player.abortTurn(77);
    player.abortAll();
    // Late segment from the aborted turn must be dropped.
    player.enqueue({
      turn_id: 77,
      message_id: "m1",
      swipe_id: "sw1",
      seg_idx: 2,
      emotion: "neutral",
      pause_after_ms: 0,
      audio_url: "/api/audio/2.wav",
    });
    assert.equal(played, 1);

    // Next turn plays normally.
    player.enqueue({
      turn_id: 78,
      message_id: "m2",
      swipe_id: "sw2",
      seg_idx: 1,
      emotion: "neutral",
      pause_after_ms: 0,
      audio_url: "/api/audio/3.wav",
    });
    assert.equal(played, 2);
  } finally {
    globalThis.window = prevWindow;
  }
});

test("SSE reconnect after disconnect unlocks stuck busy state and refreshes session", async () => {
  let latestEs = null;
  class FakeEventSource {
    constructor(url) {
      this.url = url;
      this.onerror = null;
      this.onmessage = null;
      this.closed = false;
      latestEs = this;
    }
    close() { this.closed = true; }
  }
  const prevES = globalThis.EventSource;
  globalThis.EventSource = FakeEventSource;
  try {
    const { subscribeSessionEvents, store } = await loadBuiltModules();
    store.activeCharacterSignal.value = { id: "char_test", default_emotion: "neutral" };
    store.activeSessionSignal.value = { id: "sess_reconnect" };
    store.isBusySignal.value = true;
    store.streamingMsgIdSignal.value = "msg_1";

    let refreshed = 0;
    let synced = 0;
    const unsub = subscribeSessionEvents("sess_reconnect", {
      audioPlayer: {
        getPlaybackCutState: () => null,
        finishInterruptedStream: () => {},
        abortAll: () => {},
        enqueue: () => {},
        enqueueStreamChunk: () => {},
        finishStreamSegment: () => {},
        failStreamSegment: () => {},
      },
      onRefreshSession: () => { refreshed += 1; },
      onSyncSessions: () => { synced += 1; },
    });

    // Initial connect does not clear active state.
    latestEs.onmessage({ data: JSON.stringify({ type: "connected", generating: true }) });
    assert.equal(store.isBusySignal.value, true);
    assert.equal(refreshed, 0);

    // Simulate network drop and reconnect after generation already finished on server.
    latestEs.onerror();
    latestEs.onmessage({ data: JSON.stringify({ type: "connected", generating: false }) });
    assert.equal(store.isBusySignal.value, false);
    assert.equal(store.streamingMsgIdSignal.value, null);
    assert.equal(refreshed, 1);
    assert.equal(synced, 1);

    unsub();
  } finally {
    globalThis.EventSource = prevES;
  }
});

async function liveSession(t) {
  const original = globalThis.EventSource;
  t.after(() => { globalThis.EventSource = original; });
  let source;
  globalThis.EventSource = class {
    constructor() { source = this; }
    close() {}
    emit(data) { this.onmessage?.({ data: JSON.stringify(data) }); }
  };
  const { subscribeSessionEvents, store } = await loadBuiltModules();
  store.activeCharacterSignal.value = { id: "actor" };
  store.activeSessionSignal.value = null;
  store.messagesSignal.value = [];
  const session = { id: "live", character_id: "actor", active_branch_id: "main" };
  store.applySessionDetailToStore({
    session, active_branch_id: session.active_branch_id,
    branches: [], messages: [{ id: "reply", session_id: session.id, branch_id: session.active_branch_id,
      swipes: [{ id: "swipe", raw_content: "", display_text: "", segments: [] }] }],
  });
  const calls = [];
  const unsubscribe = subscribeSessionEvents(session.id, {
    audioPlayer: new Proxy({}, { get: (_, method) => (...args) => { calls.push([method, ...args]); } }),
    onRefreshSession() { calls.push(["refresh"]); }, onSyncSessions() {},
  });
  t.after(unsubscribe);
  const turn = { turn_id: 42, branch_id: "main", message_id: "reply", swipe_id: "swipe" };
  return { store, source, calls, turn, unsubscribe };
}

test("SSE rejoin and overflow replace the partial exactly once and retain final text until refresh", async t => {
  const { store, source, turn } = await liveSession(t);
  const reply = { ...turn, type: "turn_started", display_text: "半句", thought_text: "想法" };
  source.emit({ type: "connected", generating: true, reply });
  assert.equal(store.isBusySignal.value, true);
  assert.equal(store.streamingContentSignal.value, "半句");
  assert.equal(store.streamingThoughtSignal.value, "想法");
  source.emit({ type: "content_delta", ...turn, delta: "话" });
  source.emit({ type: "stream_resync", reply: { ...reply, display_text: "半句话。" } });
  source.emit({ type: "content_delta", ...turn, delta: "写完了" });
  assert.equal(store.streamingContentSignal.value, "半句话。写完了");
  source.emit({ type: "turn_completed", ...turn, display_text: "完整的话。", usage: { cached_tokens: 18 } });
  assert.equal(store.isBusySignal.value, false);
  const swipe = store.messagesSignal.value[0].swipes[0];
  assert.equal(swipe.display_text, "完整的话。");
  assert.equal(swipe.cached_tokens, 18);
});

test("a second client can see a new message streaming before it finishes without taking over audio", async t => {
  const { store, source, calls, turn } = await liveSession(t);
  const incoming = {...turn, message_id:"another", swipe_id:"fresh", playback_client:"other-window", tts_expected:true};
  source.emit({type:"turn_started", ...incoming});
  source.emit({type:"turn_started", ...incoming});
  source.emit({type:"content_delta", ...incoming, delta:"新的一轮"});
  assert.equal(store.streamingContentSignal.value,"新的一轮");
  assert.equal(calls.filter(([k])=>k==="refresh").length,1);
  assert.equal(calls.some(([k])=>k==="beginLivePlayback"),false);
});

test("failure after live playback settlement explains the interruption without restoring unheard speech", async t => {
  const { store, source, turn } = await liveSession(t);
  source.emit({type:"turn_started", ...turn, track_playback:true, tts_expected:true});
  source.emit({type:"content_delta", ...turn, delta:"听过。还没听。"});
  source.emit({type:"message_truncated", ...turn, display_text:"听过。", raw_content:"听过。", last_completed_seg_idx:1});
  source.emit({type:"turn_error", ...turn, notice:"回复中途断开，请重试。", code:"interrupted", display_text:"不应显示"});
  assert.equal(store.statusNoticeSignal.value,"回复中途断开，请重试。");
  assert.equal(store.messagesSignal.value[0].swipes[0].display_text,"听过。");
  assert.equal(store.isBusySignal.value,false);
});

test("queued events cannot cross turns, branches, playback clients or a closed subscription", async t => {
  const { store, source, turn, unsubscribe, calls } = await liveSession(t);
  source.emit({ type: "turn_started", ...turn });
  source.emit({ type: "turn_started", ...turn, turn_id: 41 });
  source.emit({ type: "turn_started", ...turn, branch_id: "other", turn_id: 43 });
  source.emit({ type: "content_delta", ...turn, delta: "当前" });
  source.emit({ type: "content_delta", ...turn, turn_id: 41, delta: "旧轮次" });
  source.emit({ type: "thought_delta", ...turn, swipe_id: "old", delta: "旧版本" });
  source.emit({ type: "avatar_state", data: { turn_id: 41, state: "speaking" } });
  source.emit({ type: "avatar_state", data: { turn_id: 42, extras: { playback_client: "someone-else" } } });
  source.emit({ type: "segment_ready", ...turn, turn_id: 41, seg_idx: 1 });
  source.emit({ type: "turn_completed", ...turn, turn_id: 41, last_voice_seg_idx: 1 });
  source.emit({ type: "turn_error", ...turn, turn_id: 41, error: "过期" });
  assert.equal(store.streamingContentSignal.value, "当前");
  assert.equal(store.streamingThoughtSignal.value, "");
  assert.equal(store.avatarStateSignal.value, null);
  assert.equal(store.isBusySignal.value, true);
  assert.equal(store.statusNoticeSignal.value, "");
  assert.equal(calls.some(([method]) => ["enqueue", "finishLiveTurn"].includes(method)), false);
  unsubscribe();
  source.emit({ type: "turn_aborted", ...turn });
  assert.equal(store.isBusySignal.value, true);
});

test("an old segment cannot replace a newer synthesis revision", async t => {
  const { store, source, turn } = await liveSession(t);
  const segment = { type: "segment_ready", ...turn, seg_idx: 2 };
  source.emit({ ...segment, revision: 2, audio_url: "/api/audio/2.wav" });
  const messages = store.messagesSignal.peek();
  source.emit({ ...segment, revision: 1, audio_url: "/api/audio/1.wav" });
  assert.equal(store.messagesSignal.peek()[0].swipes[0].segments[0].revision, 2);
  assert.equal(store.messagesSignal.peek(), messages);
});

test("ModelTab has non-secure-context UUID fallback and MessageList keeps editor open on save failure", () => {
  const modelSrc = fs.readFileSync(path.join(ROOT, "frontend/src/components/settings/ModelTab.tsx"), "utf8");
  assert.doesNotMatch(modelSrc, /tpl\.template\s*\+\s*"_"\s*\+\s*crypto\.randomUUID\(\)/);
  assert.match(modelSrc, /function safeUuid\(/);

  const msgListSrc = fs.readFileSync(path.join(ROOT, "frontend/src/components/MessageList.tsx"), "utf8");
  assert.match(msgListSrc, /const ok = await onEditSave\(id, editRaw, editThought\);\s*if \(ok !== false\) setEditingId\(null\);/);
});
