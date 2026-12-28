import assert from "node:assert/strict";
import test from "node:test";
import {openApp, selectSettingsTab} from "./support/browser.mjs";

test("songbook pro supports batch upload, three-track BGM toggles, subtrack delete, offset align and batch actions", async t => {
  let songs = [
    {
      id: "s1", character_id: "sample", title: "青鸟", aliases: [], kind: "song",
      full_audio: "full.flac", vocal_audio: "vocals.flac", vocal_source: "separated",
      vocal_offset_ms: 0, instrumental_audio: "instrumental.flac", instrumental_duration_s: 120,
      separator_model: "mel_band_roformer", lrc_file: "lyrics.lrc", lyrics_mode: "line",
      duration_s: 120, vocal_duration_s: 120, highlight_start_s: 20, highlight_end_s: 40,
      allow_spontaneous: true, vocal_status: "ready",
    },
    {
      id: "s2", character_id: "sample", title: "清风", aliases: [], kind: "song",
      full_audio: "full.mp3", vocal_audio: "manual.wav", vocal_source: "manual",
      vocal_offset_ms: 0, instrumental_audio: "", instrumental_duration_s: 0,
      separator_model: "", lrc_file: "", lyrics_mode: "none",
      duration_s: 90, vocal_duration_s: 90, highlight_start_s: 10, highlight_end_s: 30,
      allow_spontaneous: true, vocal_status: "ready",
    },
  ];
  let bgmTracks = [];
  const batchCalls = [];
  let aligned = false;
  let batchUploaded = 0;

  const page = await openApp(t, {
    api(url, req) {
      const p = url.pathname;
      if (p === "/api/songs") return {json: {songs}};
      if (p === "/api/songs/separation_status") {
        return {
          json: {
            runtime_installed: true, runtime_device: "cuda", engines: ["roformer", "demucs"],
            upgrade_available: false, active_song_id: "s1", active_engine: "mel_band_roformer",
            queue: ["s2"], progress: 64, batch_total: 2, batch_completed: 0,
            tts_paused_for_gpu: true, error: "",
          },
        };
      }
      if (p === "/api/songs/batch_upload" && req.method() === "POST") {
        batchUploaded++;
        return {json: {imported: [{...songs[0], id: "s3", title: "新歌"}], matched_lrc: 1, skipped: [], errors: []}};
      }
      if (p === "/api/songs/batch" && req.method() === "POST") {
        const body = req.postDataJSON();
        batchCalls.push(body);
        if (body.action === "add_to_bgm") return {json: {added: 1, skipped: 1}};
        return {json: {queued: 1, skipped: 1, updated: 2, deleted: 0}};
      }
      if (p === "/api/songs/queue/cancel" && req.method() === "POST") {
        return {json: {runtime_installed: true, runtime_device: "cuda", active_song_id: "", queue: [], progress: 0, error: ""}};
      }
      if (p === "/api/songs/s2/align_vocal_offset" && req.method() === "POST") {
        aligned = true;
        songs[1] = {...songs[1], vocal_offset_ms: 140};
        return {json: {...songs[1], confidence: 0.88}};
      }
      if (p === "/api/songs/s1/tracks/instrumental" && req.method() === "DELETE") {
        songs[0] = {...songs[0], instrumental_audio: "", instrumental_duration_s: 0};
        bgmTracks = bgmTracks.filter(x => !(x.song_id === "s1" && x.song_track === "instrumental"));
        return {json: songs[0]};
      }
      if (p === "/api/bgm") return {json: {tracks: bgmTracks}};
      if (p === "/api/bgm/from_song" && req.method() === "POST") {
        const {song_id, track} = req.postDataJSON();
        const entry = {
          id: `bgm-${song_id}-${track}`,
          title: `${song_id}-${track}`,
          mood_tag: track === "instrumental" ? "伴奏" : "原曲",
          source: "song",
          song_id,
          song_track: track,
        };
        bgmTracks = [...bgmTracks, entry];
        return {json: entry};
      }
      if (p.startsWith("/api/bgm/") && req.method() === "DELETE") {
        const id = p.split("/").at(-1);
        bgmTracks = bgmTracks.filter(x => x.id !== id);
        return {json: {ok: true}};
      }
    },
  });

  await page.getByRole("button", {name: "设置", exact: true}).click();
  await selectSettingsTab(page, "songs");
  const book = page.getByRole("region", {name: "演唱曲库"});

  // Queue banner displays batch total/completed and TTS paused notice
  await book.getByText(/1\/2/).waitFor();
  await book.getByText(/已临时暂停本地语音/).waitFor();

  // Songs are collapsed by default; expand first song and verify BGM toggles + collapse back to zero
  assert.equal(await book.getByRole("button", {name: "伴奏入BGM"}).count(), 0);
  await book.getByRole("button", {name: /展开.*青鸟/}).click();
  await book.getByRole("button", {name: "伴奏入BGM"}).click();
  await book.getByRole("button", {name: "移出伴奏BGM"}).waitFor();
  await book.getByRole("button", {name: "原曲入BGM"}).click();
  await book.getByRole("button", {name: "移出原曲BGM"}).waitFor();
  await book.getByRole("button", {name: "全部收起"}).click();
  assert.equal(await book.getByRole("button", {name: "移出原曲BGM"}).count(), 0);

  // Batch upload audio + lrc
  await book.getByLabel("批量导入音频与歌词").setInputFiles([
    {name: "新歌.wav", mimeType: "audio/wav", buffer: Buffer.from("audio")},
    {name: "新歌.lrc", mimeType: "text/plain", buffer: Buffer.from("[00:01.00]词")},
  ]);
  await t.waitFor(() => assert.equal(batchUploaded, 1));
  await book.getByText(/导入 1 首，配对歌词 1 份/).waitFor();

  // Cancelling a nested <input type="file"> picker must NOT close the Settings <dialog>
  await book.getByLabel("批量导入音频与歌词").dispatchEvent("cancel", {bubbles: true});
  await page.getByRole("dialog", {name: "设置"}).waitFor({state: "visible"});

  // Switch to second song (manual vocal) and run auto vocal offset alignment inside advanced details
  await book.getByRole("button", {name: /展开.*清风/}).first().click();
  await book.getByText("曲目信息与高级操作").first().click();
  await book.getByRole("button", {name: "自动对齐人声"}).click();
  await t.waitFor(() => assert.equal(aligned, true));

  // Select all songs and run batch action
  await book.getByLabel("全选曲目").check();
  await book.getByRole("button", {name: "伴奏入BGM", exact: true}).first().click();
  await t.waitFor(() => assert.ok(batchCalls.some(c => c.action === "add_to_bgm" && c.track === "instrumental")));
});

