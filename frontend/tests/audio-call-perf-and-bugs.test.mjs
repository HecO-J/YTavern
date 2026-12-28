import assert from "node:assert/strict";
import test from "node:test";
import { setImmediate as flush } from "node:timers/promises";
import { buildSync } from "esbuild";
import { AudioQueuePlayer } from "../src/services/audioQueue.ts";
import { openApp } from "./support/browser.mjs";

const target = {turn_id:7, message_id:"message", swipe_id:"swipe"};
const clip = {...target, seg_idx:1, emotion:"neutral", audio_url:"/test.wav", pause_after_ms:0};
const pcm = {...clip, seq:0, sample_rate:16000,
  pcm_b64:Buffer.from(new Float32Array([-.75, .125, .5, 1]).buffer).toString("base64")};

function output(t, state = "running") {
  const previous = globalThis.window;
  const timers = new Map(), starts = [], errors = [], receipts = [];
  let next = 0, stops = 0, attempts = 0;
  const timer = (fn, delay) => { timers.set(++next, {fn, delay}); return next; };
  const clear = id => timers.delete(id);
  const context = Object.assign(new EventTarget(), {
    state, sampleRate:48000, currentTime:1, destination:{},
    async resume() { attempts++; throw new Error("blocked"); },
    async close() { this.state = "closed"; },
    createAnalyser() { return {context:this, connect(){}, frequencyBinCount:512}; },
    createGain() { return {gain:{value:1}, connect(){}}; },
    createBuffer(_, n, rate) {
      const data = new Float32Array(n);
      return {duration:n/rate, sampleRate:rate, getChannelData:()=>data};
    },
    async decodeAudioData() { return this.createBuffer(1, 16000, 16000); },
    createBufferSource() {
      return {connect(){}, disconnect(){}, stop(){this.stopped=true;},
        start(time, offset) { this.time = time; this.offset = offset; starts.push(this); }};
    },
  });
  globalThis.window = Object.assign(new EventTarget(), {
    AudioContext:class {constructor() {return context;}},
    setTimeout:timer, clearTimeout:clear, setInterval:timer, clearInterval:clear,
    requestAnimationFrame:fn=>timer(fn,16), cancelAnimationFrame:clear,
  });
  t.mock.method(globalThis, "fetch", async () => new Response(new Uint8Array(8)));
  const player = new AudioQueuePlayer({
    onAbort:()=>stops++, onAudioError:e=>errors.push(e), meterMode:()=>"off",
    onSpeakingStateChange(){}, onSegmentActive(){}, onAudioRmsTick(){},
  });
  t.after(() => {
    player.dispose();
    if (previous === undefined) delete globalThis.window;
    else globalThis.window = previous;
  });
  const fire = delay => {
    const matches = [...timers].filter(([, row]) => row.delay === delay);
    assert.equal(matches.length,1);
    const [[id, row]] = matches;
    if (delay !== 125) clear(id);
    row.fn();
  };
  return {player, context, starts, errors, receipts, timers, fire, get stops(){return stops;},
    get attempts(){return attempts;}, live: () => player.beginLivePlayback(target, n=>receipts.push(n))};
}

test("failed TTS settles without inventing a heard receipt or keeping the call busy", async t => {
  const {player,live,starts,receipts} = output(t);
  live();
  player.setLivePlan(7,[1,2]);
  assert.ok(player.hasActivePlaybackForCall());
  player.finishLiveTurn(7, 2, [1,2]);
  player.failStreamSegment(7, 1);
  assert.ok(player.hasActivePlaybackForCall());
  player.enqueue({...clip,seg_idx:2});
  await flush();
  assert.ok(player.hasActivePlaybackForCall());
  starts[0].onended();
  await flush();
  assert.equal(player.hasActivePlaybackForCall(), false);
  assert.equal(player.getPlaybackCutState().last_completed_seg_idx, 0);
  assert.deepEqual(receipts, []);
  player.beginLivePlayback({...target,turn_id:8});
  player.failStreamSegment(8, 1);
  player.finishLiveTurn(8, 1);
  assert.equal(player.hasActivePlaybackForCall(), false);
  assert.equal(player.getPlaybackCutState().turn_id,8);
});

