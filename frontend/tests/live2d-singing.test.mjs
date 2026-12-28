import assert from "node:assert/strict";
import {existsSync, readFileSync, readdirSync} from "node:fs";
import test from "node:test";
import {fileURLToPath} from "node:url";
import {Script} from "node:vm";
import {buildSync} from "esbuild";
import {P2LPlayer} from "../src/avatar/p2l/p2l.js";
import {vocalFrameAt,vocalLevelAt} from "../src/services/songPlayer.ts";

// Each test gets a real player, controls, signals and stage in its own virtual
// window. Advance the media timer and the render loop independently.
const bundle = new Script(buildSync({
  stdin: {resolveDir: fileURLToPath(new URL("../src/", import.meta.url)), contents: `
    export * from "./services/singingControls";
    export {playbackClient} from "./services/api";
    export {activeCharacterSignal,activeSessionSignal,isSpeakingSignal,pendingSpeechSignal} from "./state/appStore";
    export {Live2DStageAdapter} from "./avatar/Live2DStageAdapter";
    export {UnityStageAdapter} from "./avatar/UnityStageAdapter";
    export {P2LPlayer} from "./avatar/p2l/p2l.js";
  `},
  format: "iife", globalName: "app", bundle: true, write: false, logLevel: "silent",
}).outputFiles[0].text, {filename:"singing-bundle.js"});

const models = new URL("../../data/live2d/", import.meta.url);
const rigUrl = existsSync(models) && readdirSync(models)
  .map(name => new URL(name + "/live2d.json", models))
  .find(url => existsSync(url) && JSON.parse(readFileSync(url)).speech_spectrum);
// Public framework checkouts omit local models. Never copy one into a fixture.
class HeadlessRig extends P2LPlayer {
  setupGl() {}
  draw() {}
  dispose() { this.rt.p2l_rig_free(this.rig); }
  param(name) { return this.parameterValues()[this.parameters.indexOf(name)]; }
}
function loadRig() {
  const meta = JSON.parse(readFileSync(rigUrl));
  const wasm = readFileSync(new URL("../public/live2d/p2l_runtime.wasm", import.meta.url));
  const {exports} = new WebAssembly.Instance(new WebAssembly.Module(wasm));
  const rig = new HeadlessRig(null, exports, readFileSync(new URL(meta.rig_file, rigUrl)));
  return {rig, meta};
}

class ParameterRig {
  expressions = ["excited", "laugh", "surprise"];
  clips = [];
  values = {};
  expression(name) { this.face = name; }
  overrideParameter(name, value, weight) { this.values[name] = weight ? value : undefined; }
  param(name) { return this.values[name] ?? (this.face ? .4 : 0); }
  play() {} lookAt() {} setParameter() {} behaviors() {} lipSync() {} update() {} draw() {} dispose() {}
}

