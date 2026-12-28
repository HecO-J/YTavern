import assert from "node:assert/strict";
import test from "node:test";
import {build} from "esbuild";
import {openApp, selectSettingsTab} from "./support/browser.mjs";

const bundle = await build({
  stdin: {resolveDir: import.meta.dirname, contents: `
    export * from "../src/components/settings/settingsNavigation";
    export {leaveDecision} from "../src/components/settings/useSettingsLeaveGuard";
    export {filterSongs, toggleSong, visibleSelection} from "../src/components/settings/useSongSelection";
    export {createSongPoller} from "../src/components/settings/useSongJobs";
  `},
  format: "esm", bundle: true, write: false, jsx: "automatic", jsxImportSource: "preact",
});
const {
  categoryFor, navigationDirection, settingsGroups, settingsAccess, findSettings, leaveDecision,
  filterSongs, toggleSong, visibleSelection, createSongPoller,
} = await import("data:text/javascript;base64," + Buffer.from(bundle.outputFiles[0].contents).toString("base64"));

const local = {configured: true, isRemote: false, hasCompanion: true};
const categories = options => settingsGroups({...local, ...options}).flatMap(group => group.items);

test("navigation keeps grouped order, sibling direction and diagnostics during startup", () => {
  const groups = settingsGroups(local);
  assert.deepEqual(groups.map(group => group.group), ["常用", "设定", "聊天", "系统"]);
  assert.equal(categories().length, 17);
  assert.equal(categoryFor("songs"), "music_library");
  assert.equal(navigationDirection("bgm", "songs"), "right");
  assert.equal(navigationDirection("stage", "avatar"), "left");
  assert.equal(navigationDirection("model", "memory"), "down");
  assert.equal(navigationDirection("voice", "model"), "up");
  assert.deepEqual(categories({configured: false}).map(c => c.label), ["日志与诊断"]);
});

test("finder ranks direct matches and searches aliases and guide text only on available pages", () => {
  const search = (query, options = {}) => findSettings(categories(options), query, !!options.isRemote, options.memoryEngine);
  assert.deepEqual(search("音乐库").filter(r => r.direct).map(r => r.id), ["bgm", "songs"]);
  assert.equal(search("记忆")[0].id, "memory");
  assert.equal(search("角色卡")[0].id, "card");
  assert.ok(search("LiVe 2D").some(r => r.id === "avatar"));
  assert.ok(search("去混响").some(r => r.id === "songs"));
  assert.equal(search("屏幕视觉", {isRemote: true}).length, 0);
  assert.ok(!search("", {memoryEngine: "legacy"}).some(r => r.id === "context"));
  assert.ok(!search("", {hasCompanion: false}).some(r => ["call", "vision"].includes(r.id)));
  assert.equal(search("语音通话", {isRemote: true})[0].cat.label, "语音通话");
});

test("chat-only sessions lock providers and editing while keeping asset summaries visible", () => {
  const session = {remote: true, permission: "chat_only"};
  for (const id of ["preset", "persona", "world_info"]) {
    assert.equal(settingsAccess(session, id).readOnlyAsset, true);
    assert.equal(settingsAccess({...session, permission: "full_control"}, id).readOnlyAsset, false);
  }
  for (const id of ["model", "plugins", "diagnostics", "card"]) {
    assert.equal(settingsAccess(session, id).isChatOnlyRemote, true);
    assert.equal(settingsAccess({...session, remote: false}, id).isChatOnlyRemote, false);
  }
});

test("leave decisions protect model credentials first and keep card drafts on tab changes", () => {
  const clean = {modelEdit: "clean", switching: false, dirtyCard: false, cardBusy: false};
  for (const intent of ["navigate", "close", "finish"]) {
    assert.equal(leaveDecision(intent, clean), "proceed");
    assert.equal(leaveDecision(intent, {...clean, switching: true}), "block");
    assert.equal(leaveDecision(intent, {...clean, modelEdit: "saving"}), "block");
  }
  const card = {...clean, dirtyCard: true};
  assert.equal(leaveDecision("navigate", card), "proceed");
  assert.equal(leaveDecision("close", card), "confirmCard");
  assert.equal(leaveDecision("finish", card), "save");
  assert.equal(leaveDecision("close", {...card, cardBusy: true}), "block");
  const both = {...card, modelEdit: "dirty"};
  assert.equal(leaveDecision("navigate", both), "confirmModel");
  assert.equal(leaveDecision("close", both), "confirmModel");
  assert.equal(leaveDecision("finish", both), "save");
});

