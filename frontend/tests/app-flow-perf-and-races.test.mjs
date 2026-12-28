import assert from "node:assert/strict";
import test from "node:test";
import { Script } from "node:vm";
import { buildSync } from "esbuild";
import { openApp, selectSettingsTab } from "./support/browser.mjs";

const session = { id: "room", character_id: "sample", active_branch_id: "branch" };
const detail = (overrides = {}, messages = []) => ({ session: { ...session, ...overrides }, messages, branches: [] });
const script = new Script(buildSync({
  stdin: { resolveDir: import.meta.dirname, contents: `
    export * from "../src/state/appStore";
    export * from "../src/state/conversationDraft";
    export * from "../src/state/sseClient";
    export * from "../src/utils/modelSetup";
    export * from "../src/hooks/useSessionActions";
    export {parseSessionLink} from "../src/hooks/useWorkspaceBootstrap";
    export {apiRemote} from "../src/services/apiRemote";
    export {api, playbackClient} from "../src/services/api";
  ` }, bundle: true, write: false, format: "iife", globalName: "app",
}).outputFiles[0].text);

function setup() {
  const notes = [], writes = [], data = new Map();
  const localStorage = {
    setItem(key, text) { writes.push(text); data.set(key, text); },
    getItem(key) { return data.get(key) ?? null; },
    removeItem(key) { data.delete(key); },
  };
  const env = { AbortController, performance, URL, document: {}, setTimeout, clearTimeout,
    window: {localStorage, setTimeout, clearTimeout}, fetch: async () => ({ ok: true, json: async () => ({}) }) };
  script.runInNewContext(env);
  const { app } = env;
  app.activeCharacterSignal.value = { id: "sample" };
  app.activeSessionSignal.value = session;
  app.sessionsSignal.value = [session];
  app.configSignal.value = { voice_settings: {} };
  app.openConversationDraft("sample", "room");
  app.api.getSession = async () => detail();
  app.api.listSessions = async () => ({sessions: [session]});
  const audioPlayer = {abortAll() {}, abortTurn() {}, unlock() {}, enqueue() {}};
  const actions = app.createSessionActions({ audioPlayer, onAuthorNoteLoaded: note => notes.push(note) });
  writes.length = 0;
  function subscribe(t) {
    let source;
    env.EventSource = class { constructor() { source = this; } close() {} };
    t.after(app.subscribeSessionEvents(session.id, {audioPlayer, onRefreshSession() {}, onSyncSessions() {}}));
    return packet => source.onmessage({data: JSON.stringify(packet)});
  }
  return { app, actions, writes, notes, env, subscribe, audioPlayer };
}

test("draft edits stay in memory until flush or navigation", () => {
  const { app, writes } = setup();
  for (let i = 1; i <= 16; i++) app.updateComposerDraft({text: "字".repeat(i)});
  assert.equal(app.composerDraft.peek().text.length, 16);
  assert.equal(writes.length, 0);
  app.openConversationDraft("sample", "next");
  assert.equal(JSON.parse(writes[0]).text.length, 16);
});

test("malformed session response never grants local authority", async () => {
  const {app} = setup();
  await assert.rejects(app.apiRemote.getSession());
});

test("a foreign detail cannot select a session or install its note", async () => {
  const {app, actions, notes} = setup();
  app.api.getSession = async () => detail({id: "foreign", character_id: "other", author_note: "private"});
  assert.equal(await actions.selectSession("foreign"), false);
  assert.deepEqual(notes, []);
  assert.equal(app.activeSessionSignal.peek().id, "room");
});

const turn = {turn_id: 7, branch_id: "branch", message_id: "answer", swipe_id: "reply"};
const ack = {turn_id: 7, assistant_message_id: "answer", user_message_id: "question", swipe_id: "reply"};
function message(id, text, role = "assistant", seq = 1) {
  return {id, role, seq, session_id: session.id, branch_id: session.active_branch_id, active_swipe_index: 0,
    swipes: [{id: role === "assistant" ? "reply" : "user", swipe_index: 0, display_text: text, raw_content: text, segments: []}]};
}
const tick = () => new Promise(resolve => setImmediate(resolve));

test("E-04 mobile targets support legacy and paired JSON forms and reject invalid owners", () => {
  const {app} = setup();
  assert.equal(app.parseSessionLink(" room ").id, "room");
  assert.equal(app.parseSessionLink('{"session_id":"sample_room_a","character_id":"hero"}').character, "hero");
  for (const bad of ["{", "[]", "{}", '{"session_id":"sample_room_b","character_id":7}', null, 7]) {
    assert.equal(app.parseSessionLink(bad), undefined);
  }
});

test("E-05 new session locks sending and duplicate creation, commits before list sync, separates failures", async () => {
  const {app, actions, notes} = setup();
  const created = Promise.withResolvers(), listed = Promise.withResolvers();
  let posts = 0, sends = 0;
  app.api.createSession = payload => {
    assert.equal(payload.character_id, "sample");
    posts++;
    return created.promise;
  };
  app.api.listSessions = () => listed.promise;
  app.api.sendMessage = () => sends++;
  const opening = actions.createSession("新对话");
  assert.ok(app.openingSessionSignal.peek());
  await actions.createSession("新对话");
  await actions.handleSend("不能发送到旧对话");
  assert.equal(posts, 1);
  assert.equal(sends, 0);
  created.resolve(detail({id: "new", author_note: "new note"}));
  await opening;
  assert.equal(app.activeSessionSignal.peek().id, "new");
  assert.deepEqual(notes, ["new note"]);
  assert.equal(app.openingSessionSignal.peek(), null);
  listed.reject(new Error("offline"));
  await tick();
  assert.match(app.statusNoticeSignal.peek(), /同步对话列表失败/);
  assert.equal(app.activeSessionSignal.peek().id, "new");
});