const flush = () => new Promise(resolve => setImmediate(resolve));
const span = xs => Math.max(...xs) - Math.min(...xs);
const base = {character_id:"sample", id:"test", title:"test", duration_s:40, full_audio:"mix", vocal_audio:""};
function setup(t, {rig = new ParameterRig(), meta = {speech_spectrum:true}} = rigUrl ? loadRig() : {}) {
  const input = {rms:.11, bright:false, reads:0, mouth:null, requests:[], timings:[], lyricsRequests:[], clocks:[], events:[]};
  let now = 1000, serial = 0, audio, aside;
  const frames = new Map(), timers = new Map();
  const context = {
    console, AbortController, queueMicrotask, atob, performance:{now:()=>now},
    WebSocket:{OPEN:1}, matchMedia:()=>({matches:false}),
    ResizeObserver: class { observe(){} disconnect(){} },
    document: {hidden:false, addEventListener(){}, removeEventListener(){},
      createElement:()=>({style:{setProperty(){}},classList:{toggle(){}},clientHeight:500,clientWidth:500,
        appendChild(child){child.parentElement=this;}, setAttribute(){},addEventListener(){},removeEventListener(){}})},
    requestAnimationFrame(fn) { frames.set(++serial,fn); return serial; },
    cancelAnimationFrame(id) { frames.delete(id); },
    setInterval(fn, ms) { timers.set(++serial,{fn, ms, next:now+ms}); return serial; },
    clearInterval(id) { timers.delete(id); },
    setTimeout(fn,ms) { timers.set(++serial,{fn,next:now+ms}); return serial; },
    clearTimeout(id) { timers.delete(id); },
    Audio: class {
      constructor() { audio = this; }
      paused = true; currentTime = 0; readyState = 4;
      async play() { this.paused = false; this.onplaying?.(); }
      pause() { this.paused = true; }
      removeAttribute() {} load() {}
    },
    AudioContext: class {
      state = "running"; sampleRate = 48000; destination = {};
      get currentTime() { return now/1000; }
      createGain() { return {gain:{setValueAtTime(){},cancelScheduledValues(){},linearRampToValueAtTime(){}},connect(){},disconnect(){}}; }
      createMediaElementSource() { return {connect(){},disconnect(){}}; }
      createAnalyser() { return {
        get frequencyBinCount() { return this.fftSize/2; },
        getFloatTimeDomainData(samples) {
          input.reads++;
          for (let i=0; i<samples.length; i++) samples[i] = (i%2 ? 1 : -1) * input.rms;
        },
        getByteFrequencyData(bins) {
          const k = bins.length/24000;
          bins.fill(0);
          if (input.dark) {bins.fill(245, 220*k, 420*k); bins.fill(240, 1100*k, 1450*k);}
          else {bins.fill(180, 560*k, 730*k); if (input.bright) bins.fill(250, 1800*k, 2700*k);}
        },
      }; }
      async decodeAudioData() {
        const data = new Float32Array(48000).fill(.12);
        return {duration:1,sampleRate:48000,getChannelData:()=>data};
      }
      createBufferSource() {
        return aside = {connect(){},disconnect(){},start(){},stop(){this.stopped=true;}};
      }
      async close() {}
    },
    async fetch(url, options) {
      if (url === "/live2d/p2l_runtime.wasm") return {ok:true,
        arrayBuffer:async()=>readFileSync(new URL("../public/live2d/p2l_runtime.wasm", import.meta.url))};
      if (url === "/rig") return {ok:true, arrayBuffer:async()=>input.rigBytes};
      const path = url.split("?")[0];
      const data = async () => {
        if (path === "/api/songs") return {songs:input.songs ?? []};
        if (path.endsWith("/cue")) return {
          ...JSON.parse(options.body), cue_id:"issued", song_id:base.id, title:"test", turn_id:2,
          audio_url:"mix", start_s:0, end_s:40, has_lrc:false, vocal_clip_key:"song:sample:test:full", ...input.cue,
        };
        if (path.endsWith("/vocal-mouth")) {
          if (url.includes("timing_only=true")) {
            input.timings.push(options.signal);
            return input.timing ?? {};
          }
          input.requests.push(options.signal);
          if (!input.mouth) throw Error("offline");
          return input.mouth;
        }
        if (path.endsWith("/lyrics")) {
          input.lyricsRequests.push(options.signal);
          return {lyrics:await input.lyrics ?? []};
        }
        if (path.endsWith("/audition")) return {audio_url:"/aside",duration_ms:1000};
        if (path === "/api/songs/event") input.events.push(JSON.parse(options.body));
        return {};
      };
      return {ok:true,json:data,arrayBuffer:async()=>new ArrayBuffer(0)};
    },
  };
  context.window = context;
  bundle.runInNewContext(context);
  const app = context.app;
  app.activeCharacterSignal.value = {id:"sample", default_emotion:"neutral"};
  app.activeSessionSignal.value = {id:"session",active_branch_id:"main"};
  const stage = new app.Live2DStageAdapter();
  Object.assign(stage,{player:rig,meta});
  stage.startLoop();
  const clock = stage.onPlaybackClock?.bind(stage);
  stage.onPlaybackClock = (...args) => { input.clocks.push(args[0]); clock?.(...args); };
  input.target = stage;
  const unbind = app.connectSinging(()=>input.target,()=>{});
  t.after(()=>{unbind(); stage.dispose();});
  function advance(ms) {
    if (audio && !audio.paused && !audio.seeking && !app.songBuffering.peek()) audio.currentTime += ms/1000;
    now += ms;
  }
  function frame(ms = 1000/60) {
    const end = now + ms;
    while (true) {
      const next = [...timers].sort((a,b)=>a[1].next-b[1].next)[0];
      if (!next || next[1].next > end) break;
      const [id,timer] = next;
      advance(timer.next-now);
      if (timer.ms) timer.next += timer.ms;
      else timers.delete(id);
      timer.fn();
    }
    advance(end-now);
    for (const [id,fn] of [...frames]) if (frames.delete(id)) fn(now);
    return rig.param("ParamMouthOpenY");
  }
  return {app,stage,rig,input,frame, get audio(){return audio;}, get aside(){return aside;},
    async play(cue={},mode="full") {
      input.cue = cue;
      await app.requestSong(base,mode);
      await flush();
    },
    run(n,hz=60) { return Array.from({length:n},()=>frame(1000/hz)); },
  };
}

for (const real of [false,true]) {
  const label = real ? "WASM" : "parameter rig";
  const options = {skip:real && !rigUrl && "no local spectrum model"};
  test(label+" holds a steady note at six refresh rates and independent timer phases", options, async t=>{
    const h = setup(t, real ? loadRig() : {});
    await h.play({vocal_phrases:[[0,39]]});
    let worst = 0;
    for (const hz of [30,60,90,120,144,240]) {
      for (const phase of [0,4,19,33]) {
        const ms = h.audio.currentTime * 1000;
        h.frame((phase - ms % 50 + 50) % 50 || 50);
        h.run(Math.ceil(hz*.35),hz);
        const xs = h.run(Math.ceil(hz*.4),hz);
        worst = Math.max(worst,span(xs));
        assert.ok(Math.min(...xs)>.25 && span(xs)<.02, hz+"Hz "+phase+"ms jitter="+span(xs));
      }
    }
    t.diagnostic("worst sustained ParamMouthOpenY peak-to-peak = "+worst);
    assert.ok(h.input.reads > h.input.clocks.length*3);
    assert.ok(h.input.clocks.length<450);
    assert.ok(h.frame(190)>.25, "first frame after throttling samples current audio");
  });

  test(label+" holds the jaw closed through expressions, resumes and releases on pause/stop", options, async t=>{
    const h = setup(t,real ? loadRig() : {});
    for (const emotion of ["excited_hype","laugh","surprise"]) {
      await h.play({emotion,vocal_phrases:[[0,1],[6,8]]});
      assert.ok(h.run(20).at(-1)>.2);
      h.app.seekSong(1.5);
      assert.equal(Math.max(...h.run(180).slice(7)),0,emotion);
      assert.equal(h.rig.param("ParamMouthOpenY"),0);
      assert.ok(h.rig.param("ParamBrowLY")>.15,emotion);
      h.app.seekSong(6);
      assert.ok(h.run(20).at(-1)>.2);
      for (const release of [h.app.toggleSongPause,h.app.stopSinging]) {
        release();
        h.stage.onStateEvent({state:"idle",emotion});
        assert.ok(h.run(35).at(-1)>.25,emotion);
        if (release===h.app.toggleSongPause) {
          h.app.toggleSongPause(); await flush();
          h.app.seekSong(2);
          assert.equal(h.run(40).at(-1),0);
        }
      }
    }
  });
}

