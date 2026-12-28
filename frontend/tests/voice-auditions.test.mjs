import assert from "node:assert/strict";
import test from "node:test";
import { openApp, selectSettingsTab } from "./support/browser.mjs";

function silence() {
  const wav = Buffer.alloc(16000 * 2 * 5 + 44);
  wav.write("RIFF"); wav.writeUInt32LE(wav.length - 8, 4);
  wav.write("WAVEfmt ", 8); wav.writeUInt32LE(16, 16);
  wav.writeUInt16LE(1, 20); wav.writeUInt16LE(1, 22); wav.writeUInt32LE(16000, 24);
  wav.writeUInt32LE(32000, 28); wav.writeUInt16LE(2, 32); wav.writeUInt16LE(16, 34);
  wav.write("data", 36); wav.writeUInt32LE(wav.length - 44, 40);
  return wav;
}

const sample = name => ({audio_url:"/api/audio/" + name + ".wav", duration_ms:5000, emotion_id:name});

async function voice(t, api, viewport={width:390,height:844}, recipeError) {
  const presets = ["warm","soft"].map((id,i)=>({id, label:i ? "轻声" : "自然", default_speed:1, anchor_alpha:.5}));
  const config={theme_settings:{avatar_adapter_id:"portrait_2d"},voice_settings:{tts_engine:"gsv"}};
  const page = await openApp(t, {viewport, hasTouch: viewport.width <= 768, init:()=>{
    const fetch = window.fetch;
    window.previews = []; window.aborts = []; window.audioReads = [];
    // Keep Chrome's real decoder, sources and playback clock. Isolated profiles
    // must not contend for the machine's physical output device.
    window.played = 0;
    window.AudioContext = class extends window.AudioContext {
      constructor(options) { super({...options, sinkId:{type:"none"}}); }
      createBufferSource() {
        const source = super.createBufferSource();
        const start = source.start.bind(source);
        source.start = (...args) => { start(...args); window.played++; };
        return source;
      }
    };
    window.fetch = (input, params) => {
      const url = new URL(input,location.href);
      if (url.pathname.startsWith("/api/emotions/audition")) {
        window.previews.push(url.searchParams.get("pack"));
        params?.signal?.addEventListener("abort",()=>window.aborts.push(url.pathname), {once:true});
      }
      if (url.pathname.endsWith(".wav")) window.audioReads.push(url.pathname);
      return fetch(input,params);
    };
  }, api(url, request) {
    if(url.pathname==="/api/characters/active")return {json:{id:"sample",display_name:"测试角色",app_title:"测试酒馆",
      default_emotion:"warm",soundboard_labels:{"laugh":"轻笑"}}};
    if(url.pathname==="/api/config"){
      if(request.method()==="PATCH")Object.assign(config.voice_settings,request.postDataJSON().voice_settings);
      return {json:config};
    }
    if(url.pathname==="/api/emotions")return {json:{presets,recipe_error:recipeError}};
    if(url.pathname==="/api/health")return {json:{tts_ready:true,tts_engine:"gsv",is_ascii_path:true}};
    if(url.pathname==="/api/soundboard")return {json:{clips:{laugh:["laugh_01.wav"],other:["alternate.wav"]}}};
    if(url.pathname.endsWith(".wav"))return {contentType:"audio/wav",body:silence()};
    return api?.(url,request);
  }});
  await page.getByRole("button",{name:"设置",exact:true}).click();
  await selectSettingsTab(page,"voice");
  await page.locator(".voice-engine-options button[aria-pressed=true]").filter({hasText:"GPT-SoVITS"}).waitFor();
  await page.locator(".advanced-summary").first().click();
  return page;
}