test("P1-04 detach immediately, recover a failed draft without clobbering new text, retry the original attachments", async () => {
  const {app, actions} = setup();
  const pending = Promise.withResolvers();
  const history = Promise.withResolvers();
  const posts = [];
  app.api.getSession = () => history.promise;
  app.api.sendMessage = (...args) => {
    posts.push(args);
    return posts.length === 1 ? pending.promise : Promise.resolve(ack);
  };
  const attachments = [{id: "attachment"}];
  app.updateComposerDraft({text: "今天怎么样", attachments});
  const sending = actions.handleSend();
  assert.equal(app.messagesSignal.peek().at(-1).swipes[0].display_text, "今天怎么样");
  assert.equal(app.composerDraft.peek().text, "");
  assert.equal(app.composerDraft.peek().attachments.length, 0);
  app.updateComposerDraft({text: "晚上呢"});
  pending.reject(new Error("offline"));
  await sending;
  assert.equal(app.messagesSignal.peek().length, 0);
  assert.equal(app.failedSendSignal.peek().draft.text, "今天怎么样");
  assert.equal(app.composerDraft.peek().text, "晚上呢");
  await actions.retrySend();
  assert.equal(posts[1][2], "今天怎么样");
  assert.equal(posts[1][3], attachments);
  assert.equal(app.messagesSignal.peek()[0].id, "question");
  assert.equal(app.failedSendSignal.peek(), null);
  assert.equal(app.composerDraft.peek().text, "晚上呢");
  history.resolve(detail({}, [message("question", "今天怎么样", "user", 0)]));
  await tick();
  assert.equal(app.messagesSignal.peek().length, 1);
});

for (const late of [false, true]) test("failed sends stay with their conversation, late rejection=" + late, async () => {
  const {app, actions, env} = setup();
  const post = Promise.withResolvers(), file = {id:"demo", name:"demo.txt", kind:"text"};
  env.localStorage = env.window.localStorage;
  app.api.getSession = async id => detail({id});
  app.api.sendMessage = () => post.promise;
  app.updateComposerDraft({text:"原消息", attachments:[file]});
  const sending = actions.handleSend();
  await tick();
  app.updateComposerDraft({text:"下一条"});
  if (late) await actions.selectSession("other");
  post.reject(new Error("offline"));
  await sending;
  if (!late) await actions.selectSession("other");
  assert.equal(app.failedSendSignal.peek(), null);
  assert.equal(app.draftStillReferences(file), true);
  app.openConversationDraft("other-character", session.id);
  assert.equal(app.failedSendSignal.peek(), null);
  await actions.selectSession(session.id);
  assert.equal(app.composerDraft.peek().text, "下一条");
  assert.equal(app.failedSendSignal.peek().draft.attachments[0], file);
  app.api.sendMessage = async (id, branch, text, attachments) => {
    assert.equal(id, session.id);
    assert.equal(text, "原消息");
    assert.equal(attachments[0], file);
    return ack;
  };
  await actions.retrySend();
  assert.equal(app.failedSendSignal.peek(), null);
  assert.equal(app.composerDraft.peek().text, "下一条");
  assert.equal(app.draftStillReferences(file), false);
});

test("retry of a restored draft detaches it once and dismissal survives another visit", async () => {
  const {app, actions} = setup();
  app.api.getSession = async id => detail({id});
  app.api.sendMessage = async () => { throw new Error("offline"); };
  app.updateComposerDraft({text:"第一条", attachments:[{id:"demo",name:"demo.txt",kind:"text"}]});
  await actions.handleSend();
  await actions.selectSession("other");
  await actions.selectSession(session.id);
  assert.equal(app.composerDraft.peek(), app.failedSendSignal.peek().draft);
  await actions.retrySend();
  app.updateComposerDraft({text:"第二条",attachments:[]});
  await actions.handleSend();
  assert.equal(app.failedSendSignal.peek().draft.text,"第二条");
  app.dismissFailedSend();
  assert.equal(app.failedSendSignal.peek().draft.text,"第一条");
  app.dismissFailedSend();
  await actions.selectSession("other");
  await actions.selectSession(session.id);
  assert.equal(app.failedSendSignal.peek(),null);
  assert.equal(app.composerDraft.peek().text,"第二条");
});

for (const own of [false, true]) test("only the submitting client can confirm a lost POST response, own=" + own, async t => {
  const {app, actions, subscribe} = setup();
  const emit = subscribe(t), post = Promise.withResolvers();
  app.api.sendMessage = () => post.promise;
  app.updateComposerDraft({text:"本地消息"});
  const sending = actions.handleSend();
  await tick();
  app.updateComposerDraft({text:"新输入"});
  emit({type:"turn_started", ...turn, playback_client:own ? app.playbackClient : "other-client"});
  emit({type:"content_delta", ...turn, delta:"生成中"});
  if (own) emit({type:"turn_completed", ...turn});
  post.reject(new Error("offline"));
  await sending;
  assert.equal(app.failedSendSignal.peek()?.draft.text, own ? undefined : "本地消息");
  assert.equal(app.composerDraft.peek().text, "新输入");
  assert.equal(app.isBusySignal.peek(), !own);
  assert.equal(app.streamingTurnIdSignal.peek(), own ? null : turn.turn_id);
  if (!own) assert.equal(app.streamingContentSignal.peek(), "生成中");
  assert.equal(app.admissionPendingSignal.peek(), false);
  assert.ok(!app.messagesSignal.peek().some(row => row.id.startsWith("pending-user-")));
});