test("soft singing crosses the old RMS gate continuously, even with repeated breath noise",async t=>{
  const h = setup(t);
  await h.play({},"acapella");
  let previous = 0;
  for (let i=0; i<=90; i++) {
    h.input.rms = .005+i*.0001;
    const y = h.run(12).at(-1);
    assert.ok(y>=previous-1e-6 && y-previous<.012, h.input.rms+" jump "+(y-previous));
    previous = y;
  }
  assert.ok(previous>.1);
  h.input.rms=.009; h.run(25);
  const values = Array.from({length:90},(_,i)=>{
    h.input.rms = i%2 ? .0089 : .0091;
    return h.frame();
  });
  assert.ok(span(values)<.01);
  h.input.rms=0;
  assert.equal(h.run(25).at(-1),0);
});

const withStem = {...base,vocal_audio:"vocal"};
const stem = "song:sample:test:vocal";
const wasmOnly = {skip:!rigUrl && "no local spectrum model"};
const mouthParams = ["ParamMouthOpenY","ParamMouthForm","ParamPucker","ParamTongue"];
function steady(level=180, shape=[-40,115,-68]) {
  const levels = Array(1200).fill(level);
  return {fps:30,offset_ms:0,levels,shapes_b64:Buffer.from(levels.flatMap(()=>shape)).toString("base64")};
}
function envelope() {
  return {fps:30,offset_ms:500,levels:Array.from({length:150},(_,i)=>i>=45 && i<90 ? 180 : 0),
    vocal_phrases:[[0,4]]};
}

test("stem frame interpolation handles negative offsets, bounds and missing curves",()=>{
  const curve = {fps:30,offset_ms:-500,levels:[255,0,255]};
  assert.equal(vocalLevelAt(curve,.4),0);
  assert.equal(vocalLevelAt(curve,.5),1);
  assert.ok(Math.abs(vocalLevelAt(curve,.5+1/60)-.5)<1e-6);
  assert.equal(vocalLevelAt(curve,.7),0);
  assert.equal(vocalLevelAt({...curve,levels:[]},.51),undefined);
  const shapes = new Int8Array([-127,127,-127, 127,0,127, 0,0,0]);
  const frame = vocalFrameAt({...curve,shapes},.5+1/60);
  assert.ok(Math.abs(frame.vocalShape.form)<1e-6 && Math.abs(frame.vocalShape.tongue)<1e-6);
  assert.ok(Math.abs(frame.vocalShape.pucker-.5)<1e-6);
});

test("WASM isolates all four mouth parameters from mixed drums, including jaw-only curves",wasmOnly,async t=>{
  const h = setup(t,loadRig());
  for (const shaped of [true,false]) {
    h.input.mouth = steady();
    if (!shaped) delete h.input.mouth.shapes_b64;
    await h.play({vocal_clip_key:stem,vocal_phrases:[[0,35]]});
    h.run(45);
    const values = Array.from({length:90},(_,i)=>{
      h.input.rms = i%3 ? .015 : .98;
      h.input.bright = i%20<10;
      h.input.dark = !h.input.bright;
      // A stray push tick must not compete with the song's pull sampler either.
      h.stage.onAudioTick(h.input.rms,.99,new Uint8Array(1024).fill(i%2 ? 255 : 0));
      h.frame();
      return mouthParams.map(p=>h.rig.param(p));
    });
    const ranges = mouthParams.map((p,k)=>{
      const delta = span(values.map(v=>v[k]));
      assert.ok(delta < .001,p+" varied by "+delta);
      return delta;
    });
    t.diagnostic((shaped ? "vocal shapes" : "jaw only")+" peak-to-peak "+JSON.stringify(ranges));
    assert.ok(values[0][0]>.5);
    assert.ok(shaped ? values[0][2]>.8 && values[0][3]<-.4 && values[0][1]<0 : Math.abs(values[0][2])<.01);
    assert.equal(h.input.reads,0);
  }
  for (const mode of ["acapella","hum","full"]) {
    await h.play({},mode);
    h.input.rms=.09; h.input.bright=true; h.input.dark=false;
    h.run(30);
    const bright = mouthParams.map(p=>h.rig.param(p));
    h.input.rms=.16; h.input.bright=false; h.input.dark=true;
    h.run(30);
    mouthParams.forEach((p,i)=>assert.ok(Math.abs(h.rig.param(p)-bright[i])>.05,mode+" "+p));
  }
  assert.ok(h.input.reads>0);
});

test("WASM keeps a wide formal phrase closed during cold analysis and releases live audio into stem silence",wasmOnly,async t=>{
  const h = setup(t,loadRig());
  const pending = Promise.withResolvers();
  h.input.mouth=pending.promise;
  await h.play({vocal_clip_key:stem,vocal_phrases:[[0,35]]});
  assert.equal(Math.max(...h.run(96)),0);
  assert.equal(h.input.reads,0);
  pending.resolve(steady(0)); await flush();
  assert.equal(Math.max(...h.run(10)),0);
  // A previously mix-only song gets its first stem during live playback.
  await h.play();
  const before=h.run(25).at(-1);
  assert.ok(before>.6);
  const handoff=Promise.withResolvers();
  h.input.mouth=handoff.promise;
  h.input.songs=[withStem];
  await h.app.refreshSongbook();
  handoff.resolve(steady(0)); await flush();
  const release=h.run(8);
  t.diagnostic("handoff at 60 Hz "+[before,...release].map(v=>v.toFixed(3)).join(" "));
  assert.ok(release[0]>.35*before && release[0]<before);
  assert.ok(release[2]>0 && release[6]===0);
  assert.ok(release.every((v,i)=>!i || v<=release[i-1]));
  h.input.mouth=steady();
  h.input.songs=[{...withStem,vocal_audio:"new"}];
  await h.app.refreshSongbook(); await flush();
  assert.ok(h.run(12).at(-1)>.5);
});

