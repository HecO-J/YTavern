import assert from "node:assert/strict";
import test from "node:test";
import { fileURLToPath } from "node:url";
import { Script } from "node:vm";
import { buildSync } from "esbuild";
import { openApp } from "./support/browser.mjs";

const session = { id: "room", character_id: "sample", active_branch_id: "branch", is_primary_companion: true };
const actionsScript = new Script(buildSync({
  stdin: { resolveDir: fileURLToPath(new URL("../src/", import.meta.url)), contents: `
    export { createSessionActions } from "./hooks/useSessionActions";
    export { useRemoteLock } from "./hooks/useRemoteLock";
    export { useWorkspaceBootstrap } from "./hooks/useWorkspaceBootstrap";
    export { apiRemote } from "./services/apiRemote";
    export { h, render, options } from "preact";
    export { api } from "./services/api";
    export * from "./state/conversationDraft";
    export * from "./state/appStore";
  ` },
  bundle: true, write: false, format: "iife", globalName: "app",
}).outputFiles[0].text);

function conversation(onAuthorNoteLoaded = () => {}) {
  const env = { AbortController, performance, fetch: async () => ({}), window: {}, document: {} };
  actionsScript.runInNewContext(env);
  const { app } = env;
  app.activeCharacterSignal.value = { id: session.character_id };
  app.activeSessionSignal.value = session;
  app.configSignal.value = { voice_settings: { asr_auto_send: true } };
  app.openConversationDraft(session.character_id, session.id);
  const actions = app.createSessionActions({
    audioPlayer: { abortAll() {} }, onAuthorNoteLoaded, isLiveCall: () => true,
  });
  return { app, actions };
}

function workspace() {
  const notes = [];
  const setAuthorNoteDraft = note => notes.push(note);
  const { app, actions } = conversation(setAuthorNoteDraft);
  // Invoke bootstrap explicitly, without scheduling mount effects or DOM work.
  app.options.requestAnimationFrame = app.options.debounceRendering = () => {};
  let remote, bootstrap;
  function Probe() {
    remote = app.useRemoteLock();
    bootstrap = app.useWorkspaceBootstrap({ actions, remote, setAuthorNoteDraft });
    return null;
  }
  app.render(app.h(Probe), { childNodes: [] });
  return { app, actions, notes, remote, bootstrap };
}

test("a failed initial permission probe grants no local access and starts no workspace reads", async () => {
  const { app, remote, bootstrap } = workspace();
  let reads = 0;
  app.apiRemote.getSession = async () => { throw new Error("offline"); };
  for (const key of ["getActiveCharacter", "getConfig", "listSessions"]) {
    app.api[key] = async () => { reads++; };
  }
  await bootstrap.retryLoad();
  assert.equal(remote.canManageHistory, false);
  assert.equal(remote.remoteSession.authenticated, false);
  assert.equal(reads, 0);
});

for (const back of [false, true]) {
  test("delayed plugin refresh preserves the newer session and note, return to A=" + back, async () => {
    const { app, actions, notes, bootstrap } = workspace();
    const pending = Promise.withResolvers();
    const started = Promise.withResolvers();
    const detail = (id, author_note) => ({ session: { ...session, id, author_note }, messages: [], branches: [] });
    app.api.getActiveCharacter = async () => ({ id: "sample" });
    app.api.getConfig = async () => ({ active_character_id: "sample" });
    app.api.listSessions = async () => ({ sessions: [session] });
    app.api.getSession = () => { started.resolve(); return pending.promise; };
    const refresh = bootstrap.loadCharacter(session.id);
    await started.promise;
    app.api.getSession = async id => detail(id, "new " + id);
    await actions.selectSession("other");
    if (back) await actions.selectSession(session.id);
    pending.resolve(detail(session.id, "stale"));
    assert.equal(await refresh, false);
    assert.equal(app.activeSessionSignal.peek().id, back ? session.id : "other");
    assert.deepEqual(notes, back ? ["new other", "new room"] : ["new other"]);
  });
}

for (const skipped of [false, true]) {
  test("hangup during voice admission retains rejected speech once, skipped=" + skipped, async () => {
    const { app, actions } = conversation();
    const call = new AbortController();
    const pending = Promise.withResolvers();
    const started = Promise.withResolvers();
    app.api.sendMessage = () => { started.resolve(); return pending.promise; };
    const sending = actions.handleSend("转写", { live_voice_call: true }, call.signal);
    await started.promise;
    call.abort();
    app.updateComposerDraft({ text: "新输入" });
    if (skipped) pending.resolve({ skipped: true });
    else pending.reject(new TypeError("offline"));
    await sending;
    assert.equal(app.composerDraft.peek().text, "新输入 转写");
    assert.equal(app.isBusySignal.peek(), false);
  });
}