test("one manual generation per cached sentence or entire replay, with independent stop scopes", async t => {
  const env = output(t);
  const {player,starts} = env;
  player.replayCachedSpeech({...clip,turn_id:0});
  assert.equal(AudioQueuePlayer.manualGeneration,1);
  await flush();
  player.stopAudition();
  assert.ok(!starts[0].stopped);
  player.replayCachedSpeech([{...clip,turn_id:-1},{...clip,turn_id:-1,seg_idx:2}]);
  assert.equal(AudioQueuePlayer.manualGeneration,2);
  await flush();
  assert.ok(starts[0].stopped);
  const before = env.stops;
  player.stopSpeechOnly();
  assert.ok(starts[1].stopped);
  await player.playSequence([{url:"/a.wav"},{url:"/b.wav"}]);
  await flush();
  player.stopAudition();
  assert.ok(starts[2].stopped);
  assert.equal(env.stops,before);
  player.stopAllMedia();
  player.abortAll();
  assert.equal(env.stops,before+2);
  assert.equal(player.bumpManualGeneration(),4);
});

for (const state of ["suspended","interrupted"]) {
  test(state + " output waits for a gesture and schedules deferred PCM once, in order", async t => {
    const env = output(t,state);
    const {player,live,context,starts,errors,receipts} = env;
    live();
    player.enqueueStreamChunk(pcm);
    player.enqueueStreamChunk(pcm);
    player.enqueueStreamChunk({...pcm,seq:1});
    player.finishStreamSegment(clip,false,2);
    player.finishLiveTurn(7,1);
    await flush();
    assert.deepEqual([starts.length,env.attempts,player.pendingSpeech],[0,1,true]);
    context.resume = async () => { context.state="running"; context.dispatchEvent(new Event("statechange")); };
    window.dispatchEvent(new Event("pointerdown"));
    await flush();
    assert.deepEqual(starts.map(s=>s.time),[1.12,1.12+4/16000]);
    assert.deepEqual([...starts[0].buffer.getChannelData(0)],[-.75,.125,.5,1]);
    starts.forEach(s=>s.onended());
    assert.deepEqual(receipts,[1]);
    assert.equal(player.hasActivePlaybackForCall(),false);
    assert.deepEqual(errors,[]);
    assert.equal(env.timers.size,0);
  });

  test(state + " output times out even if resume never settles, then accepts a fresh request", async t => {
    const {player,context,fire,starts,live,timers,errors} = output(t,state);
    const blocked = Promise.withResolvers();
    context.resume = () => blocked.promise;
    live();
    player.enqueue(clip);
    player.finishLiveTurn(7,1);
    await flush();
    assert.equal(starts.length,0);
    fire(4000);
    assert.equal(player.hasActivePlaybackForCall(),false);
    assert.equal(player.getPlaybackCutState().last_completed_seg_idx,0);
    assert.equal(errors.length,1);
    assert.equal(timers.size,0);
    context.state = "running";
    blocked.resolve();
    await flush();
    assert.equal(starts.length,0);
    player.replayCachedSpeech({...clip,turn_id:0});
    await flush();
    assert.equal(starts.length,1);
  });
}

test("a rejected stream resume settles on timeout, removes gesture listeners and ignores late chunks", async t => {
  const env = output(t,"interrupted");
  const {player,live,context,fire,timers,starts,errors} = env;
  live();
  player.enqueueStreamChunk(pcm);
  player.finishLiveTurn(7,1);
  await flush();
  fire(4000);
  window.dispatchEvent(new Event("keydown"));
  assert.equal(env.attempts,1);
  assert.equal(timers.size,0);
  assert.equal(player.hasActivePlaybackForCall(),false);
  context.state = "running";
  player.enqueueStreamChunk({...pcm,seq:1});
  player.finishStreamSegment(clip,true,2);
  assert.deepEqual([starts.length,errors.length],[0,1]);
});