test("a failed curve waits for delayed timing before sampling the mixed track",async t=>{
  const h=setup(t,{});
  const timing=Promise.withResolvers();
  h.input.timing=timing.promise;
  h.app.previewTrack(withStem,"full"); await flush();
  assert.equal(Math.max(...h.run(60)),0);
  assert.equal(h.input.reads,0);
  timing.resolve({offset_ms:0,stem_phrases:[[8,11]]}); await flush();
  h.app.seekSong(7);
  assert.equal(Math.max(...h.run(40)),0);
  assert.equal(h.input.reads,0);
  h.app.seekSong(8);
  assert.ok(h.run(15).at(-1)>.25);
  h.app.seekSong(11);
  assert.equal(h.run(8).at(-1),0);

  h.input.timing=new Promise(()=>{});
  h.app.previewTrack(withStem,"full"); await flush();
  const reads=h.input.reads;
  assert.equal(h.frame(1490),0);
  assert.equal(h.input.reads,reads);
  h.frame(20); await flush();
  assert.ok(h.input.timings.at(-1).aborted);
  assert.ok(h.run(15).at(-1)>.25 && h.input.reads>reads);
});

for (const stale of [false,true]) test("pending timing "+(stale?"is stale":"fails")+" after edits and retries once without opening the intro",async t=>{
  const h=setup(t,{});
  const first=Promise.withResolvers(), retry=Promise.withResolvers();
  h.input.timing=first.promise;
  h.app.previewTrack({...withStem,vocal_offset_ms:0},"full"); await flush();
  assert.equal(h.input.timings.length,1);
  h.input.timing=retry.promise;
  for (const offset of [500,1000]) {
    h.input.songs=[{...withStem,vocal_offset_ms:offset}];
    await h.app.refreshSongbook();
  }
  if (stale) first.resolve({offset_ms:0,stem_phrases:[[0,3]]});
  else first.reject(Error("timing unavailable"));
  await flush();
  assert.equal(h.input.timings.length,2);
  assert.equal(Math.max(...h.run(15)),0);
  retry.resolve({offset_ms:1000,stem_phrases:[[8,10]]}); await flush();
  assert.equal(Math.max(...h.run(30)),0);
  assert.equal(h.input.reads,0);
  h.app.seekSong(7);
  assert.ok(h.run(15).at(-1)>.25);
  h.app.seekSong(9);
  assert.equal(h.run(8).at(-1),0);
  assert.equal(h.input.timings.length,2);
  assert.equal(h.input.requests.length,1);
});

test("preview timing outlives a hung curve, gates instrumental gaps and cancels stale reads",async t=>{
  const h=setup(t);
  const pending=Promise.withResolvers();
  h.input.mouth=pending.promise;
  h.input.timing={offset_ms:500,stem_phrases:[[8,10]]};
  h.app.previewTrack(withStem,"full");
  await flush();
  assert.equal(h.input.timings.length,1);
  assert.equal(h.frame(4900),0);
  assert.equal(h.input.requests[0].aborted,false);
  h.frame(110); await flush();
  assert.ok(h.input.requests[0].aborted);
  assert.equal(Math.max(...h.run(20)),0);
  h.app.seekSong(7.55);
  assert.ok(h.run(20).at(-1)>.25);
  pending.resolve(steady(0)); await flush();
  assert.ok(h.run(10).at(-1)>.25);
  h.input.mouth=h.input.timing=new Promise(()=>{});
  h.app.previewTrack(withStem,"full"); await flush();
  h.app.stopSinging();
  assert.ok(h.input.timings.at(-1).aborted && h.input.requests.at(-1).aborted);
});

test("lyrics timeout releases live fallback, cancels on switch/stop and ignores late bodies",async t=>{
  const h=setup(t);
  const pending=Promise.withResolvers();
  h.input.lyrics=pending.promise;
  await h.play({has_lrc:true});
  assert.equal(Math.max(...h.run(60)),0);
  h.frame(520); await flush();
  assert.ok(h.input.lyricsRequests[0].aborted);
  assert.ok(h.run(20).at(-1)>.25);
  pending.resolve([{time_s:30,text:"late"}]); await flush();
  assert.equal(h.app.songLyrics.peek().length,0);
  assert.ok(h.frame()>.25);
  h.input.lyrics=new Promise(()=>{});
  await h.play({has_lrc:true});
  await h.play({has_lrc:true});
  assert.ok(h.input.lyricsRequests[1].aborted);
  h.app.stopSinging();
  assert.ok(h.input.lyricsRequests[2].aborted);
});

test("empty LRC boundaries and instrumental labels never count as vocals on older servers",async t=>{
  const h=setup(t);
  const labels=["","  ","前奏","【间奏】","尾奏","纯音乐","(Instrumental)","Interlude","outro","INTRO","[Verse]"];
  h.input.lyrics=[{time_s:1,text:"line",end_s:8},...labels.map((text,i)=>({time_s:5+2*i,text})),
    {time_s:35,text:"sung"}];
  await h.play({has_lrc:true});
  h.app.seekSong(1); assert.ok(h.run(18).at(-1)>.25);
  for (const [i,label] of labels.entries()) {
    h.app.seekSong(5+2*i);
    assert.equal(Math.max(...h.run(18).slice(7)),0,label);
  }
  h.app.seekSong(35); assert.ok(h.run(18).at(-1)>.25);
});

