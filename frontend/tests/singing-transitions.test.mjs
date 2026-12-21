import assert from "node:assert/strict";
import test from "node:test";
import {setTimeout as delay} from "node:timers/promises";
import {fileURLToPath} from "node:url";
import {build} from "esbuild";
import {classifySongRemark, previousLyricStart, songPreparationMs} from "../src/services/singingInteraction.ts";
import {SongIntroQueue, SongPlayer} from "../src/services/songPlayer.ts";
import {DuetMix} from "../src/services/songDuetMix.ts";
import {openApp} from "./support/browser.mjs";

const cue = {turn_id: 8, cue_id: "warmup", mode: "acapella", start_s: 15, end_s: 32,
  audio_url: "vocal", gain_db: -3, intro_seg_indices: [1, 2]};

test("song requests, quiet humming and selected acapella have different preparation gaps", () => {
  assert.equal(songPreparationMs({...cue, mode:"full"}, 0), 1200);
  assert.equal(songPreparationMs({...cue, mode:"full"}, 1), 2200);
  assert.equal(songPreparationMs({...cue, mode:"hum"}, 1), 500);
  assert.equal(songPreparationMs(cue, 0), 500);
  assert.equal(songPreparationMs(cue, 1), 1100);
  assert.ok(songPreparationMs({...cue, spontaneous:true}, .5) < songPreparationMs(cue, .5));
  assert.ok(songPreparationMs({...cue, intro_seg_indices:[]}, .9) < 600);
});

test("preload in parallel, wait after the last spoken segment, and never play a cancelled song", async t => {
  const media = [], gains = [], ends = [];
  const previous = globalThis.window;
  globalThis.window = {
    Audio: class {
      constructor() { media.push(this); }
      paused = true;
      play() { this.paused = false; return Promise.resolve(); }
      pause() { this.paused = true; }
      removeAttribute() { this.src = ""; }
      load() {}
    },
    AudioContext: class {
      currentTime = 2; state = "running"; destination = {};
      createGain() {return {gain: {cancelScheduledValues(){}, setValueAtTime(){},
        linearRampToValueAtTime(v, when) {gains.push([v, when]);}}, connect(){},disconnect(){}};}
      createMediaElementSource(){return {connect(){}, disconnect(){}};}
      async close(){}
    },
  };
  const player = new SongPlayer({onState(){}, onClock(){}, onEnd:(_, reason) => ends.push(reason), onError:assert.fail});
  let speaking = true;
  const gate = new SongIntroQueue(() => speaking, c => player.playCue(c), c => c && player.preload(c),
    {duration: () => 60, waiting(){}, cancel: () => player.cancelPreload()});
  t.after(() => {gate.clear(); player.dispose(); globalThis.window = previous;});
  gate.begin(8);
  gate.offer(cue);
  assert.equal(media[0].currentTime, cue.start_s);
  assert.equal(media[0].paused, true);
  gate.settled(8, 1);
  gate.settled(8, 2);
  speaking = false;
  gate.speechChanged(false);
  await Promise.resolve();
  assert.ok(gate.waitingForIntro);
  gate.clear();
  await delay(90);
  assert.equal(media[0].src, "");
  assert.equal(media[0].paused, true);
  assert.deepEqual(ends, []);
  gate.begin(8);
  gate.offer(cue);
  gate.settled(8, 1);
  gate.settled(8, 2);
  assert.equal(media[1].paused, true);
  await t.waitFor(() => assert.equal(media[1].paused, false));
  assert.equal(media.length, 2);
  assert.ok(gains[0][0] > 0 && gains[0][0] < .55);
  assert.deepEqual(gains.at(-1), [0, 19]);
  player.stop("barge_in");
  assert.deepEqual(ends, ["barge_in"]);
});

test("local commands must be whole remarks, and replay respects the clip and lyric boundaries", () => {
  for (const [text, command] of [
    ["哇，太好听了！", "praise"], ["👏👏", "praise"], ["继续唱", "resume"], ["停！", "stop"],
    ["暂停一下", "pause"], ["轻一点", "softer"], ["声音大点吧", "louder"], ["上一句再唱一遍", "replay"],
    ["好听，不过我有个问题", null], ["能唱一下别的歌吗", null], ["停下来的时候会不会想哭", null],
  ]) assert.equal(classifySongRemark(text), command, text);
  assert.equal(previousLyricStart([{time_s:14,text:"A"},{time_s:16,text:"B"},{time_s:22,text:"C"}],23,15),15.88);
  assert.equal(previousLyricStart([],17,15),15);
});