test("interruption after start freezes the partial receipt and cannot strand onended", async t => {
  const {player,context,fire,starts,live,receipts} = output(t);
  live();
  player.enqueue(clip);
  player.finishLiveTurn(7,1);
  await flush();
  context.currentTime = 1.25;
  context.state = "interrupted";
  fire(125);
  fire(4000);
  await flush();
  context.currentTime = 4;
  assert.equal(player.getPlaybackCutState().played_ratio,.25);
  assert.equal(player.hasActivePlaybackForCall(),false);
  assert.equal(starts[0].onended,null);
  assert.deepEqual(receipts,[]);
});

test("an aborted resume cannot release deferred chunks over a replacement replay", async t => {
  const {player,context,starts,errors,live,timers} = output(t,"suspended");
  const resume = Promise.withResolvers();
  context.resume = () => resume.promise;
  live();
  player.enqueueStreamChunk(pcm);
  player.stopSpeechOnly();
  assert.equal(timers.size,0);
  context.state = "running";
  player.replayCachedSpeech({...clip,turn_id:0});
  await flush();
  resume.resolve();
  context.dispatchEvent(new Event("statechange"));
  await flush();
  assert.deepEqual([starts.length,starts[0].buffer.duration,!!starts[0].stopped,errors],[1,1,false,[]]);
});

test("non-abortable decoder timeout frees the queue and late data cannot become heard", async t => {
  const {player,context,starts,fire,errors,live} = output(t);
  const stalled = Promise.withResolvers();
  const decode = context.decodeAudioData.bind(context);
  context.decodeAudioData = () => stalled.promise;
  live();
  player.enqueue(clip);
  player.finishLiveTurn(7,1);
  await flush();
  fire(20000);
  await flush();
  assert.equal(player.hasActivePlaybackForCall(),false);
  assert.equal(player.getPlaybackCutState().last_completed_seg_idx,0);
  context.decodeAudioData = decode;
  player.replayCachedSpeech({...clip,turn_id:0});
  await flush();
  stalled.resolve(await decode());
  await flush();
  assert.deepEqual([starts.length,errors.length],[1,1]);
});

test("PCM16 decodes signed little-endian samples and malformed payloads never start a stream", t => {
  const {player,starts} = output(t);
  for (const pcm_b64 of ["%%", "AA==", ""]) player.enqueueStreamChunk({...pcm,pcm_b64});
  assert.equal(player.hasActivePlaybackForCall(),false);
  player.enqueueStreamChunk({...pcm,pcm_format:"pcm16",pcm_b64:Buffer.from([0,128,0,0,255,127]).toString("base64")});
  assert.deepEqual([...starts[0].buffer.getChannelData(0)],[-1,0,32767/32768]);
});