test("WASM seeks and waits without driving the curve or consuming a scheduled aside",wasmOnly,async t=>{
  const h=setup(t,loadRig());
  h.input.mouth=steady();
  await h.play({vocal_clip_key:stem,vocal_phrases:[[1,2],[9,14]],aside:{text:"hi",start_s:3,end_s:8}});
  h.audio.seeking=true;
  h.app.seekSong(1); h.audio.onseeking(); h.audio.oncanplay();
  assert.equal(Math.max(...h.run(12)),0);
  h.audio.seeking=false; h.audio.onseeked();
  assert.ok(h.run(12).at(-1)>.5);
  h.audio.seeking=true; h.audio.onseeking(); h.app.seekSong(3);
  h.audio.onwaiting();
  assert.equal(Math.max(...h.run(12)),0);
  h.audio.seeking=false; h.audio.onseeked();
  assert.equal(Math.max(...h.run(12)),0);
  assert.equal(h.aside,undefined);
  h.audio.onplaying(); h.audio.ontimeupdate();
  const scheduled=h.aside;
  assert.ok(scheduled);
  h.audio.onwaiting(); // cancelled before a single sample is audible
  assert.ok(scheduled.stopped);
  h.audio.oncanplay();
  assert.ok(h.run(20).at(-1)>.25);
  assert.notEqual(scheduled,h.aside);
  assert.equal(h.input.clocks.at(-1),"/aside");
  h.aside.onended();
  h.app.seekSong(3);
  assert.equal(h.run(10).at(-1),0);
});

for (const preview of [true,false]) test((preview?"preview":"formal")+" offset edits retime both samples and phrases without a second decode",async t=>{
  const h=setup(t);
  const song={...withStem,vocal_offset_ms:0,vocal_revision:"v1"};
  h.input.songs=[song]; await h.app.refreshSongbook();
  h.input.mouth={...envelope(),offset_ms:0,vocal_phrases:[[1.5,3]]};
  h.input.timing={offset_ms:0,stem_phrases:[[1.5,3]]};
  if (preview) {h.app.previewTrack(song,"full"); await flush();}
  else await h.play({vocal_clip_key:stem,vocal_phrases:[[1.5,3]],vocal_offset_ms:0});
  const media=h.audio;
  h.app.seekSong(.6); assert.equal(h.frame(),0);
  h.input.songs=[{...song,vocal_offset_ms:1000}]; await h.app.refreshSongbook();
  assert.ok(h.frame()>.15);
  assert.ok(h.run(10).at(-1)>.5);
  h.input.songs=[{...song,vocal_offset_ms:-1000}]; await h.app.refreshSongbook();
  assert.equal(h.run(8).at(-1),0);
  h.app.seekSong(3.2); assert.ok(h.run(10).at(-1)>.5);
  assert.equal(h.input.requests.length,1);
  h.input.mouth=steady(0);
  h.input.songs=[{...song,vocal_revision:"v2"}];
  await h.app.refreshSongbook(); await flush();
  assert.equal(h.input.requests.length,2);
  assert.equal(h.run(8).at(-1),0);
  assert.equal(h.audio,media);
});

function formalCue(h, vocals) {
  const session=h.app.activeSessionSignal.peek();
  return {character_id:base.character_id,session_id:session.id,branch_id:session.active_branch_id,
    playback_client:h.app.playbackClient,turn_id:4,cue_id:"queued",intro_seg_indices:[],song_id:base.id,
    title:base.title,mode:"full",audio_url:"mix",start_s:0,end_s:40,has_lrc:false,...vocals};
}

for (const queued of [false,true]) test("a fresh formal stem survives a pre-separation songbook, queued="+queued,async t=>{
  const h=setup(t,{});
  h.input.songs=[{...base,vocal_status:"running",vocal_offset_ms:0}];
  await h.app.refreshSongbook();
  const vocals={vocal_clip_key:stem,vocal_revision:"separated",vocal_offset_ms:0,vocal_phrases:[[8,10]]};
  // No curve or timing response can supply these rests. Only the new cue knows them.
  if (queued) {
    h.app.songIntro.begin(4);
    h.app.offerSongCue(formalCue(h,vocals));
    await h.app.refreshSongbook();
    h.frame(560); await flush();
  } else await h.play(vocals);
  const intro=h.run(30);
  assert.equal(h.input.reads,0);
  assert.equal(Math.max(...intro),0);
  assert.equal(h.input.requests.length,1);
  assert.equal(h.input.timings.length,0);
  h.app.seekSong(8);
  assert.ok(h.run(15).at(-1)>.25);
  h.app.seekSong(10);
  assert.equal(h.run(8).at(-1),0);
});

for (const replace of [false,true]) test("queued formal cue starts with edits saved during speech, replace="+replace,async t=>{
  const h=setup(t,{});
  const song={...withStem,vocal_offset_ms:0,vocal_revision:"v1"};
  h.input.songs=[song]; await h.app.refreshSongbook();
  const cue=formalCue(h,{intro_seg_indices:[1],vocal_clip_key:stem,vocal_offset_ms:0,vocal_audio:song.vocal_audio,
    vocal_revision:"v1",vocal_phrases:replace ? [[8,9]] : [[1,2]]});
  h.app.pendingSpeechSignal.value=true;
  h.app.songIntro.begin(4);
  h.app.offerSongCue(cue);
  const media=h.audio;
  assert.ok(media.paused && h.app.pendingSong.peek());
  h.input.songs=[{...song,vocal_offset_ms:1000,vocal_revision:replace ? "v2" : "v1"}];
  await h.app.refreshSongbook();
  h.input.mouth={fps:30,offset_ms:1000,levels:Array.from({length:120},(_,i)=>i>=30 && i<60 ? 200 : 0),
    vocal_phrases:[[0,1]]};
  h.app.songIntro.settled(4,1);
  h.frame(1200); await flush();
  assert.ok(media.paused && h.app.pendingSong.peek(), "delivered intro is still decoding");
  h.app.isSpeakingSignal.value=true;
  h.app.pendingSpeechSignal.value=false;
  h.app.isSpeakingSignal.value=false;
  await flush();
  for (let i=0;i<150 && media.paused;i++) h.frame();
  await flush();
  assert.equal(h.audio,media);
  assert.ok(!media.paused && media.currentTime<.05);
  assert.ok(h.frame()>.15,"the first frame samples the new offset");
  assert.equal(h.input.reads,0);
  h.app.seekSong(1.1);
  assert.equal(h.run(10).at(-1),0);
  await h.app.refreshSongbook(); await flush();
  assert.equal(h.input.requests.length,1);
});

