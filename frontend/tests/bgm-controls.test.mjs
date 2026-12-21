import assert from "node:assert/strict";
import test from "node:test";
import { openApp } from "./support/browser.mjs";

const tracks = [
  {id: "cafe", title: "午后咖啡厅", mood_tag: "放松"},
  {id: "walk", title: "去散步", mood_tag: "轻快"},
];

test("mini-window player filters tracks by mood and restores keyboard focus", async t => {
  const page = await openApp(t, {
    viewport: {width: 380, height: 540}, desktop: true,
    init: () => { window.pywebview = {api: {get_window_state: async () => ({mode: "mini", always_on_top: false})}}; },
    api(url) { if (url.pathname === "/api/bgm") return {json: {tracks}}; },
  });
  const toggle = page.getByRole("button", {name: "音乐与点歌", exact: true});
  await toggle.focus();
  await page.keyboard.press("Enter");
  const player = page.getByRole("dialog", {name: "音乐与点歌"});
  await player.getByLabel("按心情筛选").selectOption("轻快");
  assert.equal(await player.getByRole("button", {name: "午后咖啡厅", exact: true}).count(), 0);
  assert.equal(await player.getByRole("button", {name: "去散步", exact: true}).count(), 1);
  const rect = await player.boundingBox();
  assert.ok(rect.x >= 0 && rect.x + rect.width <= 380 && rect.y + rect.height <= 540);
  await page.keyboard.press("Escape");
  await player.waitFor({state: "hidden"});
  assert.equal(await toggle.evaluate(el => el === document.activeElement), true);
});

test("the playlist manager edits titles and moods, changes order and confirms removal", async t => {
  const playlist = tracks.map(t => ({...t}));
  const page = await openApp(t, {api(url, req) {
    if (url.pathname === "/api/bgm") return {json: {tracks: playlist}};
    if (url.pathname === "/api/bgm/cafe") {
      const i = playlist.findIndex(row => row.id === "cafe");
      if (req.method() === "DELETE") return {json: {ok: !!playlist.splice(i, 1).length}};
      const {position, ...patch} = req.postDataJSON();
      const row = Object.assign(playlist[i], patch);
      if (position !== undefined) playlist.splice(position, 0, ...playlist.splice(i, 1));
      return {json: row};
    }
  }});
  await page.getByRole("button", {name: "音乐与点歌", exact: true}).click();
  await page.getByRole("button", {name: "管理歌单"}).click();
  const library = page.getByRole("region", {name: "背景音乐"});
  const cafe = library.locator('[data-track-id="cafe"]');
  await cafe.getByRole("button", {name: "编辑", exact: true}).click();
  await cafe.getByLabel("曲名").fill("夜晚的咖啡厅");
  await cafe.getByLabel("心情标签").fill("安静");
  await cafe.getByRole("button", {name: "保存", exact: true}).click();
  await cafe.getByText("夜晚的咖啡厅", {exact: true}).waitFor();
  assert.equal(playlist[0].mood_tag, "安静");
  await cafe.getByRole("button", {name: "下移", exact: true}).click();
  await t.waitFor(async () => assert.equal(await library.locator("[data-track-id]").first().getAttribute("data-track-id"), "walk"));
  await cafe.getByRole("button", {name: "删除", exact: true}).click();
  assert.equal(playlist.length, 2);
  await cafe.getByRole("button", {name: "确认删除", exact: true}).click();
  await cafe.waitFor({state: "detached"});
  assert.equal(playlist.length, 1);
});

test("importing a batch keeps good files and saves playback preferences", async t => {
  const playlist = [];
  const settings = {enabled: false, last_track_id: "", loop_mode: "list", remember_last: false, volume: .35, duck_ratio: .25};
  const page = await openApp(t, {api(url, req) {
    if (url.pathname === "/api/config") {
      if (req.method() === "PATCH") Object.assign(settings, req.postDataJSON().bgm_settings);
      return {json: {bgm_settings: settings, theme_settings: {}, voice_settings: {}}};
    }
    if (url.pathname === "/api/bgm") return {json: {tracks: playlist}};
    if (url.pathname === "/api/bgm/upload") {
      assert.match(req.headers()["content-type"], /multipart\/form-data/);
      playlist.push(tracks[0]);
      return {json: tracks[0]};
    }
  }});
  const toggle = page.getByRole("button", {name: "音乐与点歌", exact: true});
  await toggle.click();
  await page.getByRole("button", {name: "管理歌单"}).click();
  const library = page.getByRole("region", {name: "背景音乐"});
  await library.getByLabel("导入音乐文件").setInputFiles([
    {name: "午后咖啡厅.wav", mimeType: "audio/wav", buffer: Buffer.from("test audio")},
    {name: "notes.txt", mimeType: "text/plain", buffer: Buffer.from("notes")},
  ]);
  await library.getByText("午后咖啡厅", {exact: true}).waitFor();
  assert.match(await library.getByRole("alert").textContent(), /notes\.txt/);
  await library.getByLabel("启动时记住上次曲目和播放状态").check();
  const duck = library.getByLabel("角色说话时保留的音乐音量", {exact: true});
  await duck.focus();
  await duck.press("ArrowRight");
  await t.waitFor(() => assert.equal(settings.duck_ratio, .26));
  assert.equal(settings.remember_last, true);
  await page.keyboard.press("Escape");
  await toggle.click();
  const player = page.getByRole("dialog", {name: "音乐与点歌"});
  await player.getByRole("button", {name: "单曲循环"}).click();
  const volume = player.getByLabel("音乐音量", {exact: true});
  await volume.press("ArrowLeft");
  await t.waitFor(() => assert.equal(settings.volume, .34));
  assert.equal(settings.loop_mode, "single");
});