test("busy live speech appends once without sending the existing text or attachment", async () => {
  const { app, actions } = conversation();
  const attachments = [{ id: "note" }];
  app.updateComposerDraft({ text: "手写", attachments });
  app.isBusySignal.value = true;
  let sends = 0;
  app.api.sendMessage = async () => { sends++; };
  await actions.handleSend("转写", { live_voice_call: true });
  await actions.handleSend("快捷回复");
  assert.equal(sends, 0);
  assert.equal(app.composerDraft.peek().text, "手写 转写");
  assert.equal(app.composerDraft.peek().attachments, attachments);
  assert.match(app.statusNoticeSignal.peek(), /草稿/);
});

for (const switched of [false, true]) {
  test("failed voice admission respects concurrent edits, switched=" + switched, async () => {
    const { app, actions } = conversation();
    const pending = Promise.withResolvers();
    const started = Promise.withResolvers();
    app.api.sendMessage = () => { started.resolve(); return pending.promise; };
    const sending = actions.handleSend("转写", { live_voice_call: true });
    await started.promise;
    if (switched) {
      app.activeSessionSignal.value = { ...session, id: "other" };
      app.openConversationDraft("sample", "other");
    }
    app.updateComposerDraft({ text: "新输入" });
    pending.reject(new TypeError("offline"));
    await sending;
    assert.equal(app.composerDraft.peek().text, switched ? "新输入" : "新输入 转写");
    if (!switched) assert.equal(app.isBusySignal.peek(), false);
  });
}

test("a persisted press-to-talk transcript survives busy, skipped and failed admission without duplication", async () => {
  const { app, actions } = conversation();
  app.updateComposerDraft({ text: "语音草稿" });
  app.isBusySignal.value = true;
  await actions.handleSend();
  app.endStreaming();
  app.api.sendMessage = async () => ({ skipped: true });
  await actions.handleSend();
  app.api.sendMessage = async () => { throw new TypeError("offline"); };
  await actions.handleSend();
  assert.equal(app.composerDraft.peek().text, "语音草稿");
  app.api.sendMessage = async () => ({ turn_id: 1 });
  app.api.getSession = async () => ({ session, messages: [], branches: [] });
  await actions.handleSend();
  assert.equal(app.composerDraft.peek().text, "");
});

function chatResponse(pathname, messages = []) {
  if (pathname === "/api/remote/session") return { json: { remote: false, authenticated: true, permission: "local" } };
  if (pathname === "/api/sessions") return { json: { sessions: [session] } };
  if (pathname === "/api/sessions/room") {
    return { json: { session, active_branch_id: "branch", messages, branches: [] } };
  }
}

test("a delayed plugin refresh cannot reopen the workspace after device revocation", async t => {
  const observation = Promise.withResolvers();
  const started = Promise.withResolvers();
  let reads = 0;
  let stops = 0;
  const page = await openApp(t, {
    init: () => {
      window.EventSource = class {
        constructor() { window.emit = packet => this.onmessage?.({ data: JSON.stringify(packet) }); }
        close() {}
      };
      window.stops = 0;
      window.addEventListener("tavern:companion-stop", () => window.stops++);
    },
    api({ pathname }) {
      if (pathname === "/api/remote/session") return { json: { remote: true, authenticated: true, permission: "full_control" } };
      if (pathname === "/api/characters/active" && ++reads > 1) {
        started.resolve();
        return observation.promise;
      }
      return chatResponse(pathname);
    },
  });
  await page.locator("#chat-composer-input").fill("待发送");
  await page.evaluate(() => window.emit({ type: "plugins_changed", active_character_id: "other" }));
  await started.promise;
  const response = page.waitForResponse(r => r.url().endsWith("/api/characters/active"));
  try {
    await page.evaluate(() => window.emit({ type: "access_revoked" }));
    await page.locator(".remote-lock-dialog[open]").waitFor();
    stops = await page.evaluate(() => window.stops);
    assert.ok(stops > 0);
  } finally {
    observation.resolve({ json: { id: "other", display_name: "新角色", app_title: "新工作区" } });
  }
  await (await response).finished();
  await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
  assert.equal(await page.evaluate(() => window.stops), stops);
  assert.equal(await page.title(), "YTavern");
  assert.equal(await page.locator("#chat-composer-input").count(), 0);
  assert.equal(reads, 2);
});