// Use real hooks and signals together. Only devices, ASR and outbound actions
// are fake, so microphone ownership and cancellation cross the same boundaries.
const harness = buildSync({
  stdin:{resolveDir:import.meta.dirname,contents:`
    import {h, render} from "preact";
    import {useTavernAudio} from "../src/hooks/useTavernAudio";
    import {useLiveVoiceCall} from "../src/hooks/useLiveVoiceCall";
    import {useVoiceAudition} from "../src/hooks/useVoiceAudition";
    import {useAsrRecorder} from "../src/hooks/useAsrRecorder";
    import {useVisionCompanion} from "../src/hooks/useVisionCompanion";
    import {CallDeviceControls, LivePrivacyPills} from "../src/components/LiveCompanionPopover";
    import {songRound} from "../src/services/songGames";
    import {pendingSong} from "../src/services/singingControls";
    import {api} from "../src/services/api";
    import {subscribeSessionEvents} from "../src/state/sseClient";
    import {activeCharacterSignal, activeSessionSignal, configSignal, isBusySignal,
      avatarManifestsSignal, pendingSpeechSignal} from "../src/state/appStore";
    import {composerDraft, openConversationDraft, updateComposerDraft} from "../src/state/conversationDraft";
    const root = document.createElement("div");
    root.id = "audio-test";
    document.body.append(root);
    const errors = [], sends = [], uploads = [];
    const lab = window.lab = {subscribeSessionEvents, errors, sends, uploads, songRound, pendingSong, busy:isBusySignal,
      pending:pendingSpeechSignal, models:avatarManifestsSignal, composerDraft, updateComposerDraft,
      settings:{}, cuts:0, auditions:0, watches:0};
    activeCharacterSignal.value = {id:"test"};
    activeSessionSignal.value = {id:"session",character_id:"test",active_branch_id:"main"};
    configSignal.value = {voice_settings:{asr_auto_send:true}};
    openConversationDraft("test","session");
    api.transcribeAsrAudio = (audio, name, signal) => new Promise(resolve => {
      uploads.push({signal, complete:text=>resolve({text})});
    });
    const onError = text=>errors.push(text);
    function Harness() {
      const audio = lab.audio = useTavernAudio();
      const player = lab.player = audio.audioPlayer;
      const recorder = lab.recorder = useAsrRecorder({
        onError, onInterrupt:()=>lab.cuts++, onSendDraft:()=>sends.push("auto"),
        onTranscribed:text=>updateComposerDraft({text:[composerDraft.peek().text,text].filter(Boolean).join(" ")})
      });
      const voice = lab.voice = useLiveVoiceCall({
        settings:lab.settings, contextKey:"test/session",
        releaseMicrophoneOnly:recorder.releaseMicrophoneOnly,
        hasPendingSpeech:()=>player.hasActivePlaybackForCall(),
        onError, onInterrupt:()=>{lab.cuts++;player.stopSpeechOnly();},
        onTranscribed:text=>{sends.push(text);isBusySignal.value=true;}
      });
      const vision = lab.vision = useVisionCompanion({scope:"test",canWatch:()=>true,
        settings:{timed_camera_watch:true,watch_interval_s:15},onError,onWatch:async()=>lab.watches++});
      lab.preview = useVoiceAudition({flashStatus:onError,onPrepareAudition:()=>player.unlock(),
        onStopAudition:audio.stopAudition},"test");
      return h("div",{},h(CallDeviceControls,{voice,voiceHint:""}),h(LivePrivacyPills,{voice,vision}));
    }
    render(h(Harness,{}),root);
  `}, bundle:true, write:false, format:"iife", jsx:"automatic", jsxImportSource:"preact",
}).outputFiles[0].text;

async function devices(t) {
  const page = await openApp(t);
  await page.evaluate(() => {
    window.sources = [];
    window.meter = {rms:0,fft:0,frames:0};
    const schedule = window.setTimeout.bind(window);
    const clear = window.clearTimeout.bind(window);
    const held = new Map();
    let id = -10;
    window.setTimeout = (fn,ms,...args) => {
      if (ms !== 5000 && ms !== 15000) return schedule(fn,ms,...args);
      held.set(--id,{fn,ms});
      return id;
    };
    window.clearTimeout = key=>{held.delete(key);clear(key);};
    window.fire = async ms=>{
      for (const [key,timer] of [...held]) if (timer.ms === ms) {
        held.delete(key);
        await timer.fn();
      }
    };
    window.AudioContext = class {
      state = "running";
      currentTime = 1;
      sampleRate = 16000;
      audioWorklet = {addModule:async()=>{}};
      async resume() {}
      async close() {}
      createMediaStreamSource() {return {connect:target=>target};}
      createGain() {return {gain:{value:1},connect(){}};}
      createAnalyser() {
        return {context:this,frequencyBinCount:512,connect(){},
          getFloatTimeDomainData(data){meter.rms++;data.fill(.125);},
          getByteFrequencyData(bins){meter.fft++;meter.bins=bins.length;}};
      }
      createBufferSource() {
        return {connect(){},disconnect(){},stop(){this.stopped=true;},
          start(time,offset){this.offset=offset;sources.push(this);}};
      }
      async decodeAudioData() { return {duration:1,sampleRate:16000,getChannelData:()=>new Float32Array(16000)}; }
      createBuffer(_,n,rate) {
        const data = new Float32Array(n);
        return {duration:n/rate,sampleRate:rate,getChannelData:()=>data};
      }
    };
    window.AudioWorkletNode = class {
      constructor() {window.port=this.port={close(){}};}
      connect(){return this;}
      disconnect(){}
    };
    navigator.mediaDevices.getUserMedia = async () => {
      if (window.delayPermission) await new Promise(resolve=>window.grant=resolve);
      const track = {stop(){this.stopped=true;}};
      window.track = track;
      return {getAudioTracks:()=>[track],getTracks:()=>[track]};
    };
    window.MediaRecorder = class {
      static isTypeSupported(){return true;}
      state = "inactive";
      onstart = null;
      start(){this.state="recording";window.startEncoder=()=>this.onstart?.();}
      stop(){
        this.state="inactive";
        queueMicrotask(()=>{
          this.ondataavailable?.({data:new Blob([new Uint8Array(500)])});
          this.onstop?.();
        });
      }
    };
    window.speak = () => {
      const voice = Float32Array.from({length:320},(_,i)=>.15*Math.sin(i*Math.PI/40)+.03*Math.sin(i*Math.PI/20));
      for(let i=0;i<22;i++) port.onmessage({data:voice});
      for(let i=0;i<50;i++) port.onmessage({data:new Float32Array(320)});
    };
  });
  await page.addScriptTag({content:harness});
  return page;
}

