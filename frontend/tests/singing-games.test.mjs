import assert from "node:assert/strict";
import test from "node:test";
import {openApp, selectSettingsTab} from "./support/browser.mjs";

function wav() {
  const b = Buffer.alloc(44 + 16000 * 15);
  b.write("RIFF"); b.writeUInt32LE(b.length-8,4); b.write("WAVEfmt ",8);
  b.writeUInt32LE(16,16); b.writeUInt16LE(1,20); b.writeUInt16LE(1,22);
  b.writeUInt32LE(8000,24); b.writeUInt32LE(16000,28); b.writeUInt16LE(2,32);
  b.writeUInt16LE(16,34); b.write("data",36); b.writeUInt32LE(b.length-44,40);
  return b;
}

async function openGames(t, {enabled=true, relay}={}) {
  const session = {id:"chat",active_branch_id:"main",character_id:"sample",title:"对话"};
  const second = {...session,id:"another",title:"第二间"};
  const song = {id:"one",character_id:"sample",title:"山间晚风",aliases:["山风"],kind:"song",
    full_audio:"full.wav", vocal_audio:"vocal.wav", instrumental_audio:"instrument.wav", duration_s:15,
    vocal_duration_s:15,highlight_start_s:1,highlight_end_s:8,lrc_file:"song.lrc",vocal_status:"ready"};
  const prefs = {spontaneous_enabled:true, spontaneous_cooldown_min:120, default_clip_seconds:20,
    subtitle_enabled:true, relay_enabled:enabled, duet_enabled:enabled};
  const hits = [];
  const page = await openApp(t, {init: () => {
    const BrowserAudioContext = window.AudioContext;
    window.AudioContext = class extends BrowserAudioContext {
      constructor(options) {super({...options, sinkId:{type:"none"}});}
    };
  },api(url, req) {
    const p = url.pathname;
    hits.push(p);
    if (p === "/api/config") {
      if (req.method() === "PATCH") Object.assign(prefs, req.postDataJSON().singing_settings);
      return {json:{active_character_id:"sample",theme_settings:{avatar_adapter_id:"portrait_2d",bg_mode:"plain"},
        quick_replies:[{id:"tired",label:"今天有点累",text:"今天有点累",enabled:true,send_mode:"send"}],
        voice_settings:{},singing_settings:prefs}};
    }
    if (p === "/api/sessions") return {json:{sessions:[session, second]}};
    if (p === "/api/sessions/another") return {json:{session:second,messages:[],branches:[],active_branch_id:"main"}};
    if (p === "/api/chat/send") return {json:{skipped:true}};
    if (p === "/api/sessions/chat") return {json:{session,messages:[],branches:[],active_branch_id:"main"}};
    if (p === "/api/songs") return {json:{songs:[song]}};
    if (p === "/api/songs/separation_status") return {json:{runtime_installed:true,active_song_id:"",queue:[],progress:0}};
    if (p.endsWith("/relay")) return relay?.(req) ?? {json:{start_s:3,end_s:13,track:"vocal"}};
    if (p.endsWith("/lyrics")) return {json:{lyrics:[{time_s:0,text:"山路很长"},{time_s:8,text:"慢慢走"}]}};
    if (p.includes("/audio/")) return {body:wav(),contentType:"audio/wav"};
  }});
  const btn = name => page.getByRole("button",{name,exact:true});
  const input = page.locator("#chat-composer-input");
  await input.waitFor();
  await t.waitFor(() => assert.ok(hits.includes("/api/songs")));
  const open = async () => {
    await btn("音乐与点歌").click();
    const tab = btn("点歌");
    if (await tab.isVisible()) await tab.click();
    await btn("开始演唱").waitFor();
  };
  const say = async text => {await input.fill(text); await input.press("Enter");};
  return {page, btn, open, say, hits, prefs};
}