test("cross-tab storage updates respect dirty edits until the pending write finishes", () => {
  const {app, env} = setup();
  const key = 'ytavern.draft.["sample","room"]';
  let flush;
  env.setTimeout = callback => { flush = callback; return 1; };
  app.updateComposerDraft({text:"当前窗口"});
  const other = JSON.stringify({text:"另一窗口",attachments:[]});
  env.window.localStorage.setItem(key, other);
  app.syncDraftFromStorage({key});
  app.syncDraftFromStorage({key:null});
  assert.equal(app.composerDraft.peek().text, "当前窗口");
  flush();
  assert.equal(JSON.parse(env.window.localStorage.getItem(key)).text, "当前窗口");
  env.window.localStorage.setItem(key, other);
  app.syncDraftFromStorage({key});
  assert.equal(app.composerDraft.peek().text, "另一窗口");
});

test("E-06 a terminal SSE before HTTP acknowledgement cannot admit another turn", async t => {
  const {app, actions, subscribe} = setup();
  const emit = subscribe(t);
  const done = Promise.withResolvers();
  let posts = 0;
  app.api.sendMessage = () => { posts++; return done.promise; };
  app.api.getSession = async () => detail({}, [message("question", "早", "user", 0), message("answer", "早啊")]);
  app.updateComposerDraft({text: "早"});
  const sending = actions.handleSend();
  await tick();
  emit({type: "turn_started", ...turn});
  emit({type: "turn_completed", ...turn, display_text: "早啊"});
  await actions.refreshSession("room");
  assert.equal(app.messagesSignal.peek().length, 2);
  assert.equal(app.isBusySignal.peek(), false);
  app.updateComposerDraft({text: "早"});
  await actions.handleSend();
  assert.equal(posts, 1);
  done.resolve(ack);
  await sending;
  assert.equal(app.admissionPendingSignal.peek(), false);
  assert.equal(app.isBusySignal.peek(), false);
  assert.equal(app.composerDraft.peek().text, "早");
  assert.equal(app.messagesSignal.peek().length, 2);
});

for (const finished of [true, false]) {
  test("E-07 idle handshake before ACK checks the reserved reply, completed=" + finished, async t => {
    const {app, actions, subscribe} = setup();
    const emit = subscribe(t);
    const done = Promise.withResolvers();
    app.api.sendMessage = () => done.promise;
    app.api.getSession = async () => detail({}, [message("answer", finished ? "已完成" : "")]);
    const sending = actions.handleSend("早");
    await tick();
    emit({type:"connected", generating:false, reply:null});
    done.resolve(ack);
    await sending;
    await tick();
    assert.equal(app.isBusySignal.peek(), !finished);
    assert.equal(app.streamingTurnIdSignal.peek(), finished ? null : 7);
  });
}

test("P1-05 stop freezes the stream until confirmation, ignores repeated clicks and preserves next draft", async t => {
  const {app, actions, subscribe} = setup();
  const emit = subscribe(t);
  const aborted = Promise.withResolvers();
  let stops = 0;
  app.messagesSignal.value = [message("answer", "")];
  app.api.abortGeneration = (_, __, id) => { assert.equal(id, 7); stops++; return aborted.promise; };
  emit({type:"turn_started", ...turn});
  emit({type:"content_delta", ...turn, delta:"半句"});
  app.updateComposerDraft({text:"下一句"});
  const stopping = actions.handleAbort();
  await actions.handleAbort();
  emit({type:"content_delta", ...turn, delta:"迟到"});
  assert.equal(app.streamingContentSignal.peek(), "半句");
  assert.equal(app.stoppingSignal.peek(), true);
  emit({type:"turn_aborted", ...turn, keep_generated:true});
  assert.equal(app.messagesSignal.peek()[0].swipes[0].display_text, "半句");
  await actions.handleSend();
  assert.equal(stops, 1);
  assert.equal(app.composerDraft.peek().text, "下一句");
  aborted.resolve({ok:true});
  await stopping;
  assert.equal(app.stoppingSignal.peek(), false);
  assert.equal(app.isBusySignal.peek(), false);
});

test("P1-06 regeneration publishes text and buffered audio on one selected swipe before history refresh", async t => {
  const {app, actions, subscribe} = setup();
  const emit = subscribe(t);
  app.messagesSignal.value = [message("answer", "旧")];
  app.api.getSession = () => new Promise(() => {});
  app.api.regenerateMessage = async () => ({...ack, swipe_id: "fresh", swipe_index: 2});
  await actions.handleRegenerate("answer");
  const target = {...turn, swipe_id:"fresh", swipe_index:2};
  emit({type:"turn_started", ...target});
  emit({type:"segment_ready", ...target, audio_url:"/api/audio/1.wav", seg_idx:1, revision:3});
  const states = [];
  const unsub = app.isBusySignal.subscribe(busy => states.push([busy, app.messagesSignal.peek()[0].active_swipe_index]));
  emit({type:"turn_completed", ...target, display_text:"新", usage:{cached_tokens:11}});
  unsub();
  const row = app.messagesSignal.peek()[0];
  assert.deepEqual(states, [[true, 0], [false, 2]]);
  assert.equal(row.swipes[1].display_text, "新");
  assert.equal(row.swipes[1].segments[0].revision, 3);
  assert.equal(row.swipes[1].cached_tokens, 11);
  assert.equal(row.swipes[0].display_text, "旧");
});

