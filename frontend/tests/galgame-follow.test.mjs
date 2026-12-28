import test from "node:test";
import assert from "node:assert/strict";
import {openApp, selectSettingsTab} from "./support/browser.mjs";

const session = {id:"room",character_id:"sample",title:"剧场",active_branch_id:"main"};
const sentence = "这一句正在朗读。";
const dialogue = "*抬头* " + "窗边的风轻轻吹过。\n".repeat(23) + sentence + "\n" + "雨停了。\n".repeat(10);

async function theatre(t,{text=dialogue,lines=[sentence],pet=false,hasTouch=false}={}) {
  const swipe = {id:"s",swipe_index:0,display_text:text,
    segments:lines.map((display_text,i)=>({seg_idx:i+1,display_text,audio_url:"/api/audio/"+i+".wav",duration_ms:5000}))};
  const messages = [{id:"m",role:"assistant",seq:1,active_swipe_index:0,swipes:[swipe]}];
  const page = await openApp(t,{hasTouch,viewport:{width:390,height:844},init:()=>{
    const Context = window.AudioContext;
    window.AudioContext = class extends Context {
      constructor(opts){super({...opts,sinkId:{type:"none"}});}
      async decodeAudioData(){return this.createBuffer(1,160000,16000);}
    };
    window.EventSource = class {
      constructor(){ window.emit = packet=>this.onmessage?.({data:JSON.stringify(packet)}); }
      close(){}
    };
  },api({pathname:p}){
    if(p === "/api/config") return {json:{theme_settings:{chat_layout_mode:"galgame",avatar_adapter_id:"portrait_2d",
      show_corner_mascot:true,corner_mascot_type:"chibi"},voice_settings:{}}};
    if(p === "/api/sessions") return {json:{sessions:[session]}};
    if(p === "/api/sessions/room") return {json:{session,messages,branches:[]}};
    if(p === "/api/characters/active") return {json:{id:"sample",app_title:"测试酒馆",display_name:"测试角色",corner_mascot_enabled:pet}};
    if(p === "/api/themes" && pet) return {json:{pack_id:"sample",packs:[],shared:{chibi_url:"/assets/themes/pet.svg",
      corner_mascot_lines:{idle:["第一声","第二声"],speaking:["正在说话"]}}}};
  }});
  await page.locator(".galgame-text").waitFor();
  return page;
}

test("spoken line scrolls locally, pauses on reread, resumes and respects the toggle",async t=>{
  const page = await theatre(t);
  await page.emulateMedia({reducedMotion:"reduce"});
  const body = page.locator(".galgame-body");
  const before = await body.textContent();
  await page.getByRole("button",{name:"重听语音"}).click();
  const mark = body.locator("mark");
  await mark.waitFor();
  assert.equal(await mark.textContent(),sentence);
  assert.equal(await body.textContent(),before);
  assert.equal(await body.locator("em").textContent(),"抬头");
  const centered = () => body.evaluate(el=>{
    const line=el.querySelector("mark").getBoundingClientRect(),box=el.getBoundingClientRect();
    return line.top>=box.top && line.bottom<=box.bottom && el.scrollTop>0 && el.scrollTop<el.scrollHeight-el.clientHeight;
  });
  await t.waitFor(async()=>assert.ok(await centered()));
  await body.evaluate(el=>el.scrollTop=0);
  await page.getByRole("button",{name:"回到当前句"}).click();
  await t.waitFor(async()=>assert.ok(await centered()));
  await page.getByRole("button",{name:"更多操作"}).click();
  await page.getByRole("button",{name:"跟随朗读"}).click();
  await mark.waitFor({state:"hidden"});
  assert.equal(await body.textContent(),before);
  assert.equal(await page.evaluate(()=>localStorage.getItem("ytavern.galgame.follow")),"off");
});

test("ambiguous repetition and mismatched speech fall back to the complete dialogue", async t=>{
  for(const lines of [["再见。"],["其他内容"]]){
    const page = await theatre(t,{text:"再见。再见。",lines});
    await page.getByRole("button",{name:"重听语音"}).click();
    await page.getByRole("button",{name:"正在播放语音"}).waitFor();
    assert.equal(await page.locator(".galgame-text mark").count(),0);
    assert.equal(await page.locator(".galgame-text").textContent(),"再见。再见。");
  }
});

