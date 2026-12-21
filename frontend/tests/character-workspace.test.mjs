import assert from "node:assert/strict";
import { after, beforeEach, test } from "node:test";
import { fileURLToPath } from "node:url";
import { createServer } from "vite";

const vite = await createServer({
  root: fileURLToPath(new URL("..", import.meta.url)),
  configFile: false,
  server: { middlewareMode: true, hmr: false, ws: false },
  optimizeDeps: { noDiscovery: true },
  appType: "custom",
  logLevel: "error",
});
after(() => vite.close());
const { api } = await vite.ssrLoadModule("/src/services/api.ts");
const store = await vite.ssrLoadModule("/src/state/appStore.ts");
const { createSessionActions } = await vite.ssrLoadModule("/src/hooks/useSessionActions.ts");
const notes = [];
const actions = createSessionActions({
  audioPlayer: { abortAll() {}, abortTurn() {}, unlock() {} },
  onAuthorNoteLoaded: (note) => notes.push(note),
});

function delayed() {
  let resolve;
  const promise = new Promise((done) => { resolve = done; });
  return { promise, resolve };
}

function detail(pack, id, note) {
  return {
    session: { id, character_id: pack, author_note: note, active_branch_id: "main" },
    active_branch_id: "main", branches: [], messages: [],
  };
}

function activate(pack) {
  store.beginCharacterSwitch();
  store.activeCharacterSignal.value = { id: pack };
  store.activeSessionSignal.value = detail(pack, pack + "-session", "").session;
  store.sessionsSignal.value = [store.activeSessionSignal.value];
  store.configSignal.value = { active_character_id: pack };
  store.statusNoticeSignal.value = pack + "-notice";
  store.switchingCharacterSignal.value = false;
}

beforeEach(() => { notes.length = 0; activate("A"); });

test("reading uncached history while a reply is streaming keeps the current audio and generation alive", async t => {
  const heard = [];
  const local = createSessionActions({
    audioPlayer: {
      unlock() { heard.push("unlock"); },
      abortAll() { heard.push("abort"); },
      enqueue(item) { heard.push(item); },
    },
    onAuthorNoteLoaded() {},
  });
  t.mock.method(api, "synthesizeVoice", async () => { heard.push("requested"); });
  store.messagesSignal.value = [{ id:"previous", swipes:[{id:"version", segments:[]}] }];
  store.isBusySignal.value = true;
  try {
    await local.handleReplayAudio("previous", "version");
    assert.deepEqual(heard, []);
    assert.match(store.statusNoticeSignal.value, /回复|生成/);
    store.messagesSignal.value[0].swipes[0].segments = [{seg_idx: 1, audio_url:"/api/audio/example.wav"}];
    await local.handleReplayAudio("previous", "version", 1);
    assert.equal(heard.at(-1).audio_url, "/api/audio/example.wav");
  } finally {
    store.endStreaming();
    store.messagesSignal.value = [];
  }
});

test("text-only send does not open the audio device, while auto-play still unlocks it on a user gesture", async t => {
  let opened = 0;
  const localActions = createSessionActions({
    audioPlayer: { unlock() { opened++; }, abortAll() {} }, onAuthorNoteLoaded() {},
  });
  t.mock.method(api, "sendMessage", async () => ({skipped:true}));
  store.endStreaming();
  store.healthSignal.value = {tts_ready:false};
  await localActions.handleSend("one");
  assert.equal(opened, 0);
  store.healthSignal.value = {tts_ready:true};
  store.configSignal.value = {voice_settings:{auto_play:false}};
  await localActions.handleSend("two");
  assert.equal(opened, 0);
  store.configSignal.value = {voice_settings:{auto_play:true}};
  await localActions.handleSend("three");
  assert.equal(opened, 1);
});

test("same-session refreshes settle in request order without replacing a note draft", async t => {
  const old = delayed();
  let reads = 0;
  t.mock.method(api, "getSession", async id => {
    if (!reads++) return old.promise;
    return { ...detail("A", id, ""), messages: [{id: "latest", swipes: []}] };
  });
  const earlier = actions.refreshSession("A-session");
  await actions.refreshSession("A-session");
  old.resolve(detail("A", "A-session", "expired"));
  await earlier;
  assert.deepEqual(store.messagesSignal.value.map(m => m.id), ["latest"]);
  assert.deepEqual(notes, []);
});

