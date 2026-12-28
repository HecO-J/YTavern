import assert from "node:assert/strict";
import test from "node:test";
import { getEventListeners } from "node:events";
import { existsSync, readFileSync, readdirSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { Script } from "node:vm";
import { buildSync } from "esbuild";
import { P2LPlayer } from "../src/avatar/p2l/p2l.js";
import { Live2DExpressionEngine, blinkWeight } from "../src/avatar/live2dExpressionEngine.ts";
import { interpolateSpeechShape, resolveEmotionReaction } from "../src/avatar/live2dController.ts";

const mouth = ["ParamMouthOpenY", "ParamMouthForm", "ParamPucker", "ParamTongue"];
const event = (state, extra = {}) => ({
  state, emotion: "neutral", turn_id: 1, seg_idx: 0, gaze_target: "user",
  blink_suppress: false, motion_cue: "", mouth_form: .15, ...extra,
});

function simulation(random = () => .5) {
  const engine = new Live2DExpressionEngine(random);
  const base = {}, values = {}, weights = {};
  const rig = {
    setParameter(id, value) { base[id] = value; },
    overrideParameter(id, value, weight) { values[id] = value; weights[id] = weight; },
  };
  let now = 0;
  function step(level = 0, song) {
    engine.apply(rig, now, .01, level, song);
    now += 10;
    return { ...base, ...Object.fromEntries(Object.keys(values).map(id => [id, values[id] * weights[id]])) };
  }
  const run = (n, ...args) => Array.from({length:n}, () => step(...args));
  return {engine, step, run, weights, get now() { return now; }};
}

test("autonomous saccade holds then settles and yields to input and semantic gaze", () => {
  const h = simulation();
  const xs = h.run(700).map(f => f.ParamEyeBallX);
  assert.equal(Math.max(...xs.slice(0, 550).map(Math.abs)), 0);
  assert.ok(xs[575] < -.05 && xs[575] >= -.08 && xs[590] < -.05);
  assert.ok(Math.abs(xs[650]) < .0001);
  h.engine.setPointer(1, 1, false, h.now);
  assert.ok(h.run(20).at(-1).ParamEyeBallX > .3);
  h.engine.onStateEvent(event("speaking", {gaze_target:"shy_down"}), h.now);
  assert.ok(h.run(20).at(-1).ParamEyeBallY < -.1);
  h.engine.onStateEvent(event("idle"), h.now);
  h.engine.setPointer(.6, 1, true, h.now);
  assert.ok(h.run(20).at(-1).ParamEyeBallY < -.3);
  for (let i = 0; i < 160; i++) {
    h.engine.setPointer(-.7, 1, true, h.now);
    h.step();
  }
  assert.ok(Math.abs(h.step().ParamEyeBallY) < .001, "focus and mouse moves cannot renew typing");
  h.engine.setTyping(true, h.now);
  assert.ok(h.run(20).at(-1).ParamEyeBallY < -.3);
  assert.ok(Math.abs(h.run(200).at(-1).ParamEyeBallY) < .001);
});

test("normalized half-response is eyes, head, then body on the same target", () => {
  const h = simulation();
  h.engine.setPointer(1, .3, false, 0);
  const frames = h.run(120);
  const half = key => frames.findIndex(f => f[key] >= frames.at(-1)[key] / 2) * 10;
  const eye = half("ParamEyeBallX"), head = half("ParamAngleX"), body = half("ParamBodyAngleX");
  assert.ok(eye < 50 && head - eye >= 70 && head - eye <= 140, [eye,head]);
  assert.ok(body - head >= 100 && body - head <= 220, [head,body]);
});

test("nonlinear close, hold, heavy reopen, shallow and paired blinks never lift a closed lid", () => {
  const b = {close:80, hold:40, reopen:160, depth:1};
  assert.deepEqual([0,40,80,120,160,200,240,280].map(age => blinkWeight(age,b)),
    [0,.875,1,1,.84375,.5,.15625,0]);
  const h = simulation(() => .05);
  const starts = [];
  let max = 0, previous = 0;
  for (let i = 0; i < 400; i++) {
    const f = h.step();
    const weight = h.weights.ParamEyeLOpen;
    assert.equal(f.ParamEyeLOpen, 0);
    assert.equal(f.ParamEyeROpen, 0);
    assert.equal(weight, h.weights.ParamEyeROpen);
    if (weight && !previous) starts.push(i);
    if (weight > .5) assert.ok(f.ParamEyeBallY < -.01);
    max = Math.max(max, weight);
    previous = weight;
  }
  assert.equal(starts.length, 2);
  assert.ok(max > .5 && max < .85);
  h.engine.onStateEvent(event("speaking", {blink_suppress:true}), h.now);
  for (let i = 0; i < 700; i++) {
    h.step();
    assert.equal(h.weights.ParamEyeROpen, 0);
  }
});

test("listening leans in, quiets sway, nods on a pause and releases while thinking varies", () => {
  let i = 0;
  const h = simulation(() => [ .1,.2,.3,.4,.9,.7,.6,.8 ][i++ % 8]);
  h.engine.setListeningState("listening", 0);
  const attentive = h.run(100).at(-1);
  assert.ok(attentive.ParamLean > .1 && attentive.ParamEyeBallY > 0 && h.weights.ParamWeight > .7);
  h.engine.setListeningState("transcribing", h.now);
  assert.ok(h.run(27).at(-1).ParamNod > .06);
  h.engine.setListeningState("waiting_first_audio", h.now);
  h.engine.setListeningState("idle", h.now);
  const directions = [.5,.5,.05,.15,.4,.1,.95,.7,.8,.9];
  const varied = simulation(() => directions.shift() ?? .5);
  varied.step(); // schedule the initial blink and glance
  varied.engine.onStateEvent(event("thinking"), varied.now);
  assert.ok(varied.run(40).at(-1).ParamEyeBallX < -.1);
  assert.ok(Math.abs(varied.run(115).at(-1).ParamEyeBallX) < .001);
  varied.engine.onStateEvent(event("thinking", {turn_id:2}), varied.now);
  assert.ok(varied.run(155).at(-1).ParamEyeBallX > .15);
  varied.engine.onStateEvent(event("preparing_voice"), varied.now);
  assert.ok(Math.abs(varied.run(30).at(-1).ParamEyeBallX) < .001);
  assert.ok(h.run(140).at(-1).ParamLean < .001);
  assert.ok(h.run(120).every(f => Math.abs(f.ParamGazeFocus) < .2));
});

test("speech accent follows a sustained rise or a new segment, not every syllable", () => {
  const h = simulation();
  h.engine.onStateEvent(event("speaking"), 0);
  const beats = [];
  for (let i = 0; i < 280; i++) {
    if (i === 175) h.engine.onStateEvent(event("speaking", {seg_idx:1}), h.now);
    const f = h.step(i % 16 < 8 ? .6 : .25);
    if (f.ParamNod > .02 && (!beats.length || i - beats.at(-1) > 60)) beats.push(i);
    if (f.ParamNod > .02) assert.ok(f.ParamBrowLY > .03 && f.ParamLean > 0);
  }
  assert.equal(beats.length, 2);
  assert.ok(beats[0] < 50 && beats[1] > 175);
});

test("phrase attack, sustained stillness, release and interlude weight shift scale down for soft singing", () => {
  function phrase(mode) {
    const h = simulation();
    const intro = h.run(90, 0, mode);
    const note = h.run(230, .62, mode);
    const gap = h.run(180, 0, mode);
    const still = note.slice(-100).map(f => f.ParamLean);
    assert.ok(Math.max(...still) - Math.min(...still) < .001);
    assert.ok(Math.max(...note.map(f => f.ParamLean)) > still[0]);
    assert.ok(gap.at(-1).ParamLean < .001 && Math.abs(gap.at(-1).ParamWeight) > .005);
    assert.ok(intro.every(f => f.ParamLean === 0 && f.ParamNod === 0));
    return still.at(-1);
  }
  assert.ok(phrase("sing_soft") < phrase("sing_full") * .6);
  const h = simulation();
  for (let i = 0; i < 200; i++) assert.equal(h.step(i%20 === 0 ? .9 : 0, "sing_full").ParamLean, 0);
});

test("facial cues ease in and out through fixed non-mouth channels, semantic clips beat defaults", () => {
  const h = simulation();
  const evt = event("speaking", {emotion:"warm", motion_cue:"head_tilt", extras:{
    arousal:.9, facial_cues:{blush:.8,wide:.6,teary:.5,deadpan:.3,brow:.4,ParamMouthForm:1,untrusted:1},
  }});
  h.engine.onStateEvent(evt, 0);
  const first = h.step(), held = h.run(90).at(-1);
  assert.ok(first.ParamCheek > 0 && first.ParamCheek < .1 && held.ParamCheek > .6);
  assert.ok(held.ParamWide > .4 && held.ParamTear > .45 && held.ParamDeadpan > .25 && held.ParamBrowLY > .1);
  assert.ok(held.ParamGazeFocus > .06);
  for (const id of [...mouth,"untrusted"]) assert.ok(!(id in held));
  h.engine.onStateEvent(event("idle"), h.now);
  assert.ok(h.run(100).at(-1).ParamCheek < .01);
  assert.equal(resolveEmotionReaction(evt, [], ["nod","tilt"], {warm:{clip:"nod"}}).clip, "tilt");
});

const bundle = new Script(buildSync({
  stdin: {resolveDir:fileURLToPath(new URL("../src/avatar/", import.meta.url)),
    contents:'export {Live2DStageAdapter} from "./Live2DStageAdapter"; export {P2LPlayer} from "./p2l/p2l.js";'},
  bundle:true, format:"iife", globalName:"app", write:false, logLevel:"silent",
}).outputFiles[0].text);
const wasmBytes = readFileSync(new URL("../public/live2d/p2l_runtime.wasm", import.meta.url));
const element = () => ({
  style:{setProperty(){}}, classList:{toggle(){}}, dataset:{}, clientWidth:400, clientHeight:600,
  appendChild(node){node.parentElement=this;}, replaceChildren(){}, setAttribute(){}, getAttribute(){},
  addEventListener(){}, removeEventListener(){}, getBoundingClientRect:()=>({left:0,right:400,top:0,width:400,height:600}),
});

function stageFixture(t, player, meta = {}) {
  let now = 100, frame;
  const motion = Object.assign(new EventTarget(), {matches:false});
  const context = {
    window:{matchMedia:()=>motion},
    performance:{now:()=>now}, document:{...element(),createElement:element},
    requestAnimationFrame(fn){frame=fn;return 1;}, cancelAnimationFrame(){frame=null;},
    ResizeObserver:class {observe(){} disconnect(){}},
  };
  bundle.runInNewContext(context);
  const stage = new context.app.Live2DStageAdapter();
  if (player) {
    Object.assign(stage, {player,meta,canvas:element(),idleClipId:"idle"});
    stage.updateBehaviors();
    stage.startLoop();
  }
  t.after(()=>stage.dispose());
  return {stage,context,motion, step(ms = 10){now+=ms;frame(now);}};
}

test("preparation and speech share one clip, automatic wink expires while manual wink sticks", t => {
  const played = [];
  const player = {
    clips:["idle","tilt"], expressions:["wink"], hitAreas:[],
    behaviors(flags){assert.equal(flags,10);}, play(id){played.push(id);},
    expression(id){this.face=id;}, clipFinished:()=>false, overrideParameter(){}, setParameter(){},
    lipSync(_,enable){assert.equal(enable,false);}, update(){}, draw(){}, dispose(){},
  };
  const h = stageFixture(t,player,{emotion_map:{playful_tease:{expression:"wink",clip:"tilt"}}});
  const tease = {emotion:"playful_tease"};
  h.stage.onStateEvent(event("preparing_voice",tease));
  h.step(150);
  h.stage.onStateEvent(event("speaking",tease));
  assert.deepEqual(played, ["tilt"]);
  h.step(2000);
  assert.equal(player.face,"wink");
  h.step(1400);
  assert.equal(player.face,null);
  player.clipFinished = () => true;
  h.step();
  h.stage.onStateEvent(event("preparing_voice",{...tease,turn_id:2}));
  h.step(3600);
  assert.equal(player.face,null);
  h.stage.onStateEvent(event("speaking",{...tease,turn_id:2}));
  assert.equal(player.face,null);
  assert.deepEqual(played,["tilt","idle","tilt","idle"]);
  h.stage.onStateEvent(event("speaking",tease));
  h.stage.setLive2DExpression("wink");
  h.stage.onStateEvent(event("idle"));
  h.step(5000);
  assert.equal(player.face,"wink");
});

test("touch looks first, shares manual clip poses, attenuates repeats and waits for native completion", t => {
  const h = simulation();
  assert.equal(h.engine.touch(1,1,0),1);
  const second = h.engine.touch(1,1,150);
  assert.ok(second < .6 && h.engine.touch(1,1,300) < second && h.engine.touch(1,1,9500) > .98);
  let elapsed = 0;
  const played = [], poses = [];
  const player = {
    clips:["tilt","idle"], expressions:[], hitAreas:["head"], hitTest:()=>"head",
    play(id){played.push(id);elapsed=0;}, showPose(i,j){poses.push([i,j]);return 1;},
    behaviors(){}, expression(){}, overrideParameter(){}, setParameter(k,v){this[k]=v;},
    clipFinished:()=>elapsed>=1640, lipSync(){}, update(dt){elapsed+=dt*1000;}, draw(){}, dispose(){},
  };
  const f = stageFixture(t,player,{hit_clips:{head:"tilt"},clip_poses:{tilt:{hand:"open"},idle:{hand:"closed"}}});
  f.stage.poseGroups=[{name:"hand",entries:["closed","open"]}];
  const tap = () => f.stage.onCanvasPointerDown({button:0,clientX:380,clientY:200});
  tap();
  f.step(50);
  assert.ok(player.ParamEyeBallX > .12 && !played.length);
  f.step(50);
  assert.deepEqual(played,["tilt"]);
  tap();
  for(let i=0;i<15;i++) f.step(100);
  assert.deepEqual(played,["tilt"]);
  f.step(100);
  assert.deepEqual(played,["tilt","idle"]);
  f.stage.setLive2DClip("tilt");
  assert.deepEqual(poses,[[0,1],[0,0],[0,1]]);
});

test("fallback retry is single-flight and clears failure information after recovery", async t => {
  const {stage,context} = stageFixture(t);
  let requests=0, notify;
  const statuses=[];
  context.fetch=async url => {
    if (url.endsWith(".wasm")) return {ok:true,arrayBuffer:async()=>wasmBytes};
    requests++;
    return {ok:requests>1,status:503,arrayBuffer:async()=>new ArrayBuffer(1)};
  };
  context.app.P2LPlayer.fromBytes=async()=>({
    clips:[],expressions:[],hitAreas:[],poseGroups:()=>[],parameterRanges:()=>[],behaviors(){},dispose(){},
  });
  const failed=Promise.withResolvers(), recovered=Promise.withResolvers();
  notify=failed.resolve;
  stage.mount(element(),{modelUrl:"/rig",portraitUrl:"/portrait",
    onStatusChange:s=>{statuses.push(s);if(!s.loading) notify(s);}});
  const fallback=await failed.promise;
  assert.equal(fallback.desiredAdapterId,"live2d_web");
  assert.equal(fallback.actualAdapterId,"portrait_2d");
  assert.match(fallback.fallbackReason,/503/);
  notify=recovered.resolve;
  fallback.retryLoad();
  fallback.retryLoad();
  assert.ok(statuses.at(-1).loading);
  const ready=await recovered.promise;
  assert.equal(requests,2);
  assert.equal(ready.actualAdapterId,"live2d_web");
  assert.equal(ready.fallbackReason,undefined);
  assert.equal(ready.retryLoad,undefined);
  assert.equal(stage.getLive2DInfo().fallbackActive,false);
});

async function mountedStage(t, meta = {}) {
  const h = stageFixture(t);
  const statuses = [], players = [];
  const ready = Promise.withResolvers();
  h.context.fetch = async url => ({ok:true, arrayBuffer:async()=>url.endsWith(".wasm") ? wasmBytes : new ArrayBuffer(1)});
  h.context.app.P2LPlayer.fromBytes = async () => {
    const player = {
      clips:["idle","nod"], expressions:["wink","smile"], hitAreas:["head"], hitTest:()=>"head",
      poseGroups:()=>meta.pose_groups?.map(g=>g.entries.length) ?? [], showPose:()=>true,
      parameterRanges:()=>[], behaviors(flags){this.flags=flags;},
      expression(id){this.face=id;}, play(id){this.clip=id;}, clipFinished:()=>false,
      overrideParameter(id,v,w){assert.ok(Number.isFinite(w));this.setParameter(id,v);},
      setParameter(id,v){assert.ok(Number.isFinite(v),id);this[id]=v;},
      lipSync(v){assert.ok(Number.isFinite(v));}, update(){}, draw(){}, dispose(){},
    };
    players.push(player);
    return player;
  };
  h.stage.mount(element(), {modelUrl:"/rig",portraitUrl:"/portrait",live2dMeta:meta,
    onStatusChange:s=>{statuses.push(s);if(!s.loading) ready.resolve(s);}});
  assert.equal((await ready.promise).actualAdapterId,"live2d_web");
  return {...h,players,player:players[0],statuses};
}

test("loss during async texture loading abandons the old player and exposes retry", async t => {
  const {stage,context}=stageFixture(t);
  const started=Promise.withResolvers(), textures=Promise.withResolvers();
  const statuses=[];
  context.document.createElement=()=>Object.assign(new EventTarget(),{
    ...element(), addEventListener:EventTarget.prototype.addEventListener,
    removeEventListener:EventTarget.prototype.removeEventListener,
  });
  context.fetch=async url=>({ok:true,arrayBuffer:async()=>url.endsWith(".wasm") ? wasmBytes : new ArrayBuffer(1)});
  context.app.P2LPlayer.fromBytes=canvas=>{started.resolve(canvas);return textures.promise;};
  stage.mount(element(),{modelUrl:"/rig",portraitUrl:"/portrait",onStatusChange:s=>statuses.push(s)});
  const canvas=await started.promise;
  canvas.dispatchEvent(new Event("webglcontextlost"));
  assert.equal(statuses.at(-1).actualAdapterId,"portrait_2d");
  assert.equal(typeof statuses.at(-1).retryLoad,"function");
  const dispose=t.mock.fn();
  textures.resolve({dispose});
  await new Promise(resolve=>setImmediate(resolve));
  assert.equal(dispose.mock.callCount(),1);
  assert.equal(stage.player,null);
  assert.equal(stage.rafId,0);
});

test("draw/update failure leaves no orphan RAF and retry restores user camera and poses only", async t=>{
  const {stage,player,step,statuses}=await mountedStage(t,{
    views:[{name:"full",box:[0,0,1,1]},{name:"close",box:[0,0,.4,.4]}],
    pose_groups:[{name:"coat",entries:["white","blue"]},{name:"hat",entries:["off","on"]}],
    clip_poses:{nod:{coat:"white",hat:"on"}},
  });
  stage.setLive2DView("close");
  stage.setLive2DPose("coat","blue");
  stage.setLive2DClip("nod");
  assert.equal(stage.getLive2DInfo().activePoses.hat,"on");
  for (const failure of ["update","draw"]) {
    stage.player[failure]=()=>{throw Error("private shader log");};
    step(32);
    assert.equal(stage.rafId,0);
    assert.equal(statuses.at(-1).actualAdapterId,"portrait_2d");
    assert.doesNotMatch(statuses.at(-1).fallbackReason,/private/);
    const ready=Promise.withResolvers();
    stage.mountOptions.onStatusChange=s=>{statuses.push(s); if(!s.loading)ready.resolve(s);};
    statuses.at(-1).retryLoad();
    await ready.promise;
    assert.notEqual(stage.player,player);
    const info=stage.getLive2DInfo();
    assert.equal(info.activeView,"close");
    assert.deepEqual({...info.activePoses},{coat:"blue",hat:"off"});
  }
});

test("high refresh displays pace idle and modal at 30, active at 60 and hidden at zero", async t=>{
  for(const hz of [60,120,144,240]) {
    const {stage,player,step,context}=await mountedStage(t);
    let draws=0, samples=0;
    player.draw=()=>{draws++;};
    const run=target=>{
      draws=0;
      for(let i=0;i<hz*3;i++)step(1000/hz);
      assert.ok(Math.abs(draws-3*target)<=1, hz+" Hz: "+draws+" draws for "+target+" FPS");
    };
    run(30);
    stage.setListeningState("listening");
    run(60);
    stage.setListeningState("idle");
    stage.onPlaybackClock("song",0,0,{songAudio:()=>{samples++;return {rms:.2,peak:.4};}});
    run(60);
    stage.covered=true;
    run(30);
    assert.equal(samples,hz*6);
    context.document.hidden=true;
    stage.onVisibilityChange();
    assert.equal(stage.rafId,0);
    context.document.hidden=false;
    stage.onVisibilityChange();
    stage.covered=false;
    run(60);
  }
});

test("reloading a live rig replays locally and an ordinary speech stop clears the cue", async t => {
  const {stage}=await mountedStage(t,{speech_spectrum:true});
  const input=t.mock.method(stage,"onStateEvent");
  stage.onStateEvent(event("speaking"));
  stage.onPlaybackClock("/voice",0,.2,{performance_mode:"speech"});
  await stage.loadRig("/rig","Rig");
  assert.equal(input.mock.callCount(),1);
  assert.equal(stage.speaking,true);
  stage.onAudioTick(.3,.4);
  stage.onPlaybackClock(null,0,0);
  assert.equal(stage.speaking,false);
  assert.equal(stage.latestState,undefined);
  assert.equal(stage.lipLevel,0);
});

test("context recovery applies a saved hand pose after the idle clip's pose", async t => {
  const {stage,statuses}=await mountedStage(t,{
    pose_groups:[{name:"hand",entries:["closed","open"]}],
    clip_poses:{idle:{hand:"closed"}},
  });
  stage.setLive2DPose("hand","open");
  stage.onContextLost();
  const recovered=Promise.withResolvers();
  stage.mountOptions.onStatusChange=s=>{if(!s.loading)recovered.resolve(s);};
  statuses.at(-1).retryLoad();
  assert.equal((await recovered.promise).actualAdapterId,"live2d_web");
  assert.equal(stage.getLive2DInfo().activeClip,"idle");
  assert.equal(stage.getLive2DInfo().activePoses.hand,"open");
});

test("context recovery restores a manual smile before replaying an automatic wink", async t => {
  const {stage,players,statuses,step} = await mountedStage(t);
  stage.onStateEvent(event("speaking",{emotion:"playful_tease"}));
  assert.equal(players[0].face,"wink");
  stage.setLive2DExpression("smile");
  stage.onContextLost();
  const recovered = Promise.withResolvers();
  const retry = statuses.at(-1).retryLoad;
  stage.mountOptions.onStatusChange = s=>{if(!s.loading) recovered.resolve(s);};
  retry();
  assert.equal((await recovered.promise).actualAdapterId,"live2d_web");
  stage.onStateEvent(event("idle"));
  step(4000);
  assert.equal(players[1].face,"smile");
  await stage.loadRig("/other","Other");
  assert.equal(stage.getLive2DInfo().activeExpression,null);
});

test("nonfinite vocal shapes and expression parameters recover on the next valid frame", async t => {
  const {stage,player,step} = await mountedStage(t,{speech_spectrum:true,default_params:{ParamCheek:Infinity},
    emotion_map:{warm:{params:{ParamMouthForm:NaN,ParamBrowLY:-Infinity}}}});
  stage.onStateEvent(event("speaking",{emotion:"warm",mouth_form:Infinity}));
  const frame = {rms:.4,peak:.5,vocalLevel:.8,vocalShape:{form:NaN,pucker:Infinity,tongue:-Infinity}};
  stage.onPlaybackClock("song",0,0,{songAudio:()=>frame});
  step();
  assert.ok(Object.values(stage.speechTarget).every(Number.isFinite));
  const good = {form:.2,pucker:.7,tongue:.6,aperture:1};
  const bad = {...frame.vocalShape,aperture:NaN};
  assert.ok(Object.values(interpolateSpeechShape(bad,good,.02)).every(Number.isFinite));
  assert.ok(Object.values(interpolateSpeechShape(good,bad,.02)).every(Number.isFinite));
  frame.vocalShape = good;
  step();
  assert.ok(player.ParamPucker > 0 && player.ParamTongue > 0);
});

test("visibility changes cancel delayed touches and stalled frames expire them", async t => {
  for (const hide of [true,false]) {
    const {stage,context,player,step} = await mountedStage(t);
    stage.onCanvasPointerDown({button:0,clientX:200,clientY:100});
    assert.ok(stage.pendingTouch);
    if (hide) {
      context.document.hidden=true;
      stage.onVisibilityChange();
      context.document.hidden=false;
      stage.onVisibilityChange();
    }
    step(hide ? 110 : 501);
    assert.equal(player.clip,"idle");
    assert.equal(stage.pendingTouch,undefined);
  }
});

test("runtime motion preferences switch native breath and idle together and unsubscribe", async t => {
  const {stage,motion,player} = await mountedStage(t);
  const change = matches=>{motion.matches=matches;motion.dispatchEvent(new Event("change"));};
  assert.deepEqual([player.flags,player.clip],[10,"idle"]);
  change(true);
  assert.deepEqual([player.flags,player.clip],[8,null]);
  change(false);
  assert.deepEqual([player.flags,player.clip],[10,"idle"]);
  assert.equal(getEventListeners(motion,"change").length,1);
  stage.dispose();
  assert.equal(getEventListeners(motion,"change").length,0);
});

test("outgoing rig FPS cannot mark the incoming rig ready during a delayed load", async t => {
  const {stage,context,statuses,step} = await mountedStage(t);
  const response = Promise.withResolvers();
  context.fetch = ()=>response.promise;
  const loading = stage.loadRig("/other","Other");
  const count = statuses.length;
  step(1200);
  assert.equal(statuses.length,count);
  assert.equal(statuses.at(-1).loading,true);
  response.resolve({ok:true,arrayBuffer:async()=>new ArrayBuffer(1)});
  await loading;
  assert.equal(statuses.at(-1).loadedName,"Other");
  assert.equal(statuses.at(-1).loading,false);
});

const models = new URL("../../data/live2d/",import.meta.url);
const manifest = existsSync(models) && readdirSync(models).map(name => new URL(name+"/live2d.json",models))
  .find(path => existsSync(path) && JSON.parse(readFileSync(path)).speech_spectrum);

class HeadlessRig extends P2LPlayer {
  setupGl() {}
  draw() {}
  dispose() { this.rt.p2l_rig_free(this.rig); }
}

test("real WASM wink and closed laugh eyes survive a full blink and tilt runs past 1.5 seconds", {
  skip: !manifest && "local spectrum model unavailable",
}, t => {
  const meta = JSON.parse(readFileSync(manifest));
  const rt = new WebAssembly.Instance(new WebAssembly.Module(wasmBytes)).exports;
  const rig = new HeadlessRig(null,rt,readFileSync(new URL(meta.rig_file,manifest)));
  const h = stageFixture(t,rig,meta);
  const lids = ["ParamEyeLOpen","ParamEyeROpen"].map(id=>rig.parameters.indexOf(id));
  for (const expression of ["wink","laugh"]) {
    h.stage.engine = new Live2DExpressionEngine(()=>.5);
    h.stage.setLive2DExpression(expression);
    const samples = Array.from({length:460},()=>{
      h.step();
      const values = rig.parameterValues();
      return lids.map(i=>values[i]);
    }).slice(90);
    assert.ok(samples.every(([,right])=>right===0));
    if (expression==="wink") {
      assert.ok(samples[0][0]>.8 && samples.at(-1)[0]>.8);
      assert.ok(samples.some(([left])=>left===0),"the other eye actually blinked");
    } else assert.ok(samples.every(([left])=>left===0));
  }
  h.stage.playTransientClip("tilt");
  for (let i=0;i<155;i++) h.step();
  assert.equal(h.stage.activeClip,"tilt");
  for (let i=0;i<15;i++) h.step();
  assert.equal(h.stage.activeClip,"idle");
});

test("real WASM engine ON/OFF has exactly zero delta on all four singing parameters", {
  skip: !manifest && "local spectrum model unavailable",
}, t => {
  const meta = JSON.parse(readFileSync(manifest));
  const bytes = readFileSync(new URL(meta.rig_file,manifest));
  const module = new WebAssembly.Module(wasmBytes);
  const pair = [true,false].map(enabled => {
    const rig = new HeadlessRig(null,new WebAssembly.Instance(module).exports,bytes);
    const h = stageFixture(t,rig,meta);
    if (!enabled) h.stage.engine.apply = () => {};
    h.stage.setLive2DClip("idle");
    return {...h,rig};
  });
  const indices = mouth.map(id=>pair[0].rig.parameters.indexOf(id));
  assert.ok(indices.every(i=>i>=0));
  const delta = mouth.map(()=>0), changed = mouth.map(()=>new Set());
  let frame = 0, reads = 0, eyeDelta = 0, lag = 0, breath = 0;
  const bins = new Uint8Array(512);
  const sample = () => {
    reads++;
    return {rms:frame%19===0 ? 0 : .12,peak:.21,bins,rate:48000};
  };
  for (const hz of [30,60,90,120,144,240]) {
    for (const [i,emotion] of ["bright_smile","playful_tease","excited_hype","sad_vulnerable"].entries()) {
      for (const {stage} of pair) {
        stage.onStateEvent(event("speaking",{emotion,seg_idx:i,extras:{arousal:.8,facial_cues:{blush:.6,wide:.4}}}));
        stage.onPlaybackClock("track",0,0,{emotion,performance_mode:i%2 ? "sing_soft":"sing_full",songAudio:sample});
        stage.setPointer(i%2 ? .9 : -.9,.5,false);
      }
      for(let j=0;j<hz;j++) {
        const bin = Math.round([320,750,1340,2400,5100][Math.floor(j*5/hz)]*1024/48000);
        bins.fill(0);
        bins.fill(200,bin-1,bin+2);
        const [on,off] = pair.map(({step,rig})=>{step(1000/hz);return rig.parameterValues();});
        frame++;
        indices.forEach((index,k)=>{
          delta[k]=Math.max(delta[k],Math.abs(on[index]-off[index]));
          changed[k].add(on[index]);
        });
        const index = id=>pair[0].rig.parameters.indexOf(id);
        eyeDelta=Math.max(eyeDelta,Math.abs(on[index("ParamEyeBallX")]-off[index("ParamEyeBallX")]));
        lag=Math.max(lag,Math.abs(on[index("LagX")]));
        breath=Math.max(breath,on[index("ParamBreath")]);
      }
    }
  }
  assert.equal(reads,frame*2,"one sampler call per adapter per animation frame");
  assert.ok(changed.every(values=>values.size>20),"all four articulation channels exercised");
  assert.ok(eyeDelta>.2 && lag>.01 && breath>.2,"gaze, pupil inertia and native breathing are active");
  assert.deepEqual(delta,[0,0,0,0]);
  t.diagnostic(frame+" paired frames, max absolute deltas "+JSON.stringify(delta));
});