test("E-08 queued fork and checkpoint retain the captured source and follow the reported branch", async () => {
  const {app, actions} = setup();
  const first = Promise.withResolvers(), requests = [];
  const fork = detail({active_branch_id: "fork"});
  app.api.createBranch = (_, body) => {
    requests.push(body);
    return requests.length === 1 ? first.promise : Promise.resolve(fork);
  };
  const one = actions.handleBranchFrom("question", false);
  const two = actions.handleBranchFrom("question", true);
  assert.equal(requests.length, 1);
  first.resolve(fork);
  await Promise.all([one, two]);
  assert.deepEqual(requests.map(r => r.source_branch_id), ["branch", "branch"]);
  assert.equal(app.activeSessionSignal.peek().active_branch_id, "fork");
});

test("E-09 and E-11 immediate edit survives failed navigation and its original calibration is not aborted", async () => {
  const {app, actions} = setup();
  app.messagesSignal.value = [message("answer", "原文")];
  const history = Promise.withResolvers();
  let signal;
  app.api.editMessage = async () => ({ok:true});
  app.api.listSessions = () => new Promise(() => {});
  app.api.getSession = async (id, _, __, abort) => {
    if (id === "other") throw new Error("offline");
    signal = abort;
    return history.promise;
  };
  await actions.messageActions("room").onEditSave("answer", {expected_swipe_id:"reply", raw_content:"修改", thought_text:""});
  assert.equal(app.messagesSignal.peek()[0].swipes[0].display_text, "修改");
  assert.equal(app.sessionsSignal.peek()[0].last_message_preview, "修改");
  assert.equal(await actions.selectSession("other"), false);
  assert.equal(signal.aborted, false);
  history.resolve(detail({}, [message("answer", "已校准")]));
  await tick();
  assert.equal(app.messagesSignal.peek()[0].swipes[0].display_text, "已校准");
});

test("E-16 overlapping rejected previews roll back to the confirmed config and ignore other workspaces", async () => {
  const {app} = setup();
  const jobs = [Promise.withResolvers(), Promise.withResolvers(), Promise.withResolvers()];
  let i = 0;
  app.api.patchConfig = () => jobs[i++].promise;
  const baseline = app.configSignal.value = {theme_settings:{appearance:"dark", chat_layout_mode:"bubble"}};
  const one = app.patchVisualConfigOptimistic({theme_settings:{appearance:"light"}});
  const two = app.patchVisualConfigOptimistic({theme_settings:{chat_layout_mode:"galgame"}});
  jobs[0].reject(new Error("first"));
  await assert.rejects(one);
  assert.equal(app.configSignal.peek().theme_settings.appearance, "dark");
  assert.equal(app.configSignal.peek().theme_settings.chat_layout_mode, "galgame");
  jobs[1].reject(new Error("second"));
  await assert.rejects(two);
  assert.equal(app.configSignal.peek(), baseline);
  const stale = app.patchVisualConfigOptimistic({theme_settings:{appearance:"light"}}, () => true);
  app.beginCharacterSwitch();
  const replacement = app.configSignal.value = {theme_settings:{}};
  jobs[2].resolve(baseline);
  await stale;
  assert.equal(app.configSignal.peek(), replacement);
});

test("P1-21 setup follows the active or session-specific model, including loopback and unrelated credentials", () => {
  const {app} = setup();
  const cfg = {active_model_id:"m", active_provider_id:"cloud", providers:[
    {id:"cloud", requires_key:true, has_api_key:false, base_url:"https://example.invalid"},
    {id:"other", requires_key:true, has_api_key:true},
    {id:"local", requires_key:true, has_api_key:false, base_url:"http://127.0.0.1:11434"},
  ]};
  assert.equal(app.needsConversationSetup(cfg, session), true);
  assert.equal(app.needsConversationSetup(cfg, {...session, profile_id:"local::model"}), false);
  assert.equal(app.needsConversationSetup(cfg, {...session, profile_id:"missing::model"}), true);
  assert.equal(app.needsConversationSetup({...cfg, active_provider_id:"other"}, session), false);
});

const browserApi = ({pathname}) => {
  if (pathname === "/api/sessions") return {json:{sessions:[session]}};
  if (pathname === "/api/sessions/room") return {json:detail()};
};
function fakeStream() {
  window.EventSource = class {
    constructor(url) {
      if (url.startsWith("/api/events/")) window.emit = data => this.onmessage?.({data:JSON.stringify(data)});
    }
    close() {}
  };
}

// Instrument the actual Preact render hook in an in-memory browser bundle.
// No production flags, component mocks or vnode implementation traversal.
let measuredBundle;
async function measuredApp(t, api = browserApi) {
  const page = await openApp(t, {init:fakeStream, api});
  measuredBundle ??= buildSync({
    stdin:{resolveDir:import.meta.dirname, contents:`
      import {h, render, options} from "preact";
      import {App} from "../src/App";
      import {TopBar} from "../src/components/TopBar";
      import {ComposerBar} from "../src/components/ComposerBar";
      import {SettingsDrawer} from "../src/components/SettingsDrawer";
      import {MessageList} from "../src/components/MessageList";
      import {AvatarStageControls} from "../src/components/AvatarStageControls";
      import {requestJson} from "../src/services/apiHttp";
      import * as store from "../src/state/appStore";
      window.store = store;
      window.requestJson = requestJson;
      const components = {App, TopBar, ComposerBar, SettingsDrawer, MessageList, AvatarStageControls};
      window.counts = Object.fromEntries(Object.keys(components).map(name => [name, 0]));
      const prev = options.__r;
      options.__r = vnode => {
        for (const [name, view] of Object.entries(components)) if (vnode.type === view) window.counts[name]++;
        prev?.(vnode);
      };
      render(h(App), document.getElementById("app"));
    `},
    bundle:true, format:"iife", write:false, jsx:"automatic", jsxImportSource:"preact",
  }).outputFiles[0].text;
  await page.route("**/main.js", route => route.fulfill({contentType:"text/javascript", body:measuredBundle}));
  await page.reload();
  await page.waitForFunction(() => window.emit && window.counts?.SettingsDrawer > 0);
  return page;
}