test("a long spoken line wraps on the phone and the global timbre control has its own label", async t=>{
  const page = await voice(t);
  const line = page.getByRole("textbox",{name:"单句试听台词"});
  await line.fill("今晚收工以后，要不要一起沿着河边散散步？听说桥那边的桂花这两天刚刚开，风一吹就能闻到了。");
  await line.scrollIntoViewIfNeeded();
  assert.ok(await line.evaluate(e=>e.clientWidth>=e.scrollWidth-1 && e.clientHeight>=e.scrollHeight-1));
  const enable=page.getByRole("checkbox",{name:"统一原声音色占比"});
  const range=page.getByRole("slider",{name:"统一原声音色占比",exact:true});
  assert.equal(await range.isDisabled(),true);
  const patch=page.waitForRequest(r=>r.method()==="PATCH" && r.url().endsWith("/api/config"));
  await enable.check();
  assert.equal((await patch).postDataJSON().voice_settings.anchor_alpha_override,.5);
  assert.equal(await range.isEnabled(),true);
  assert.ok(await range.evaluate(e=>e.clientWidth >= e.parentElement.clientWidth-1));
});

test("switching previews cancels the slow one and only the newest audio is played", async t=>{
  const first = Promise.withResolvers();
  const page = await voice(t,(url,request)=>{
    if(url.pathname === "/api/emotions/audition") {
      return request.postDataJSON().emotion_id==="warm" ? first.promise : {json:sample("soft")};
    }
  });
  try {
    const dialog=page.getByRole("dialog",{name:"设置"});
    await dialog.getByRole("button",{name:"试听",exact:true}).first().click();
    await page.waitForFunction(()=>window.previews.length===1);
    await dialog.getByRole("button",{name:"试听",exact:true}).last().click();
    await page.waitForFunction(()=>window.audioReads.length>0);
    assert.deepEqual(await page.evaluate(()=>window.aborts),["/api/emotions/audition"]);
    assert.deepEqual(await page.evaluate(()=>window.previews),["sample","sample"]);
  } finally { first.resolve({json:sample("warm")}); }
  await page.waitForFunction(()=>window.played===1);
  await page.waitForTimeout(180);
  assert.deepEqual(await page.evaluate(()=>window.audioReads),["/api/audio/soft.wav"]);
  await page.getByRole("button",{name:"停止试听",exact:true}).click();
  await page.getByRole("button",{name:"停止试听",exact:true}).waitFor({state:"hidden"});
});

test("a playing preview reports its activity until the listener stops it", async t=>{
  const page = await voice(t, url => url.pathname === "/api/emotions/audition" ? {json:sample("warm")} : undefined);
  const audio = Promise.withResolvers();
  await page.route("**/api/audio/warm.wav", async route => {
    await audio.promise;
    await route.fallback();
  });
  const presence = active => page.waitForRequest(request =>
    request.url().endsWith("/api/voice/playback-presence") && request.postDataJSON().active === active);
  const start = presence(true);
  await page.getByRole("button",{name:"试听",exact:true}).first().click();
  const started = (await start).postDataJSON();
  try {
    await page.waitForFunction(()=>window.audioReads.length===1);
    await page.getByRole("button",{name:"停止试听",exact:true}).waitFor();
    assert.equal(await page.evaluate(()=>window.played),0);
  } finally { audio.resolve(); }
  await page.waitForFunction(()=>window.played === 1);
  const stop = presence(false);
  await page.getByRole("button",{name:"停止试听",exact:true}).click();
  const stopped = (await stop).postDataJSON();
  assert.equal(stopped.client,started.client);
  assert.ok(stopped.sequence > started.sequence);
  assert.deepEqual(Object.keys(started).sort(),["active","client","sequence"]);
});