for (const terminal of ["turn_error", "turn_aborted"]) test(terminal + " releases unfinished voice plans after a TTS failure", async t => {
  const page = await devices(t);
  const states = await page.evaluate(async ({target, terminal}) => {
    lab.settings.barge_in_enabled = false;
    await lab.voice.toggleLiveCall();
    let stream;
    window.EventSource = class { constructor(){stream=this;} close(){} };
    const close = lab.subscribeSessionEvents("session", {audioPlayer:lab.player, onRefreshSession(){}, onSyncSessions(){}});
    const emit = (type, fields = {}) => stream.onmessage({data:JSON.stringify({...target,type,...fields})});
    emit("turn_started", {tts_expected:true});
    emit("speech_plan", {segments:[1,2]});
    emit("tts_error", {seg_idx:1});
    const pending = lab.player.hasActivePlaybackForCall();
    emit(terminal);
    const released = !lab.player.hasActivePlaybackForCall();
    speak();
    close();
    return {pending,released};
  }, {target, terminal});
  assert.deepEqual(states,{pending:true,released:true});
  await page.waitForFunction(()=>lab.uploads.length===1);
});

test("barge-in off accepts VAD again after failed-only synthesis, and shows queued and waiting states", async t => {
  const page = await devices(t);
  await page.evaluate(async target=>{
    lab.settings.barge_in_enabled=false;
    await lab.voice.toggleLiveCall();
    lab.player.beginLivePlayback(target);
    lab.player.finishLiveTurn(7,1);
    speak();
  },target);
  assert.equal(await page.evaluate(()=>lab.uploads.length),0);
  await page.evaluate(()=>{lab.player.failStreamSegment(7,1); speak(); speak(); speak();});
  await page.waitForFunction(()=>lab.voice.transcribing && lab.voice.queuedUtterances===2);
  const panel = page.locator("#audio-test");
  assert.match(await panel.innerText(),/正在转写语音.*2 句排队/);
  assert.equal(await page.evaluate(()=>lab.uploads.length),1);
  await page.evaluate(()=>lab.uploads[0].complete(""));
  await page.waitForFunction(()=>lab.voice.queuedUtterances===1 && lab.uploads.length===2);
  await page.evaluate(()=>lab.uploads[1].complete(""));
  await page.waitForFunction(()=>!lab.voice.queuedUtterances && lab.uploads.length===3);
  await page.evaluate(()=>lab.uploads[2].complete("继续聊天"));
  await page.waitForFunction(()=>lab.voice.waitingForReply);
  assert.match(await panel.innerText(),/正在等待回复/);
  assert.deepEqual(await page.evaluate(()=>[lab.cuts,lab.sends]),[0,["继续聊天"]]);
});

