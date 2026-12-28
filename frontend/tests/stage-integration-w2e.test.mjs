import assert from "node:assert/strict";
import test from "node:test";
import {readFileSync} from "node:fs";
import {fileURLToPath} from "node:url";
import {Script} from "node:vm";
import {buildSync} from "esbuild";

const bundle = new Script(buildSync({
  stdin: {resolveDir: fileURLToPath(new URL("../src/", import.meta.url)), contents: `
    export {Live2DStageAdapter} from "./avatar/Live2DStageAdapter";
    export {UnityStageAdapter} from "./avatar/UnityStageAdapter";
    export {UnityStream} from "./avatar/unity/unityTransport";
    export {songSettling} from "./services/singingControls";
    export {apiSongs} from "./services/apiSongs";
    export {connectSinging, currentSong, requestSong, stopSinging, previewTrack} from "./services/singingControls";
    export {connectSongGames, queueSong, songQueue} from "./services/songGames";
    export {activeCharacterSignal, activeSessionSignal, isSpeakingSignal} from "./state/appStore";
  `},
  format: "iife", globalName: "app", bundle: true, write: false, logLevel: "silent",
}).outputFiles[0].text);

function setup() {
  let audio;
  const timers = new Map();
  const env = {
    console, performance, AbortController, queueMicrotask, document: {hidden:false},
    WebSocket: {OPEN:1}, matchMedia: () => ({matches:false}),
    setInterval: () => 1, clearInterval() {},
    setTimeout(fn, delay) { timers.set(fn, delay); return fn; },
    clearTimeout(fn) { timers.delete(fn); },
    Audio: class {
      constructor() { audio = this; }
      currentTime = 0; paused = true; readyState = 4;
      async play() { this.paused = false; this.onplaying?.(); }
      pause() { this.paused = true; }
      removeAttribute() {} load() {}
    },
    AudioContext: class {
      state = "running"; currentTime = 0; destination = {};
      createGain() {
        return {connect(){}, disconnect(){}, gain:{
          setValueAtTime(){}, cancelScheduledValues(){}, linearRampToValueAtTime(){},
        }};
      }
      createMediaElementSource() { return {connect(){}, disconnect(){}}; }
      createAnalyser() { return {frequencyBinCount: 1024}; }
      async close() {}
    },
  };
  env.window = env;
  bundle.runInNewContext(env);
  return {env, app:env.app, get audio() { return audio; }, async settle() {
    for (const [fn, delay] of timers) if (delay === 850 && timers.delete(fn)) fn();
    await new Promise(resolve => setImmediate(resolve));
  }};
}

const sentence = {
  turn_id: 12, seg_idx: 3, state: "idle", emotion: "happy", blink_suppress: true,
  motion_cue: "nod", gaze_target: "user", mouth_form: .6,
};

test("Unity returns push credit exactly once when an error interrupts QOI decode", async () => {
  const {env, app} = setup();
  const sent = [];
  Object.assign(env, {
    URL, location:{href:"http://localhost/"}, addEventListener(){},
    ResizeObserver: class {}, fetch:async () => ({json:async () => ({})}),
    WebSocket: class { static OPEN = 1; readyState = 1; send(message) { sent.push(message); } },
  });
  const stream = new app.UnityStream({getContext:()=>null}, "hd60", "qoi", undefined, ()=>{});
  stream.connect();
  const socket = stream.streamSocket;
  stream.pushing = stream.supportsPush = true;
  for (const seq of [undefined, 42]) {
    let finish;
    stream.decoder.draw = () => new Promise(resolve => { finish = resolve; });
    if (seq !== undefined) socket.onmessage({data:JSON.stringify({seq})});
    const decoding = socket.onmessage({data:new Uint8Array([113,111,105,102])});
    socket.onmessage({data:JSON.stringify({error:"offline"})});
    finish(4);
    await decoding;
    assert.equal(stream.frames, 0);
  }
  assert.deepEqual(sent, ["stream_ack", 'stream_ack:{"seq":42}']);
});