test("history refresh keeps the validated prefix and replaces the whole tail, including deletions", async t => {
  const base = detail("A", "A-session", "");
  const message = seq => ({id: "m" + seq, session_id: base.session.id, branch_id: base.active_branch_id, seq, swipes: []});
  const initial = { ...base, messages: Array.from({length: 12}, (_, i) => message(i)),
    history_cursor: "4.0123456789abcdef0123456789abcdef" };
  store.applySessionDetailToStore(initial);
  const oldRow = store.messagesSignal.peek()[2];
  const cursors = [];
  t.mock.method(globalThis, "fetch", async (_url, init) => {
    cursors.push(new Headers(init?.headers).get("X-History-Cursor"));
    return Response.json(cursors.length === 1 ? {
      ...initial, history_from_seq: 4, messages: [4,5,6,8,9,10,11,12].map(message),
      history_cursor: "5.0123456789abcdef0123456789abcdef",
    } : { ...initial, messages: [message(0)], history_cursor: undefined });
  });
  await actions.refreshSession("A-session");
  assert.deepEqual(cursors, [initial.history_cursor]);
  assert.deepEqual(store.messagesSignal.peek().map(m => m.seq), [0,1,2,3,4,5,6,8,9,10,11,12]);
  assert.equal(store.messagesSignal.peek()[2], oldRow);
  await actions.refreshSession("A-session");
  assert.equal(cursors[1], "5.0123456789abcdef0123456789abcdef");
  assert.deepEqual(store.messagesSignal.peek().map(m => m.seq), [0]);
});

test("rejected history cursor and a branch switch cannot splice old rows into another timeline", async t => {
  const base = detail("A", "A-session", "");
  store.applySessionDetailToStore({ ...base, history_cursor: "2.0123456789abcdef0123456789abcdef",
    messages: [{id:"old", seq:1, session_id:base.session.id, branch_id:base.active_branch_id, swipes:[]}] });
  const next = { ...base, session: {...base.session, active_branch_id:"other"}, active_branch_id:"other",
    messages: [{id:"new", seq:2, session_id:base.session.id, branch_id:"other", swipes:[]}] };
  const calls = [];
  t.mock.method(globalThis, "fetch", async (_url, init) => {
    calls.push(new Headers(init?.headers).get("X-History-Cursor"));
    return Response.json(calls.length === 1 ? {...next, history_from_seq:2} : next);
  });
  await actions.refreshSession("A-session");
  assert.deepEqual(calls, ["2.0123456789abcdef0123456789abcdef", "start"]);
  assert.deepEqual(store.messagesSignal.peek().map(m => m.id), ["new"]);
  assert.equal(store.activeSessionSignal.peek().active_branch_id, "other");
});

test("leaving a branch and returning to it permanently invalidates old work", () => {
  const held = store.captureCharacterContext("A-session");
  store.isBusySignal.value = true;
  store.streamingMsgIdSignal.value = "on-main";
  const next = detail("A", "A-session", "");
  next.session.active_branch_id = next.active_branch_id = "alternate";
  store.applySessionDetailToStore(next);
  assert.equal(store.isBusySignal.value, false);
  assert.equal(store.streamingMsgIdSignal.value, null);
  store.applySessionDetailToStore(detail("A", "A-session", ""));
  assert.equal(held(), false);
});

test("a delayed stop carries the intended turn and cannot release a newer one", async t => {
  const stopped = delayed();
  let request;
  t.mock.method(globalThis, "fetch", async (_, options) => {
    request = JSON.parse(options.body);
    await stopped.promise;
    return Response.json({ ok: true, epoch: 17 });
  });
  store.isBusySignal.value = true;
  store.streamingMsgIdSignal.value = "original";
  store.streamingTurnIdSignal.value = 16;
  const stopping = actions.handleAbort();
  store.streamingMsgIdSignal.value = "new";
  store.streamingTurnIdSignal.value = 18;
  stopped.resolve();
  await stopping;
  assert.equal(request.turn_id, 16);
  assert.equal(store.streamingMsgIdSignal.value, "new");
  assert.equal(store.isBusySignal.value, true);
});

