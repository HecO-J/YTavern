import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { createRequire } from "node:module";
import { after, test } from "node:test";
import { fileURLToPath } from "node:url";
import { build } from "esbuild";

const require = createRequire(import.meta.url);
const { chromium } = require(require.resolve("playwright-core", {
  paths: [fileURLToPath(new URL("../../.runtime/web-preview-qa/", import.meta.url))],
}));
const bundle = (await build({
  stdin: {
    resolveDir: fileURLToPath(new URL("../src/", import.meta.url)),
    contents: [
      'export { h, render } from "preact";',
      'export { UnityFrameDecoder } from "./avatar/unity/unityFrameDecoder";',
      'export { UnityStageAdapter } from "./avatar/UnityStageAdapter";',
      'export { P2LPlayer } from "./avatar/p2l/p2l.js";',
      'export { AvatarStageControls } from "./components/AvatarStageControls";',
      'export { AvatarTab } from "./components/settings/AvatarTab";',
      'export { CornerPetWidget } from "./components/CornerPetWidget";',
      'export { useAvatarStage, stageListeningState } from "./hooks/useAvatarStage";',
      'export { songPaused } from "./services/singingControls";',
      'export { api } from "./services/api";',
      'export * from "./state/appStore";',
    ].join("\n"),
  },
  write:false, bundle:true, format:"iife", globalName:"stageTest", jsx:"automatic", jsxImportSource:"preact",
})).outputFiles[0].text;
const browser = await chromium.launch({channel:"chrome", headless:true});
after(() => browser.close());

async function setup(t) {
  const page = await browser.newPage({ viewport: {width: 1280,height: 800} });
  t.after(() => page.close());
  page.setDefaultTimeout(5000);
  const errors = [];
  page.on("pageerror", error => errors.push(error.message));
  t.after(() => assert.deepEqual(errors, []));
  await page.route("http://127.0.0.1/**", route => route.fulfill({
    contentType:"text/html", body:'<main class="app-shell"></main>',
  }));
  await page.goto("http://127.0.0.1/");
  await page.addScriptTag({content:bundle});
  return page;
}

test("native 720p QOI/WebP alpha probes stay below 1 ms P95 with no loss at the touch threshold", async t => {
  const page = await setup(t);
  const results = await page.evaluate(async () => {
    const width = 1280, height = 720;
    const canvas = document.createElement("canvas");
    document.body.append(canvas);
    const decoder = new stageTest.UnityFrameDecoder(canvas);
    const probe = document.createElement("canvas");
    probe.width = probe.height = 1;
    const ctx = probe.getContext("2d",{willReadFrequently:true});
    ctx.imageSmoothingEnabled = false;
    ctx.globalCompositeOperation = "copy";
    function read(x,y) {
      ctx.drawImage(canvas,x,y,1,1,0,0,1,1);
      return ctx.getImageData(0,0,1,1).data[3];
    }
    const pixels = document.createElement("canvas");
    pixels.width = width; pixels.height = height;
    const source = pixels.getContext("2d",{willReadFrequently:true});
    source.fillRect(1,0,width-1,height);
    const blob = await new Promise(resolve => pixels.toBlob(resolve, "image/webp"));
    const webp = await blob.arrayBuffer();
    const qoi = [113,111,105,102, 0,0,5,0, 0,0,2,208, 4,0, 255,0,0,0,15, 255,0,0,0,16];
    for (let n = width*height-2; n>0; n-=62) qoi.push(0xc0 | (Math.min(62,n)-1));
    const bytes = new Uint8Array([...qoi,0,0,0,0,0,0,0,1]).buffer;
    const p95 = values => values.sort((a,b) => a-b)[Math.ceil(.95*values.length)-1];
    const timings = [];
    for (const data of [bytes,webp]) {
      const draw = [], hover = [];
      for (let i = 0; i < 68; i++) {
        await new Promise(requestAnimationFrame);
        const start = performance.now();
        await decoder.draw(data, false, () => true, () => {});
        const drawn = performance.now();
        const alpha = read(i%2, 0);
        const sampled = performance.now();
        const expected = data===bytes ? [15,16] : [0,255];
        if (alpha !== expected[i%2]) throw Error("alpha changed: "+alpha);
        if (i>=8) {
          hover.push(sampled-drawn);
          draw.push(drawn-start);
        }
      }
      timings.push({format:data===bytes?"QOI":"WebP", readP95:p95(hover), decodeAndDrawP95:p95(draw)});
    }
    decoder.dispose();
    return timings;
  });
  for (const run of results) {
    t.diagnostic(run.format+" 1280×720 hover P95 "+run.readP95.toFixed(3)+" ms, decode + draw P95 "+run.decodeAndDrawP95.toFixed(3)+" ms");
    assert.ok(run.readP95<1);
    assert.ok(run.decodeAndDrawP95<1000/60);
  }
});