test("after soft-pause expiry, accepted text appends to the latest draft and playback continues", async t => {
  const page = await devices(t);
  await page.evaluate(async clip=>{
    await lab.voice.toggleLiveCall();
    lab.player.beginLivePlayback(clip);
    lab.player.enqueue(clip);
  },clip);
  await page.waitForFunction(()=>sources.length===1);
  await page.evaluate(()=>{lab.player.ctx.currentTime=1.25; speak();});
  await page.waitForFunction(()=>lab.voice.checking && lab.voice.transcribing);
  assert.match(await page.locator("#audio-test").innerText(),/正在确认是否要打断/);
  await page.evaluate(()=>fire(5000));
  await page.waitForFunction(()=>!lab.voice.checking && sources.length===2);
  await page.evaluate(()=>{
    lab.updateComposerDraft({text:"正在编辑",attachments:[{id:"keep"}]});
    lab.uploads[0].complete("迟到的语音");
  });
  await page.waitForFunction(()=>!lab.voice.transcribing);
  assert.deepEqual(await page.evaluate(()=>[lab.cuts,lab.sends,sources[1].offset,!!sources[1].stopped,
    lab.composerDraft.peek(),lab.errors.at(-1)]),
    [0,[],.25,false,{text:"正在编辑 迟到的语音",attachments:[{id:"keep"}]},"朗读已继续，转写已保留在草稿。"]);
});

for (const kind of ["guess","relay"]) test("ASR cannot answer the next " + kind + " round with identical metadata",async t=>{
  const page = await devices(t);
  await page.evaluate(async kind=>{
    await lab.voice.toggleLiveCall();
    lab.songRound.value={roundId:101,kind,song:{id:"same",title:"同一首歌"},phase:"waiting",hint:"原提示"};
    speak();
    lab.songRound.value={...lab.songRound.peek(),roundId:102};
    lab.newRound=lab.songRound.peek();
  },kind);
  await page.waitForFunction(()=>lab.voice.transcribing);
  await page.evaluate(()=>lab.uploads[0].complete("退出游戏"));
  await page.waitForFunction(()=>!lab.voice.transcribing);
  assert.deepEqual(await page.evaluate(()=>[lab.songRound.peek()===lab.newRound,lab.cuts,lab.sends,lab.errors]),[true,0,[],[]]);
});

test("manual cached replay supersedes a live utterance even when chat and turn signals stay idle", async t=>{
  const page = await devices(t);
  await page.evaluate(async clip=>{
    await lab.voice.toggleLiveCall();
    speak();
    lab.player.replayCachedSpeech({...clip,turn_id:0});
  },clip);
  await page.waitForFunction(()=>lab.voice.transcribing && sources.length===1);
  await page.evaluate(()=>lab.uploads[0].complete("不要打断"));
  await page.waitForFunction(()=>!lab.voice.transcribing);
  assert.deepEqual(await page.evaluate(()=>[lab.cuts,lab.sends,!!sources[0].stopped]),[0,[],false]);
});

test("opening permission and encoder start both remain distinct from PTT recording", async t=>{
  const page = await devices(t);
  await page.evaluate(()=>{window.delayPermission=true;lab.recorder.startRecording(5);});
  await page.waitForFunction(()=>lab.recorder.phase==="opening_mic" && !!window.grant);
  assert.deepEqual(await page.evaluate(()=>[lab.recorder.hint,lab.recorder.isRecordingAsr]),["正在打开麦克风…",false]);
  await page.evaluate(()=>{lab.recorder.stopRecording(5);grant();});
  await page.waitForFunction(()=>window.track?.stopped && !lab.recorder.micInUse);
  await page.evaluate(()=>{window.delayPermission=false;lab.recorder.startRecording(6);});
  await page.waitForFunction(()=>lab.recorder.phase==="opening_mic" && !!window.startEncoder);
  await page.evaluate(()=>{lab.recorder.stopRecording(6);startEncoder();});
  assert.deepEqual(await page.evaluate(()=>[lab.errors,lab.cuts,lab.uploads.length,track.stopped]),
    [["麦克风尚未就绪，请再按住说话","麦克风尚未就绪，请再按住说话"],0,0,true]);
});