test("singing together is opt-in per game, and toggling one does not start the other", async t => {
  const {page, btn, open, say, hits, prefs} = await openGames(t,{enabled:false});
  await open();
  assert.equal(await btn("接唱").count(),0);
  assert.equal(await btn("合唱").count(),0);
  await btn("音乐与点歌").click();
  await say("我们一起唱《山间晚风》吧");
  await page.getByText(/合唱默认关闭/).first().waitFor();
  await page.locator(".top-settings").click();
  await selectSettingsTab(page,"songs");
  assert.equal(await page.getByLabel("开启接唱",{exact:true}).isVisible(),false);
  await page.getByText("演唱与处理偏好",{exact:true}).click();
  await page.getByLabel("开启接唱",{exact:true}).check();
  await t.waitFor(()=>assert.equal(prefs.relay_enabled,true));
  assert.equal(prefs.duet_enabled,false);
  await page.keyboard.press("Escape");
  await open();
  assert.equal(await btn("接唱").count(),1);
  assert.equal(await btn("合唱").count(),0);
  assert.ok(!hits.some(p => p.includes("/audio/") || p === "/api/chat/send"));
});

test("discussing or declining a duet never launches an activity", async t => {
  const {page, say, hits} = await openGames(t);
  const input = page.locator("#chat-composer-input");
  let count = 0;
  for (const text of ["合唱版的《山间晚风》真好听", "接唱《山间晚风》有点难", "合唱《山间晚风》就算了吧"]) {
    const sent = page.waitForRequest(req => new URL(req.url()).pathname === "/api/chat/send");
    await say(text);
    assert.equal((await sent).postDataJSON().text, text);
    // The route sees a POST before the skipped response restores its draft.
    await t.waitFor(async () => {
      assert.equal(await input.inputValue(), text);
      assert.ok(await page.locator(".send-circle-btn").isEnabled());
    });
    count++;
    await t.waitFor(() => assert.equal(hits.filter(p=>p === "/api/chat/send").length, count));
  }
  assert.equal(await page.locator(".singing-bar").count(), 0);
  assert.ok(!hits.some(p=>p.includes("/audio/")));
});

test("relay works by text, local playback accepts comments and cancels stale matches", async t => {
  let finish;
  const delayed = new Promise(resolve => {finish=resolve;});
  const {page, btn, open, say, hits} = await openGames(t,{relay(req) {
    return req.postDataJSON().line === "山路很长" ? delayed : undefined;
  }});
  await open();
  await btn("接唱").click();
  await page.getByText(/你先唱或输入/).waitFor();
  for (const [width,height] of [[1440,900],[1024,768],[768,1024],[390,844],[844,390],[380,540]]) {
    await page.setViewportSize({width,height});
    const box = await btn("退出").boundingBox();
    assert.ok(box.x >= 0 && box.x + box.width <= width && box.y + box.height <= height);
    assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth),width);
  }
  await say("山路很长");
  await page.getByText("在找下一句…").waitFor();
  await btn("退出").click();
  finish({json:{start_s:3,end_s:9,track:"vocal"}});
  await say("接唱《山间晚风》");
  await page.getByText(/你先唱或输入/).waitFor();
  assert.ok(!hits.some(p=>p.includes("/audio/")));
  await say("山间有阵风");
  await btn("暂停演唱").waitFor();
  await say("好听！");
  await btn("暂停演唱").waitFor();
  await say("等一下");
  await btn("继续演唱").waitFor();
  await say("继续");
  await btn("暂停演唱").waitFor();
  await say("别唱了");
  await btn("暂停演唱").waitFor({state:"detached"});
  assert.ok(hits.some(p=>p.endsWith("/audio/vocal")));
  assert.ok(!hits.includes("/api/chat/send"));
});

test("relay reserves the composer for lyrics and shows just the selected part", async t => {
  const {page,btn,say,hits} = await openGames(t);
  await btn("今天有点累").waitFor();
  await say("接唱《山间晚风》");
  await page.getByText(/你先唱或输入/).waitFor();
  assert.equal(await btn("今天有点累").count(),0);
  assert.match(await page.locator("#chat-composer-input").getAttribute("placeholder"), /歌词/);
  await page.keyboard.press("Escape");
  await btn("今天有点累").waitFor();
  assert.ok(!hits.some(p => p.endsWith("/relay")));
  await say("接唱《山间晚风》");
  await page.getByText(/你先唱或输入/).waitFor();
  await say("山路很长");
  const live = page.getByRole("region",{name:"正在演唱"});
  await live.getByText("慢慢走").waitFor();
  assert.match(await live.innerText(), /我来接.*1\/1/);
  assert.doesNotMatch(await live.innerText(), /山路很长/);
});