test("a clipped cue cannot mute a valid stem after timeout and a saved offset retries timing once",async t=>{
  const h=setup(t,{});
  const timing=Promise.withResolvers();
  h.input.timing=new Promise(()=>{});
  h.input.mouth={fps:30,offset_ms:1000,levels:Array.from({length:120},(_,i)=>i>=8 && i<60 ? 200 : 0),
    vocal_phrases:[[0,1]]};
  await h.play({vocal_clip_key:stem,vocal_offset_ms:1000,vocal_phrases:[[0,1]]});
  assert.ok(h.run(12).at(-1)>.5,"valid samples do not wait for timing");
  h.frame(1501); await flush();
  assert.ok(h.input.timings[0].aborted);
  assert.equal(h.run(8).at(-1),0);
  h.input.timing=timing.promise;
  h.input.songs=[{...withStem,vocal_offset_ms:0}];
  await h.app.refreshSongbook();
  h.app.seekSong(0);
  assert.equal(Math.max(...h.run(10)),0);
  h.app.seekSong(.27);
  assert.ok(h.run(10).at(-1)>.5,"recover the clipped opening before timing arrives");
  await h.app.refreshSongbook();
  assert.equal(h.input.timings.length,2);
  timing.resolve({offset_ms:0,stem_phrases:[[.25,2]]}); await flush();
  h.app.seekSong(1.8);
  assert.ok(h.run(9).at(-1)>.5);
  h.app.seekSong(2);
  assert.equal(h.run(8).at(-1),0);
  await h.app.refreshSongbook(); await flush();
  assert.equal(h.input.timings.length,2);
  assert.equal(h.input.requests.length,1);
  assert.equal(h.input.reads,0);
});

test("a newer curve offset wins over a stale cue and repeated failed timing never loops",async t=>{
  const h=setup(t,{});
  h.input.mouth={fps:30,offset_ms:1000,levels:Array.from({length:120},(_,i)=>i>=30 && i<60 ? 200 : 0),
    vocal_phrases:[[0,1]]};
  await h.play({vocal_clip_key:stem,vocal_offset_ms:0,vocal_phrases:[[1,2]]});
  assert.ok(h.frame()>.15);
  for (const [i,offset] of [0,500].entries()) {
    h.input.timing=new Promise(()=>{});
    h.input.songs=[{...withStem,vocal_offset_ms:offset}];
    await h.app.refreshSongbook(); await flush();
    assert.equal(h.input.timings.length,i+1);
    h.frame(1510); await flush();
    assert.ok(h.input.timings.at(-1).aborted);
    for (let j=0;j<3;j++) await h.app.refreshSongbook();
    h.frame(2000); await flush();
    assert.equal(h.input.timings.length,i+1);
  }
  assert.equal(h.input.requests.length,1);
});

test("offset edits recover phrase endpoints clipped from an earlier formal cue",async t=>{
  const h=setup(t);
  h.input.mouth={...steady(),offset_ms:1000,vocal_phrases:[[0,1]]};
  h.input.timing={offset_ms:1000,stem_phrases:[[.25,2]]};
  await h.play({vocal_clip_key:stem,vocal_offset_ms:1000,vocal_phrases:[[0,1]]});
  h.input.songs=[{...withStem,vocal_offset_ms:0}];
  await h.app.refreshSongbook();
  h.app.seekSong(.3);
  assert.ok(h.run(10).at(-1)>.5);
  assert.equal(h.input.requests.length,1);
});

test("a cold preview starts audio immediately and adopts a late curve at the current media time",async t=>{
  const h = setup(t);
  const pending = Promise.withResolvers();
  h.input.mouth=pending.promise;
  h.app.previewTrack(withStem,"full");
  await flush();
  assert.ok(!h.audio.paused);
  assert.equal(Math.max(...h.run(6)),0);
  assert.equal(Math.max(...h.run(77)),0,"no mix during a 1.38 s cold analysis");
  assert.equal(h.input.reads,0);
  h.app.seekSong(1.5);
  pending.resolve(envelope()); await flush();
  assert.ok(h.run(10).at(-1)>.25);
  h.app.seekSong(0);
  assert.equal(h.run(7).at(-1),0);
  assert.equal(h.input.requests.length,1);
});

test("mixed playback interpolates the offset vocal envelope independent of drum RMS and spectral transients",async t=>{
  const h = setup(t);
  h.input.mouth=envelope();
  await h.play({vocal_clip_key:stem,vocal_phrases:[[0,3.5]]});
  h.frame(); await flush();
  assert.equal(h.input.requests.length,1);
  h.input.rms=.88;
  assert.equal(Math.max(...h.run(45)),0);
  h.app.seekSong(1.1);
  h.run(20);
  const opening = Array.from({length:40},(_,i)=>{
    h.input.rms = i%3 ? .012 : .8;
    h.input.bright = i%5 === 0;
    return h.frame();
  });
  assert.ok(Math.min(...opening)>.3 && span(opening)<.02);
  h.app.seekSong(2.7);
  assert.equal(h.run(15).at(-1),0);
  h.app.seekSong(1.1);
  assert.ok(h.run(18).at(-1)>.3);
  h.app.seekSong(3.6);
  assert.equal(h.run(7).at(-1),0);
  assert.equal(h.input.requests.length,1);
});

