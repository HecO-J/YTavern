import assert from "node:assert/strict";
import test from "node:test";
import {openApp} from "./support/browser.mjs";

async function room(t,{auto=false,remote=false,touch=false,transcribe,send}={}) {
  const s = {id:"room",title:"试聊",character_id:"sample",active_branch_id:"main"};
  const uploads = [], sends = [], aborts = [];
  const page = await openApp(t,{
    hasTouch:touch, viewport:touch ? {width:390,height:844} : undefined,
    init:()=>{
      window.EventSource = class {
        constructor(){ window.emit = data=>this.onmessage?.({data:JSON.stringify(data)}); }
        close(){}
      };
      window.mics = window.starts = 0;
      window.stops = [];
      navigator.mediaDevices.getUserMedia = async () => {
        if (window.deny) throw new DOMException("denied","NotAllowedError");
        if (window.delayPermission) await new Promise(resolve=>window.grant=resolve);
        window.mics++;
        return {getTracks:()=>[{stop(){window.mics--;}}]};
      };
      window.MediaRecorder = class {
        static isTypeSupported(){return true;}
        state = "inactive";
        onstart = null;
        start(){
          if (window.failStart) throw new DOMException("busy","NotReadableError");
          this.id = ++window.starts;
          this.state = "recording";
          queueMicrotask(()=>window.encoderError ? this.onerror?.() : this.onstart?.());
        }
        stop(){
          this.state = "inactive";
          const finish = () => {
            this.ondataavailable?.({data:new Blob([new Uint8Array(512*this.id)])});
            this.onstop?.();
          };
          if (window.deferStop) window.stops.push(finish);
          else setTimeout(finish,0);
        }
      };
    },
    api({pathname:p},req) {
      if (p === "/api/remote/session" && remote) return {json:{remote,authenticated:true,permission:"chat_only"}};
      if (p === "/api/config") return {json:{theme_settings:{avatar_adapter_id:"portrait_2d"},
        voice_settings:{asr_enabled:true,asr_auto_send:auto}}};
      if (p === "/api/health") return {json:{asr_ready:true,tts_ready:false,is_ascii_path:true}};
      if (p === "/api/sessions") return {json:{sessions:[s,{...s,id:"other",title:"另一个房间"}]}};
      if (p === "/api/sessions/other") return {json:{session:{...s,id:"other",title:"另一个房间"},messages:[],branches:[]}};
      if (p === "/api/sessions/room") return {json:{session:s,messages:[],branches:[]}};
      if (p === "/api/voice/asr") {
        uploads.push(req.postDataBuffer().length);
        return transcribe?.(uploads.length) ?? {json:{text:"第二句"}};
      }
      if (p === "/api/chat/send") {
        sends.push(req.postDataJSON());
        return send?.() ?? {json:{turn_id:11}};
      }
      if (p === "/api/chat/abort") {aborts.push(req.postDataJSON());return {json:{ok:true,epoch:1}};}
    },
  });
  const mic = page.locator(".mic-hold-btn"), input = page.locator("#chat-composer-input");
  await mic.waitFor();
  const speak = async () => {
    await mic.hover();
    await page.mouse.down();
    await page.locator(".mic-hold-btn.is-recording").waitFor();
    await page.waitForTimeout(230);
    await page.mouse.up();
  };
  const busy = () => page.evaluate(()=>window.emit({type:"turn_started",turn_id:10,message_id:"m",swipe_id:"s"}));
  return {page,input,mic,busy,speak,uploads,sends,aborts};
}

test("re-press queues one more recording without cancelling or reordering the first upload",async t=>{
  const first = Promise.withResolvers();
  const {page,input,mic,speak,uploads} = await room(t,{transcribe:n=>n===1?first.promise:undefined});
  try {
    await speak();
    await t.waitFor(()=>assert.equal(uploads.length,1));
    await speak();
    await t.waitFor(async()=>assert.ok(await mic.isDisabled()));
    assert.equal(uploads.length,1);
    assert.equal(await page.evaluate(()=>window.mics),0);
  } finally { first.resolve({json:{text:"第一句"}}); }
  await t.waitFor(async()=>assert.equal(await input.inputValue(),"第一句 第二句"));
  assert.equal(uploads.length,2);
});

test("permission and recorder failures leave the response alone, successful start interrupts once",async t=>{
  const {page,mic,busy,speak,aborts} = await room(t);
  await busy();
  for (const failure of ["deny","failStart","encoderError"]) {
    await page.evaluate(key=>{window.deny=window.failStart=false; window[key]=true;},failure);
    await mic.click();
    await page.locator(".composer-notice").waitFor();
    assert.equal(aborts.length,0);
    assert.equal(await page.evaluate(()=>window.mics),0);
  }
  await page.evaluate(()=>{window.encoderError=false;});
  await speak();
  await t.waitFor(()=>assert.equal(aborts.length,1));
});

