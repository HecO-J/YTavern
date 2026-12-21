import assert from "node:assert/strict";
import test from "node:test";
import { openApp } from "./support/browser.mjs";

function pcm(seconds) {
  const samples = seconds * 8000;
  const b = Buffer.alloc(44 + samples * 2);
  b.write("RIFF"); b.writeUInt32LE(b.length - 8, 4); b.write("WAVEfmt ", 8);
  b.writeUInt32LE(16, 16); b.writeUInt16LE(1, 20); b.writeUInt16LE(1, 22);
  b.writeUInt32LE(8000, 24); b.writeUInt32LE(16000, 28); b.writeUInt16LE(2, 32);
  b.writeUInt16LE(16, 34); b.write("data", 36); b.writeUInt32LE(samples * 2, 40);
  return b;
}

test("singing player supports 6-anchor drag snapping, top_center capsule expand, Escape cancel, and Galgame auto-top-dock", async t => {
  const session = {id: "chat", active_branch_id: "main", character_id: "sample", title: "听歌"};
  const song = {
    id: "s1", character_id: "sample", title: "月下清歌", aliases: [], kind: "song",
    full_audio: "full.wav", vocal_audio: "vocal.wav", duration_s: 12,
    highlight_start_s: 0, highlight_end_s: 12, allow_spontaneous: true,
    lrc_file: "lyrics.lrc", vocal_status: "ready",
  };
  const cfg = {
    active_character_id: "sample",
    theme_settings: {
      appearance: "light",
      ui_style: "classic",
      chat_layout_mode: "bubble",
      singing_bar_anchor: "composer",
    },
    voice_settings: {},
  };
  const page = await openApp(t, {
    viewport: {width: 1280, height: 800},
    init: () => {
      const BrowserAudioContext = window.AudioContext;
      window.AudioContext = class extends BrowserAudioContext {
        constructor(options) { super({...options, sinkId: {type: "none"}}); }
      };
    },
    api(url, req) {
      const p = url.pathname;
      if (p === "/api/config") {
        if (req.method() === "PATCH") Object.assign(cfg.theme_settings, req.postDataJSON().theme_settings);
        return {json: cfg};
      }
      if (p === "/api/sessions") return {json: {sessions: [session]}};
      if (p === "/api/sessions/chat") return {json: {session, messages: [], branches: [], active_branch_id: "main"}};
      if (p === "/api/songs") return {json: {songs: [song]}};
      if (p === "/api/songs/separation_status") return {json: {runtime_installed: true, active_song_id: "", queue: [], progress: 0, error: ""}};
      if (p.endsWith("/cue")) {
        const body = req.postDataJSON();
        return {json: {...body, song_id: "s1", cue_id: "manual", turn_id: 1, intro_seg_indices: [],
          start_s: 0, end_s: 12, has_lrc: true, title: song.title,
          vocal_clip_key: "song:sample:s1:vocal", audio_url: "/api/songs/s1/audio/full?character_id=sample"}};
      }
      if (p.endsWith("/audio/full")) return {body: pcm(12), contentType: "audio/wav"};
      if (p.endsWith("/lyrics")) return {json: {lyrics: [{time_s: 0.1, text: "清风拂过窗檐"}, {time_s: 5, text: "星影落入长川"}]}};
      if (p.endsWith("/event")) return {json: {ok: true, outro: false}};
    },
  });

  await page.getByRole("button", {name: "音乐与点歌", exact: true}).click();
  await page.getByRole("button", {name: "点歌", exact: true}).click();
  await page.getByRole("button", {name: "开始演唱", exact: true}).click();

  const bar = page.getByRole("region", {name: "正在演唱"});
  await bar.getByText("清风拂过窗檐").waitFor();
  assert.equal(await bar.getAttribute("data-anchor"), "composer");

  // Drag from composer to top_center (below TopBar)
  const startBox = await bar.boundingBox();
  await page.mouse.move(startBox.x + 80, startBox.y + 18);
  await page.mouse.down();
  await page.mouse.move(640, 110, {steps: 8});
  await page.locator(".singing-snap-overlay").waitFor();
  await page.mouse.up();

  await t.waitFor(async () => assert.equal(await bar.getAttribute("data-anchor"), "top_center"));
  assert.equal(cfg.theme_settings.singing_bar_anchor, "top_center");

  // Verify top_center docks cleanly BELOW .top-bar without collision
  const topBarBox = await page.locator(".top-bar").boundingBox();
  const capsuleBox = await bar.boundingBox();
  assert.ok(capsuleBox.y >= topBarBox.y + topBarBox.height, "top_center capsule must dock below TopBar");

  // Clicking capsule expand button reveals full lyrics & collapses cleanly
  await bar.getByRole("button", {name: "展开歌词"}).click();
  await bar.getByText("星影落入长川").waitFor();
  await bar.getByRole("button", {name: "收起歌词"}).click();

  // Dragging to top_right and pressing Escape cancels cleanly without changing anchor
  const capBox2 = await bar.boundingBox();
  await page.mouse.move(capBox2.x + 60, capBox2.y + 18);
  await page.mouse.down();
  await page.mouse.move(1160, 120, {steps: 6});
  await page.locator(".singing-snap-overlay").waitFor();
  await page.keyboard.press("Escape");
  await page.locator(".singing-snap-overlay").waitFor({state: "hidden"});
  await page.mouse.up();
  assert.equal(await bar.getAttribute("data-anchor"), "top_center");
  assert.equal(cfg.theme_settings.singing_bar_anchor, "top_center");

  // Drag to bottom_right and verify bounds + no ghost grid row
  const capBox3 = await bar.boundingBox();
  await page.mouse.move(capBox3.x + 60, capBox3.y + 18);
  await page.mouse.down();
  await page.mouse.move(1150, 720, {steps: 8});
  await page.mouse.up();
  await t.waitFor(async () => assert.equal(await bar.getAttribute("data-anchor"), "bottom_right"));
  const brBox = await bar.boundingBox();
  assert.ok(brBox.x >= 0 && brBox.x + brBox.width <= 1280 && brBox.y + brBox.height <= 800);

  // Drag back to composer, then switch to Galgame -> auto-docks to top_center without overwriting saved anchor
  await page.mouse.move(brBox.x + 60, brBox.y + 18);
  await page.mouse.down();
  await page.mouse.move(640, 620, {steps: 8});
  await page.mouse.up();
  await t.waitFor(async () => assert.equal(await bar.getAttribute("data-anchor"), "composer"));
  assert.equal(cfg.theme_settings.singing_bar_anchor, "composer");

  await page.getByRole("button", {name: "切换剧场字幕", exact: true}).click();
  await t.waitFor(async () => assert.equal(await bar.getAttribute("data-anchor"), "top_center"));
  assert.equal(cfg.theme_settings.singing_bar_anchor, "composer");

  await bar.getByRole("button", {name: "停止演唱"}).click();
  await bar.waitFor({state: "hidden"});
});