test("sent questions, automatic turns and regenerated replies carry the displayed branch", async t => {
  store.activeSessionSignal.value = {...store.activeSessionSignal.value, active_branch_id: "shown-branch"};
  store.isBusySignal.value = false;
  const submitted = [];
  t.mock.method(globalThis, "fetch", async (url, options) => {
    if (!url.startsWith("/api/chat/")) return Response.json({});
    submitted.push([url, JSON.parse(options.body).branch_id]);
    return Response.json({detail: "branch changed"}, {status: 409});
  });
  await actions.handleSend("question");
  await actions.handleSend("", {turn_source: "proactive"});
  await actions.handleRegenerate("shown-reply");
  assert.deepEqual(submitted, [["/api/chat/send", "shown-branch"], ["/api/chat/send", "shown-branch"],
                               ["/api/chat/regenerate", "shown-branch"]]);
});

for (const destination of ["B", "A"]) {
  test(`late branch and session creation cannot overwrite the active workspace after a switch to ${destination}`, async (t) => {
    const branch = delayed();
    const list = delayed();
    const listStarted = delayed();
    t.mock.method(api, "createBranch", () => branch.promise);
    t.mock.method(api, "createSession", async () => detail("A", "A-created", "old note"));
    t.mock.method(api, "listSessions", () => { listStarted.resolve(); return list.promise; });
    const branchResult = actions.handleBranchFrom("old-message", false);
    const newSession = actions.createSession("old title");
    await listStarted.promise;
    activate("B");
    if (destination === "A") activate("A");
    branch.resolve(detail("A", "A-session", "old branch"));
    list.resolve({ sessions: [detail("A", "A-created", "old note").session] });
    await Promise.all([branchResult, newSession]);
    assert.equal(store.activeSessionSignal.value.id, destination + "-session");
    assert.equal(store.activeSessionSignal.value.author_note, "");
    assert.deepEqual(store.sessionsSignal.value.map((s) => s.id), [destination + "-session"]);
    assert.equal(store.statusNoticeSignal.value, destination + "-notice");
    assert.deepEqual(notes, []);
  });
}

test("a context captured during switching stays invalid, and a delayed config PATCH cannot write back", async (t) => {
  const patch = delayed();
  const call = t.mock.method(api, "patchConfig", () => patch.promise);
  const oldContext = store.captureCharacterContext();
  const earlier = store.patchCurrentConfig({ active_theme_id: "old" }, oldContext);
  store.beginCharacterSwitch();
  const inProgress = store.captureCharacterContext();
  await store.patchCurrentConfig({ active_theme_id: "pending" }, inProgress);
  assert.equal(call.mock.callCount(), 1);
  activate("B");
  activate("A");
  patch.resolve({ active_character_id: "A", active_theme_id: "stale" });
  await earlier;
  assert.equal(oldContext(), false);
  assert.equal(inProgress(), false);
  assert.equal(store.configSignal.value.active_theme_id, undefined);
  assert.equal(store.captureCharacterContext()(), true);
});

test("a held branch response cannot replace a different session within the same pack", async (t) => {
  const branch = delayed();
  t.mock.method(api, "createBranch", () => branch.promise);
  t.mock.method(api, "getSession", async (id) => detail("A", id, "new session note"));
  const oldAction = actions.handleBranchFrom(undefined, true);
  await actions.selectSession("A-other");
  branch.resolve(detail("A", "A-session", "old branch note"));
  await oldAction;
  assert.equal(store.activeSessionSignal.value.id, "A-other");
  assert.deepEqual(notes, ["new session note"]);
  assert.equal(store.statusNoticeSignal.value, "A-notice");
});

test("switching characters waits for edits already queued for the current character", async t => {
  let active = "A";
  const entered = delayed();
  const release = delayed();
  const saved = [];
  t.mock.method(globalThis, "fetch", async (url, options) => {
    const body = JSON.parse(options.body);
    if (url === "/api/characters/active") {
      active = body.character_id;
    } else {
      entered.resolve();
      await release.promise;
      if (active !== body.expected_character_id) return Response.json({}, {status: 409});
      saved.push(body.theme_settings);
    }
    return Response.json({});
  });
  const first = api.patchConfig({theme_settings: {cutout_scale: 84}}, "A");
  const next = api.patchConfig({theme_settings: {cutout_opacity: 0.65}}, "A");
  const switching = api.switchActiveCharacter("B");
  await entered.promise;
  release.resolve();
  const results = await Promise.allSettled([first, next, switching]);
  assert.deepEqual(results.map(value => value.status), ["fulfilled", "fulfilled", "fulfilled"]);
  assert.deepEqual(saved, [{cutout_scale: 84}, {cutout_opacity: 0.65}]);
  assert.equal(active, "B");
});
