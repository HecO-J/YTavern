import assert from "node:assert/strict";
import test from "node:test";
import { openApp, selectSettingsTab } from "./support/browser.mjs";

const session = {id:"room", title:"雨天", active_branch_id:"main", character_id:"sample"};
const turn = {turn_id:9, message_id:"reply", swipe_id:"voice", branch_id:"main"};
const message = {id:"reply", session_id:session.id, branch_id:session.active_branch_id, seq:1, role:"assistant", active_swipe_index:0,
  swipes:[{id:"voice", swipe_index:0, display_text:"雨停了。", raw_content:"雨停了。", segments:[]}]};

async function room(t, read, voiceReady = !!read) {
  const stops = [], audio = [];
  const page = await openApp(t, {
    init: () => {
      const ActualContext = window.AudioContext;
      window.AudioContext = class extends ActualContext {
        constructor(options) { super({...options, sinkId:{type:"none"}}); }
      };
      window.EventSource = class {
        constructor(){
          window.pushEvent = data=>this.onmessage?.({data:JSON.stringify(data)});
          window.disconnectEvents = ()=>this.onerror?.({});
        }
        close() {}
      };
    }, api(url, request) {
      if(url.pathname==="/api/health")return {json:{tts_ready:voiceReady,tts_engine:voiceReady?"gsv":null,is_ascii_path:true}};
      if(url.pathname==="/api/sessions")return {json:{sessions:[session]}};
      if(url.pathname==="/api/sessions/room")return {json:{session,branches:[],messages:[message]}};
      if(url.pathname==="/api/voice/synthesize")return read?.(request);
      if(url.pathname==="/api/chat/abort"){
        stops.push(request.postDataJSON());
        return {json:{ok:true,epoch:3}};
      }
      if(url.pathname.startsWith("/api/audio/"))audio.push(url.pathname);
    }
  });
  await page.waitForFunction(()=>!!window.pushEvent);
  const stop=page.getByRole("button",{name:"停止",exact:true});
  const waiting=page.getByText("准备朗读…",{exact:true});
  const emit=data=>page.evaluate(packet=>window.pushEvent(packet),{...turn,...data});
  return {page,emit,stops,stop,waiting,audio};
}

test("the wait after an audible clip identifies the next sentence until stopped", async t => {
  const {page, emit, stop, waiting} = await room(t);
  await page.evaluate(() => {
    window.AudioContext.prototype.decodeAudioData = async function() { return this.createBuffer(1, 1600, 16000); };
  });
  await emit({type:"turn_started",tts_expected:true});
  await emit({type:"turn_completed",speech_plan:[1,2],last_voice_seg_idx:2});
  await waiting.waitFor({timeout:1800});
  await emit({type:"segment_ready",seg_idx:1,audio_url:"/api/audio/first.wav"});
  const gap = page.getByText("等下一句…", {exact:true});
  await gap.waitFor({timeout:3000});
  await stop.click();
  await gap.waitFor({state:"hidden",timeout:1800});
  assert.equal(await waiting.count(),0);
});

test("an unavailable engine opens voice settings before requesting synthesis",async t=>{
  let requested = false;
  const {page}=await room(t,()=>{ requested = true; },false);
  await page.locator(".message-floor").first().hover();
  await page.getByRole("button",{name:"朗读",exact:true}).first().click();
  await page.getByText(/当前无法合成新语音/).waitFor();
  assert.equal(requested,false);
});