async function mountStage(t, {mode="portrait_2d", catalog=true, settings=false}={}) {
  const page = await setup(t);
  await page.evaluate(({mode,catalog,settings}) => {
    const {h,render,useAvatarStage,AvatarStageControls,AvatarTab,configSignal,activeCharacterSignal,
      avatarAdaptersSignal,avatarManifestsSignal,api}=stageTest;
    window.frames = async (n=2) => {while(n--) await new Promise(requestAnimationFrame);};
    window.writes=[];
    window.fetch = async () => Response.json({player_stats:{loaded_outfit_id:"coat",stream_push:true}});
    window.WebSocket = class {
      static OPEN = 1;
      sent = [];
      readyState = 0;
      constructor(url) {
        if (url.pathname.endsWith("/stream")) window.stream=this;
        else window.control=this;
        queueMicrotask(()=>{if(!this.readyState) {this.readyState=1;this.onopen();}});
      }
      send(value) {this.sent.push(value.startsWith("{")?JSON.parse(value):value);}
      close() {this.readyState=3; this.onclose?.();}
    };
    window.qoi=alpha=>Uint8Array.of(113,111,105,102,0,0,0,1,0,0,0,1,4,0,255,0,0,0,alpha,0,0,0,0,0,0,0,1).buffer;
    window.picture=(alpha=255)=>stream.onmessage({data:qoi(alpha)});
    activeCharacterSignal.value={id:"demo"};
    configSignal.value={active_character_id:"demo", theme_settings:{avatar_adapter_id:mode, bg_mode:"studio",
      cutout_scale:70, portrait_2d_x_pct:0, avatar_manifest_id:"coat"}};
    window.catalogReady=(withModels=true)=>{
      avatarAdaptersSignal.value=[{id:"portrait_2d"}];
      avatarManifestsSignal.value=withModels?[{id:"coat",name:"Coat",adapter_id:"unity_stage",available:true,
        source:"user",thumb_url:"/thumb",tuning:{offset_x_pct:10,offset_y_pct:0,zoom_scale:1}}]:[];
    };
    if(catalog)catalogReady();
    api.patchConfig=async patch=>{
      writes.push(patch.theme_settings);
      if(window.hold)await hold.promise;
      if(window.rejectWrite)throw Error("failed");
      const config=configSignal.peek();
      return {...config,theme_settings:{...config.theme_settings,...patch.theme_settings}};
    };
    api.patchOutfitOverrides=async(id,patch)=>{
      writes.push(patch);
      if(window.rejectWrite)throw Error("failed");
      return {outfit:{id,tuning:patch}};
    };
    function Stage(){
      const cfg=configSignal.value, ts=cfg.theme_settings;
      const manifests=avatarManifestsSignal.value;
      const hook=window.hook=useAvatarStage({characterId:activeCharacterSignal.value.id,avatarAdapterId:ts.avatar_adapter_id,
        avatarManifests:manifests,showCutoutLayer:true,studioCutoutUrl:"/image",themeSettings:ts,appearanceMode:"light"});
      return h("div",{},h("div",{ref:hook.stageContainerRef,style:"height:400px"}),
        h(AvatarStageControls,{...hook,visible:true,themeSettings:ts,status:hook.stageStatus,
          onSwitchTo2D:hook.switchTo2D,onSwitchTo3D:hook.switchTo3D,onPatchTheme:()=>{},motions:[]}),
        settings && h(AvatarTab,{page:mode==="unity_stage"?"stage":"avatar",config:cfg,
          stageStatus:hook.stageStatus,avatars:[],avatarManifests:manifests,themes:null,
          updateCfg:async patch=>{configSignal.value=await api.patchConfig(patch);},flashStatus:msg=>window.notice=msg}));
    }
    render(h(Stage,{}),document.querySelector("main"));
  },{mode,catalog,settings});
  await page.waitForFunction(()=>window.hook?.avatarAdapterRef.current);
  return page;
}

