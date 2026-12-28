import assert from "node:assert/strict";
import test from "node:test";
import {Script} from "node:vm";
import {build} from "esbuild";
import {openApp, selectSettingsTab} from "./support/browser.mjs";

const track = {id:"one", title:"原曲甲", character_id:"sample", aliases:["song-one"], kind:"song",
  full_audio:"mix.wav", vocal_audio:"stem.wav", vocal_revision:"v1", vocal_source:"manual", vocal_offset_ms:0,
  lrc_file:"lyrics.lrc", highlight_start_s:1, highlight_end_s:5, duration_s:60, vocal_duration_s:60, allow_spontaneous:true};
const second = {...track, id:"two", title:"原曲乙"};
const session = {id:"chat", character_id:"sample", active_branch_id:"main"};
const status = {runtime_installed:true, lyrics_installed:true, queue:[], active_song_id:"", progress:0};
const button = (page, name) => page.getByRole("button",{name,exact:true});
async function settings(t, songs, api = () => {}, init) {
  const page = await openApp(t, {init, api(url, req) {
    const path = url.pathname;
    return api(path, req) ?? (path === "/api/songs" ? {json:{songs}} :
      path.endsWith("/separation_status") ? {json:status} :
      path.endsWith("/lyrics") ? {json:{raw_text:"原文", lyrics:[]}} : undefined);
  }});
  await button(page,"设置").click();
  await selectSettingsTab(page,"songs");
  return page;
}

test("1,500 tracks have bounded DOM, exact filtered batches and one normalization per query", async t => {
  const songs = Array.from({length:1500}, (_, i) => ({...track,id:"s"+i,title:"测试曲"+i,aliases:["alias-"+i]}));
  const page = await settings(t, songs, p => p.endsWith("/separation_status") ?
    {json:{...status,active_song_id:"s1499",queue:songs.map(s => s.id)}} : undefined, () => {
    const normalize = String.prototype.normalize;
    window.indexCalls = 0;
    window.renderTimes = [];
    const measure = () => {
      const start = performance.now();
      const observer = new MutationObserver(() => {
        const list = document.querySelector(".songbook-list");
        if (!list?.children.length) return;
        observer.disconnect();
        list.getBoundingClientRect(); // include synchronous style and layout
        window.renderTimes.push(+(performance.now() - start).toFixed(2));
      });
      observer.observe(document.body,{subtree:true,childList:true});
    };
    document.addEventListener("click", e => {if (e.target.closest("#settings-subtab-songs")) measure();},true);
    document.addEventListener("input", e => {if (e.target.closest(".song-filter-bar")) measure();},true);
    String.prototype.normalize = function(...args) {
      if (this.startsWith("alias-")) window.indexCalls++;
      return normalize.apply(this,args);
    };
  });
  const rows = page.locator(".songbook-list .song-row");
  await button(page,"展开 测试曲1499").waitFor();
  assert.ok(await rows.count() <= 40);
  await button(page,"展开 测试曲2").click();
  await page.getByLabel("选择 测试曲3",{exact:true}).check();
  await button(page,"下一页").click();
  await button(page,"收起 测试曲2").waitFor();
  assert.ok(await page.getByLabel("选择 测试曲3",{exact:true}).isChecked());
  await page.getByLabel("全选曲目").check();
  await page.getByText(/已选 1500 首/).waitFor();
  assert.ok(await rows.count() < 50);
  const before = await page.evaluate(() => window.indexCalls);
  const search = page.getByRole("searchbox");
  await search.fill("ＡＬＩＡＳ-１４９");
  await page.getByText(/已选 11 首/).waitFor();
  await search.fill("ＡＬＩＡＳ-１４９８");
  await button(page,"展开 测试曲1498").waitFor();
  assert.equal(await rows.count(),1);
  assert.equal(await page.evaluate(() => window.indexCalls),before);
  const times = await page.evaluate(() => window.renderTimes);
  assert.equal(times.length,3);
  t.diagnostic(`1,500 tracks, event to layout (ms) — open ${times[0]}, search ${times[1]} / ${times[2]}`);
});