test("legacy demucs install displays RoFormer upgrade button and posts upgrade flag", async t => {
  let upgradePosted = false;
  const page = await openApp(t, {
    api(url, req) {
      if (url.pathname === "/api/songs") return {json: {songs: []}};
      if (url.pathname === "/api/songs/separation_status") {
        return {
          json: {
            runtime_installed: true, runtime_device: "cpu", engines: ["demucs"],
            upgrade_available: true, active_song_id: "", queue: [], progress: 0, error: "",
          },
        };
      }
      if (url.pathname === "/api/songs/separation/install") {
        if (req.method() === "GET") return {json: {state: "ready", engines: ["demucs"], upgrade_available: true}};
        if (req.method() === "POST") {
          assert.deepEqual(req.postDataJSON(), {upgrade: true});
          upgradePosted = true;
          return {json: {state: "running", engines: ["demucs"], upgrade_available: true}};
        }
      }
    },
  });
  await page.getByRole("button", {name: "设置", exact: true}).click();
  await selectSettingsTab(page, "songs");
  const book = page.getByRole("region", {name: "演唱曲库"});
  await book.getByText("离线处理组件", {exact:true}).click();
  await book.getByRole("button", {name: "升级到高质量 RoFormer / GPU 版"}).click();
  await t.waitFor(() => assert.equal(upgradePosted, true));
});