test("ordered repeated segments resolve to one occurrence",async t=>{
  const page = await theatre(t,{text:"再见。再见。",lines:["再见。","再见。"]});
  await page.getByRole("button",{name:"重听语音"}).click();
  const mark = page.locator(".galgame-text mark");
  await mark.waitFor();
  assert.equal(await mark.count(),1);
  assert.equal(await mark.evaluate(el=>el.nextSibling.textContent),"再见。");
});

test("streaming tokens cannot move the spoken line or override a manual reread", async t=>{
  const page = await theatre(t);
  await page.emulateMedia({reducedMotion:"reduce"});
  await page.evaluate(text=>{
    const target = {turn_id:5,message_id:"m",swipe_id:"s",branch_id:"main"};
    window.push = data=>window.emit({...target,...data});
    window.push({type:"turn_started",tts_expected:true,display_text:text});
    window.push({type:"segment_ready",seg_idx:1,display_text:"这一句正在朗读。",audio_url:"/api/audio/current.wav"});
  }, dialogue);
  const body = page.locator(".galgame-body");
  await body.locator("mark").waitFor();
  const before = await body.evaluate(el=>el.scrollTop);
  assert.ok(before>0);
  const append = async delta=>{
    await page.evaluate(delta=>window.push({type:"content_delta",delta}),delta);
    await t.waitFor(async()=>assert.ok((await body.textContent()).includes(delta)));
  };
  await append("更多内容。\n".repeat(8));
  assert.equal(await body.evaluate(el=>el.scrollTop),before);
  await body.evaluate(el=>el.scrollTop=0);
  await page.getByRole("button",{name:"回到当前句"}).waitFor();
  await append("最后一行。");
  assert.equal(await body.evaluate(el=>el.scrollTop),0);
});

test("a pack without a pet explains its disabled switch",async t=>{
  const page = await theatre(t);
  await page.locator(".top-settings").click();
  await selectSettingsTab(page,"interface");
  const toggle = page.getByRole("checkbox",{name:"显示角落小人"});
  assert.equal(await toggle.isDisabled(),true);
  assert.equal(await toggle.isChecked(),false);
  await page.getByText("当前角色包没有提供角落小人。").waitFor();
});

test("pack theme lines take precedence and taps respect the cooldown",async t=>{
  const page = await theatre(t,{pet:true});
  await page.setViewportSize({width:1280,height:900});
  const tap = page.locator(".pet-micro-toolbar button").filter({hasText:"互动"});
  await tap.evaluate(el=>el.click());
  const bubble = page.locator(".pet-speech-bubble");
  assert.equal(await bubble.textContent(),"第一声");
  await tap.evaluate(el=>el.click());
  assert.equal(await bubble.textContent(),"第一声");
});

test("grabbing the scrollbar mid-smooth-scroll immediately suspends spoken follow",async t=>{
  const page = await theatre(t,{hasTouch:true});
  await page.emulateMedia({reducedMotion:"no-preference"});
  const body = page.locator(".galgame-body");
  await body.evaluate(el=>{
    el.scrollTop = el.scrollHeight;
    const scroll = el.scrollTo.bind(el);
    el.scrollTo = options=>{
      scroll(options);
      if (options.behavior !== "smooth") return;
      const start = el.scrollTop;
      function grab() {
        if (el.scrollTop === start) return requestAnimationFrame(grab);
        window.grabbed = el.scrollTop > options.top && el.scrollTop < start;
        el.dispatchEvent(new PointerEvent("pointerdown",{bubbles:true,clientX:el.getBoundingClientRect().right-1}));
        window.readingTop = el.scrollTop;
      }
      requestAnimationFrame(grab);
    };
  });
  await page.getByRole("button",{name:"重听语音"}).click();
  const resume = page.getByRole("button",{name:"回到当前句"});
  await resume.waitFor();
  assert.equal(await page.evaluate(()=>window.grabbed),true);
  await page.waitForTimeout(350);
  assert.equal(await body.evaluate(el=>el.scrollTop),await page.evaluate(()=>window.readingTop));
  for (const gesture of ["wheel","touchstart"]) {
    await page.emulateMedia({reducedMotion:"reduce"});
    await resume.click();
    await resume.waitFor({state:"hidden"});
    await body.dispatchEvent(gesture);
    await resume.waitFor();
  }
});