test("closing settings cancels a pending pair and never reopens the conversation audio queue", async t=>{
  const pair = Promise.withResolvers();
  const page = await voice(t,url=>url.pathname.endsWith("/audition_transition") ? pair.promise : undefined,
    {width:1024,height:768});
  try {
    await page.getByRole("button",{name:/生成并播放/}).click();
    await page.waitForFunction(()=>window.previews.length===1);
    await page.getByRole("button",{name:"完成",exact:true}).click();
    await page.getByRole("dialog",{name:"设置"}).waitFor({state:"hidden"});
    assert.deepEqual(await page.evaluate(()=>window.aborts),["/api/emotions/audition_transition"]);
  } finally {
    pair.resolve({json:{first:sample("a"),second_raw:sample("b"),second_smoothed:sample("smooth"),smoothing:.4}});
  }
  await page.waitForTimeout(220);
  assert.deepEqual(await page.evaluate(()=>window.audioReads),[]);
  assert.equal(await page.evaluate(()=>window.played),0);
});

test("the pack labels its soundboard and slow previews can be cancelled without leaving the drawer", async t=>{
  const pending = Promise.withResolvers();
  const page=await voice(t,url=>url.pathname.endsWith("/audition") ? pending.promise : undefined);
  try {
    await page.getByRole("button",{name:"试听",exact:true}).first().click();
    await page.waitForFunction(()=>window.previews.length===1);
    await page.getByRole("button",{name:"取消合成",exact:true}).click({timeout:1800});
    const sound=page.getByRole("button",{name:"轻笑",exact:true});
    assert.match(await sound.getAttribute("title"),/sfx:laugh/);
    await page.getByRole("button",{name:"other",exact:true}).waitFor();
    await sound.click();
    await page.waitForFunction(()=>window.audioReads.length>0);
    assert.deepEqual(await page.evaluate(()=>window.aborts),["/api/emotions/audition"]);
  } finally { pending.resolve({json:sample("warm")}); }
  await page.waitForFunction(()=>window.played===1);
  await page.waitForTimeout(150);
  assert.deepEqual(await page.evaluate(()=>window.audioReads),["/assets/pack/soundboard/laugh_01.wav"]);
});

test("an unreadable override is protected until the user explicitly backs it up and restores defaults", async t=>{
  const writes = [];
  const page = await voice(t,(url,request)=>{
    if(request.method()==="POST" && url.pathname.endsWith("/reset_override")) {
      writes.push(url.searchParams.get("pack"));
      return {json:{presets:[{id:"warm",label:"自然",anchor_alpha:.45,default_speed:1}]}};
    }
  },undefined,"override");
  const panel=page.getByRole("dialog",{name:"设置"});
  await panel.getByText(/自定义情绪配方.*保留/).waitFor({timeout:2000});
  assert.equal(await panel.getByRole("button",{name:"保存",exact:true}).first().isDisabled(),true);
  assert.deepEqual(writes,[]);
  await panel.getByRole("button",{name:"备份并还原默认配方"}).click();
  await panel.getByText(/已备份.*还原/).waitFor({timeout:2000});
  assert.deepEqual(writes,["sample"]);
  assert.equal(await panel.getByRole("button",{name:"保存",exact:true}).first().isEnabled(),true);
  assert.equal(await panel.locator(".voice-recipe").count(),1);
});

test("failed emotion writes keep the edited controls retryable and stay scoped to their character",async t=>{
  const calls=[], errors=[];
  const page=await voice(t,(url,request)=>{
    if(request.method()==="PUT"||url.pathname.endsWith("/reset_override")){
      calls.push([request.method(),url.searchParams.get("pack")]);
      return {status:503,json:{detail:"private machine location"}};
    }
  });
  page.on("pageerror",e=>errors.push(e.message));
  const panel=page.getByRole("dialog",{name:"设置"});
  await panel.getByRole("button",{name:"保存",exact:true}).first().click();
  await panel.getByText(/情绪.*保存失败|保存情绪.*失败/).waitFor({timeout:2200});
  await panel.getByRole("button",{name:"还原默认配方"}).click();
  await panel.getByText(/还原.*失败/).waitFor({timeout:2200});
  assert.deepEqual(calls,[["PUT","sample"],["POST","sample"]]);
  assert.deepEqual(errors,[]);
  assert.doesNotMatch(await panel.innerText(),/private machine/);
});