test("16 keystrokes rerender only the composer, with no shell or settings renders and no synchronous writes", async t => {
  const page = await measuredApp(t);
  const field = page.locator("#chat-composer-input");
  await field.focus();
  const result = await page.evaluate(async () => {
    await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
    const el = document.querySelector("#chat-composer-input");
    const original = Storage.prototype.setItem;
    const writes = [];
    Storage.prototype.setItem = function(key, value) {
      if (key.startsWith("ytavern.draft.")) writes.push(JSON.parse(value).text);
      original.call(this, key, value);
    };
    const initial = {...window.counts};
    for (let i = 0; i < 16; i++) {
      el.value += "字";
      el.dispatchEvent(new InputEvent("input", {bubbles:true, data:"字"}));
      await Promise.resolve();
    }
    await Promise.resolve();
    const synchronous = writes.length;
    const renders = Object.fromEntries(Object.keys(initial).map(name => [name, window.counts[name] - initial[name]]));
    window.dispatchEvent(new Event("pagehide"));
    return {initial, renders, synchronous, writes};
  });
  for (const name of ["App", "TopBar", "MessageList", "AvatarStageControls", "SettingsDrawer"]) {
    assert.ok(result.initial[name] > 0, name);
    assert.equal(result.renders[name], 0, name);
  }
  assert.equal(result.renders.ComposerBar, 16);
  assert.equal(result.synchronous, 0);
  assert.deepEqual(result.writes, ["字".repeat(16)]);
});

test("P1-09 a transient copy notice and its dismissal leave reply retry accessible", async t => {
  const page = await measuredApp(t, url => url.pathname === "/api/sessions/room" ?
    {json:detail({}, [message("answer", "")])} : browserApi(url));
  await page.evaluate(packet => {
    window.emit({type:"turn_started", ...packet});
    window.emit({type:"turn_error", ...packet, notice:"回复失败", code:"model"});
    window.store.statusNoticeSignal.value = "已复制";
  }, turn);
  await page.getByText("已复制", {exact:true}).waitFor();
  const retry = page.getByRole("button", {name:"重试回复", exact:true});
  assert.ok(await retry.isVisible());
  await page.getByRole("button", {name:"关闭提示", exact:true}).click();
  assert.ok(await retry.isVisible());
  assert.ok(await page.getByText("回复失败", {exact:true}).isVisible());
});

test("D-20 post-pair 503 retries only the permission probe without spending another code", async t => {
  let probes = 0, claims = 0;
  const page = await openApp(t, {init:fakeStream, ready:false, api(url) {
    if (url.pathname === "/api/remote/session") {
      if (++probes === 1) return {status:401, json:{}};
      if (probes === 2) return {status:503, json:{}};
      return {json:{remote:true, permission:"chat_only", authenticated:true}};
    }
    if (url.pathname === "/api/remote/pair/claim") { claims++; return {json:{}}; }
    return browserApi(url);
  }});
  await page.locator("#remote-pair-code").fill("123456");
  await page.getByRole("button", {name:"连接并解锁"}).click();
  await page.getByRole("button", {name:"重试验证"}).click();
  await page.waitForFunction(() => document.title === "测试酒馆");
  assert.equal(claims, 1);
  assert.equal(probes, 3);
});

for (const tab of ["sessions", "memory"]) test("remote downgrade clears privileged " + tab + " before config reload", async t => {
  let permission = "full_control";
  const gate = Promise.withResolvers(), reading = Promise.withResolvers();
  t.after(() => gate.resolve());
  const page = await measuredApp(t, async url => {
    const path = url.pathname;
    if (path === "/api/remote/session") return {json:{remote:true,authenticated:true,permission}};
    if (path === "/api/config") {
      const full = permission === "full_control";
      if (!full) { reading.resolve(); await gate.promise; }
      return {json:{theme_settings:{avatar_adapter_id:"portrait_2d"},voice_settings:{},
        active_model_id:full ? "before" : "sanitized", memory_settings:{engine_version:"legacy",
          summarizer_prompt:full ? "私有模板" : undefined}}};
    }
    if (path === "/api/sessions/test/trash") return {json:{sessions:[{...session,id:"deleted",title:"已删除的对话"}]}};
    if (path.startsWith("/api/memory/status/")) return {json:{}};
    if (path.startsWith("/api/capsules/")) return {json:{capsules:[]}};
    return browserApi(url);
  });
  await page.locator(".top-settings").click();
  await selectSettingsTab(page, tab);
  const drawer = page.locator(".apple-settings-dialog");
  if (tab === "sessions") {
    await drawer.getByRole("button",{name:"回收站",exact:true}).click();
    await drawer.getByText(/已删除的对话/).waitFor();
  } else {
    await drawer.locator("summary").filter({hasText:"高级记忆设置"}).click();
    await drawer.getByLabel("记忆归纳提示词模板").fill("已编辑的模板");
  }
  permission = "chat_only";
  await page.evaluate(() => window.dispatchEvent(new Event("focus")));
  await page.waitForFunction(() => !window.store.configSignal.peek()?.memory_settings?.summarizer_prompt);
  await reading.promise;
  if (tab === "sessions") {
    await drawer.getByText(/此设备仅可聊天/).waitFor();
    assert.equal(await drawer.getByText(/已删除的对话/).count(), 0);
    assert.equal(await drawer.getByRole("button",{name:/^全部/}).getAttribute("aria-pressed"), "true");
  }
  const prompts = () => drawer.locator("textarea").evaluateAll(nodes => nodes.map(node => node.value).join(""));
  assert.doesNotMatch(await prompts(), /模板/);
  gate.resolve();
  await page.waitForFunction(() => window.store.configSignal.peek()?.active_model_id === "sanitized");
  assert.doesNotMatch(await prompts(), /模板/);
});

