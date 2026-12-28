import assert from "node:assert/strict";
import test from "node:test";
import {openApp} from "./support/browser.mjs";

const song = {id:"one", character_id:"sample", title:"山间晚风", aliases:["夜风"], kind:"song",
  full_audio:"full.wav", vocal_audio:"vocal.wav", duration_s:8, vocal_duration_s:8,
  highlight_start_s:0, highlight_end_s:2, lrc_file:"song.lrc", vocal_status:"ready"};

function silence() {
  const b = Buffer.alloc(44 + 16000 * 8);
  b.write("RIFF"); b.writeUInt32LE(b.length-8,4); b.write("WAVEfmt ",8);
  b.writeUInt32LE(16,16); b.writeUInt16LE(1,20); b.writeUInt16LE(1,22);
  b.writeUInt32LE(8000,24); b.writeUInt32LE(16000,28); b.writeUInt16LE(2,32);
  b.writeUInt16LE(16,34); b.write("data",36); b.writeUInt32LE(b.length-44,40);
  return b;
}

async function fixture(t, songs=[song]) {
  const session = {id:"chat",active_branch_id:"main",character_id:"sample",title:"对话"};
  const sessions=[session,{...session,id:"other",title:"另一间"}];
  const hits = [];
  const page = await openApp(t,{init:()=>{
    window.gameTimers = {};
    const schedule=window.setTimeout;
    window.setTimeout=(fn,ms,...args)=>{
      if (ms===60000 || ms===75000) window.gameTimers[ms]=fn;
      return schedule(fn,ms,...args);
    };
    const NativeContext=window.AudioContext;
    window.AudioContext=class extends NativeContext {
      constructor(options){super({...options,sinkId:{type:"none"}});}
    };
    navigator.mediaDevices.getUserMedia=()=>{window.micRequested=true;throw Error("unexpected microphone");};
  },api({pathname:p},req) {
    hits.push(p);
    if (p==="/api/config") return {json:{active_character_id:"sample",theme_settings:{},voice_settings:{},singing_settings:{relay_enabled:true}}};
    if (p==="/api/sessions") return {json:{sessions}};
    if (p.startsWith("/api/sessions/")) return {json:{session:sessions.find(s=>p.endsWith("/"+s.id)),messages:[],branches:[],active_branch_id:"main"}};
    if (p==="/api/songs") return {json:{songs}};
    if (p.endsWith("/relay")) return {json:{start_s:0,end_s:0.5,track:"vocal"}};
    if (p.endsWith("/lyrics")) return {json:{lyrics:[]}};
    if (p.endsWith("/cue")) return {json:{...req.postDataJSON(),song_id:"one",cue_id:"manual",title:song.title,
      start_s:0,end_s:8,audio_url:"/api/songs/one/audio/full",vocal_clip_key:"",intro_seg_indices:[]}};
    if (p.includes("/audio/")) return {body:silence(),contentType:"audio/wav"};
  }});
  const button=name=>page.getByRole("button",{name,exact:true});
  const input=page.locator("#chat-composer-input");
  await input.waitFor();
  await t.waitFor(()=>assert.ok(hits.includes("/api/songs")));
  const say=async text=>{await input.fill(text);await input.press("Enter");};
  const open=async()=>{
    await button("音乐与点歌").click();
    await button("点歌").click();
    await button("开始演唱").waitFor();
  };
  return {page,input,say,button,hits,open};
}

test("guess supports hint, replay, reveal, next and a local full playback",async t=>{
  const {page,say,button,hits}=await fixture(t);
  await say("来玩猜歌吧");
  await button("给提示").click();
  await page.getByText(/歌名有 4 个字/).waitFor();
  assert.doesNotMatch(await page.locator(".singing-bar").innerText(),/山间晚风/);
  await button("再听").click();
  await button("暂停演唱").waitFor();
  await button("揭晓").click();
  await button("下一题").click();
  await say("我猜是夜风");
  await page.getByText(/猜对了/).waitFor();
  await button("听完整首").click();
  await t.waitFor(()=>assert.ok(hits.includes("/api/songs/one/audio/full")));
  assert.ok(!hits.some(path=>/chat\/send|\/cue$|songs\/event|memory/.test(path)));
  assert.equal(await page.evaluate(()=>!!window.micRequested),false);
});

test("guess replays only complete requests and preserves longer chat as a draft",async t=>{
  const {page,say,button,input}=await fixture(t);
  await say("来玩猜歌吧");
  for (const replay of ["再听","再放一遍","重听","再听一次"]) {
    await button("给提示").click();
    await page.getByText(/歌名有 4 个字/).waitFor();
    await say(replay);
    await button("暂停演唱").waitFor();
  }
  await say("再来讲一个故事吧");
  await page.getByText(/还差一点/).waitFor();
  await page.evaluate(()=>window.gameTimers[75000]());
  await button("恢复到输入框").click();
  assert.equal(await input.inputValue(),"再来讲一个故事吧");
});

test("timeout warning is non-destructive and draft recovery never sends or overwrites",async t=>{
  const {page,say,input,button,hits}=await fixture(t);
  await say("来玩猜歌吧");
  await say("我原本想聊聊今天的事");
  await page.getByText(/还差一点/).waitFor();
  await page.evaluate(()=>window.gameTimers[60000]());
  await page.getByText(/还有约 15 秒/).waitFor();
  await input.fill("后来写的");
  await page.evaluate(()=>window.gameTimers[75000]());
  await button("恢复到输入框").click();
  assert.equal(await input.inputValue(),"后来写的\n我原本想聊聊今天的事");
  assert.ok(!hits.includes("/api/chat/send"));
});

test("relay can continue twice without starting a microphone or a chat turn",async t=>{
  const {page,say,button,hits}=await fixture(t);
  await say("接唱《山间晚风》");
  for (let i=0;i<2;i++) {
    await page.getByText(/你先唱或输入/).waitFor();
    await say("换一句歌词");
    await button("继续接唱").click();
  }
  assert.equal(hits.filter(p=>p.endsWith("/relay")).length,2);
  assert.ok(!hits.includes("/api/chat/send") && !hits.includes("/api/songs/event"));
  assert.equal(await page.evaluate(()=>!!window.micRequested),false);
});

test("alias search, manual short queue, recent picks, context reset and track shortcut",async t=>{
  const {page,button,hits,open}=await fixture(t,[song,{...song,id:"two",title:"竹林",aliases:["bamboo"],vocal_audio:"",lrc_file:""}]);
  await open();
  const search=page.getByRole("searchbox");
  await search.fill("ＢＡＭＢＯＯ");
  await button("管理这首歌").waitFor();
  await search.fill("夜风");
  await button("接着唱").click();
  assert.ok(!hits.some(p=>p.endsWith("/cue")));
  await page.getByText(/下一首 · 山间晚风/).click();
  await button("播放下一首").click();
  await t.waitFor(()=>assert.equal(hits.filter(p=>p.endsWith("/cue")).length,1));
  await button("开始演唱").waitFor({state:"detached"});
  await button("停止演唱").click();
  await open();
  await page.getByText("最近点过").waitFor();
  await button("接着唱").click();
  await button("音乐与点歌").click();
  await button("切换对话").click();
  await page.getByRole("option",{name:/另一间/}).click();
  await t.waitFor(async()=>assert.equal(await button("切换对话").innerText(),"另一间"));
  await open();
  assert.equal(await page.getByText(/最近点过|下一首 ·/).count(),0);
  await search.fill("竹林");
  await button("管理这首歌").click();
  await button("收起 竹林").waitFor();
});