test("a pending catalog does not flash a missing-model warning and the last rapid choice wins",async t=>{
  const page=await mountStage(t,{mode:"live2d_web",catalog:false});
  assert.equal(await page.evaluate(()=>hook.stageStatus.manifestLoading),true);
  assert.doesNotMatch(await page.locator("main").textContent(),/暂无可用|未找到|已切至立绘/);
  await page.evaluate(()=>catalogReady(false));
  await page.getByText(/暂无可用的舞台模型/).waitFor();
  await page.getByRole("button",{name:"保留立绘"}).click();
  await page.evaluate(()=>{catalogReady();window.hold=Promise.withResolvers();});
  await page.waitForFunction(()=>hook.has3dModels && hook.effectiveAdapterId==="portrait_2d");
  await page.getByRole("button",{name:"3D",exact:true}).click();
  await page.waitForFunction(()=>hook.stageStatus.desiredMode==="unity_stage");
  await page.getByRole("button",{name:"2D",exact:true}).click();
  await page.waitForFunction(()=>hook.stageStatus.activeMode==="portrait_2d");
  await page.evaluate(()=>hold.resolve());
  await page.evaluate(()=>frames(5));
  assert.deepEqual(await page.evaluate(()=>[hook.effectiveAdapterId,...writes.slice(-2).map(p=>p.avatar_adapter_id)]),
    ["portrait_2d","unity_stage","portrait_2d"]);
});

test("switching characters waits for the new catalog before reporting a missing model",async t=>{
  const page=await mountStage(t,{mode:"unity_stage"});
  await page.evaluate(async()=>{
    stageTest.beginCharacterSwitch();
    await frames();
    stageTest.activeCharacterSignal.value={id:"other"};
    stageTest.configSignal.value={...stageTest.configSignal.peek(),active_character_id:"other"};
    stageTest.avatarAdaptersSignal.value=[];
    stageTest.avatarManifestsSignal.value=[];
    await frames(3);
    stageTest.switchingCharacterSignal.value=false;
    await frames(3);
  });
  assert.equal(await page.evaluate(()=>hook.stageStatus.manifestLoading),true);
  assert.doesNotMatch(await page.locator("main").textContent(),/暂无可用|未找到|已切至立绘/);
  await page.evaluate(()=>catalogReady(false));
  await page.getByText(/暂无可用的舞台模型/).waitFor();
});

test("gaze forwards only the latest position, caches layout, and invalidates on scroll and canvas changes",async t=>{
  const page=await mountStage(t,{mode:"unity_stage"});
  const counts=await page.evaluate(async()=>{
    await frames(4);
    const calls=[];
    const root=hook.stageContainerRef.current, canvas=root.querySelector("canvas");
    const query=root.querySelector.bind(root), bounds=canvas.getBoundingClientRect.bind(canvas);
    let reads=0, queries=0;
    root.querySelector=(...args)=>{queries++;return query(...args);};
    canvas.getBoundingClientRect=()=>{reads++;return bounds();};
    hook.avatarAdapterRef.current.setPointer=(...args)=>calls.push(args);
    const burst=()=>{for(let i=0;i<527;i++)window.dispatchEvent(new PointerEvent("pointermove",{clientX:i,clientY:120}));};
    burst();
    const initial=[calls.length,reads,queries];
    await frames();
    burst();
    await frames();
    const idle=[calls.length,reads,queries];
    window.dispatchEvent(new Event("scroll"));
    burst();
    await frames();
    canvas.style.marginLeft="60px";
    await frames();
    burst();
    await frames();
    return {initial,idle,total:[calls.length,reads,queries],xs:calls.map(call=>call[0])};
  });
  assert.deepEqual(counts.initial,[0,0,0]);
  assert.deepEqual(counts.idle,[2,1,0]);
  assert.deepEqual(counts.total,[4,3,0]);
  assert.ok(counts.xs[0]===counts.xs[1] && counts.xs[2]>counts.xs[3]);
});