async function dirtyCardPage(t, save) {
  const provider = {id:"cloud", name:"云端", base_url:"https://example.test", requires_key:true,
    protocol:"openai_compat", enabled:true, models:[{id:"chat", name:"对话", enabled:true}]};
  const config = {theme_settings:{avatar_adapter_id:"portrait_2d", bg_mode:"plain"}, voice_settings:{},
    active_provider_id:"cloud", active_model_id:"chat", providers:[provider]};
  const page = await openApp(t, {api(url, req) {
    if (url.pathname === "/api/config") return {json:config};
    if (url.pathname === "/api/providers") {
      if (req.method() === "POST") provider.has_api_key = true;
      return {json:{providers:[provider]}};
    }
    if (url.pathname === "/api/character") {
      if (req.method() === "PUT") return save(req.postDataJSON());
      return {json:{data:{name:"星", nickname:"甲"}, _meta:{revision:"one"}}};
    }
  }});
  await page.getByRole("button", {name:"设置", exact:true}).click();
  await selectSettingsTab(page, "card");
  await page.getByLabel("昵称", {exact:true}).fill("乙");
  return page;
}

test("saving the model hands off to an enabled card confirmation that Escape dismisses", async t => {
  const page = await dirtyCardPage(t, card => ({json:card}));
  await selectSettingsTab(page, "model");
  await page.locator('.provider-fields input[type="password"]').fill(crypto.randomUUID());
  await page.keyboard.press("Escape");
  const dialog = page.locator("dialog.unsaved-changes");
  await dialog.getByRole("button", {name:"保存并继续"}).click();
  await dialog.getByText(/角色档案尚未保存/).waitFor();
  assert.equal(await dialog.locator("button:enabled").count(), 3);
  await page.keyboard.press("Escape");
  await dialog.waitFor({state:"hidden"});
  await selectSettingsTab(page, "card");
  assert.equal(await page.getByLabel("昵称", {exact:true}).inputValue(), "乙");
});

async function navigateDuringFinish(t) {
  const started = Promise.withResolvers(), release = Promise.withResolvers();
  const page = await dirtyCardPage(t, async card => {
    started.resolve();
    await release.promise;
    return {json:card};
  });
  await page.getByRole("button", {name:"保存并完成"}).click();
  await started.promise;
  await selectSettingsTab(page, "model");
  const field = page.locator('.provider-fields input[type="password"]');
  await field.waitFor();
  return {page, field, release};
}

test("changing tabs alone cancels the pending finish even when the new tab stays clean", async t => {
  const {page, field, release} = await navigateDuringFinish(t);
  release.resolve();
  await page.getByRole("button", {name:"完成", exact:true}).waitFor({timeout:3000});
  assert.ok(await field.isVisible());
});

test("navigating during finish preserves credentials entered during the card write", async t => {
  const {page, field, release} = await navigateDuringFinish(t);
  const key = crypto.randomUUID();
  await field.fill(key);
  release.resolve();
  await page.getByRole("button", {name:"保存并完成"}).waitFor({timeout:3000});
  assert.equal(await field.inputValue(), key);
});

test("search and batch selection retain check order but exclude hidden and removed songs", () => {
  const rows = [
    {id: "a", title: "A", kind: "song", aliases: ["Wind"], plain_draft: true},
    {id: "b", title: "B", kind: "hum_clip", aliases: [], vocal_status: "error"},
    {id: "c", title: "C", kind: "song", aliases: [], vocal_audio: "vocals.wav", lrc_file: "c.lrc"},
  ];
  const filter = (mode, query = "") => filterSongs(rows, query, mode, new Set(["c"]));
  assert.deepEqual(filter("unseparated", " WIND "), [rows[0]]);
  assert.deepEqual(filter("no_lrc"), [rows[1]]);
  assert.deepEqual(filter("error"), [rows[1]]);
  assert.deepEqual(filter("in_bgm"), [rows[2]]);
  const ids = toggleSong(["b", "removed"], "a");
  assert.deepEqual(toggleSong(ids, "b"), ["removed", "a"]);
  const selected = visibleSelection(filter("no_lrc"), ids, ["a", "b"]);
  assert.deepEqual(selected.validChecked, ["b"]);
  assert.equal(selected.allSelected, true);
  assert.deepEqual([...selected.expanded], ["b"]);
  assert.deepEqual(visibleSelection(rows, ids, []).validChecked, ["b", "a"]);
  assert.equal(visibleSelection([], ids, []).allSelected, false);
});