test("after the last token the pending voice can still be stopped without truncating text",async t=>{
  const {page,emit,stops,stop,waiting,audio}=await room(t);
  await emit({type:"turn_started",tts_expected:true});
  await emit({type:"speech_plan",segments:[1,3]});
  await emit({type:"turn_completed",speech_plan:[1,3],last_voice_seg_idx:3,display_text:"雨停了。"});
  await waiting.waitFor({timeout:1800});
  await page.locator('.composer-textarea').fill("下一条");
  assert.equal(await page.getByRole("button",{name:"发送消息"}).isEnabled(),true);
  await stop.click();
  await page.waitForTimeout(80);
  assert.equal(stops.length,1);
  assert.equal(stops[0].turn_id,9);
  assert.equal(stops[0].truncated_message_id,undefined);
  await emit({type:"segment_ready",seg_idx:1,audio_url:"/api/audio/late.wav"});
  await page.waitForTimeout(100);
  assert.deepEqual(audio,[]);
  assert.equal(await stop.count(),0);
  assert.equal(await waiting.count(),0);
  await page.getByText("雨停了。",{exact:true}).first().waitFor();
});

test("failed and skipped segments cannot leave a phantom stop control",async t=>{
  const {emit,stop,waiting}=await room(t);
  await emit({type:"turn_started",tts_expected:true});
  await emit({type:"tts_error",seg_idx:1,error:"busy"});
  await emit({type:"turn_completed",speech_plan:[1,4],last_voice_seg_idx:4});
  await waiting.waitFor({timeout:1800});
  await emit({type:"tts_error",seg_idx:4,error:"busy"});
  await stop.waitFor({state:"hidden",timeout:1800});
  assert.equal(await waiting.count(),0);
  await emit({type:"turn_started",turn_id:10,tts_expected:true});
  await emit({type:"turn_completed",turn_id:10,speech_plan:[],last_voice_seg_idx:0});
  assert.equal(await stop.count(),0);
});

test("escape stops a manual re-read even before the synthesis acknowledgement arrives",async t=>{
  const result = Promise.withResolvers();
  const requested = Promise.withResolvers();
  const {page,emit,stops,stop,waiting,audio}=await room(t,request=>{
    requested.resolve(request.postDataJSON().playback_client);
    return result.promise;
  });
  try {
    await page.locator(".message-floor").first().hover();
    await page.getByRole("button",{name:"朗读",exact:true}).first().click();
    await waiting.waitFor({timeout:1800});
    await page.keyboard.press("Escape");
    await stop.waitFor({state:"hidden",timeout:1800});
    assert.equal(stops.length,0);
    const client = await requested.promise;
    assert.ok(client);
    await emit({type:"segment_ready",playback_client:client,seg_idx:1,audio_url:"/api/audio/raced.wav"});
    await page.waitForTimeout(100);
    assert.deepEqual(audio,[]);
  } finally {
    result.resolve({json:{turn_id:9,epoch:2,queued_segments:3}});
  }
  await page.waitForTimeout(160);
  assert.equal(stops[0]?.turn_id,9);
  await emit({type:"segment_ready",seg_idx:1,audio_url:"/api/audio/ignored.wav"});
  await page.waitForTimeout(100);
  assert.deepEqual(audio,[]);
  assert.equal(await stop.count(),0);
});

test("overlapping re-reads of the same line only play the last selection, even before acknowledgement",async t=>{
  const first = Promise.withResolvers(), second = Promise.withResolvers();
  const clients = [];
  const {page,emit,audio,waiting}=await room(t,request=>{
    clients.push(request.postDataJSON().playback_client);
    return clients.length===1 ? first.promise : second.promise;
  });
  try {
    const read=page.getByRole("button",{name:"朗读",exact:true}).first();
    for (let i=0;i<2;i++) {
      await page.locator(".message-floor").first().hover();
      await read.click();
      await page.waitForTimeout(80);
    }
    assert.equal(clients.length,2);
    await emit({type:"tts_error",turn_id:9,playback_client:clients[0],seg_idx:2,error:"cancelled"});
    await emit({type:"segment_ready",turn_id:9,playback_client:clients[0],seg_idx:1,audio_url:"/api/audio/old.wav"});
    await emit({type:"segment_ready",turn_id:10,playback_client:clients[1],seg_idx:1,audio_url:"/api/audio/new.wav"});
    await page.waitForTimeout(140);
    assert.deepEqual(audio,["/api/audio/new.wav"]);
    assert.equal(await page.getByText("朗读失败，可以继续看文字。").count(),0);
  } finally {
    second.resolve({json:{turn_id:10,epoch:3,queued_segments:1}});
    first.resolve({json:{turn_id:9,epoch:2,queued_segments:2}});
  }
  await waiting.waitFor({state:"hidden",timeout:1800});
});