test("a sibling sidebar moves the gaze anchor without changing canvas size",async t=>{
  const page=await mountStage(t,{mode:"unity_stage"});
  const result=await page.evaluate(async()=>{
    const root=hook.stageContainerRef.current, canvas=root.querySelector("canvas");
    root.parentElement.style.display="flex";
    root.style.width="300px";
    const sidebar=document.createElement("aside");
    sidebar.style.width="40px";
    root.before(sidebar);
    await frames(4);
    const gaze=[];
    hook.avatarAdapterRef.current.setPointer=x=>gaze.push(x);
    const move=async()=>{
      window.dispatchEvent(new PointerEvent("pointermove",{clientX:480,clientY:120}));
      await frames();
      const {left,width}=canvas.getBoundingClientRect();
      return (480-left-width/2)*2.2/innerWidth;
    };
    const expected=[await move()];
    sidebar.style.width="180px";
    await frames();
    expected.push(await move());
    sidebar.style.transition="width 80ms linear";
    sidebar.style.width="270px";
    await sidebar.getAnimations()[0].finished;
    await frames();
    expected.push(await move());
    root.style.transition="transform 2s linear";
    root.style.transform="translateX(80px)";
    const slide=root.getAnimations()[0];
    slide.pause();
    await slide.ready;
    for(const time of [500,1500]){
      slide.currentTime=time;
      await frames();
      expected.push(await move());
    }
    slide.finish();
    return {expected,gaze};
  });
  assert.equal(result.gaze.length,5);
  result.expected.forEach((x,i)=>assert.ok(Math.abs(x-result.gaze[i])<1e-6,JSON.stringify(result)));
});

test("without ResizeObserver, window resize refreshes cached gaze geometry and the Unity viewport", async t=>{
  const page=await mountStage(t);
  await page.evaluate(async()=>{
    window.ResizeObserver=undefined;
    await hook.switchTo3D();
  });
  await page.waitForFunction(()=>window.stream?.sent.includes("frame"));
  const result=await page.evaluate(async()=>{
    await frames(3);
    const canvas=hook.stageContainerRef.current.querySelector("canvas");
    let left=100, reads=0;
    canvas.getBoundingClientRect=()=>{reads++;return {left,width:300};};
    const gaze=[];
    hook.avatarAdapterRef.current.setPointer=x=>gaze.push(x);
    const move=async()=>{
      window.dispatchEvent(new PointerEvent("pointermove",{clientX:500,clientY:120}));
      await frames();
    };
    await move();
    left=300;
    await move();
    hook.stageContainerRef.current.style.height="333px";
    window.dispatchEvent(new Event("resize"));
    await move();
    return {reads,gaze};
  });
  assert.equal(result.reads,2);
  assert.equal(result.gaze[0],result.gaze[1]);
  assert.ok(result.gaze[2]<result.gaze[1]);
  await page.waitForFunction(()=>stream.sent.some(m=>m.type==="set_viewport" && m.display_height===333));
});