const idle = {active_song_id: "", queue: [], installation: {state: "ready"}};

function polling(t) {
  t.mock.timers.enable({apis: ["setTimeout"]});
  return mountPoller(t, t.name);
}

function mountPoller(t, character) {
  const reads = [], states = [], statuses = [];
  const complete = t.mock.fn();
  const poller = createSongPoller({
    character,
    current: () => true,
    read(signal) {
      const deferred = Promise.withResolvers();
      reads.push({...deferred, signal});
      return deferred.promise;
    },
    onStatus: value => statuses.push(value),
    onRead: value => states.push(value),
    onComplete: complete,
  });
  t.after(() => poller.stop());
  poller.restart();
  return {...poller, reads, states, statuses, complete, tick: ms => t.mock.timers.tick(ms)};
}

test("remount refreshes jobs finished while away once and only for their character", async t => {
  t.mock.timers.enable({apis: ["setTimeout"]});
  const first = mountPoller(t, "first");
  first.reads[0].resolve({...idle, active_song_id:"song"});
  await Promise.resolve();
  first.stop();
  for (const [character, expected] of [["other", 0], ["first", 1], ["first", 0]]) {
    const next = mountPoller(t, character);
    next.reads[0].resolve(idle);
    await Promise.resolve();
    assert.equal(next.complete.mock.callCount(), expected);
    next.stop();
  }
});

test("queue, active jobs and both installers poll serially and refresh once on idle", async t => {
  const p = polling(t);
  for (const step of [{queue: ["a"]}, {active_song_id: "a"}, {installation: {state: "running"}},
    {lyrics_installation: {state: "running"}}]) {
    const count = p.reads.length;
    p.reads.at(-1).resolve({...idle, ...step});
    await Promise.resolve();
    p.tick(1299);
    assert.equal(p.reads.length, count);
    p.tick(1);
    assert.equal(p.reads.length, count + 1);
    assert.equal(p.complete.mock.callCount(), 0);
  }
  p.reads.at(-1).resolve(idle);
  await Promise.resolve();
  p.tick(4000);
  assert.equal(p.reads.length, 5);
  assert.equal(p.complete.mock.callCount(), 1);
  assert.ok(!p.states.includes("slow"));
});

test("aborting or replacing a read suppresses stale responses and preserves the new slow timer", async t => {
  const p = polling(t);
  p.restart(true);
  assert.ok(p.reads[0].signal.aborted);
  p.reads[0].resolve(idle);
  await Promise.resolve();
  p.tick(200);
  assert.equal(p.states.at(-1), "slow");
  assert.deepEqual(p.statuses, []);
  p.stop();
  p.reads[1].reject(new Error("late failure"));
  await Promise.resolve();
  p.tick(5000);
  assert.ok(p.reads[1].signal.aborted);
  assert.deepEqual(p.states, ["pending", "pending", "slow"]);
  assert.equal(p.reads.length, 2);
  assert.equal(p.complete.mock.callCount(), 0);
});

test("failed reads retain completion across retry and local_required is a successful status", async t => {
  const p = polling(t);
  p.reads[0].resolve({...idle, queue: ["a"]});
  await Promise.resolve();
  p.tick(1300);
  p.reads[1].reject(new TypeError("offline"));
  await Promise.resolve();
  assert.equal(p.states.at(-1), "error");
  assert.equal(p.statuses.at(-1), null);
  p.tick(5000);
  assert.equal(p.reads.length, 2);
  p.restart();
  const remote = {...idle, installation: {state: "local_required"}};
  p.reads[2].resolve(remote);
  await Promise.resolve();
  assert.equal(p.states.at(-1), "ready");
  assert.equal(p.statuses.at(-1), remote);
  assert.equal(p.complete.mock.callCount(), 1);
});