test("recording, transcription and live-call waiting reach the mounted stage, then clear on hangup", async t => {
  const pressed = Promise.withResolvers();
  const live = Promise.withResolvers();
  let uploads = 0;
  t.after(() => { for (const job of [pressed, live]) job.resolve({ json: { text: "" } }); });
  const page = await openApp(t, {
    init: () => {
      window.WebSocket = class {
        static OPEN = 1;
        readyState = 1;
        constructor(url) {
          this.control = new URL(url).pathname === "/api/stage/ws";
          queueMicrotask(() => this.onopen?.());
        }
        send(message) {
          if (!this.control) return;
          const packet = JSON.parse(message);
          if (packet.type === "presence") window.stagePhase = packet.listening_state;
        }
        close() { this.readyState = 3; this.onclose?.(); }
      };
      navigator.mediaDevices.getUserMedia = async () => ({ getTracks: () => [], getAudioTracks: () => [] });
      window.MediaRecorder = class {
        static isTypeSupported() { return true; }
        start() { this.state = "recording"; }
        stop() {
          this.state = "inactive";
          this.ondataavailable?.({ data: new Blob([new Uint8Array(512)]) });
          this.onstop?.();
        }
      };
      window.AudioContext = class {
        sampleRate = 16000;
        audioWorklet = { addModule: async () => {} };
        async resume() {}
        async close() {}
        createMediaStreamSource() { return { connect: target => target }; }
      };
      window.AudioWorkletNode = class {
        constructor() { window.port = this.port = { close() {} }; }
        connect() {}
        disconnect() {}
      };
      window.feed = voiced => {
        const data = Float32Array.from({ length: 320 }, (_, i) => voiced ? .15 * Math.sin(i * Math.PI / 40) : 0);
        for (let i = 0; i < 55; i++) window.port.onmessage({ data });
      };
    },
    api({ pathname }) {
      if (pathname === "/api/health") return { json: { asr_ready: true, tts_ready: false } };
      if (pathname === "/api/config") return { json: { voice_settings: { asr_enabled: true },
        theme_settings: { bg_mode: "studio", avatar_adapter_id: "unity_stage" } } };
      if (pathname === "/api/avatars") return { json: { adapters: [], manifests: [
        { id: "model", name: "模型", adapter_id: "unity_stage", available: true },
      ] } };
      if (pathname === "/api/voice/asr") return ++uploads === 1 ? pressed.promise : live.promise;
      if (pathname === "/api/chat/send") return { json: { turn_id: 4 } };
      return chatResponse(pathname);
    },
  });
  const phase = value => page.waitForFunction(expected => window.stagePhase === expected, value);
  await phase("idle");
  await page.locator(".mic-hold-btn").hover();
  await page.mouse.down();
  await phase("listening");
  await page.waitForTimeout(230);
  await page.mouse.up();
  await phase("transcribing");
  pressed.resolve({ json: { text: "留作草稿" } });
  await phase("idle");
  await page.getByRole("button", { name: "通话", exact: true }).click();
  const toggle = page.getByLabel("自由语音通话", { exact: true });
  await toggle.check();
  await page.waitForFunction(() => window.port?.onmessage);
  await page.evaluate(() => window.feed(true));
  await phase("listening");
  await page.evaluate(() => window.feed(false));
  await phase("transcribing");
  live.resolve({ json: { text: "听到了吗" } });
  await phase("waiting_first_audio");
  await toggle.uncheck();
  await phase("idle");
  assert.equal(await page.locator("#chat-composer-input").inputValue(), "留作草稿");
});

test("short memory shortcut can return to the original message after saving", async t => {
  const item = { kind: "live", id: "tea", text: "我喜欢茶", version: "v1", state: "current", status: "active",
    scope: "user", source: "manual", actions: [], updated_at: "" };
  const message = { id: "question", session_id: session.id, branch_id: "branch", role: "user", seq: 1,
    active_swipe_index: 0, swipes: [{ id: "swipe", swipe_index: 0, display_text: item.text, segments: [] }] };
  const page = await openApp(t, { api({ pathname }) {
    if (pathname === "/api/config") return { json: { active_character_id: "sample", memory_settings: { engine_version: "v2" },
      theme_settings: {}, voice_settings: {} } };
    if (pathname.endsWith("/library/change")) return { json: { item, related: [], message: "已保存", revision: "r1" } };
    if (pathname.endsWith("/library/detail")) return { json: { item, history: [], related: [], evidence: [], revision: "r1" } };
    if (pathname.startsWith("/api/memory/v2/")) return { json: {
      library_version: 1, character_id: "sample", primary_session_id: session.id, primary_branch_id: "branch",
      primary_memory_enabled: true, items: [item], slots: [], counts: { all: 1 }, total: 1, revision: "r1",
    } };
    return chatResponse(pathname, [message]);
  } });
  const button = name => page.getByRole("button", { name, exact: true });
  await page.locator(".role-user .message-more").click();
  await button("记住这件事").click();
  assert.equal(await page.locator(".ml-editor textarea").first().inputValue(), item.text);
  await button("保存记忆").click();
  await button("返回原对话").click();
  await page.waitForFunction(() => document.activeElement?.closest("[data-message-id]")?.dataset.messageId === "question");
  assert.equal(await page.locator("dialog.apple-settings-dialog[open]").count(), 0);
});