test("full-song lip sync follows aligned vocals across rests and backward seeks, with lyrics as fallback", async t => {
  const page = await openApp(t);
  const module = await build({
    stdin: {resolveDir: fileURLToPath(new URL("../", import.meta.url)),
      contents: 'import {songVocalWindow} from "./src/services/singingControls"; window.windowAt = songVocalWindow;'},
    bundle: true, format: "iife", write: false,
  });
  await page.addScriptTag({content:module.outputFiles[0].text});
  const states = await page.evaluate(() => {
    const full = {mode:"full", end_s:30, vocal_clip_key:"song:sample:test:vocal"};
    const phrases = {...full, vocal_phrases:[[1.25,3.5],[9,10.2]]};
    const lyrics = [{time_s:2,end_s:7,text:"歌声"}];
    return [
      ...[0,1.25,3.49,3.5,8.9,9,10.2,2].map(time => window.windowAt(phrases, time, [])),
      window.windowAt(phrases, 4, lyrics),
      window.windowAt(full, 4, lyrics),
      window.windowAt(full, 4, []),
      window.windowAt({...full, vocal_phrases:[]}, 4, lyrics),
      window.windowAt(null, 2, lyrics),
    ];
  });
  assert.deepEqual(states.map(v => v.active),
    [false,true,true,false,false,true,false,true,false,true,false,false,false]);
  assert.deepEqual(states.slice(0,8).map(v=>v.longRest),
    [true,false,false,true,false,false,true,false]);
});

for (const mode of ["pause", "resume", "external"]) test("a rejected song start respects the latest playback action: " + mode, async t => {
  const previous = globalThis.window;
  const pending = Promise.withResolvers();
  const ended = [], clocks = [], errors = [], buffering = [], states = [];
  let attempts = 0, audio;
  globalThis.window = {
    Audio: class {
      constructor() { audio = this; }
      paused = true;
      play() { this.paused = false; return ++attempts === 1 ? pending.promise : Promise.resolve(); }
      pause() { this.paused = true; }
      removeAttribute() {}
      load() {}
    },
    AudioContext: class {
      currentTime = 2; state = "running"; destination = {};
      createGain() {return {gain: {cancelScheduledValues(){}, setValueAtTime(){},linearRampToValueAtTime(){}},connect(){},disconnect(){}};}
      createMediaElementSource(){return {connect(){}, disconnect(){}};}
      async close(){}
    },
  };
  const player = new SongPlayer({onState:c => states.push(c), onClock:c => clocks.push(c),
    onEnd:(_, reason) => ended.push(reason), onError:e => errors.push(e), onBufferingChange:b => buffering.push(b)});
  t.after(() => {player.dispose(); globalThis.window = previous;});
  const first = player.playCue(cue);
  if (mode === "external") audio.pause();
  else assert.equal(player.togglePause(), true);
  if (mode === "resume") {
    assert.equal(player.togglePause(), false);
    await t.waitFor(() => assert.equal(clocks.at(-1),cue));
  }
  pending.reject(new DOMException("first start was cancelled","AbortError"));
  await first;
  if (mode === "external") {
    assert.deepEqual(ended, ["stopped"]);
    assert.equal(errors.length, 1);
    assert.equal(buffering.at(-1), false);
    assert.equal(states.at(-1), null);
    return;
  }
  assert.deepEqual(errors, []);
  assert.equal(player.paused, mode === "pause");
  assert.deepEqual(ended, []);
  player.stop("stopped");
  assert.deepEqual(ended, ["stopped"]);
});

test("a delayed backing track survives a quick pause and resume in duet mode", async t => {
  const before = globalThis.window;
  const pending = Promise.withResolvers();
  let backing, attempts = 0;
  globalThis.window = {Audio:class {
    constructor() { backing = this; }
    paused = true;
    play() { this.paused = false; return ++attempts === 1 ? pending.promise : Promise.resolve(); }
    pause() { this.paused = true; }
    removeAttribute() { this.src = ""; }
    load() {}
  }};
  const audio = {paused:false,currentTime:8};
  const node = () => ({gain:{value:1},connect(){},disconnect(){}});
  const mix = new DuetMix({createGain:node,createMediaElementSource:node}, audio, node(), node(), "backing");
  t.after(() => {mix.dispose();globalThis.window = before;});
  mix.start();
  mix.pause();
  audio.currentTime = 12;
  mix.start();
  pending.reject(new DOMException("previous attempt", "AbortError"));
  await Promise.resolve();
  assert.equal(attempts,2);
  assert.equal(backing.paused,false);
  assert.equal(backing.src,"backing");
  assert.equal(backing.currentTime,12);
});