test("a job finishing before its first poll still refreshes, and stopping clears scheduled reads", async t => {
  const p = polling(t);
  p.reads[0].resolve(idle);
  await Promise.resolve();
  assert.equal(p.complete.mock.callCount(), 0);
  p.restart(true);
  p.reads[1].resolve(idle);
  await Promise.resolve();
  assert.equal(p.complete.mock.callCount(), 1);
  p.restart();
  p.reads[2].resolve({...idle, active_song_id: "b"});
  await Promise.resolve();
  p.stop();
  p.tick(5000);
  assert.equal(p.reads.length, 3);
});

test("filtered batch jobs preserve manual tracks, distinguish both cancellation targets and refresh results", async t => {
  const songs = ["甲", "乙"].map(id => ({id, title: id, aliases: [], kind: "song", character_id: "sample"}));
  const requests = [];
  let status = {...idle, runtime_installed: true, lyrics_installed: true, dereverb_installed: true};
  const page = await openApp(t, {api(url, req) {
    if (url.pathname === "/api/songs") return {json: {songs}};
    if (url.pathname === "/api/songs/separation_status") return {json: status};
    if (url.pathname === "/api/songs/batch") {
      requests.push(req.postDataJSON());
      status = {...status, active_song_id: "乙"};
      return {json: {queued: 1}};
    }
    if (url.pathname === "/api/songs/queue/cancel") {
      requests.push(req.postDataJSON());
      status = {...status, active_song_id: ""};
      songs[1].title += "新";
      return {json: status};
    }
  }});
  await page.getByRole("button", {name: "设置", exact: true}).click();
  await selectSettingsTab(page, "songs");
  const book = page.getByRole("region", {name: "演唱曲库"});
  await book.getByLabel("全选曲目").check();
  await book.getByRole("searchbox").fill("乙");
  await book.getByLabel("覆盖已有").check();
  for (const [job, cancel] of [["一键全流程", "取消当前"], ["批量去混响", "清空队列"]]) {
    await book.getByRole("button", {name: job}).click();
    await book.getByRole("button", {name: cancel}).click();
    await book.getByRole("progressbar").waitFor({state: "hidden"});
  }
  await book.getByRole("button", {name: "展开 乙新新"}).waitFor();
  const common = {song_ids: ["乙"], prefer_cpu: false, pause_tts_for_gpu: true, overwrite: true};
  assert.deepEqual(requests, [
    {...common, action: "pipeline", protect_manual: true}, {song_id: "乙"},
    {...common, action: "dereverb"}, {},
  ]);
});

test("starting chat with a newly imported character closes settings and focuses the new composer", async t => {
  const first = {id: "sample", display_name: "原角色", app_title: "测试酒馆"};
  const created = {id: "created", display_name: "新角色", app_title: "测试酒馆"};
  let active = first;
  const packs = [first];
  const page = await openApp(t, {api(url, req) {
    if (url.pathname === "/api/characters") return {json: {characters: packs}};
    if (url.pathname === "/api/characters/import") {
      packs.push(created);
      return {json: created};
    }
    if (url.pathname === "/api/characters/active") {
      if (req.method() === "POST") {
        assert.equal(req.postDataJSON().character_id, created.id);
        active = created;
        return {json: {ok: true, character: created, health: {tts_ready: false, is_ascii_path: true}}};
      }
      return {json: active};
    }
    if (url.pathname === "/api/character") return {json: {data: {name: active.display_name}, _meta: {}}};
    const session = {id: "chat-" + active.id, character_id: active.id, title: "对话", active_branch_id: "main"};
    if (url.pathname === "/api/sessions") return {json: {sessions: [session]}};
    if (url.pathname === "/api/sessions/" + session.id) return {json: {session, messages: [], branches: [], active_branch_id: "main"}};
  }});
  await page.getByRole("button", {name: "设置", exact: true}).click();
  await selectSettingsTab(page, "card");
  await page.locator('input[type=file][accept=".json,.png"]').setInputFiles({
    name: "new.json", mimeType: "application/json", buffer: Buffer.from('{"data":{"name":"新角色"}}'),
  });
  // A synthetic cancel would mask a missing onStartChat callback.
  await page.evaluate(() => document.addEventListener("cancel", event => {
    if (event.target.matches("dialog.apple-settings-dialog")) event.stopImmediatePropagation();
  }, true));
  await page.getByRole("button", {name: "立即切换并开始聊天"}).click();
  await page.getByRole("dialog", {name: "设置", exact: true}).waitFor({state: "hidden"});
  await page.locator("#chat-composer-input:focus").waitFor();
  assert.equal(active.id, created.id);
});