test("dragging a volume slider previews every step but writes only at native change", async t => {
  const writes = [];
  const page = await openApp(t, {api(url, req) {
    if (url.pathname === "/api/config" && req.method() === "PATCH") {
      writes.push(req.postDataJSON().bgm_settings.volume);
      return {json: req.postDataJSON()};
    }
    if (url.pathname === "/api/bgm") return {json: {tracks}};
  }});
  await page.getByRole("button", {name: "音乐与点歌", exact: true}).click();
  const slider = page.getByRole("slider", {name: "音乐音量"});
  await slider.evaluate(el => {
    for (let i = 10; i <= 60; i += 5) {
      el.value = String(i / 100);
      el.dispatchEvent(new Event("input", {bubbles:true}));
    }
  });
  await page.getByText("60%", {exact:true}).waitFor();
  await slider.dispatchEvent("change");
  await t.waitFor(() => assert.deepEqual(writes, [.6]));
});

test("failed settings saves restore slider values and failed list refresh preserves import errors", async t => {
  let libraryOffline = false;
  const page = await openApp(t, {api(url, req) {
    if (url.pathname === "/api/config" && req.method() === "PATCH") return {status: 503, json: {}};
    if (url.pathname === "/api/bgm") return libraryOffline ? {status: 503, json: {}} : {json: {tracks}};
  }});
  await page.getByRole("button", {name: "音乐与点歌", exact: true}).click();
  const player = page.getByRole("dialog", {name: "音乐与点歌"});
  const volume = player.getByRole("slider", {name: "音乐音量"});
  await volume.press("ArrowLeft");
  await player.getByRole("alert").waitFor();
  assert.equal(await volume.inputValue(), "0.35");
  await player.getByRole("button", {name: "管理歌单"}).click();
  const library = page.getByRole("region", {name: "背景音乐"});
  const duck = library.getByRole("slider", {name: "角色说话时保留的音乐音量"});
  await duck.press("ArrowLeft");
  await library.getByRole("alert").waitFor();
  assert.equal(await duck.inputValue(), "0.25");
  libraryOffline = true;
  await library.getByLabel("导入音乐文件").setInputFiles({name: "notes.txt", mimeType: "text/plain", buffer: Buffer.from("notes")});
  await library.getByRole("button", {name: "重新读取"}).waitFor();
  assert.match(await library.innerText(), /notes\.txt/);
});

test("deleting the playing track stops it even if the playlist reload fails", async t => {
  // Thirty seconds of silent mono PCM keep the real media element playing throughout deletion.
  const pcmBytes = 30 * 8000 * 2;
  const wav = Buffer.alloc(44 + pcmBytes);
  wav.write("RIFF");
  wav.writeUInt32LE(36 + pcmBytes, 4);
  wav.write("WAVEfmt ", 8);
  wav.writeUInt32LE(16, 16);
  wav.writeUInt16LE(1, 20);
  wav.writeUInt16LE(1, 22);
  wav.writeUInt32LE(8000, 24);
  wav.writeUInt32LE(16000, 28);
  wav.writeUInt16LE(2, 32);
  wav.writeUInt16LE(16, 34);
  wav.write("data", 36);
  wav.writeUInt32LE(pcmBytes, 40);
  let deleted = false;
  const page = await openApp(t, {api(url, req) {
    if (url.pathname === "/api/bgm/cafe/audio") return {body: wav, contentType: "audio/wav"};
    if (url.pathname === "/api/bgm/cafe" && req.method() === "DELETE") {
      deleted = true;
      return {json: {ok: true}};
    }
    if (url.pathname === "/api/bgm") return deleted ? {status: 503, json: {}} : {json: {tracks}};
  }});
  const toggle = page.getByRole("button", {name: "音乐与点歌", exact: true});
  await toggle.click();
  await page.getByRole("button", {name: "播放", exact: true}).click();
  await page.getByText("正在播放", {exact: true}).waitFor();
  await page.getByRole("button", {name: "管理歌单"}).click();
  const library = page.getByRole("region", {name: "背景音乐"});
  const cafe = library.locator('[data-track-id="cafe"]');
  await cafe.getByRole("button", {name: "删除", exact: true}).click();
  await cafe.getByRole("button", {name: "确认删除", exact: true}).click();
  await library.getByRole("button", {name: "重新读取"}).waitFor();
  assert.equal(await cafe.count(), 0);
  await page.keyboard.press("Escape");
  await toggle.click();
  await page.getByRole("button", {name: "播放", exact: true}).waitFor();
  assert.equal(await toggle.getAttribute("data-playing"), "false");
});