test("D-21 resume, 403 and focus re-check the device without bypassing revocation", async t => {
  let permission = "full_control", probes = 0;
  const page = await measuredApp(t, url => {
    if (url.pathname === "/api/remote/session") {
      probes++;
      return permission ? {json:{remote:true, authenticated:true, permission}} : {status:401, json:{}};
    }
    if (url.pathname === "/api/forbidden") return {status:403, json:{}};
    return browserApi(url);
  });
  const before = probes;
  permission = "chat_only";
  await page.evaluate(() => document.dispatchEvent(new Event("visibilitychange")));
  await t.waitFor(() => assert.ok(probes > before));
  await page.waitForFunction(() => document.querySelector("#composer-fn-menu")?.textContent.includes("对话列表")
    && !document.querySelector("#composer-fn-menu").textContent.includes("便签"));
  permission = "full_control";
  await page.evaluate(() => window.requestJson("/api/forbidden").catch(() => {}));
  await page.waitForFunction(() => document.querySelector("#composer-fn-menu [role=menuitemcheckbox]")?.textContent.includes("便签"));
  permission = null;
  await page.evaluate(() => window.dispatchEvent(new Event("focus")));
  await page.locator(".remote-lock-dialog[open]").waitFor();
  assert.equal(await page.locator("#chat-composer-input").count(), 0);
});

test("P2 mixed paste inserts text at the selection, click-send returns focus and busy Enter preserves the next draft", async t => {
  const pending = Promise.withResolvers(), sent = [];
  t.after(() => pending.resolve({json:ack}));
  const page = await openApp(t, {init:fakeStream, api(url, req) {
    if (url.pathname === "/api/chat/upload") return {json:{id:"upload", name:"test.txt", kind:"text"}};
    if (url.pathname === "/api/chat/send") { sent.push(req.postDataJSON()); return pending.promise; }
    return browserApi(url);
  }});
  const input = page.locator("#chat-composer-input");
  await input.fill("今天好");
  await input.evaluate(el => {
    el.setSelectionRange(2, 3);
    const data = new DataTransfer();
    data.items.add(new File(["test"], "test.txt"));
    data.setData("text/plain", "怎么样");
    el.dispatchEvent(new ClipboardEvent("paste", {clipboardData:data, bubbles:true, cancelable:true}));
  });
  await page.getByText("test.txt", {exact:true}).waitFor();
  assert.equal(await input.inputValue(), "今天怎么样");
  await page.locator(".composer-resize-handle").press("ArrowUp");
  await page.locator(".send-circle-btn").click();
  await page.locator(".role-user").getByText("今天怎么样", {exact:true}).waitFor();
  assert.equal(await input.inputValue(), "");
  assert.ok(await input.evaluate(el => document.activeElement === el && el.classList.contains("is-custom-height")));
  await input.fill("晚上呢");
  assert.equal(await input.evaluate(el => {
    const composing = new KeyboardEvent("keydown", {key:"Enter", isComposing:true, bubbles:true, cancelable:true});
    const legacy = new KeyboardEvent("keydown", {key:"Enter", keyCode:229, bubbles:true, cancelable:true});
    return el.dispatchEvent(composing) && el.dispatchEvent(legacy);
  }), true);
  await input.press("Enter");
  await page.getByText(/当前输入已保留/).waitFor();
  assert.equal(await input.inputValue(), "晚上呢");
  await input.press("Shift+Enter");
  assert.equal(await input.inputValue(), "晚上呢\n");
  assert.equal(sent.length, 1);
  assert.equal(sent[0].attachments.length, 1);
  pending.resolve({json:ack});
  await page.waitForFunction(() => !document.querySelector(".composer-textarea").classList.contains("is-custom-height"));
});

test("E-14 mobile and hash opens respect a dirty settings editor, and Android targets respect character ownership", async t => {
  const linked = {...session, id:"sample_room_next", title:"通知对话"};
  const requests = [];
  const page = await openApp(t, {init:() => {
    window.__TAVERN_MOBILE_BRIDGE__ = {consumePendingSession: () => JSON.stringify({session_id:"sample_room_next", character_id:"sample"})};
    window.EventSource = class {close() {}};
  }, api({pathname}) {
    if (pathname === "/api/sessions") return {json:{sessions:[{...session, title:"第一段"}, linked]}};
    if (pathname === "/api/sessions/" + linked.id) return {json:detail(linked)};
    if (pathname.startsWith("/api/sessions/")) {
      requests.push(pathname);
      return {json:detail({title:"第一段"})};
    }
  }});
  const selected = page.getByRole("button", { name: "切换对话" });
  assert.match(await selected.innerText(), /通知对话/);
  await page.evaluate(() => window.__TAVERN_OPEN_SESSION__("room", "foreign"));
  await page.getByRole("button", {name:"设置", exact:true}).click();
  await selectSettingsTab(page, "quick");
  await page.getByRole("button", {name:"批量编辑", exact:true}).click();
  await page.getByPlaceholder("每行写一条回复，也可以粘贴备份内容").fill("草稿");
  await page.getByText(/快捷回复有未保存的修改/).waitFor();
  await page.evaluate(() => window.__TAVERN_OPEN_SESSION__("room", "sample"));
  const guard = page.locator(".unsaved-changes[open]");
  await guard.getByRole("button", {name:"取消"}).click();
  assert.deepEqual(requests, []);
  await page.evaluate(() => { window.location.hash = "#session=room"; });
  await guard.getByRole("button", {name:"放弃修改"}).click();
  await t.waitFor(async () => assert.match(await selected.innerText(), /第一段/));
  assert.deepEqual(requests, ["/api/sessions/room"]);
});