test("chunked batch upload sends audio files before lrc files across 40-file chunks", async t => {
  const chunkNames = [];
  const overwrite = [];
  const page = await openApp(t, {
    api(url, req) {
      if (url.pathname === "/api/songs") return {json: {songs: []}};
      if (url.pathname === "/api/songs/separation_status") {
        return {json: {runtime_installed: true, runtime_device: "cpu", active_song_id: "", queue: [], progress: 0, error: ""}};
      }
      if (url.pathname === "/api/songs/batch_upload" && req.method() === "POST") {
        const raw = req.postDataBuffer()?.toString("utf-8") || "";
        const names = [...raw.matchAll(/filename="([^"]+)"/g)].map(m => m[1]);
        chunkNames.push(names);
        overwrite.push(raw.match(/name="overwrite_lrc"\s+(true|false)/)?.[1]);
        return {json: {imported: [], matched_lrc: 0, skipped: [], errors: []}};
      }
    },
  });
  await page.getByRole("button", {name: "设置", exact: true}).click();
  await selectSettingsTab(page, "songs");
  const book = page.getByRole("region", {name: "演唱曲库"});
  // 25 .lrc files followed by 25 .wav files (50 total -> 2 chunks of 40 + 10)
  const files = [];
  for (let i = 1; i <= 25; i++) {
    files.push({name: `song_${i}.lrc`, mimeType: "text/plain", buffer: Buffer.from("[00:01.00]x")});
  }
  for (let i = 1; i <= 25; i++) {
    files.push({name: `song_${i}.wav`, mimeType: "audio/wav", buffer: Buffer.from("wav")});
  }
  await book.getByLabel("批量导入音频与歌词").setInputFiles(files);
  await t.waitFor(() => assert.equal(chunkNames.length, 2));
  // All 25 wavs must be in chunk 1 (before the trailing lrcs in chunk 2)
  assert.equal(chunkNames[0].filter(n => n.endsWith(".wav")).length, 25);
  assert.equal(chunkNames[1].every(n => n.endsWith(".lrc")), true);
  assert.deepEqual(overwrite, ["false","false"]);
  await book.getByLabel("批量导入音频与歌词").setInputFiles(files.slice(0, 2));
  await t.waitFor(() => assert.equal(chunkNames.length, 3));
  assert.equal(overwrite[2], "true");
  // Simulate the declared file sizes without allocating two gigabytes of test data.
  await book.getByLabel("批量导入音频与歌词").evaluate(input => {
    const transfer = new DataTransfer();
    for (let n = 0; n < 27; n++) transfer.items.add(new File(["a"], "large-" + n + ".wav"));
    input.files = transfer.files;
    for (const file of input.files) Object.defineProperty(file, "size", {value:80 * 1024 * 1024});
    input.dispatchEvent(new Event("change", {bubbles:true}));
  });
  await t.waitFor(() => assert.equal(chunkNames.length, 5));
  assert.deepEqual(chunkNames.slice(3).map(row => row.length), [25, 2]);
});