test("refocusing a draft preserves typing and relaxes gaze after four seconds", () => {
  const source = readFileSync(new URL("../src/hooks/useAvatarStage.ts", import.meta.url), "utf8");
  const start = source.indexOf("let typingTimer =");
  const end = source.indexOf("return () =>", start);
  const js = buildSync({stdin:{loader:"ts", contents:
    source.match(/const TYPING_GAZE_MS = .*?;/)[0] + source.slice(start, end)}, write:false}).outputFiles[0].text;
  class Textarea {}
  const input = Object.assign(new Textarea(), {id:"chat-composer-input", value:"draft"});
  const handlers = {}, timers = new Map(), typing = [true], gaze = [];
  const window = {
    innerWidth:1000, addEventListener(name, fn) { handlers[name] = fn; },
    setTimeout(fn, delay) { timers.set(fn, delay); return fn; }, clearTimeout(fn) { timers.delete(fn); },
  };
  new Script(js).runInNewContext({
    window, document:{activeElement:input, hasFocus:()=>true, addEventListener(){}},
    HTMLElement:Textarea, HTMLTextAreaElement:Textarea, live:false, activeOffsetX:0, stageContainerRef:{},
    avatarAdapterRef:{current:{setTyping:v=>typing.push(v), setPointer:(x,y,v)=>gaze.push(v)}},
  });
  handlers.focusin({target:input, type:"focusin"});
  assert.equal(typing.at(-1), true);
  assert.deepEqual([...timers.values()], [4000]);
  [...timers.keys()][0]();
  assert.equal(typing.at(-1), false);
  assert.deepEqual(gaze, [true,false]);
});

test("Unity maps all listening phases to director presence and sends sentence cues without fake audio", () => {
  const {app} = setup();
  const stage = new app.UnityStageAdapter();
  const messages = [];
  stage.controlSocket = {readyState:1, send:json => messages.push(JSON.parse(json))};
  stage.canvas = {};
  for (const state of ["listening", "transcribing", "waiting_first_audio", "idle"]) {
    stage.setListeningState(state);
    assert.equal(messages.at(-1).listening_state, state);
    assert.equal(messages.at(-1).state, state === "idle" ? "idle" : "thinking");
  }
  stage.onStateEvent({...sentence, extras:{text_only_cue:true}});
  assert.deepEqual(messages.at(-2).avatar_state, {...sentence, text_only_cue:true, mouth_closed:true});
  assert.deepEqual(messages.at(-1), {type:"stage_action", action:"happy"});
  stage.onStateEvent({...sentence, seg_idx:4, gaze_target:"shy_down", extras:{text_only:true}});
  assert.equal(messages.at(-1).action, "shy");
  stage.onStateEvent({...sentence, state:"speaking", seg_idx:5});
  assert.equal(messages.at(-2).avatar_state.seg_idx, 5);
  assert.equal(messages.at(-2).avatar_state.mouth_closed, false);
  assert.equal(messages.at(-1).action, "happy");
  stage.onStateEvent({...sentence, state:"speaking", seg_idx:5});
  assert.equal(messages.at(-1).type, "presence", "no duplicate gesture for the same segment");
  assert.ok(!messages.some(m => m.type === "playback"));
  stage.onPlaybackClock("clip", 0, .1);
  assert.equal(messages.at(-1).emotion, "happy");
});

for (const spectrum of [false, true]) {
  test("Live2D silent expressions close briefly and yield to singing, spectrum=" + spectrum, () => {
    const {app} = setup();
    const stage = new app.Live2DStageAdapter();
    const rig = {
      expressions:["happy"], clips:["nod"], expression(value) { this.face = value; },
      play(value) { this.motion = value; }, setParameter() {},
      overrideParameter(key, value, weight) { if (key === "ParamMouthOpenY") this.jaw = weight ? value : undefined; },
      lipSync(value) { this.level = value; },
    };
    Object.assign(stage, {player:rig, meta:{speech_spectrum:spectrum}});
    for (const flag of ["text_only_cue", "mouth_closed", "text_only"]) {
      stage.onStateEvent({...sentence, extras:{[flag]:true}});
      stage.updateSpeech(rig, performance.now(), 1/60);
      assert.equal(rig.face, "happy");
      assert.equal(rig.motion, "nod");
      assert.equal(rig.jaw, 0);
      assert.equal(rig.level, 0);
      for (const state of ["idle", "speaking", "singing"]) {
        stage.onStateEvent({...sentence, state});
        assert.equal(rig.jaw, undefined, state);
        stage.onStateEvent({...sentence, extras:{[flag]:true}});
        stage.updateSpeech(rig, performance.now(), 1/60);
        assert.equal(rig.jaw, 0);
      }
      stage.updateSpeech(rig, performance.now() + 2000, 1/60);
      assert.equal(rig.jaw, undefined);
    }
    stage.onStateEvent({...sentence, mouth_closed:true});
    stage.onPlaybackClock("song", 0, 0, {performance_mode:"sing_full"});
    stage.onStateEvent({...sentence, extras:{mouth_closed:true}});
    stage.lipLevel = .65;
    stage.updateSpeech(rig, performance.now(), 1/60);
    assert.ok(rig.jaw > .4);
  });
}