test("the stop button cancels a busy synthesis queue before the HTTP request completes",async t=>{
  const result=Promise.withResolvers(), requested=Promise.withResolvers();
  const {page,emit,stops,stop,waiting}=await room(t,request=>{
    requested.resolve(request.postDataJSON().playback_client);
    return result.promise;
  });
  try {
    await page.locator(".message-floor").first().hover();
    await page.getByRole("button",{name:"朗读",exact:true}).first().click();
    const client=await requested.promise;
    await emit({type:"reading_started",turn_id:26,playback_client:client});
    await waiting.waitFor({timeout:1800});
    await stop.click();
    await page.waitForTimeout(150);
    assert.equal(stops[0]?.turn_id,26);
    assert.equal(await waiting.count(),0);
  } finally {
    result.resolve({status:503,json:{detail:"朗读已取消。"}});
  }
  await page.waitForTimeout(150);
  assert.equal(await page.getByText(/朗读已取消|朗读失败/).count(),0);
});

test("a line with only stage directions explains why there is no audio",async t=>{
  const {page,stop}=await room(t,()=>({json:{turn_id:11,epoch:1,queued_segments:0}}));
  await page.locator(".message-floor").first().hover();
  await page.getByRole("button",{name:"朗读",exact:true}).first().click();
  await page.getByText("这条消息没有可朗读的内容。",{exact:true}).first().waitFor({timeout:1800});
  assert.equal(await stop.count(),0);
});

test("engine changes in another window and reconnects keep the selected mode accurate",async t=>{
  const {page,emit}=await room(t);
  await page.getByRole("button",{name:"设置",exact:true}).click();
  await selectSettingsTab(page,"voice");
  const selected=page.locator(".voice-engine-options button[aria-pressed=true]");
  await selected.waitFor();
  assert.match(await selected.innerText(), /纯文字.+已选/s);
  await emit({type:"voice_state",ready:true,engine:"gsv"});
  await selected.filter({hasText:"GPT-SoVITS"}).waitFor({timeout:1800});
  await emit({type:"connected",voice_state:{ready:true,engine:"cosyvoice3"}});
  await selected.filter({hasText:"CosyVoice 3"}).waitFor({timeout:1800});
  await emit({type:"voice_state",ready:false,engine:null});
  await selected.filter({hasText:"纯文字"}).waitFor({timeout:1800});
});

for(const loss of ["disconnect","stream_resync","speech_stopped","new reply elsewhere"]) {
  test("lost voice work clears the stop control and rejects delayed audio on "+loss,async t=>{
    const {page,emit,stop,waiting,audio}=await room(t);
    await emit({type:"turn_started",tts_expected:true});
    await emit({type:"turn_completed",speech_plan:[1,2],last_voice_seg_idx:2});
    await waiting.waitFor({timeout:1800});
    if(loss==="disconnect") await page.evaluate(()=>window.disconnectEvents());
    else if(loss==="new reply elsewhere") {
      await emit({type:"turn_started",turn_id:10,playback_client:"other",message_id:"other",swipe_id:"else"});
      await emit({type:"turn_completed",turn_id:10,last_voice_seg_idx:0});
    } else await emit({type:loss});
    await stop.waitFor({state:"hidden",timeout:1600});
    await emit({type:"segment_ready",seg_idx:1,audio_url:"/api/audio/late.wav"});
    await page.waitForTimeout(100);
    assert.deepEqual(audio,[]);
    assert.equal(await waiting.count(),0);
  });
}