test("busy during transcription keeps the utterance as a draft",async t=>{
  const first = Promise.withResolvers();
  const {input,speak,busy,sends} = await room(t,{auto:true,transcribe:()=>first.promise});
  try { await speak(); await busy(); } finally { first.resolve({json:{text:"晚点发"}}); }
  await t.waitFor(async()=>assert.equal(await input.inputValue(),"晚点发"));
  assert.equal(sends.length,0);
});

test("opening a live call during PTT transcription preserves the result without auto-sending it",async t=>{
  const first = Promise.withResolvers();
  const {page,input,speak,sends,uploads} = await room(t,{auto:true,transcribe:()=>first.promise});
  try {
    await speak();
    await t.waitFor(()=>assert.equal(uploads.length,1));
    await page.evaluate(()=>{
      navigator.mediaDevices.getUserMedia=async()=>({getTracks:()=>[],getAudioTracks:()=>[]});
      window.AudioContext=class {
        state="running";
        audioWorklet={addModule:async()=>{}};
        async resume(){}
        async close(){}
        createMediaStreamSource(){return {connect:node=>node};}
      };
      window.AudioWorkletNode=class {
        port={close(){}};
        connect(){return this;}
        disconnect(){}
      };
    });
    await page.getByRole("button",{name:"通话",exact:true}).click();
    await page.getByLabel("自由语音通话",{exact:true}).check();
    await page.getByRole("button",{name:"关闭自由通话"}).filter({hasText:"通话中"}).waitFor();
  } finally { first.resolve({json:{text:"留在原稿"}}); }
  await t.waitFor(async()=>assert.equal(await input.inputValue(),"留在原稿"));
  assert.deepEqual(sends,[]);
});

test("chat-only remote can retry a failed automatic send from the saved draft without opening logs",async t=>{
  let attempt = 0;
  const {page,input,speak,sends} = await room(t,{auto:true,remote:true,
    send:()=>++attempt === 1 ? {status:503,json:{}} : {json:{turn_id:11}}});
  await speak();
  const recovery = page.getByRole("button",{name:"重试发送"});
  await recovery.waitFor();
  assert.equal(await page.getByText("查看日志").count(),0);
  assert.equal(await input.inputValue(),"第二句");
  await recovery.click();
  await t.waitFor(()=>assert.equal(sends.length,2));
  await t.waitFor(async()=>assert.equal(await input.inputValue(),""));
  assert.deepEqual(sends.map(s=>s.text),["第二句","第二句"]);
});

test("automatic mode never submits an existing draft with the transcript",async t=>{
  const {input,speak,sends} = await room(t,{auto:true});
  await input.fill("未写完");
  await speak();
  await t.waitFor(async()=>assert.equal(await input.inputValue(),"未写完 第二句"));
  assert.deepEqual(sends,[]);
});

test("re-press before asynchronous onstop keeps both recordings in press order",async t=>{
  const {page,speak,input,uploads} = await room(t,{transcribe:n=>({json:{text:String(n)}})});
  await page.evaluate(()=>window.deferStop=true);
  await speak();
  await speak();
  assert.equal(await page.evaluate(()=>window.stops.length),2);
  await page.evaluate(()=>window.stops.pop()());
  assert.equal(uploads.length,0);
  await page.evaluate(()=>window.stops.pop()());
  await t.waitFor(async()=>assert.equal(await input.inputValue(),"1 2"));
  assert.ok(uploads[0]<uploads[1]);
  assert.equal(await page.evaluate(()=>window.mics),0);
});

test("delayed microphone permission after switching sessions releases the stream without starting",async t=>{
  const {page,mic,aborts,uploads} = await room(t);
  await page.evaluate(()=>window.delayPermission=true);
  await mic.dispatchEvent("pointerdown",{pointerId:77,isPrimary:true,button:0});
  await page.waitForFunction(()=>!!window.grant);
  await page.getByLabel("切换对话",{exact:true}).click();
  await page.getByText("另一个房间",{exact:true}).click();
  await page.getByLabel("切换对话",{exact:true}).filter({hasText:"另一个房间"}).waitFor();
  await page.evaluate(()=>window.grant());
  assert.deepEqual(await page.evaluate(()=>[window.mics,window.starts]),[0,0]);
  assert.deepEqual([aborts,uploads],[[],[]]);
});

test("touch users can cancel both transcription slots even when the microphone is disabled",async t=>{
  const first = Promise.withResolvers();
  const {page,mic,input,speak,uploads} = await room(t,{touch:true,transcribe:()=>first.promise});
  const cancel = page.getByRole("button",{name:"取消转写"});
  try {
    await speak();
    await cancel.waitFor();
    await t.waitFor(()=>assert.equal(uploads.length,1));
    await speak();
    await t.waitFor(async()=>assert.ok(await mic.isDisabled()));
    await cancel.tap();
    await cancel.waitFor({state:"hidden"});
    assert.ok(await mic.isEnabled());
  } finally { first.resolve({json:{text:"取消的内容"}}); }
  assert.equal(await input.inputValue(),"");
  assert.equal(uploads.length,1);
});