test("drafts survive collapse, filtering, tab changes and a stale metadata response without blocking another track", async t => {
  const songs = [track,second];
  const writing = Promise.withResolvers(), release = Promise.withResolvers();
  t.after(() => release.resolve());
  let bgmReads = 0;
  const page = await settings(t, songs, (p,req) => {
    if (p === "/api/bgm") bgmReads++;
    if (p === "/api/songs/one" && req.method() === "PATCH") {
      writing.resolve();
      return release.promise.then(() => {
        songs[0] = {...track,...req.postDataJSON()};
        return {json:songs[0]};
      });
    }
    if (p.endsWith("/lyrics/edit")) return {json:{lyrics_saved:true,song:track}};
  });
  const row = page.locator('[data-song-id="one"]');
  const open = async () => {
    await row.getByText("曲目信息与高级操作",{exact:true}).click();
    await button(row,"编辑 / 选段").click();
  };
  await button(page,"展开 原曲甲").click();
  await open();
  const lyrics = row.getByLabel("歌词文本",{exact:true});
  const title = row.getByLabel("曲名",{exact:true});
  const offset = row.getByRole("slider",{name:/口型人声偏移/});
  await lyrics.fill("还没保存的文本");
  await title.fill("修改后");
  await row.getByLabel(/别名（/).fill("新别名");
  await row.getByLabel(/清唱起点/).fill("2");
  await offset.press("End");
  await button(page,"收起 原曲甲").click();
  await row.getByText("未保存",{exact:true}).waitFor();
  const search = page.getByRole("searchbox");
  await search.fill("原曲乙");
  await row.waitFor({state:"detached"});
  await search.fill("");
  await selectSettingsTab(page,"bgm");
  await selectSettingsTab(page,"songs");
  await button(page,"展开 原曲甲").click();
  await open();
  assert.equal(await lyrics.inputValue(),"还没保存的文本");
  assert.equal(await title.inputValue(),"修改后");
  assert.equal(await row.getByLabel(/别名（/).inputValue(),"新别名");
  assert.equal(await row.getByLabel(/清唱起点/).inputValue(),"2");
  assert.equal(await offset.inputValue(),"2000");
  await button(row,"保存曲目").click();
  await writing.promise;
  await title.fill("继续编辑");
  await button(page,"展开 原曲乙").click();
  assert.equal(await button(page.locator('[data-song-id="two"]'),"编辑 / 选段").isEnabled(),true);
  release.resolve();
  await button(page,"收起 修改后").waitFor();
  assert.equal(await title.inputValue(),"继续编辑");
  const before = bgmReads;
  await button(row,"直接保存歌词").click();
  await row.getByText(/基本信息未保存.*歌词已保存.*偏移未保存/).waitFor();
  await row.locator("button[type=submit]:enabled").waitFor();
  assert.equal(bgmReads,before);
});

test("a remount while the post-save list is pending keeps a title edited back to its pre-save value dirty", async t => {
  const refresh = Promise.withResolvers(), release = Promise.withResolvers();
  t.after(() => release.resolve());
  let saved;
  const page = await settings(t,[track],(path,req) => {
    if (path === "/api/songs/one" && req.method() === "PATCH") {
      saved = {...track,...req.postDataJSON()};
      return {json:saved};
    }
    if (path === "/api/songs" && saved) {
      refresh.resolve();
      return release.promise.then(() => ({json:{songs:[saved]}}));
    }
  });
  const row = page.locator('[data-song-id="one"]');
  const title = row.getByLabel("曲名",{exact:true});
  await row.locator(".song-row-toggle").click();
  await row.getByText("曲目信息与高级操作",{exact:true}).click();
  await title.fill("已保存的新名");
  await button(row,"保存曲目").click();
  await refresh.promise;
  await title.fill(track.title);
  await row.getByText("未保存",{exact:true}).waitFor();
  await selectSettingsTab(page,"bgm");
  await row.waitFor({state:"detached"});
  await selectSettingsTab(page,"songs");
  await row.locator(".song-row-toggle").click();
  await row.getByText("曲目信息与高级操作",{exact:true}).click();
  assert.match(await row.innerText(),/基本信息未保存/);
  release.resolve();
  await row.locator("button[type=submit]:enabled").waitFor();
  assert.equal(await title.inputValue(),track.title);
  assert.match(await row.innerText(),/基本信息未保存/);
});