test("live call hears praise and playback commands without an abort, defers to real interruption and respects duets", async t => {
  const events = [], sends = [], aborts = [];
  let transcript;
  const chat = {id:"voices", character_id:"sample", active_branch_id:"main"};
  const song = {id:"test", title:"春天", character_id:"sample", aliases:[], kind:"song", full_audio:"mix",
    vocal_audio:"vocal", instrumental_audio:"backing", duration_s:100, highlight_start_s:15, highlight_end_s:32};
  const page = await openApp(t, {
    init: () => {
      navigator.mediaDevices.getUserMedia = async () => ({getTracks: () => [], getAudioTracks: () => []});
      window.AudioWorkletNode = class {
        constructor() {window.mic = this.port = {close(){}};}
        connect(){return this;}
        disconnect(){}
      };
      window.media = [];
      window.Audio = class {
        constructor(){window.media.push(this);}
        currentTime = 0;
        paused = true;
        play(){this.paused = false; this.onplaying?.(); return Promise.resolve();}
        pause(){this.paused = true;}
        load(){}
        removeAttribute(){}
      };
      window.AudioContext = class {
        currentTime = 0; sampleRate = 16000; state = "running"; destination = {};
        audioWorklet = {addModule: async () => {}};
        createMediaStreamSource(){return {connect: target => target};}
        createMediaElementSource(){return {connect(){},disconnect(){}};}
        createGain(){return {gain:{value:1,setValueAtTime(){}, linearRampToValueAtTime(){},cancelScheduledValues(){}},connect(){},disconnect(){}};}
        async resume(){}
        async close(){}
      };
    },
    api(url, req) {
      const p = url.pathname;
      if (p === "/api/sessions") return {json:{sessions:[chat]}};
      if (p === "/api/sessions/voices") return {json:{session:chat, active_branch_id:chat.active_branch_id,messages:[], branches:[]}};
      if (p === "/api/config") return {json:{voice_settings:{},singing_settings:{duet_enabled:true},theme_settings:{avatar_adapter_id:"portrait_2d"}}};
      if (p === "/api/songs") return {json:{songs:[song]}};
      if (p === "/api/songs/test/cue") return {json:{...req.postDataJSON(),cue_id:"play",turn_id:8,song_id:song.id,title:song.title,
        audio_url:"mix",vocal_clip_key:"song:sample:test:vocal",start_s:0,end_s:100,intro_seg_indices:[]}};
      if (p === "/api/songs/event") {events.push(req.postDataJSON()); return {json:{ok:true}};}
      if (p === "/api/voice/asr") return {json:{text:transcript}};
      if (p === "/api/chat/send") {sends.push(req.postDataJSON()); return {json:{}};}
      if (p === "/api/chat/abort") {aborts.push(req.postDataJSON()); return {json:{ok:true}};}
    },
  });
  const button = name => page.getByRole("button",{name,exact:true});
  const play = async name => {
    await button("音乐与点歌").click();
    await button("点歌").click();
    await button(name).click();
    await button("暂停演唱").waitFor();
  };
  const speak = async words => {
    transcript = words;
    await page.evaluate(async () => {
      const tone = Float32Array.from({length:1600}, (_,i) =>
        .15 * Math.sin(i * 2 * Math.PI * 200 / 16000) + .03 * Math.sin(i * 2 * Math.PI * 400 / 16000));
      for (let i=0; i<7; i++) await window.mic.onmessage({data:tone});
      for (let i=0; i<12; i++) await window.mic.onmessage({data:new Float32Array(1600)});
    });
  };
  await button("通话").click();
  await page.getByLabel("自由语音通话",{exact:true}).check();
  await page.waitForFunction(() => !!window.mic?.onmessage);
  await page.keyboard.press("Escape");
  await play("合唱");
  await speak("啦啦啦，向着天空唱");
  assert.equal(await page.evaluate(() => window.media.filter(a => !a.paused).length),2);
  await speak("停");
  await button("暂停演唱").waitFor({state:"hidden"});
  assert.equal(await page.evaluate(() => window.media.every(a => a.paused)),true);
  assert.deepEqual(events,[]);
  await play("开始演唱");
  await speak("好好听呀");
  await speak("稍微小声一点");
  await speak("暂停");
  await button("继续演唱").waitFor();
  await speak("继续唱");
  await button("暂停演唱").waitFor();
  assert.equal(sends.length + aborts.length + events.length,0);
  const endNaturally = () => page.evaluate(() => {
    const audio = window.media.at(-1);
    audio.currentTime = 100;
    audio.onended();
  });
  await endNaturally();
  assert.equal(events.length,0);
  await page.locator("#chat-composer-input").fill("等我一下");
  await t.waitFor(() => assert.equal(events[0]?.allow_outro, false));
  await page.locator("#chat-composer-input").fill("");
  await play("开始演唱");
  await endNaturally();
  await t.waitFor(() => assert.equal(events[1]?.allow_outro, true));
  await play("开始演唱");
  await speak("我有正事和你说");
  await t.waitFor(() => assert.deepEqual(events.map(e => e.outcome),["completed","completed","barge_in"]));
  await t.waitFor(() => assert.equal(sends.length,1));
});