test("outfit recovery requires a matching confirmation followed by fresh non-transparent pixels",async t=>{
  const page=await mountStage(t,{mode:"unity_stage"});
  const result=await page.evaluate(async()=>{
    const notify=msg=>stream.onmessage({data:JSON.stringify(msg)});
    const states=[];
    const sample=async()=>{
      await frames(2);
      const s=hook.stageStatus;
      states.push([s.outfitFailed,Boolean(s.error),s.actualAdapterId]);
    };
    notify({type:"outfit_error",outfit_id:"coat",error:"failed"});
    await picture(0);
    notify({type:"outfit_loaded",outfit_id:"old"});
    await sample();
    hook.stageStatus.retryLoad();
    notify({type:"stats",active_outfit_id:"coat"});
    await picture();
    await sample();
    const delayed=Promise.withResolvers();
    const blob=new Blob();
    blob.arrayBuffer=()=>delayed.promise;
    const decoding=stream.onmessage({data:blob});
    notify({type:"outfit_loaded",outfit_id:"coat"});
    await sample();
    delayed.resolve(qoi(255));
    await decoding;
    await sample();
    await picture(0);
    await sample();
    await picture();
    await sample();
    return {states,loads:control.sent.filter(m=>m.type==="load_outfit").length};
  });
  assert.deepEqual(result.states,[...Array(5).fill([true,true,"portrait_2d"]),[false,false,"unity_stage"]]);
  assert.equal(result.loads,2);
});

test("a control confirmation during stream reconnect waits for visible WebP pixels",async t=>{
  const page=await mountStage(t,{mode:"unity_stage"});
  await page.evaluate(()=>{
    const notify=type=>control.onmessage({data:JSON.stringify({type,outfit_id:"coat"})});
    notify("outfit_error");
    window.oldStream=stream;
    stream.close();
    notify("outfit_loaded");
  });
  await page.waitForFunction(()=>stream!==oldStream && stream.sent.includes("frame"));
  const result=await page.evaluate(async()=>{
    const canvas=document.createElement("canvas");
    const webp=async()=>{
      const blob=await new Promise(resolve=>canvas.toBlob(resolve,"image/webp"));
      await stream.onmessage({data:await blob.arrayBuffer()});
      await frames();
      return [hook.stageStatus.outfitFailed,hook.stageStatus.actualAdapterId];
    };
    const blank=await webp();
    canvas.getContext("2d").fillRect(0,0,1,1);
    return [blank,await webp()];
  });
  assert.deepEqual(result,[[true,"portrait_2d"],[false,"unity_stage"]]);
});

test("stopping ordinary speech while the Live2D rig loads leaves no speaking cue for Unity",async t=>{
  const page=await mountStage(t);
  const result=await page.evaluate(async()=>{
    const ready=Promise.withResolvers(), release=Promise.withResolvers();
    const fetchStage=window.fetch;
    window.fetch=url=>url.endsWith(".wasm") ? Promise.resolve(new Response(Uint8Array.of(0,97,115,109,1,0,0,0)))
      : url==="/rig" ? Promise.resolve(new Response("rig")) : fetchStage(url);
    stageTest.P2LPlayer.fromBytes=async()=>{
      ready.resolve();
      await release.promise;
      return {expressions:[],clips:[],hitAreas:[],poseGroups:()=>[],parameterRanges:()=>[],
        behaviors(){},expression(){},play(){},setParameter(){},overrideParameter(){},lipSync(){},update(){},draw(){},dispose(){}};
    };
    stageTest.avatarManifestsSignal.value=[...stageTest.avatarManifestsSignal.peek(),
      {id:"live",name:"Live",adapter_id:"live2d_web",available:true,model_url:"/rig"}];
    await frames();
    await hook.switchToLive2D();
    await ready.promise;
    const live=hook.avatarAdapterRef.current;
    live.onStateEvent({state:"speaking",turn_id:7,seg_idx:2,emotion:"happy",motion_cue:"nod",gaze_target:"user"});
    live.onPlaybackClock("/voice",.4,.2,{performance_mode:"speech"});
    live.onPlaybackClock(null,0,0);
    release.resolve();
    await frames(4);
    const status=[hook.stageStatus.actualAdapterId,live.speaking,live.latestState?.state??null];
    await hook.switchTo3D();
    await frames(5);
    return [status,control.sent.filter(m=>m.type==="playback" || m.avatar_state?.state==="speaking")];
  });
  assert.deepEqual(result,[["live2d_web",false,null],[]]);
});