test("P1-01 history starts before slow config and shows loading until the workspace is ready", async t => {
  const config = Promise.withResolvers();
  let reads = 0;
  t.after(() => config.resolve({json:{theme_settings:{},voice_settings:{}}}));
  const page = await openApp(t, {ready:false, init:fakeStream, api(url) {
    if (url.pathname === "/api/config") return config.promise;
    if (url.pathname === "/api/sessions/room") reads++;
    return browserApi(url);
  }});
  await t.waitFor(() => assert.equal(reads, 1));
  assert.ok(await page.getByText("正在加载对话…").isVisible());
  assert.equal(await page.getByText(/写下第一句话/).count(), 0);
  config.resolve({json:{theme_settings:{},voice_settings:{}}});
  await page.getByText(/写下第一句话/).waitFor();
});

test("E-20 a deferred native transition surfaces a failed PATCH, restores the theme and handles rejection", async t => {
  const page = await openApp(t, {init:() => {
    window.errors = [];
    window.addEventListener("unhandledrejection", e => window.errors.push(e.reason?.message));
    document.startViewTransition = callback => {
      const finished = new Promise(resolve => setTimeout(resolve, 5)).then(callback);
      return {ready:finished, updateCallbackDone:finished, finished};
    };
  }, api(url, req) {
    if (url.pathname === "/api/config" && req.method() === "PATCH") return {status:503, json:{}};
    return browserApi(url);
  }});
  const initial = await page.evaluate(() => document.documentElement.dataset.theme);
  await page.locator(".theme-toggle").click();
  await page.getByText(/外观设置保存失败/).waitFor();
  await page.waitForFunction(theme => document.documentElement.dataset.theme === theme, initial);
  assert.deepEqual(await page.evaluate(() => window.errors), []);
});

test("E-17 malformed authentication, contradictory roles and invalid device data are rejected", async () => {
  const {app, env} = setup();
  for (const value of [null, [], {remote:false}, {remote:false, authenticated:true, permission:"chat_only"},
    {remote:true, authenticated:true, permission:"local"}, {remote:true, permission:"full_control"},
    {remote:true, authenticated:"false", permission:"full_control"},
    {remote:true, authenticated:false, permission:"full_control"},
    {remote:true, authenticated:true, permission:"full_control", device:{id:"id",name:"name",permission:"chat_only"}}]) {
    env.fetch = async () => ({ok:true, json:async () => value});
    await assert.rejects(app.apiRemote.getSession());
  }
});

test("duplicate segment packets preserve list identity and cached replay advances manual generation on both paths", async t => {
  const {app, subscribe, actions, audioPlayer} = setup();
  const emit = subscribe(t);
  let plays = 0, manual = 0;
  audioPlayer.enqueue = () => plays++;
  audioPlayer.bumpManualGeneration = () => manual++;
  app.messagesSignal.value = [message("answer", "回复")];
  const packet = {type:"segment_ready", ...turn, seg_idx:1, audio_url:"/api/audio/clip.wav", revision:1};
  emit(packet);
  const rows = app.messagesSignal.peek();
  emit(packet);
  assert.equal(app.messagesSignal.peek(), rows);
  assert.equal(plays, 1);
  await actions.handleReplayAudio("answer", "reply", 1);
  await actions.handleReplayAudio("answer", "reply");
  assert.equal(manual, 2);
  assert.equal(plays, 3);
});

test("stage outfit deletion encodes the optional expected pack and preserves the legacy URL", async () => {
  const {app, env} = setup();
  const calls = [];
  env.fetch = async (url, init) => { calls.push([url, init.method]); return {ok:true, json:async () => ({})}; };
  await app.api.deleteStageOutfit("a/b", "c d");
  await app.api.deleteStageOutfit("a/b");
  assert.deepEqual(calls, [["/api/stage/outfits/a%2Fb?pack=c%20d","DELETE"], ["/api/stage/outfits/a%2Fb","DELETE"]]);
});

test("stopping during capture detaches the old admission without waiting for the camera", async () => {
  const {app, audioPlayer} = setup();
  const camera = Promise.withResolvers();
  const actions = app.createSessionActions({audioPlayer, onAuthorNoteLoaded() {}, captureVision:() => camera.promise});
  let posts = 0;
  app.api.sendMessage = () => { posts++; };
  app.updateComposerDraft({text:"旧消息"});
  const sending = actions.handleSend();
  app.updateComposerDraft({text:"新内容"});
  await actions.handleAbort();
  assert.equal(app.admissionPendingSignal.peek(), false);
  assert.equal(app.isBusySignal.peek(), false);
  assert.equal(app.composerDraft.peek().text, "新内容");
  actions.restoreFailedSend();
  assert.equal(app.composerDraft.peek().text, "新内容\n旧消息");
  camera.resolve([]);
  await sending;
  assert.equal(posts, 0);
  assert.equal(app.messagesSignal.peek().length, 0);
});

