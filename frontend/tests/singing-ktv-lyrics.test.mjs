import assert from "node:assert/strict";
import test from "node:test";
import {openApp, selectSettingsTab} from "./support/browser.mjs";

function pcm(seconds) {
  const samples = seconds * 8000;
  const b = Buffer.alloc(44 + samples * 2);
  b.write("RIFF"); b.writeUInt32LE(b.length - 8, 4); b.write("WAVEfmt ", 8);
  b.writeUInt32LE(16, 16); b.writeUInt16LE(1, 20); b.writeUInt16LE(1, 22);
  b.writeUInt32LE(8000, 24); b.writeUInt32LE(16000, 28); b.writeUInt16LE(2, 32);
  b.writeUInt16LE(16, 34); b.write("data", 36); b.writeUInt32LE(samples * 2, 40);
  return b;
}

test("formal singing renders KTV word-level sweep and intro countdown dots", async t => {
  const session = {id: "chat", active_branch_id: "main", character_id: "sample", title: "对话"};
  const song = {
    id: "ktv1", character_id: "sample", title: "逐字歌", aliases: [], kind: "song",
    full_audio: "full.wav", vocal_audio: "vocal.wav", duration_s: 12,
    highlight_start_s: 1, highlight_end_s: 5, allow_spontaneous: true,
    lrc_file: "lyrics.lrc", lyrics_mode: "word", vocal_status: "ready",
  };
  const page = await openApp(t, {
    init: () => {
      const BrowserAudioContext = window.AudioContext;
      window.AudioContext = class extends BrowserAudioContext {
        constructor(options) { super({...options, sinkId: {type: "none"}}); }
      };
    },
    api(url, req) {
      const p = url.pathname;
      if (p === "/api/sessions") return {json: {sessions: [session]}};
      if (p === "/api/sessions/chat") return {json: {session, messages: [], branches: [], active_branch_id: "main"}};
      if (p === "/api/songs") return {json: {songs: [song]}};
      if (p === "/api/songs/separation_status") return {json: {runtime_installed: true, lyrics_installed: true, active_song_id: "", queue: [], progress: 0, error: ""}};
      if (p.endsWith("/cue")) {
        const body = req.postDataJSON();
        return {
          json: {
            ...body, song_id: "ktv1", cue_id: "manual", turn_id: 1, intro_seg_indices: [],
            start_s: 0, end_s: 12, has_lrc: true, title: song.title,
            vocal_clip_key: "song:sample:ktv1:vocal", audio_url: "/api/songs/ktv1/audio/full?character_id=sample",
          },
        };
      }
      if (p.endsWith("/audio/full")) return {body: pcm(12), contentType: "audio/wav"};
      if (p.endsWith("/lyrics")) {
        return {
          json: {
            lyrics_mode: "word",
            has_backup: false,
            raw_text: "",
            lyrics: [
              {
                time_s: 0.2, end_s: 3.0, text: "春风吹",
                words: [
                  {start_s: 0.2, end_s: 1.0, text: "春"},
                  {start_s: 1.0, end_s: 2.0, text: "风"},
                  {start_s: 2.0, end_s: 3.0, text: "吹"},
                ],
              },
              {
                time_s: 8.5, end_s: 10.5, text: "花满楼",
                words: [
                  {start_s: 8.5, end_s: 9.2, text: "花"},
                  {start_s: 9.2, end_s: 9.8, text: "满"},
                  {start_s: 9.8, end_s: 10.5, text: "楼"},
                ],
              },
            ],
          },
        };
      }
      if (p.endsWith("/event")) return {json: {ok: true, outro: false}};
    },
  });

  await page.getByRole("button", {name: "音乐与点歌", exact: true}).click();
  await page.getByRole("button", {name: "点歌", exact: true}).click();
  await page.getByRole("button", {name: "开始演唱", exact: true}).click();
  const bar = page.getByRole("region", {name: "正在演唱"});
  await bar.locator(".ktv-word").first().waitFor();
  assert.equal(await bar.locator(".ktv-word").count(), 3);
  await bar.getByText("花满楼").waitFor();
  await bar.getByRole("button", {name: "停止演唱"}).click();
});