test("dereverbed songs expose dual acapella preview and clip version switching", async t => {
  const audioHits = [];
  const songs = [
    {
      id: "d1", character_id: "sample", title: "回声测试", aliases: [], kind: "song",
      full_audio: "full.flac", vocal_audio: "vocals-dry.flac", vocal_source: "separated",
      vocal_offset_ms: 0, vocal_dereverbed: true, vocal_raw_backup: "vocals.flac",
      instrumental_audio: "instrumental.flac", instrumental_duration_s: 120,
      separator_model: "mel_band_roformer", lrc_file: "lyrics.lrc", lyrics_mode: "line",
      duration_s: 120, vocal_duration_s: 120, highlight_start_s: 10, highlight_end_s: 30,
      allow_spontaneous: true, vocal_status: "ready",
    },
    {
      id: "d2", character_id: "sample", title: "普通人声", aliases: [], kind: "song",
      full_audio: "full.flac", vocal_audio: "vocals.flac", vocal_source: "separated",
      vocal_offset_ms: 0, vocal_dereverbed: false, vocal_raw_backup: "",
      instrumental_audio: "", instrumental_duration_s: 0,
      separator_model: "mel_band_roformer", lrc_file: "", lyrics_mode: "none",
      duration_s: 90, vocal_duration_s: 90, highlight_start_s: 10, highlight_end_s: 30,
      allow_spontaneous: true, vocal_status: "ready",
    },
  ];

  // Minimal valid silent WAV header so HTMLAudioElement can load/play cleanly in Chromium
  const silentWav = Buffer.alloc(44 + 8000);
  silentWav.write("RIFF", 0);
  silentWav.writeUInt32LE(36 + 8000, 4);
  silentWav.write("WAVEfmt ", 8);
  silentWav.writeUInt32LE(16, 16);
  silentWav.writeUInt16LE(1, 20);
  silentWav.writeUInt16LE(1, 22);
  silentWav.writeUInt32LE(8000, 24);
  silentWav.writeUInt32LE(16000, 28);
  silentWav.writeUInt16LE(2, 32);
  silentWav.writeUInt16LE(16, 34);
  silentWav.write("data", 36);
  silentWav.writeUInt32LE(8000, 40);

  const page = await openApp(t, {
    api(url) {
      if (url.pathname === "/api/songs") return {json: {songs}};
      if (url.pathname === "/api/songs/separation_status") {
        return {
          json: {
            runtime_installed: true, runtime_device: "cuda", dereverb_installed: true,
            active_song_id: "", queue: [], progress: 0, error: "",
          },
        };
      }
      if (url.pathname === "/api/songs/d1/lyrics") {
        return {
          json: {
            raw_text: "[00:10.00]第一句\n[00:25.00]第二句\n",
            lyrics_mode: "line",
            has_backup: false,
            lyrics: [
              {time_s: 10, end_s: 20, text: "第一句"},
              {time_s: 25, end_s: 30, text: "第二句"},
            ],
          },
        };
      }
      if (url.pathname.startsWith("/api/songs/d1/audio/")) {
        audioHits.push(url.pathname.split("/").at(-1));
        return {contentType: "audio/wav", body: silentWav};
      }
    },
  });

  await page.getByRole("button", {name: "设置", exact: true}).click();
  await selectSettingsTab(page, "songs");
  const book = page.getByRole("region", {name: "演唱曲库"});

  // Dereverbed song with raw backup shows both acapella preview buttons
  await book.getByRole("button", {name: /展开.*回声测试/}).click();
  const rawBtn = book.getByRole("button", {name: "试听清唱原版", exact: true});
  const dryBtn = book.getByRole("button", {name: "试听去混响版", exact: true});
  await rawBtn.waitFor();
  await dryBtn.waitFor();

  await rawBtn.click();
  await t.waitFor(() => assert.equal(audioHits.at(-1), "vocal_raw"));
  await book.getByText(/清唱原版/).first().waitFor();

  await dryBtn.click();
  await t.waitFor(() => assert.equal(audioHits.at(-1), "vocal"));
  await book.getByText(/去混响版/).first().waitFor();

  // Lyrics clip editor also exposes dual version switch
  await book.getByRole("button", {name: "编辑 / 选段"}).click();
  const switcher = book.getByRole("group", {name: "选段试听版本"});
  await switcher.waitFor();
  await switcher.getByRole("button", {name: "清唱原版", exact: true}).click();
  await book.getByRole("button", {name: "试听选段", exact: true}).click();
  await t.waitFor(() => assert.equal(audioHits.at(-1), "vocal_raw"));

  await switcher.getByRole("button", {name: "去混响版", exact: true}).click();
  await t.waitFor(() => assert.equal(audioHits.at(-1), "vocal"));

  // Non-dereverbed song keeps a single preview button on the vocal row
  await book.getByRole("button", {name: "停止", exact: true}).click();
  await book.getByRole("button", {name: /展开.*普通人声/}).click();
  const secondCard = book.locator('li[data-song-id="d2"]');
  assert.equal(await secondCard.getByRole("button", {name: "试听清唱原版"}).count(), 0);
  assert.equal(await secondCard.getByRole("button", {name: "试听去混响版"}).count(), 0);
});