test("removing an attachment checks the latest draft even inside its persistence debounce", () => {
  const {app, env} = setup();
  const file = {id:"file", name:"test.txt", kind:"text"};
  env.localStorage = env.window.localStorage;
  const key = 'ytavern.draft.["sample","room"]';
  env.localStorage.length = 1;
  env.localStorage.key = () => key;
  app.updateComposerDraft({text:"保留", attachments:[file]});
  app.flushConversationDraft();
  app.updateComposerDraft({attachments:[]});
  assert.equal(app.draftStillReferences(file), false);
  assert.equal(JSON.parse(env.localStorage.getItem(key)).text, "保留");
});

test("P1-08 refresh latency cannot delay selected version, visibility, removal or conversation badges", async () => {
  const {app, actions} = setup();
  const row = message("answer", "原始");
  row.swipes.push({...row.swipes[0], id:"new", swipe_index:1, display_text:"替代"});
  app.messagesSignal.value = [message("question", "问题", "user", 0), row];
  app.branchesSignal.value = [{id:"branch", message_count:2}];
  app.api.listSessions = app.api.getSession = () => new Promise(() => {});
  app.api.editMessage = app.api.deleteMessage = async () => ({ok:true});
  app.api.swipeMessage = async () => ({ok:true, active_swipe_index:1});
  const mutations = actions.messageActions("room");
  await mutations.onSwipe("answer", 1);
  assert.equal(app.messagesSignal.peek()[1].active_swipe_index, 1);
  assert.equal(app.sessionsSignal.peek()[0].last_message_preview, "替代");
  await mutations.onToggleHide("answer", true);
  assert.equal(app.messagesSignal.peek()[1].is_hidden, 1);
  assert.equal(app.sessionsSignal.peek()[0].message_count, 1);
  assert.equal(app.branchesSignal.peek()[0].message_count, 1);
  await mutations.onDelete("question", true);
  assert.equal(app.messagesSignal.peek().length, 0);
  assert.equal(app.sessionsSignal.peek()[0].message_count, 0);
});

test("E-16 a confirmed earlier write survives failure of the newer visual patch", async () => {
  const {app} = setup();
  const first = Promise.withResolvers(), second = Promise.withResolvers();
  const confirmed = {theme_settings:{appearance:"dark", chat_layout_mode:"bubble"}};
  const calls = [first.promise, second.promise];
  app.api.patchConfig = () => calls.shift();
  const one = app.patchVisualConfigOptimistic({theme_settings:{appearance:"dark"}});
  const two = app.patchVisualConfigOptimistic({theme_settings:{chat_layout_mode:"galgame"}});
  first.resolve(confirmed);
  await one;
  assert.equal(app.configSignal.peek().theme_settings.chat_layout_mode, "galgame");
  second.reject(new Error("503"));
  await assert.rejects(two);
  assert.equal(app.configSignal.peek(), confirmed);
});

test("a stale draft timer cannot overwrite a newer draft or a sent conversation", () => {
  const {app, env, writes} = setup();
  const timers = [];
  env.setTimeout = (callback, ms) => {assert.equal(ms, 200); timers.push(callback); return timers.length;};
  env.clearTimeout = () => {};
  app.updateComposerDraft({text:"旧"});
  app.updateComposerDraft({text:"新"});
  timers[0]();
  assert.equal(writes.length, 0);
  timers[1]();
  assert.equal(JSON.parse(writes[0]).text, "新");
  app.updateComposerDraft({text:"发送"});
  app.clearSentDraft("sample", "room", app.composerDraft.peek());
  timers[2]();
  assert.equal(app.composerDraft.peek().text, "");
  assert.equal(writes.length, 1);
});

test("P1-21 a pristine chat with a credential on another provider still offers setup, while localhost stays ready", async t => {
  for (const local of [false, true]) {
    const page = await openApp(t, {init:fakeStream, api(url) {
      if (url.pathname === "/api/config") return {json:{
        theme_settings:{}, voice_settings:{}, active_provider_id:"active", active_model_id:"m",
        providers:[{id:"active", requires_key:true, has_api_key:false,
          base_url:local ? "http://localhost:11434" : "https://example.invalid"}, {id:"other", has_api_key:true}],
      }};
      return browserApi(url);
    }});
    assert.equal(await page.locator(".model-setup-prompt").count(), local ? 0 : 1);
  }
});

test("retrying failed history shows one retry action and no misleading empty invitation", async t => {
  let reads = 0;
  const page = await openApp(t, {ready:false, init:fakeStream, api(url) {
    if (url.pathname === "/api/sessions/room" && ++reads === 1) return {status:503, json:{}};
    return browserApi(url);
  }});
  await page.getByText("角色资料没能打开，请重试。", {exact:true}).waitFor();
  assert.equal(await page.getByText(/写下第一句话/).count(), 0);
  await page.getByRole("button", {name:"重试", exact:true}).click();
  await page.getByText(/写下第一句话/).waitFor();
  assert.equal(reads, 2);
});

test("new-chat double click creates one room and focuses its composer while the list is still pending", async t => {
  const listed = Promise.withResolvers();
  const created = {...session, id:"next", title:"新的一段"};
  let posts = 0;
  t.after(() => listed.resolve({json:{sessions:[created, session]}}));
  const page = await openApp(t, {init:fakeStream, api(url, request) {
    if (url.pathname === "/api/sessions") {
      if (request.method() === "POST") { posts++; return {json:detail(created)}; }
      if (posts) return listed.promise;
    }
    return browserApi(url);
  }});
  await page.locator(".new-session").evaluate(el => { el.click(); el.click(); });
  await page.waitForFunction(() => document.activeElement?.id === "chat-composer-input");
  assert.match(await page.getByRole("button", {name:"切换对话"}).innerText(), /新的一段/);
  assert.equal(posts, 1);
  listed.resolve({json:{sessions:[created, session]}});
});