test("reopening dirty lyrics adopts the external saved text without overwriting local edits", async t => {
  let server = "原文";
  const page = await settings(t,[track],path => path.endsWith("/lyrics")
    ? {json:{raw_text:server, lyrics:[], has_backup:server !== "原文"}} : undefined);
  await button(page,"展开 原曲甲").click();
  const toggle = button(page,"编辑 / 选段");
  const lyrics = page.getByLabel("歌词文本",{exact:true});
  await toggle.click();
  await t.waitFor(async () => assert.equal(await lyrics.inputValue(),"原文"));
  await lyrics.fill("本地修改");
  await toggle.click();
  server = "外部修改";
  await toggle.click();
  await button(page,"还原上次歌词").waitFor();
  assert.equal(await lyrics.inputValue(),"本地修改");
  await lyrics.fill("原文");
  const row = page.locator('[data-song-id="one"]');
  assert.match(await row.innerText(),/歌词未保存/);
  await lyrics.fill(server);
  await row.getByText(/歌词已保存/).waitFor();
});

test("standalone alignment and retry require explicit acceptance and show the backend rejection inline", async t => {
  const replies = [{align_queued:false,align_error:"忙碌"},{queued:true},{align_queued:true}];
  const page = await settings(t,[track],p => p.endsWith("/align") ? {json:replies.shift()} : undefined);
  await button(page,"展开 原曲甲").click();
  await button(page,"字字对轴").click();
  await page.getByText("对轴未排队。忙碌").waitFor();
  await button(page,"重试对轴").click();
  await page.getByText(/对轴任务未被接受/).waitFor();
  await button(page,"重试对轴").click();
  await page.getByText("已加入字字对轴队列",{exact:true}).waitFor();
  assert.equal(await button(page,"重试对轴").count(),0);
  assert.equal(replies.length,0);
});

for (const [endpoint,action,stage] of [["align","字字对轴","align"],["separate_vocals","重新提取","separate"]]) {
  test(action + " accepted after leaving and returning wakes the mounted song poller", async t => {
    const submitted = Promise.withResolvers(), release = Promise.withResolvers();
    t.after(() => release.resolve());
    let active = false;
    const page = await settings(t,[track],path => {
      if (path.endsWith("/" + endpoint)) {
        submitted.resolve();
        return release.promise.then(() => ({json:{align_queued:true}}));
      }
      if (path.endsWith("/separation_status") && active) {
        return {json:{...status, active_song_id:"one", active_stage:stage, progress:37}};
      }
    });
    await button(page,"展开 原曲甲").click();
    await button(page,action).click();
    await submitted.promise;
    await selectSettingsTab(page,"bgm");
    await selectSettingsTab(page,"songs");
    await button(page,"展开 原曲甲").click();
    await button(page,action).waitFor();
    assert.equal(await button(page,action).isDisabled(),true);
    active = true;
    release.resolve();
    const row = page.locator('[data-song-id="one"]');
    await row.getByText("37%",{exact:true}).waitFor({timeout:3000});
    active = false;
    await row.getByText("37%",{exact:true}).waitFor({state:"detached"});
    assert.equal(await button(page,action).isEnabled(),true);
  });
}

