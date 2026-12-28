import assert from "node:assert/strict";
import test from "node:test";
import {openApp, selectSettingsTab} from "./support/browser.mjs";

test("a delayed lyrics save preserves newer typing and a plain draft remains editable", async t => {
  const song = {id:"draft", character_id:"sample", title:"夜航", aliases:[], kind:"song",
    full_audio:"mix.wav", vocal_audio:"vocal.wav", vocal_status:"ready", lrc_file:"", plain_draft:true,
    duration_s:64, vocal_duration_s:64, highlight_start_s:8, highlight_end_s:26};
  let saved = "第一稿";
  let release;
  const delayed = new Promise(done => {release = done;});
  const page = await openApp(t, {async api({pathname}, req) {
    if (pathname === "/api/songs") return {json:{songs:[song]}};
    if (pathname === "/api/songs/separation_status") return {json:{
      runtime_installed:true, lyrics_installed:true, active_song_id:"", queue:[], progress:0,
    }};
    if (pathname === "/api/songs/draft/lyrics") return {json:{raw_text:saved,lyrics:[]}};
    if (pathname === "/api/songs/draft/lyrics/edit") {
      await delayed;
      saved = req.postDataJSON().text;
      return {json:{song,queued_align:false}};
    }
  }});
  const button = name => page.getByRole("button", {name,exact:typeof name === "string"});
  await button("设置").click();
  await selectSettingsTab(page, "songs");
  await button(/展开 夜航/).click();
  await button("编辑 / 选段").click();
  const input = page.getByLabel("歌词文本", {exact:true});
  try {
    await input.fill("第二稿");
    const sent = page.waitForRequest(req => new URL(req.url()).pathname.endsWith("/lyrics/edit"));
    await button("直接保存歌词").click();
    await sent;
    await input.fill("第三稿");
    release();
    await t.waitFor(async () => assert.equal(await button("直接保存歌词").isEnabled(), true));
    assert.equal(saved, "第二稿");
    assert.equal(await input.inputValue(), "第三稿");
    assert.equal(await button("字字对轴").isVisible(), true);
    await page.getByText("曲目信息与高级操作", {exact:true}).click();
    await button("删歌词").waitFor();
    await button("直接保存歌词").click();
    await t.waitFor(() => assert.equal(saved, "第三稿"));
  } finally { release(); }
});

test("songbook previews complete phrases and keeps a manual selection during reanalysis", async t => {
  const song = {
    id: "phrase", character_id: "sample", title: "夜航", aliases: [], kind: "song",
    full_audio: "mix.wav", vocal_audio: "vocal.wav", vocal_status: "ready",
    lrc_file: "lyrics.lrc", duration_s: 64, vocal_duration_s: 64,
    highlight_start_s: 8, highlight_end_s: 26,
    highlight_candidates: [
      {start_s: 8, end_s: 26, label: "完整乐句"},
      {start_s: 30.82, end_s: 50.32, label: "副歌候选"},
    ],
  };
  const changes = [];
  let previews = 0;
  const wav = Buffer.alloc(44 + 64 * 8000);
  wav.write("RIFF", 0);
  wav.writeUInt32LE(wav.length - 8, 4);
  wav.write("WAVEfmt ", 8);
  wav.writeUInt32LE(16, 16);
  wav.writeUInt16LE(1, 20);
  wav.writeUInt16LE(1, 22);
  wav.writeUInt32LE(8000, 24);
  wav.writeUInt32LE(8000, 28);
  wav.writeUInt16LE(1, 32);
  wav.writeUInt16LE(8, 34);
  wav.write("data", 36);
  wav.writeUInt32LE(wav.length - 44, 40);
  wav.fill(128, 44);
  const page = await openApp(t, {api(url, req) {
    if (url.pathname === "/api/songs") return {json: {songs: [song]}};
    if (url.pathname === "/api/songs/separation_status") return {json: {
      runtime_installed: true, active_song_id: "", queue: [], progress: 0,
    }};
    if (url.pathname === "/api/songs/phrase/audio/vocal") {
      previews++;
      return {contentType: "audio/wav", body: wav};
    }
    if (url.pathname === "/api/songs/phrase/lyrics") return {json: {
      lyrics: [{time_s: 31, text: "第一句"}, {time_s: 42, text: "最后一句"}],
      clip_lines: [
        {time_s: 31, text: "第一句", clip_start_s: 30.82, clip_end_s: 40.1},
        {time_s: 42, text: "最后一句", clip_start_s: 41.82, clip_end_s: 50.32},
      ],
    }};
    if (url.pathname === "/api/songs/phrase" && req.method() === "PATCH") {
      const patch = req.postDataJSON();
      changes.push(patch);
      if (patch.resume_auto) Object.assign(song, {highlight_start_s: 8, highlight_end_s: 26, highlight_manual: false});
      if (patch.highlight_start_s != null) Object.assign(song, patch, {highlight_manual: true});
      return {json: song};
    }
  }});
  const button = name => page.getByRole("button", {name, exact: typeof name === "string"});
  await button("设置").click();
  await selectSettingsTab(page, "songs");
  await button(/展开 夜航/).click();
  await button("编辑 / 选段").click();
  await button("试听候选 2").click();
  await t.waitFor(() => assert.ok(previews > 0));
  await button("停止").click();
  assert.deepEqual(changes, []);
  await button("设为起点 00:31").click();
  await button("设为终点 00:42").click();
  await button("保存并锁定").click();
  await button("恢复自动选段").waitFor();
  assert.deepEqual(changes[0], {highlight_start_s: 30.82, highlight_end_s: 50.32});
  await button("重新分析选段").click();
  await t.waitFor(() => assert.equal(changes[1]?.reanalyze_highlight, true));
  assert.equal(await button("锁定候选 2").getAttribute("aria-pressed"), "true");
  await button("恢复自动选段").click();
  await t.waitFor(() => assert.equal(changes[2]?.resume_auto, true));
  await button("锁定候选 1").click();
  await t.waitFor(() => assert.deepEqual(changes[3], {highlight_start_s: 8, highlight_end_s: 26}));
  await t.waitFor(async () => assert.equal(await button("锁定候选 1").getAttribute("aria-pressed"), "true"));
  for (const [width, height] of [[1440, 900], [1024, 768], [768, 1024], [390, 844], [844, 390], [380, 540]]) {
    await page.setViewportSize({width, height});
    await button("锁定候选 1").scrollIntoViewIfNeeded();
    assert.equal(await page.locator(".song-clip-picker").evaluate(el => el.scrollWidth <= el.clientWidth + 1), true);
  }
});