test("speech, waiting, listening and paused song state survive adapter replacement without stale playback", async t=>{
  const page=await mountStage(t);
  const result=await page.evaluate(async()=>{
    const cue={state:"speaking",turn_id:4,seg_idx:1,emotion:"happy",motion_cue:"nod",gaze_target:"user",mouth_form:.4};
    const sink=()=>hook.avatarAdapterRef.current;
    const switchStage=async mode=>{await hook[mode]();await frames(5);};
    stageTest.stageListeningState.value="transcribing";
    sink().onAwaitingReply(true);
    await switchStage("switchTo3D");
    const waiting=control.sent.find(m=>m.type==="presence");
    await switchStage("switchTo2D");
    stageTest.stageListeningState.value="idle";
    sink().onStateEvent(cue);
    sink().onPlaybackClock("/voice",.8,.2,{emotion:"happy"});
    await switchStage("switchTo3D");
    const clock=control.sent.find(m=>m.type==="playback");
    await switchStage("switchTo2D");
    sink().onPlaybackClock("track",2,0,{performance_mode:"sing_full",songAudio:()=>null});
    stageTest.songPaused.value=true;
    await switchStage("switchTo3D");
    return [waiting.state,waiting.listening_state,clock?.clip,clock?.time,control.sent.some(m=>m.type==="playback")];
  });
  assert.deepEqual(result,["thinking","transcribing","/voice",.8,false]);
});

for (const settings of [false,true]) test((settings?"settings":"quick gear")+" previews portrait immediately and rolls back a rejected save",async t=>{
  const page=await mountStage(t,{settings});
  if(!settings) await page.locator(".avatar-gear-btn").click();
  const input=page.locator(settings?'label:has-text("立绘大小缩放") input':'.avatar-pop-sliders input').first();
  const immediate=await input.evaluate(async node=>{
    window.rejectWrite=true;
    for(let step=71;step<=82;step++) {
      node.value=String(step);
      node.dispatchEvent(new Event("input",{bubbles:true}));
    }
    await frames();
    return [document.querySelector(".portrait-stage-img").style.getPropertyValue("--cutout-scale"),writes.length];
  });
  assert.deepEqual(immediate,["82vh",0]);
  await page.waitForFunction(()=>writes.length===1 && document.querySelector(".portrait-stage-img").style.getPropertyValue("--cutout-scale")==="70vh");
  if(settings) assert.match(await page.evaluate(()=>window.notice),/未能保存/);
  else {
    await page.evaluate(()=>{window.rejectWrite=false;});
    await page.getByRole("button",{name:"重试保存"}).click();
    await page.waitForFunction(()=>stageTest.configSignal.peek().theme_settings.cutout_scale===82);
  }
});