test("mixed import refreshes partial writes and retries only failed files with the original policy", async t => {
  const batches = [], overwrite = [], songs = [];
  const tail = Promise.withResolvers();
  t.after(() => tail.resolve());
  const page = await settings(t,songs,(p,req) => {
    if (!p.endsWith("/batch_upload")) return;
    const raw = req.postDataBuffer().toString("utf8");
    batches.push([...raw.matchAll(/filename="([^"]+)"/g)].map(m => m[1]));
    overwrite.push(raw.match(/name="overwrite_lrc"\s+(true|false)/)?.[1]);
    if (batches.length === 1) {
      songs.push(track);
      return {json:{imported:Array(39).fill(track),matched_lrc:0,skipped:[],errors:["a17.wav: 格式错误"]}};
    }
    if (batches.length === 2) return tail.promise;
    return {json:{imported:[second],matched_lrc:1,skipped:[],errors:[]}};
  });
  const files = Array.from({length:40}, (_, i) => ({name:"a"+i+".wav",mimeType:"audio/wav",buffer:Buffer.from("a")}));
  files.unshift({name:"a17.txt",mimeType:"text/plain",buffer:Buffer.from("b")});
  await page.getByLabel("批量导入音频与歌词").setInputFiles(files);
  await page.getByText(/正在导入 40\/41 · 成功 39/).waitFor();
  tail.resolve({status:503,json:{detail:"连接中断"}});
  await button(page,"展开 原曲甲").waitFor();
  await page.getByText("失败文件（2）").click();
  await page.getByText("a17.txt",{exact:true}).waitFor();
  await button(page,"仅重试失败文件").click();
  await page.getByText(/导入结束 2\/2 · 成功 2/).waitFor();
  assert.deepEqual(batches[2],["a17.wav","a17.txt"]);
  assert.deepEqual(overwrite,["false","false","false"]);
});

const bundle = build({stdin:{resolveDir:import.meta.dirname, contents:`
  export * from "../src/components/settings/songDraftStore";
  export {importSongFiles} from "../src/services/songImport";
  export * from "../src/services/songGames";
  export * from "../src/services/singingControls";
  export {apiSongs} from "../src/services/apiSongs";
  export {composerDraft} from "../src/state/conversationDraft";
  export {activeCharacterSignal,activeSessionSignal,isBusySignal,configSignal} from "../src/state/appStore";
`},bundle:true,write:false,format:"iife",globalName:"app"}).then(result => new Script(result.outputFiles[0].text));

async function playback(t) {
  const timers = new Map(), audio = [], events = [];
  const env = {performance, AbortController, queueMicrotask, setInterval:() => 1, clearInterval(){},
    setTimeout(fn,ms) {timers.set(fn,ms); return fn;}, clearTimeout(fn) {timers.delete(fn);},
    Audio:class {
      constructor(){audio.push(this);}
      paused = true;
      async play(){if (this.src === "broken") throw Error("decode"); this.paused = false; await env.loading;}
      pause(){this.paused = true;}
      removeAttribute(){this.src = "";}
      load(){}
    },
    AudioContext:class {
      currentTime = 0; state = "running"; destination = {};
      createGain(){return {connect(){},disconnect(){},gain:{setValueAtTime(){},cancelScheduledValues(){},linearRampToValueAtTime(){}}};}
      createMediaElementSource(){return {connect(){},disconnect(){}};}
      async close(){}
    },
  };
  env.window = env;
  (await bundle).runInNewContext(env);
  const {app} = env;
  app.activeCharacterSignal.value = {id:"sample"};
  app.activeSessionSignal.value = session;
  app.configSignal.value = {singing_settings:{relay_enabled:true}};
  app.apiSongs.list = async () => ({songs:[track,second]});
  app.apiSongs.event = async (cue,outcome) => events.push([cue.song_id,outcome]);
  const cue = app.apiSongs.cue = async (character_id,song_id,mode,session_id,branch_id,playback_client) =>
    ({character_id,song_id,mode,session_id,branch_id,playback_client,cue_id:song_id,turn_id:2,has_lrc:false,
      start_s:0,end_s:60,audio_url:"mix",vocal_clip_key:"",intro_seg_indices:[]});
  const disconnect = app.connectSinging(() => null, {stopSpeech(options){
    assert.equal(options.stopSpeechOnly,true);
    app.stopSinging();
  },hasVoiceInput:() => !!env.recording});
  const detach = app.connectSongGames();
  t.after(() => {detach();disconnect();});
  const settle = async () => {
    for (const [fn,ms] of timers) if (ms === 850 && timers.delete(fn)) fn();
    await new Promise(resolve => setImmediate(resolve));
  };
  await app.requestSong(track,"full");
  return {app,env,audio,events,cue,settle};
}

test("folder import retries the failed same-named file from the correct directory", async t => {
  const {app} = await playback(t);
  const files = ["first","second"].map(dir => Object.defineProperty(new File([dir],"mix.wav"),
    "webkitRelativePath",{value:dir + "/mix.wav"}));
  const batches = [];
  app.apiSongs.batchUpload = async (_character,batch) => {
    const fails = batches.length < 2 && batch.includes(files[1]);
    batches.push(Array.from(batch,file => file.webkitRelativePath));
    return {imported:batch.filter(file => !fails || file !== files[1]).map(() => track),
      matched_lrc:0,skipped:[],errors:fails ? ["mix.wav: 解码失败"] : []};
  };
  const upload = list => app.importSongFiles("sample",list,"song",() => true);
  const report = await upload(files);
  assert.equal(report.succeeded,1);
  assert.equal(report.failed.length,1);
  assert.equal(report.failed[0],files[1]);
  assert.equal((await upload(report.failed)).succeeded,1);
  assert.deepEqual(batches,[["first/mix.wav"],["second/mix.wav"],["second/mix.wav"]]);
});

test("character and recording identities isolate drafts and committed fields keep newer input", async t => {
  const {app} = await playback(t);
  const draft = app.getSongDraft(track);
  draft.edit("offsetMs",50);
  draft.edit("rawLyrics","A");
  const at = draft.snapshot();
  draft.edit("rawLyrics","B");
  draft.edit("offsetMs",0);
  draft.commit(at,{rawLyrics:"A",offsetMs:50});
  draft.reconcile({...track,vocal_offset_ms:50});
  assert.equal(draft.values.peek().rawLyrics,"B");
  assert.equal(draft.values.peek().offsetMs,0);
  assert.ok(draft.dirty.peek().offset);
  assert.equal(app.hasUnsavedSongDrafts("sample"),true);
  assert.equal(app.hasUnsavedSongDrafts("other"),false);
  assert.notEqual(app.getSongDraft({...track,audio_sha256:"other"}),draft);
  draft.reconcile({...track,vocal_revision:"v2"});
  assert.equal(draft.dirty.peek().offset,false);
  assert.equal(draft.dirty.peek().lyrics,true);
  app.forgetSongDrafts("sample",new Set([track.id]));
  assert.equal(app.hasUnsavedSongDrafts("sample"),false);
});

test("recording replacement migrates recoverable edits and retires the old unsaved draft", async t => {
  const {app} = await playback(t);
  const original = app.getSongDraft(track);
  original.edit("title","保留这个标题");
  original.edit("rawLyrics","保留这些歌词");
  original.edit("start","3");
  original.edit("offsetMs",350);
  const replacement = {...track, audio_sha256:"other", title:"新版", aliases:["新版别名"],
    vocal_revision:"v2", vocal_offset_ms:100};
  const draft = app.getSongDraft(replacement);
  assert.notEqual(draft,original);
  assert.equal(draft.values.peek().title,"保留这个标题");
  assert.equal(draft.values.peek().rawLyrics,"保留这些歌词");
  assert.equal(draft.values.peek().start,"3");
  assert.equal(draft.values.peek().aliases,"新版别名");
  assert.equal(draft.values.peek().offsetMs,100);
  assert.equal(draft.saved.peek().title,"新版");
  assert.equal(draft.unsaved.peek(),true);
  draft.commit(draft.snapshot(),draft.values.peek());
  app.releaseCleanDraft(replacement,draft);
  assert.equal(app.hasUnsavedSongDrafts("sample"),false);
  assert.equal(app.getSongDraft(track).unsaved.peek(),false);
});

test("manual switch preserves live audio through cue rejection, invalid payload and media failure", async t => {
  const {app,audio,events,cue} = await playback(t);
  const original = app.currentSong.peek();
  app.apiSongs.cue = async () => {throw Error("offline");};
  await assert.rejects(app.requestSong(second,"full"),/offline/);
  app.apiSongs.cue = async (...args) => ({...await cue(...args),end_s:0});
  assert.equal(await app.requestSong(second,"full"),false);
  app.apiSongs.cue = async (...args) => ({...await cue(...args),audio_url:"broken"});
  await assert.rejects(app.requestSong(second,"full"),/decode/);
  assert.equal(app.currentSong.peek(),original);
  assert.equal(audio[0].paused,false);
  assert.deepEqual(events,[]);
  app.apiSongs.cue = cue;
  assert.equal(await app.requestSong(second,"full"),true);
  assert.equal(audio[0].paused,true);
  assert.equal(app.currentSong.peek().song_id,"two");
  assert.deepEqual(events,[["one","stopped"]]);
});

for (const phase of ["outro", "cue", "media"]) {
  test("typing then clearing permanently cancels auto advance during " + phase, async t => {
    const {app,env,audio,events,settle,cue} = await playback(t);
    app.queueSong(second,"full");
    const ready = Promise.withResolvers();
    if (phase === "cue") app.apiSongs.cue = async (...args) => {await ready.promise; return cue(...args);};
    if (phase === "media") env.loading = ready.promise;
    audio[0].onended();
    if (phase !== "outro") await settle();
    assert.equal(app.songSettling.peek(),true);
    app.composerDraft.value = {text:"问",attachments:[]};
    app.composerDraft.value = {text:"",attachments:[]};
    ready.resolve();
    await settle();
    assert.equal(app.currentSong.peek(),null);
    assert.equal(app.songSettling.peek(),false);
    assert.equal(app.songQueue.peek()[0]?.id,second.id);
    assert.deepEqual(events,[["one","completed"]]);
    assert.equal(await app.playNextQueuedSong(),true);
  });
}

for (const reason of ["speech only","typing","recording","attachment","head removed","stop","busy","session"]) {
  test("auto advance rechecks the queued request during media readiness · "+reason, async t => {
    const {app,env,audio,events,settle} = await playback(t);
    app.queueSong(second,"full");
    const ready = Promise.withResolvers();
    env.loading = ready.promise;
    audio[0].onended();
    await settle();
    assert.equal(app.songSettling.peek(),true);
    assert.equal(audio[1].muted,true);
    app.stopSpeechOnly();
    if (reason==="typing") app.composerDraft.value = {text:"question",attachments:[]};
    if (reason==="attachment") app.composerDraft.value = {text:"",attachments:[{}]};
    if (reason==="recording") env.recording = true;
    if (reason==="head removed") app.songQueue.value = [];
    if (reason==="stop") app.stopSingingOnly();
    if (reason==="busy") app.isBusySignal.value = true;
    if (reason==="session") app.activeSessionSignal.value = {...session,id:"other"};
    ready.resolve();
    await settle();
    assert.equal(app.songSettling.peek(),false);
    assert.equal(app.currentSong.peek()?.song_id,reason==="speech only" ? "two" : undefined);
    assert.equal(app.songQueue.peek().length,["speech only","session","head removed"].includes(reason) ? 0 : 1);
    assert.deepEqual(events,[["one","completed"]]);
  });
}

test("deleting an announced vocal stops its preload but deleting an unrelated stem does not", async t => {
  const {app,audio} = await playback(t);
  const cue = {...app.currentSong.peek(), mode:"acapella", intro_seg_indices:[3]};
  app.stopSinging();
  app.songIntro.begin(2);
  app.offerSongCue(cue);
  assert.equal(app.pendingSong.peek(),cue);
  app.stopDeletedSongs("sample",new Set(["two"]),"vocal");
  assert.equal(app.pendingSong.peek(),cue);
  app.stopDeletedSongs("sample",new Set(["one"]),"vocal");
  assert.equal(app.pendingSong.peek(),null);
  assert.equal(audio.at(-1).src,"");
  app.songIntro.settled(2,3);
  assert.equal(app.currentSong.peek(),null);
});

test("Relay keeps over-limit input submitted directly to a round with an empty composer", async t => {
  const {app} = await playback(t);
  app.startSongGame("relay",track);
  const text = "字".repeat(241);
  assert.equal(app.composerDraft.peek().text,"");
  assert.equal(app.handleSongGameInput(text,app.songRoundId.peek()),true);
  assert.match(app.songRound.peek().hint,/输入已保留/);
  assert.equal(app.gameDraft.peek(),text);
  await Promise.resolve();
  app.cancelSongGame();
  assert.equal(app.recoverableAnswer.peek(),text);
});

test("manual playback replaces a playing Guess clip and records the successful pick", async t => {
  const {app,audio,settle} = await playback(t);
  app.startSongGame("guess",track);
  await settle();
  const clip = audio.at(-1);
  assert.equal(app.songRound.peek().phase,"playing");
  assert.equal(clip.paused,false);
  assert.equal(await app.playRequest(second,"full"),true);
  assert.equal(clip.paused,true);
  assert.equal(app.songRound.peek(),null);
  assert.equal(app.songGameMode.peek(),"");
  assert.equal(app.currentSong.peek().song_id,second.id);
  assert.equal(app.recentSongIds.peek()[0],second.id);
  assert.equal(audio.at(-1).paused,false);
});

test("Guess and Relay issue monotonic round IDs while hints and replays keep their ASR origin", async t => {
  const {app} = await playback(t);
  app.startSongGame("guess");
  const first = app.songRoundId.peek();
  app.hintGuess();
  app.replayGuess();
  assert.equal(app.songRound.peek().roundId,first);
  app.revealSong();
  app.continueGame();
  const secondId = app.songRoundId.peek();
  assert.ok(secondId > first);
  const question = app.songRound.peek();
  assert.equal(app.handleSongGameInput(question.song.title,first),true);
  assert.equal(app.songRound.peek(),question);
  app.startSongGame("relay",track);
  assert.ok(app.songRoundId.peek() > secondId);
});

test("a hum request for a song accepts the server's resolved acapella selection", async t => {
  const {app,cue} = await playback(t);
  app.apiSongs.cue = async (...args) => ({...await cue(...args),mode:"acapella"});
  assert.equal(await app.requestSong(second,"hum"),true);
  assert.equal(app.currentSong.peek().mode,"acapella");
});

async function stage(t, words = [
  {text:"甲",start_s:10,end_s:15},{text:"乙",start_s:15,end_s:20},{text:"丙",start_s:20,end_s:25},
]) {
  const calls = [];
  let issued;
  const page = await openApp(t,{init:() => {
    window.EventSource = class {
      constructor(){window.emitSong = payload => this.onmessage?.({data:JSON.stringify(payload)});}
      close(){}
    };
    window.Audio = class {
      constructor(){window.trackAudio = this;}
      currentTime = 0;
      paused = true;
      play(){this.paused=false; this.onplaying?.(); return Promise.resolve();}
      pause(){this.paused=true;}
      removeAttribute(){this.src="";}
      load(){}
    };
    window.AudioContext = class {
      currentTime = 0; destination = {}; state = "running";
      createGain(){return {gain:{setValueAtTime(){},linearRampToValueAtTime(){},cancelScheduledValues(){}},connect(){},disconnect(){}};}
      createMediaElementSource(){return {connect(){},disconnect(){}};}
      async close(){}
    };
  },api({pathname:p},req) {
    calls.push(p);
    if (p === "/api/config") return {json:{theme_settings:{},voice_settings:{},singing_settings:{relay_enabled:true}}};
    if (p === "/api/sessions") return {json:{sessions:[session]}};
    if (p === "/api/sessions/chat") return {json:{session,messages:[],branches:[],active_branch_id:"main"}};
    if (p === "/api/chat/send") return {json:{skipped:true}};
    if (p === "/api/songs") return {json:{songs:[track,second]}};
    if (p.endsWith("/separation_status")) return {json:status};
    if (p.endsWith("/cue")) return {json:issued = {...req.postDataJSON(),song_id:"one",cue_id:"manual",turn_id:1,
      start_s:10,end_s:50,title:track.title,audio_url:"/api/songs/one/audio/full",has_lrc:true,vocal_clip_key:"",intro_seg_indices:[]}};
    if (p.endsWith("/lyrics")) return {json:{lyrics:[{time_s:10,text:"甲乙丙",words}]}};
  }});
  const click = name => button(page,name).click();
  const input = page.locator("#chat-composer-input");
  await input.waitFor();
  await click("音乐与点歌");
  await click("点歌");
  await button(page,"开始演唱").waitFor();
  return {page,click,calls,input,issued:() => issued};
}

test("karaoke paints overlapping words independently through forward and backward seeks", async t => {
  const {page,click} = await stage(t,[
    {text:"甲",start_s:10,end_s:12},{text:"乙",start_s:11,end_s:13},{text:"丙",start_s:11.5,end_s:12},
  ]);
  await click("开始演唱");
  const words = page.locator(".ktv-word");
  await words.first().waitFor();
  async function check(time, expected) {
    await page.evaluate(value => {window.trackAudio.currentTime = value;},time);
    await t.waitFor(async () => assert.deepEqual(await words.evaluateAll(nodes =>
      nodes.map(node => parseFloat(node.style.getPropertyValue("--ktv-fill")))),expected));
  }
  await check(11.5,[75,25,0]);
  await check(11.75,[87.5,37.5,50]);
  await check(12.5,[100,75,100]);
  await check(10.5,[25,0,0]);
  await check(11.5,[75,25,0]);
});

test("karaoke updates just the active word and keyboard/drag scrubbing respects clip offsets", async t => {
  const {page,click} = await stage(t);
  await click("开始演唱");
  const slider = page.getByRole("slider",{name:"演唱进度"});
  await slider.waitFor();
  await page.locator(".ktv-word").first().waitFor();
  await page.evaluate(() => {
    const words = Array.from(document.querySelectorAll(".ktv-word"));
    window.changedWords = [];
    const observer = new MutationObserver(records => {
      for (const change of records) window.changedWords.push(words.indexOf(change.target));
    });
    words.forEach(el => observer.observe(el,{attributes:true,attributeFilter:["style"]}));
    window.trackAudio.currentTime = 12;
  });
  await page.waitForFunction(() => window.changedWords.length > 0);
  assert.deepEqual(await page.evaluate(() => window.changedWords),[0]);
  await click("暂停演唱");
  await slider.press("Home");
  await slider.press("ArrowRight");
  assert.equal(await page.evaluate(() => window.trackAudio.currentTime),15);
  await slider.press("ArrowLeft");
  assert.equal(await page.evaluate(() => window.trackAudio.currentTime),10);
  const box = await slider.boundingBox();
  const move = fraction => page.mouse.move(box.x+box.width*fraction,box.y+box.height/2);
  await move(.25);
  await page.mouse.down();
  await move(.75);
  await slider.locator("output").waitFor();
  assert.ok(Math.abs(Number(await slider.getAttribute("aria-valuenow"))-30)<.2);
  assert.equal(await page.evaluate(() => window.trackAudio.currentTime),10);
  assert.equal(await page.locator(".singing-snap-overlay").count(),0);
  await page.mouse.up();
  await slider.locator("output").waitFor({state:"detached"});
  assert.ok(Math.abs(await page.evaluate(() => window.trackAudio.currentTime)-40)<.2);
  assert.equal(await page.getByRole("region",{name:"正在演唱"}).getAttribute("data-anchor"),"composer");
});

test("random Guess survives empty filters and Relay keeps over-limit text for explicit exit or chat", async t => {
  const {page,click,calls,input} = await stage(t);
  await page.getByRole("searchbox").fill("不存在的曲目");
  await click("随机猜歌");
  await click("给提示");
  await click("退出");
  await input.fill("接唱《原曲甲》");
  await input.press("Enter");
  await page.getByText(/接唱每句最多 240 字/).waitFor();
  const long = "字".repeat(241);
  await input.fill(long);
  await input.press("Enter");
  await page.getByText(/输入已保留/).waitFor();
  assert.equal(await input.inputValue(),long);
  assert.ok(!calls.some(p => p.endsWith("/relay") || p.endsWith("/chat/send")));
  await click("退出并保留输入");
  assert.equal(await input.inputValue(),long);
  await input.fill("来玩猜歌吧");
  await input.press("Enter");
  await input.fill("只是普通聊天");
  await click("作为聊天发送");
  await t.waitFor(() => assert.equal(calls.filter(p => p === "/api/chat/send").length,1));
  assert.equal(await button(page,"给提示").count(),0);
});

for (const action of ["删除曲目","批量删除","删纯人声"]) {
  test(action+" cancels the announced song before its intro settles", async t => {
    const {page,click,issued} = await stage(t);
    await click("开始演唱");
    await click("停止演唱");
    await page.waitForFunction(() => !!window.emitSong);
    await page.evaluate(cue => {
      window.emitSong({type:"turn_started",turn_id:22,message_id:"intro"});
      window.emitSong({...cue,type:"song_cue",cue_id:"pending",turn_id:22,mode:"acapella",intro_seg_indices:[2]});
      window.emitSong({type:"turn_completed",turn_id:22});
    },issued());
    await button(page,"取消演唱").waitFor();
    await click("设置");
    await selectSettingsTab(page,"songs");
    if (action === "批量删除") await page.getByLabel("选择 原曲甲",{exact:true}).check();
    else {
      await click("展开 原曲甲");
      await page.getByText("曲目信息与高级操作",{exact:true}).click();
    }
    await click(action);
    await click("确认删除");
    await page.waitForFunction(() => window.trackAudio.src === "");
    await page.evaluate(() => window.emitSong({type:"tts_error",turn_id:22,seg_idx:2}));
    assert.equal(await page.locator(".singing-bar").count(),0);
    assert.ok(await page.evaluate(() => window.trackAudio.paused));
  });
}

test("panel-started games park existing chat across hints and never send it as an answer", async t => {
  const {page,click,calls,input} = await stage(t);
  await click("音乐与点歌");
  await input.fill("聊天草稿");
  await click("音乐与点歌");
  await click("点歌");
  await click("随机猜歌");
  await click("给提示");
  assert.equal(await input.inputValue(),"");
  await input.fill("无关内容");
  await input.press("Enter");
  await page.getByText(/还差一点/).waitFor();
  assert.equal(await input.inputValue(),"");
  await click("退出");
  await t.waitFor(async () => assert.equal(await input.inputValue(),"聊天草稿"));
  assert.ok(!calls.includes("/api/chat/send"));
});