async function submitPtt(page) {
  await page.evaluate(()=>{window.startEncoder=null;lab.recorder.startRecording(1);});
  await page.waitForFunction(()=>!!window.startEncoder);
  await page.evaluate(()=>startEncoder());
  await page.waitForFunction(()=>lab.recorder.phase==="recording");
  await page.waitForTimeout(220);
  await page.evaluate(()=>lab.recorder.stopRecording(1));
}

test("handoff to a call releases the mic and preserves both sequential PTT uploads as draft only", async t=>{
  const page = await devices(t);
  await submitPtt(page);
  await submitPtt(page);
  await page.waitForFunction(()=>lab.recorder.asrQueueFull);
  assert.deepEqual(await page.evaluate(()=>[track.stopped,lab.uploads.length]),[true,1]);
  await page.evaluate(async()=>{
    await lab.voice.toggleLiveCall();
    lab.uploads[0].complete("第一句");
  });
  await page.waitForFunction(()=>lab.uploads.length===2);
  await page.evaluate(()=>lab.uploads[1].complete("第二句"));
  await page.waitForFunction(()=>!lab.recorder.isTranscribingAsr);
  assert.deepEqual(await page.evaluate(()=>[lab.composerDraft.peek().text,lab.sends,
    lab.uploads.map(u=>u.signal.aborted)]),["第一句 第二句",[],[false,false]]);
});

test("Escape closes the top modal before it can cancel a submitted recording",async t=>{
  const page = await devices(t);
  await submitPtt(page);
  await page.waitForFunction(()=>lab.uploads.length===1);
  await page.evaluate(()=>{
    const dialog = document.createElement("dialog");
    dialog.id="asr-modal";
    document.body.append(dialog);
    dialog.showModal();
  });
  await page.keyboard.press("Escape");
  await page.waitForFunction(()=>!document.querySelector("#asr-modal").open);
  assert.equal(await page.evaluate(()=>lab.uploads[0].signal.aborted),false);
  await page.keyboard.press("Escape");
  assert.equal(await page.evaluate(()=>lab.uploads[0].signal.aborted),true);
  await page.evaluate(()=>lab.uploads[0].complete("已取消"));
  assert.deepEqual(await page.evaluate(()=>[lab.composerDraft.peek().text,lab.sends]),["",[]]);
});

test("auditions yield to pending speech, singing and a reply arriving during synthesis",async t=>{
  const page = await devices(t);
  await page.evaluate(()=>{
    const play=()=>lab.preview.play("clip",()=>lab.auditions++);
    lab.pending.value=true;
    play();
    lab.pending.value=false;
    lab.pendingSong.value={song_id:"s"};
    play();
    lab.pendingSong.value=null;
  });
  assert.deepEqual(await page.evaluate(()=>[lab.auditions,lab.errors.length]),[0,2]);
  await page.evaluate(()=>{
    lab.generating=lab.preview.generate("slow","合成中",(_,signal)=>new Promise(done=>{
      lab.synthesis={signal,done};
    }),()=>lab.auditions++);
    lab.pending.value=true;
  });
  await page.waitForFunction(()=>lab.synthesis.signal.aborted);
  await page.evaluate(()=>{lab.synthesis.done();return lab.generating;});
  assert.equal(await page.evaluate(()=>lab.auditions),0);
});