test("songbook, highlights and game previews follow vocals without requiring lyrics or creating history",async t=>{
  const h = setup(t);
  h.input.mouth = envelope();
  h.app.previewTrack(withStem,"full");
  await flush(); h.frame(); await flush();
  assert.equal(Math.max(...h.run(30)),0);
  h.app.seekSong(1.1);
  const sustained = h.run(45).slice(-20);
  assert.ok(Math.min(...sustained)>.3 && span(sustained)<.02);
  h.app.previewHighlight(base,5,9,"full");
  await flush();
  assert.ok(h.run(20).at(-1)>.25);
  await h.app.playSongGame(base,{mode:"guess",track:"full",start_s:7,end_s:12});
  assert.ok(h.run(20).at(-1)>.25);
  h.app.previewTrack({...base,instrumental_audio:"backing"},"instrumental");
  await flush();
  assert.equal(Math.max(...h.run(30)),0);
  assert.equal(h.input.requests.length,1);
  assert.equal(h.input.events.length,0);
});

test("missing stem data falls back to smooth analysis without overriding an explicit rest or timed lyrics",async t=>{
  const h = setup(t);
  await h.play({vocal_clip_key:stem,vocal_phrases:[[0,1]]});
  h.frame(); await flush();
  const fallback = h.run(45).slice(-20);
  assert.ok(Math.min(...fallback)>.2 && span(fallback)<.02);
  h.app.seekSong(1.1);
  assert.equal(Math.max(...h.run(40).slice(7)),0);
  await h.play({vocal_phrases:[]});
  assert.equal(Math.max(...h.run(20)),0);
  await h.play({});
  assert.ok(h.run(20).at(-1)>.25);
  h.input.lyrics=[{time_s:0,is_meta:true,text:"credits"}];
  h.app.previewTrack({...base,lrc_file:"lyrics.lrc"},"full");
  await flush();
  assert.ok(h.run(20).at(-1)>.25);
  h.input.lyrics=[{time_s:2,end_s:4,text:"hello"}];
  await h.play({has_lrc:true});
  assert.equal(Math.max(...h.run(20)),0);
  h.app.seekSong(2);
  assert.ok(h.run(20).at(-1)>.25);
});

test("preview still uses indexed rests when only the vocal curve is unavailable",async t=>{
  const h = setup(t);
  h.input.mouth={...envelope(),levels:[],vocal_phrases:[[1,2]]};
  h.app.previewTrack(withStem,"full");
  await flush();
  assert.equal(Math.max(...h.run(30)),0);
  h.app.seekSong(1);
  assert.ok(h.run(20).at(-1)>.25);
  h.app.seekSong(2);
  assert.equal(h.run(7).at(-1),0);
});

test("Unity → loading Live2D → Unity → Live2D replays active gesture, expression and vocal curve",wasmOnly,async t=>{
  const h=setup(t,{});
  const unity=new h.app.UnityStageAdapter();
  const sent=[];
  unity.controlSocket={readyState:1, send:message=>sent.push(JSON.parse(message))};
  h.input.target=unity;
  h.input.mouth=steady();
  await h.play({emotion:"excited_hype",vocal_clip_key:stem,vocal_phrases:[[0,20]]});
  assert.equal(sent.at(-1).clip,stem);
  assert.equal(sent.at(-1).performance_mode,"sing_full");
  assert.equal(h.input.requests.length,0);
  const live=new h.app.Live2DStageAdapter();
  const states=[];
  const onState=live.onStateEvent.bind(live);
  live.onStateEvent=evt=>{states.push(evt); onState(evt);};
  const delayed=Promise.withResolvers(), loaded=Promise.withResolvers();
  const meta=JSON.parse(readFileSync(rigUrl));
  h.input.rigBytes=delayed.promise;
  // Exercise mount/loadRig and the actual WASM instance, omitting GPU textures only.
  h.app.P2LPlayer.fromBytes=async (canvas,rt,bytes)=>new HeadlessRig(canvas,rt,bytes);
  live.mount({replaceChildren(){}},{modelUrl:"/rig",live2dMeta:meta,
    onStatusChange:status=>{if (!status.loading) loaded.resolve();}});
  t.after(()=>live.dispose());
  h.input.target=live;
  h.run(5); await flush();
  assert.equal(sent.at(-1).type,"stop");
  assert.equal(states.at(-1).state,"speaking");
  assert.equal(states.at(-1).emotion,"excited_hype");
  assert.equal(states.at(-1).motion_cue,"idle_breath");
  assert.equal(live.getLive2DInfo(),null);
  delayed.resolve(readFileSync(new URL(meta.rig_file,rigUrl)));
  await loaded.promise;
  h.run(20);
  assert.ok(live.getLive2DInfo().activeExpression);
  assert.ok(live.speaking);
  assert.ok(live.player.param("ParamBrowLY")>.15);
  assert.ok(live.player.param("ParamMouthOpenY")>.5);
  assert.ok(live.player.param("ParamPucker")>.8);
  const stateCount=states.length;
  unity.lastVoicedTurn=0;
  h.input.target=unity;
  h.run(6);
  assert.equal(sent.at(-1).clip,stem);
  assert.equal(sent.at(-1).emotion,"excited_hype");
  assert.equal(unity.lastVoicedTurn,2);
  assert.equal(live.songClip,null);
  h.input.target=live;
  h.run(18);
  assert.equal(states.length,stateCount+1);
  assert.equal(states.at(-1).emotion,"excited_hype");
  assert.ok(live.player.param("ParamMouthOpenY")>.5);
  assert.equal(h.input.requests.length,1);
  assert.equal(h.input.reads,0);
});