for (const pending of [false,true]) test("a failed horizontal save preserves the confirmed scale"+
    (pending?" and a pending vertical edit":""),async t=>{
  const page=await mountStage(t);
  await page.locator(".avatar-gear-btn").click();
  await page.evaluate(async pending=>{
    const first=Promise.withResolvers(), second=Promise.withResolvers();
    stageTest.api.patchConfig=async({theme_settings:patch})=>{
      writes.push(patch);
      if(patch.cutout_scale)await first.promise;
      if(patch.portrait_2d_x_pct)await second.promise;
      const cfg=stageTest.configSignal.peek();
      return {...cfg,theme_settings:{...cfg.theme_settings,...patch}};
    };
    const edit=(i,value,commit=true)=>{
      const input=document.querySelectorAll(".avatar-pop-sliders input")[i];
      input.value=String(value);
      input.dispatchEvent(new Event("input",{bubbles:true}));
      if(commit)input.dispatchEvent(new Event("change",{bubbles:true}));
    };
    edit(0,85);
    edit(1,17);
    first.resolve();
    await frames(4);
    if(pending)edit(2,9,false);
    second.reject(Error("horizontal save failed"));
    await frames(3);
  },pending);
  const snapshot=()=>page.evaluate(()=>{
    const style=document.querySelector(".portrait-stage-img").style;
    return [...Array.from(document.querySelectorAll(".avatar-pop-sliders input"),n=>n.value).slice(0,3),
      ...["--cutout-scale","--portrait-offset-x","--portrait-offset-y"].map(k=>style.getPropertyValue(k))];
  });
  const expected=["85","0",pending?"9":"0","85vh","0vw",pending?"-9vh":"0vh"];
  assert.deepEqual(await snapshot(),expected);
  await page.getByRole("button",{name:"重试保存"}).waitFor();
  if(pending)await page.waitForFunction(()=>writes.length===3);
  assert.deepEqual(await snapshot(),expected);
  assert.deepEqual(await page.evaluate(()=>writes),[{cutout_scale:85},{portrait_2d_x_pct:17},...(pending?[{portrait_2d_y_pct:9}]:[])]);
  await page.evaluate(()=>{
    stageTest.api.patchConfig=async({theme_settings:patch})=>{
      writes.push(patch);
      const cfg=stageTest.configSignal.peek();
      return {...cfg,theme_settings:{...cfg.theme_settings,...patch}};
    };
  });
  await page.getByRole("button",{name:"重试保存"}).click();
  await page.waitForFunction(()=>stageTest.configSignal.peek().theme_settings.portrait_2d_x_pct===17);
  assert.deepEqual(await page.evaluate(()=>writes.at(-1)),{portrait_2d_x_pct:17});
});

test("Unity settings preview scoped zoom and offset changes, then restore both on failure",async t=>{
  const page=await mountStage(t,{mode:"unity_stage",settings:true});
  const data=await page.evaluate(async()=>{
    window.rejectWrite=true;
    for (const [label,value] of [["左右位置",-25],["镜头远近",1.4]]) {
      const row=[...document.querySelectorAll("label.field-label")].find(n=>n.textContent.includes(label));
      const slider=row.querySelector("input");
      slider.value=String(value);
      slider.dispatchEvent(new Event("input",{bubbles:true}));
    }
    await frames(2);
    return [writes.length,document.querySelector(".unity-stage-canvas").style.getPropertyValue("--unity-offset-x"),
      control.sent.filter(m=>m.zoom_scale).map(m=>[m.outfit_id,m.zoom_scale])];
  });
  assert.deepEqual(data,[0,"-25%",[["coat",1.4]]]);
  await page.waitForFunction(()=>window.notice && control.sent.some(m=>m.zoom_scale===1));
  assert.equal(await page.locator(".unity-stage-canvas").evaluate(node=>node.style.getPropertyValue("--unity-offset-x")),"10%");
  assert.deepEqual(await page.evaluate(()=>writes),[{offset_x_pct:-25,zoom_scale:1.4}]);
});

test("confirmed outfit deletion captures the originating character and ignores late responses",async t=>{
  const page=await mountStage(t,{mode:"unity_stage",settings:true});
  await page.evaluate(()=>{
    window.deleted=[];
    window.deletion=Promise.withResolvers();
    stageTest.api.deleteStageOutfit=(id,characterId)=>{
      deleted.push([id,characterId]);
      return deletion.promise;
    };
  });
  const card=page.locator('[data-outfit-id="coat"]');
  await card.getByRole("button",{name:"删除",exact:true}).click();
  await card.getByRole("button",{name:"确认删除"}).click();
  assert.deepEqual(await page.evaluate(()=>deleted),[["coat","demo"]]);
  await page.evaluate(async()=>{
    stageTest.beginCharacterSwitch();
    stageTest.activeCharacterSignal.value={id:"other"};
    deletion.resolve({ok:true,active_outfit_id:"other-coat"});
    await frames(4);
  });
  assert.deepEqual(await page.evaluate(()=>[stageTest.avatarManifestsSignal.peek().length,writes.length]),[1,0]);
});