test("no meter without consumers, pet and plain Live2D use RMS, only spectrum rigs request 512 FFT bins",async t=>{
  const page = await devices(t);
  await page.evaluate(pcm=>{
    lab.setAdapter=(id,actualAdapterId=id)=>{
      lab.audio.avatarAdapterHookRef.current.current={id,actualAdapterId,onStateEvent(){},
        onAudioTick(rms,peak,bins){meter.frames++;meter.delivered=bins?.length;},
        onPlaybackClock(clip,time,rms){meter.clock=rms;}};
    };
    lab.setAdapter("portrait_2d");
    lab.player.enqueueStreamChunk(pcm);
    lab.player.ctx.currentTime=1.25;
    lab.player.clockTick();
  },pcm);
  assert.deepEqual(await page.evaluate(()=>[lab.player.rafId,meter.rms,meter.fft]),[null,0,0]);
  await page.evaluate(()=>{lab.setAdapter("unity_stage");lab.player.clockTick();});
  assert.deepEqual(await page.evaluate(()=>[lab.player.rafId,meter.clock,meter.fft]),[null,.125,0]);
  await page.evaluate(()=>{
    lab.setAdapter("portrait_2d");
    lab.audio.mascotImgRef.current=document.createElement("img");
    lab.player.clockTick();
  });
  await page.waitForFunction(()=>!!lab.audio.mascotImgRef.current.style.transform);
  assert.equal(await page.evaluate(()=>meter.fft),0);
  await page.evaluate(()=>{
    lab.audio.mascotImgRef.current=null;
    lab.models.value=[{id:"rig",available:true,adapter_id:"live2d_web",live2d_meta:{speech_spectrum:false}}];
    lab.setAdapter("live2d_web");
    meter.frames=0;
  });
  await page.waitForFunction(()=>meter.frames>=2);
  assert.equal(await page.evaluate(()=>meter.fft),0);
  await page.evaluate(()=>{lab.models.value=[{...lab.models.peek()[0],live2d_meta:{speech_spectrum:true}}];});
  await page.waitForFunction(()=>meter.fft>0);
  assert.deepEqual(await page.evaluate(()=>[meter.bins,meter.delivered]),[512,512]);
  await page.evaluate(()=>lab.setAdapter("live2d_web","portrait_2d"));
  await page.waitForFunction(()=>lab.player.rafId===null);
});

test("camera checks and JPEG snapshots share one canvas and closing discards a late encode",async t=>{
  const page = await devices(t);
  await page.evaluate(async()=>{
    const create=document.createElement.bind(document);
    const source=create("canvas");
    source.width=1600;source.height=900;
    Object.assign(source,{videoWidth:1600,videoHeight:900,readyState:4,play:async()=>{},pause(){}});
    window.paint=()=>{const ctx=source.getContext("2d");ctx.fillStyle="white";ctx.fillRect(0,0,800,900);};
    navigator.mediaDevices.getUserMedia=async()=>source.captureStream(0);
    lab.canvases=0; lab.encodes=[]; lab.sync=0;
    document.createElement=(name,...args)=>{
      if (name==="video") return source;
      const el=create(name,...args);
      if(name==="canvas"){
        lab.canvases++;
        const encode=el.toBlob.bind(el);
        el.toDataURL=()=>{lab.sync++;throw new Error("synchronous capture");};
        el.toBlob=(cb,type,q)=>{
          lab.encodes.push([type,q,el.width,el.height]);
          if(lab.hold) lab.resumeEncode=()=>encode(cb,type,q);
          else encode(cb,type,q);
        };
      }
      return el;
    };
    await lab.vision.setCameraEnabled(true);
  });
  await page.waitForFunction(()=>lab.vision.cameraActive);
  await page.evaluate(async()=>{
    await fire(15000);
    paint();
    await fire(15000);
    lab.frame=(await lab.vision.captureActiveFrames()).visionFrames[0];
    lab.hold=true;
    lab.job=lab.vision.captureActiveFrames();
  });
  assert.deepEqual(await page.evaluate(()=>[lab.canvases,lab.sync,lab.watches,lab.encodes,
    lab.frame.b64_jpeg.startsWith("/9j/")]),[1,0,1,Array(3).fill(["image/jpeg",.8,1024,576]),true]);
  const frames=await page.evaluate(async()=>{
    lab.vision.stopVision();
    lab.resumeEncode();
    return (await lab.job).visionFrames;
  });
  assert.deepEqual(frames,[]);
});