test("Unity stops on waiting or seeking and resumes immediately when both clear",async t=>{
  const h=setup(t,{});
  const unity=new h.app.UnityStageAdapter(), sent=[];
  unity.controlSocket={readyState:1,send:message=>sent.push(JSON.parse(message))};
  h.input.target=unity;
  await h.play({vocal_clip_key:stem});
  function held() {
    assert.equal(unity.playing,false);
    assert.equal(sent.at(-1).type,"stop");
    const count=sent.length;
    h.audio.ontimeupdate();
    h.run(20);
    assert.equal(sent.length,count,"no extrapolating playback messages while held");
  }
  function active() {
    assert.equal(unity.playing,true);
    assert.equal(sent.at(-1).type,"playback");
    assert.equal(sent.at(-1).clip,stem);
    assert.equal(sent.at(-1).time,h.audio.currentTime);
  }
  active();
  h.audio.onwaiting(); held();
  h.audio.onplaying(); active();
  h.audio.seeking=true; h.audio.onseeking(); h.app.seekSong(5); held();
  h.audio.seeking=false; h.audio.onseeked(); active();
  h.audio.seeking=true; h.audio.onseeking(); h.audio.onwaiting();
  h.audio.seeking=false; h.audio.onseeked(); held();
  h.audio.onplaying(); active();
});

test("the Unity clock keeps its clip, mode and 50 ms cadence without requesting Web Audio or a second cache",async t=>{
  const h = setup(t,{});
  const clocks=[];
  h.stage.id = "unity_stage";
  h.stage.onPlaybackClock = (clip, time, rms, delivery) => clocks.push([clip,time,rms,delivery?.performance_mode]);
  await h.play({vocal_clip_key:stem,vocal_phrases:[[2,4]]});
  h.run(239,240);
  assert.equal(clocks.length,20);
  for (let i=0;i<20;i++) {
    assert.equal(clocks[i][0],stem);
    assert.ok(Math.abs(clocks[i][1] - i*.05)<1e-6);
    assert.deepEqual(clocks[i].slice(2),[0,"sing_full"]);
  }
  assert.equal(h.input.requests.length,0);
  assert.equal(h.input.reads,0);
});

test("late cache responses cannot drive a replacement song, paused audio, failure, end or disposed stage",async t=>{
  const h = setup(t);
  const pending = Promise.withResolvers();
  h.input.mouth=pending.promise;
  await h.play({vocal_clip_key:stem,vocal_phrases:[[0,20]]});
  h.run(2);
  const old = h.audio;
  await h.play({},"hum");
  assert.ok(old.paused && h.input.requests[0].aborted);
  pending.resolve(envelope()); await flush();
  assert.ok(h.run(20).at(-1)>.25);
  h.app.toggleSongPause();
  const paused = h.input.reads;
  assert.equal(h.run(20).at(-1),0);
  assert.equal(h.input.reads,paused);
  h.app.toggleSongPause(); await flush();
  assert.ok(h.run(20).at(-1)>.25);
  h.audio.onwaiting();
  assert.equal(h.run(20).at(-1),0);
  h.audio.onplaying();
  assert.ok(h.run(20).at(-1)>.25);
  h.audio.pause(); h.audio.onpause();
  assert.equal(h.input.clocks.at(-1),null);
  assert.equal(h.frame(),0);
  await h.audio.play();
  assert.ok(h.run(20).at(-1)>.25);
  h.audio.onerror();
  assert.equal(h.app.currentSong.peek(),null);
  assert.equal(h.frame(),0);
  await h.play({},"acapella");
  h.run(20);
  h.audio.onended();
  assert.equal(h.frame(),0);
  await h.play({},"hum");
  h.run(20);
  h.stage.dispose();
  const stopped=h.input.reads;
  h.run(20);
  assert.equal(h.input.reads,stopped);
});

test("spoken aside follows its buffer in an instrumental gap, then returns to silence and singing",async t=>{
  const h = setup(t);
  await h.play({emotion:"laugh",vocal_phrases:[[0,1],[8,10]],aside:{text:"hi",start_s:2,end_s:6}});
  h.app.seekSong(2);
  assert.equal(h.input.clocks.at(-1),"/aside");
  h.input.rms=0;
  const aside = h.run(48).slice(-25);
  assert.ok(Math.min(...aside)>.2 && span(aside)<.02);
  h.aside.onended();
  assert.equal(h.run(40).at(-1),0);
  h.input.rms=.11;
  h.app.seekSong(8);
  assert.ok(h.run(20).at(-1)>.25);
  h.app.seekSong(2);
  assert.equal(h.run(30).at(-1),0,"an aside plays once");
});

test("TTS takeover releases the song and keeps the responsive attack and 35 ms speech timeout",async t=>{
  const h = setup(t);
  await h.play({},"hum");
  h.run(12);
  h.app.isSpeakingSignal.value = true;
  h.stage.onStateEvent({state:"speaking",emotion:"neutral"});
  h.stage.onPlaybackClock("/spoken",0,0,{emotion:"neutral"});
  assert.ok(h.audio.paused);
  h.stage.onAudioTick(.13,.21,new Uint8Array(512));
  const first = h.frame();
  assert.ok(first>.4);
  assert.equal(h.frame(),first);
  assert.ok(h.frame()<first*.7);
  assert.equal(h.run(12).at(-1),0);
});

test("push-only song clocks tolerate sparse ticks and still close on true dropout", t=>{
  const h = setup(t, {meta:{speech_spectrum:false}});
  h.stage.onPlaybackClock("song:sample:test:vocal",0,0,{performance_mode:"sing_soft"});
  for (let i=0;i<8;i++) {
    h.stage.onAudioTick(.14,.21);
    const start = h.frame(15);
    assert.ok(start>.3);
    assert.equal(h.frame(65),start);
  }
  assert.equal(h.run(30).at(-1),0);
  h.stage.onStateEvent({state:"idle",emotion:"laugh"});
  assert.equal(h.frame(),0);
  h.stage.onPlaybackClock(null,0,0);
  assert.ok(h.frame()>.25);
});