test("guessing rejects denials and multiple titles and drops paused feedback after replay", async t => {
  const {page,btn,say} = await openGames(t);
  await say("来玩猜歌吧");
  await btn("暂停演唱").waitFor();
  await say("暂停");
  await page.getByText("已暂停演唱").first().waitFor();
  await say("再听一遍");
  await btn("暂停演唱").waitFor();
  assert.equal(await page.getByText("已暂停演唱").count(),0);
  for (const answer of ["肯定不是山间晚风","我猜是山间晚风或者别的歌"]) {
    await say(answer);
    await page.getByText(/还差一点/).waitFor();
    assert.equal(await page.getByText(/猜对了/).count(),0);
  }
  await say("是山风吧");
  await page.getByText(/猜对了/).first().waitFor();
  await btn("切换对话").click();
  await page.getByRole("option",{name:/第二间/}).click();
  await t.waitFor(async () => assert.equal(await btn("切换对话").innerText(),"第二间"));
  assert.equal(await page.getByText(/猜对了/).count(),0);
});

test("a title following 答案是 is a guess, but an explicit request reveals the answer", async t => {
  const {page,btn,say} = await openGames(t);
  await say("来玩猜歌吧");
  await btn("暂停演唱").waitFor();
  await say("答案是《别的歌》");
  await page.getByText(/还差一点/).waitFor();
  await say("答案是《山间晚风》");
  await page.getByText(/猜对了/).first().waitFor();
  await say("来玩猜歌吧");
  await btn("暂停演唱").waitFor();
  await say("揭晓答案吧");
  await page.getByText("答案是《山间晚风》。", {exact:true}).first().waitFor();
});

test("a replacement lyric supersedes a slow relay even when the original response arrives late", async t => {
  const first = Promise.withResolvers(), second = Promise.withResolvers();
  const lines = [];
  t.after(() => { first.resolve({json:{}}); second.resolve({json:{}}); });
  const {page, btn, open, say, hits} = await openGames(t,{relay(req) {
    lines.push(req.postDataJSON().line);
    return lines.length === 1 ? first.promise : second.promise;
  }});
  // A response that has already reached the browser can still resolve after abort.
  await page.evaluate(() => {
    const fetch = window.fetch.bind(window);
    window.fetch = async (url, options) => {
      if (!String(url).includes("/relay") || window.originalMatch) return fetch(url, options);
      window.originalMatch = options.signal;
      const reply = await fetch(url, {...options, signal:undefined});
      const result = await reply.json();
      window.firstDelivered = true;
      return {ok:true, json:async()=>result};
    };
  });
  await open();
  await btn("接唱").click();
  await say("山路很长");
  await page.getByText("在找下一句…").waitFor();
  await t.waitFor(() => assert.equal(lines.length, 1));
  await say("更正后的歌词");
  await t.waitFor(() => assert.deepEqual(lines, ["山路很长", "更正后的歌词"]));
  await page.getByText(/已用新歌词替换上一句/).waitFor();
  assert.equal(await page.evaluate(() => window.originalMatch.aborted), true);
  first.resolve({json:{start_s:1,end_s:7,track:"full"}});
  await page.waitForFunction(() => window.firstDelivered);
  await page.getByText(/已用新歌词替换上一句/).waitFor();
  second.resolve({json:{start_s:3,end_s:13,track:"vocal"}});
  await btn("暂停演唱").waitFor();
  assert.ok(hits.some(p => p.endsWith("/audio/vocal")));
  assert.ok(!hits.some(p => p.endsWith("/audio/full") || p === "/api/chat/send"));
});

test("duet uses backing track and lyrics, guessing hides both title and lyrics", async t => {
  const {page,btn,say,hits} = await openGames(t);
  await say("和我合唱《山间晚风》");
  const live = page.getByRole("region",{name:"正在演唱"});
  await live.getByText("山路很长").waitFor();
  await t.waitFor(()=>assert.ok(hits.some(p=>p.endsWith("/audio/instrumental"))));
  await btn("停止演唱").click();
  await say("来玩猜歌吧");
  await live.getByText("猜猜是哪首歌").waitFor();
  assert.doesNotMatch(await live.innerText(),/山间晚风|山路很长/);
  await say("我猜是山风");
  await page.getByText(/猜对了/).first().waitFor();
  assert.equal(await live.count(),0);
  assert.ok(!hits.includes("/api/chat/send") && !hits.includes("/api/songs/event"));
});