test("without ResizeObserver the pet reclamps after image load and bubble growth",async t=>{
  const page=await setup(t);
  await page.addStyleTag({content:readFileSync(new URL("../src/styles/widgets.css",import.meta.url),"utf8")});
  await page.evaluate(async()=>{
    window.ResizeObserver=undefined;
    localStorage.setItem("ytavern_pet_offset",JSON.stringify({x:-9999,y:-9999}));
    const {h,render,CornerPetWidget}=stageTest;
    const imgRef={current:null};
    window.mountPet=stateHint=>render(h(CornerPetWidget,{
      stateHint,imgRef,side:"right",sizePx:100,strollEnabled:false,
      mascotUrl:"data:image/svg+xml,"+encodeURIComponent('<svg xmlns="http://www.w3.org/2000/svg" width="100" height="210"/>'),
    }),document.querySelector("main"));
    mountPet("");
    await imgRef.current.decode();
    await new Promise(requestAnimationFrame);
  });
  for (const hint of ["","hello","较长的台词".repeat(10),""]) {
    const box=await page.evaluate(async text=>{
      mountPet(text);
      await new Promise(requestAnimationFrame);
      const {left,top,right,bottom}=document.querySelector(".corner-mascot").getBoundingClientRect();
      return {left,top,right,bottom};
    },hint);
    assert.ok(box.left>=-1 && box.top>=-1 && box.right<=1281 && box.bottom<=801,JSON.stringify(box));
  }
});

test("desktop pet clamps persisted and wandering coordinates and commits only on release, narrow taps preserve desktop offsets", async t=>{
  const page=await setup(t);
  await page.addStyleTag({content:readFileSync(new URL("../src/styles/widgets.css",import.meta.url),"utf8")});
  await page.evaluate(()=>{
    const {h,render,CornerPetWidget}=stageTest;
    const key="ytavern_pet_offset";
    localStorage.setItem(key,JSON.stringify({x:-9999,y:9999}));
    window.saved=()=>localStorage.getItem(key);
    const interval=window.setInterval;
    window.setInterval=(fn,ms,...args)=>ms===3900 ? (window.walk=fn,0) : interval(fn,ms,...args);
    window.mount=(side="right",sizePx=110)=>render(h(CornerPetWidget,{
      side,sizePx,strollEnabled:true,hasRightCutout:true,imgRef:{current:null},
      mascotUrl:"data:image/svg+xml,"+encodeURIComponent('<svg xmlns="http://www.w3.org/2000/svg" width="130" height="180"/>'),
    }),document.querySelector("main"));
    window.inside=()=>{
      const r=document.querySelector(".corner-mascot").getBoundingClientRect();
      return r.left>=-1 && r.right<=innerWidth+1 && r.top>=-1 && r.bottom<=innerHeight+1;
    };
    mount();
  });
  const pet=page.locator(".corner-mascot");
  await page.waitForFunction(()=>window.walk && inside() && !saved().includes("9999"));
  await page.evaluate(async()=>{for(let i=0;i<20;i++){walk();await new Promise(requestAnimationFrame);}});
  assert.equal(await page.evaluate(()=>inside()),true);
  await page.evaluate(()=>mount("left",180));
  await page.setViewportSize({width:900,height:500});
  await page.waitForFunction(()=>inside());
  const old=await page.evaluate(()=>saved());
  const box=await pet.boundingBox();
  await page.mouse.move(box.x+box.width/2,box.y+box.height/2);
  await page.mouse.down();
  await page.mouse.move(650,200,{steps:12});
  assert.equal(await page.evaluate(()=>saved()),old);
  const dragged=await pet.boundingBox();
  assert.ok(dragged.x>400);
  await page.mouse.up();
  const desktop=await page.evaluate(()=>saved());
  assert.notEqual(desktop,old);
  await page.setViewportSize({width:380,height:700});
  await page.waitForFunction(()=>!document.querySelector(".corner-mascot").title.includes("拖动"));
  const narrow=await pet.boundingBox();
  await page.mouse.move(narrow.x+20,narrow.y+20);
  await page.mouse.down();
  await page.mouse.move(10,300);
  await page.mouse.up();
  assert.equal(await page.evaluate(()=>saved()),desktop);
  await pet.click();
  await page.locator(".pet-speech-bubble").waitFor();
});