async function queued(t) {
  const h = setup();
  const {app} = h;
  const songs = ["one","two","three"].map(id => ({id, title:id, character_id:"demo", kind:"song", duration_s:15}));
  const events = [], requests = [];
  app.activeCharacterSignal.value = {id:"demo"};
  app.activeSessionSignal.value = {id:"chat", active_branch_id:"main"};
  app.apiSongs.list = async () => ({songs});
  app.apiSongs.cue = async (character_id, song_id, mode, session_id, branch_id, playback_client) => {
    requests.push(song_id);
    return {character_id, song_id, mode, session_id, branch_id, playback_client,
      cue_id:song_id, start_s:0, end_s:15, audio_url:"mix", vocal_clip_key:"", has_lrc:false};
  };
  app.apiSongs.event = async (cue, outcome, played, outro) => events.push([cue.song_id, outcome, outro]);
  const disconnect = app.connectSinging(() => null, () => {});
  const detach = app.connectSongGames();
  t.after(() => { detach(); disconnect(); });
  await app.requestSong(songs[0], "full");
  assert.equal(app.currentSong.peek()?.song_id, "one");
  app.queueSong(songs[1], "full");
  app.queueSong(songs[2], "full");
  assert.equal(app.songQueue.peek().length, 2);
  return Object.assign(h, {events, requests, songs});
}

test("natural completion acknowledges once and advances one queue item at a time", async t => {
  const h = await queued(t);
  for (const id of ["two", "three"]) {
    h.audio.onended();
    await h.settle();
    assert.equal(h.app.currentSong.peek()?.song_id, id);
  }
  h.audio.onended();
  await h.settle();
  assert.deepEqual(h.requests, ["one","two","three"]);
  assert.deepEqual(h.events, [["one","completed",false],["two","completed",false],["three","completed",true]]);
  assert.equal(h.app.songQueue.peek().length, 0);
});

for (const reason of ["stopped","barge_in","error","late stop","speech","session","branch","character","manual","preview"]) {
  test("queue never auto-advances on " + reason, async t => {
    const h = await queued(t);
    const {app} = h;
    if (reason === "error") h.audio.onerror();
    else if (reason === "stopped" || reason === "barge_in") app.stopSinging(reason);
    else if (reason === "preview") {
      app.previewTrack(h.songs[0], "full");
      await Promise.resolve();
      h.audio.onended();
    } else {
      h.audio.onended();
      if (reason === "late stop") app.stopSinging();
      if (reason === "speech") {
        app.isSpeakingSignal.value = true;
        app.isSpeakingSignal.value = false;
      }
      if (reason === "session") app.activeSessionSignal.value = {id:"other",active_branch_id:"main"};
      if (reason === "branch") app.activeSessionSignal.value = {id:"chat",active_branch_id:"new"};
      if (reason === "character") app.activeCharacterSignal.value = {id:"other"};
      if (reason === "manual") await app.requestSong(h.songs[2], "full");
    }
    await h.settle();
    assert.deepEqual(h.requests, reason === "manual" ? ["one","three"] : ["one"]);
    assert.equal(h.events.length, 1);
    const switched = ["session","branch","character"].includes(reason);
    assert.equal(app.songQueue.peek().length, switched ? 0 : 2);
  });
}

test("an unavailable next track stays queued and the previous song is acknowledged once", async t => {
  const h = await queued(t);
  h.app.apiSongs.cue = async () => { throw new Error("offline"); };
  h.audio.onended();
  await h.settle();
  assert.equal(h.app.currentSong.peek(), null);
  assert.equal(h.app.songQueue.peek()[0].id, "two");
  assert.deepEqual(h.events, [["one","completed",false]]);
});

for (const reason of ["barge_in", "stopped", "speech", "removed", "preview", "manual", "switch"]) {
test(reason + " while fetching the next cue invalidates its eventual response", async t => {
  const h = await queued(t);
  const {app} = h;
  const cue = app.apiSongs.cue;
  let resolve;
  app.apiSongs.cue = (...args) => new Promise(done => { resolve = () => done(cue(...args)); });
  h.audio.onended();
  await h.settle();
  assert.equal(app.songSettling.peek(), true);
  app.apiSongs.cue = cue;
  if (reason === "speech") {
    app.isSpeakingSignal.value = true;
    app.isSpeakingSignal.value = false;
  } else if (reason === "removed") app.songQueue.value = app.songQueue.peek().slice(1);
  else if (reason === "preview") app.previewTrack(h.songs[2], "full");
  else if (reason === "manual") await app.requestSong(h.songs[2], "full");
  else app.stopSinging(reason);
  resolve();
  await h.settle();
  assert.equal(app.songSettling.peek(), false);
  assert.equal(app.currentSong.peek()?.song_id, ["manual","preview"].includes(reason) ? "three" : undefined);
  assert.equal(app.songQueue.peek()[0]?.id, reason === "removed" ? "three" : reason === "switch" ? undefined : "two");
  assert.deepEqual(h.events, [["one","completed",false]]);
});
}