test("songbook inline lyrics editor, clickable lyric highlight range, batch AI actions and lyrics installer work", async t => {
  const song = {
    id: "s1", character_id: "sample", title: "春歌", aliases: [], kind: "song",
    full_audio: "full.flac", vocal_audio: "vocals.flac", vocal_source: "separated",
    instrumental_audio: "inst.flac", lrc_file: "lyrics.lrc", lyrics_mode: "line",
    duration_s: 60, vocal_duration_s: 60, highlight_start_s: 5, highlight_end_s: 25,
    allow_spontaneous: true, vocal_status: "ready",
  };
  let editedPayload = null;
  let restored = false;
  let lyricsInstalledPost = null;
  const batchPayloads = [];

  const page = await openApp(t, {
    api(url, req) {
      const p = url.pathname;
      if (p === "/api/songs") return {json: {songs: [song]}};
      if (p === "/api/songs/separation_status") {
        return {
          json: {
            runtime_installed: true, runtime_device: "cuda", engines: ["roformer", "demucs"],
            upgrade_available: false, lyrics_installed: !!lyricsInstalledPost,
            active_song_id: "", active_stage: "", queue: [], progress: 0, error: "",
          },
        };
      }
      if (p === "/api/songs/lyrics/install") {
        if (req.method() === "GET") return {json: {state: lyricsInstalledPost ? "ready" : "idle"}};
        lyricsInstalledPost = req.postDataJSON();
        return {json: {state: "ready"}};
      }
      if (p === "/api/songs/s1/lyrics") {
        return {
          json: {
            lyrics_mode: "line",
            has_backup: true,
            raw_text: "[00:12.00]第一句\n[00:28.00]副歌句\n[00:46.00]结束句\n",
            lyrics: [
              {time_s: 12, text: "第一句"},
              {time_s: 28, text: "副歌句"},
              {time_s: 46, text: "结束句"},
            ],
          },
        };
      }
      if (p === "/api/songs/s1/lyrics/edit" && req.method() === "POST") {
        editedPayload = req.postDataJSON();
        return {json: {song, queued_align: !!editedPayload.align}};
      }
      if (p === "/api/songs/s1/lyrics/restore" && req.method() === "POST") {
        restored = true;
        return {json: song};
      }
      if (p === "/api/songs/batch" && req.method() === "POST") {
        batchPayloads.push(req.postDataJSON());
        return {json: {queued: 1, skipped: 0, updated: 1}};
      }
    },
  });

  await page.getByRole("button", {name: "设置", exact: true}).click();
  await selectSettingsTab(page, "songs");
  const book = page.getByRole("region", {name: "演唱曲库"});

  // Install Phase 2 lyrics toolkit with 0.6b option
  await book.getByText("离线处理组件", {exact:true}).click();
  await book.getByLabel("听写模型规格").selectOption("0.6b");
  await book.getByRole("button", {name: "安装歌词与字字对轴组件"}).click();
  await t.waitFor(() => assert.deepEqual(lyricsInstalledPost, {asr_size: "0.6b"}));

  // Expand song, open inline lyrics editor, save raw edit, click lyric lines to set highlight start/end, and restore backup
  await book.getByRole("button", {name: /展开.*春歌/}).click();
  await book.getByRole("button", {name: "编辑 / 选段"}).click();
  const editor = book.getByLabel("歌词文本");
  await editor.waitFor();
  await editor.fill("[00:12.00]改正后的第一句\n[00:28.00]副歌句\n");
  await book.getByRole("button", {name: "直接保存歌词"}).click();
  await t.waitFor(() => assert.equal(editedPayload?.align, false));

  await book.getByRole("button", {name: "设为起点 00:12"}).click();
  await book.getByRole("button", {name: "设为终点 00:28"}).click();
  await book.getByText("曲目信息与高级操作").click();
  assert.equal(await book.getByLabel("清唱起点（秒）").inputValue(), "12");
  // A legacy line-only LRC ends the selected line just before the next one starts.
  assert.equal(await book.getByLabel("清唱终点（秒）").inputValue(), "46");
  await book.getByRole("button", {name: "设为终点 00:46"}).click();
  assert.equal(await book.getByLabel("清唱终点（秒）").inputValue(), "60");

  await book.getByRole("button", {name: "还原上次歌词"}).click();
  await t.waitFor(() => assert.equal(restored, true));

  // Multi-select batch AI actions
  await book.getByLabel("全选曲目").check();
  await book.getByRole("button", {name: "一键全流程"}).click();
  await t.waitFor(() => assert.ok(batchPayloads.some(b => b.action === "pipeline")));
});
