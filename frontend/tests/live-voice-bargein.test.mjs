import assert from "node:assert/strict";
import test from "node:test";
import { openApp } from "./support/browser.mjs";

async function openCall(t, {sustained = false, beforeAudio = false, reply} = {}) {
  const session = {id: "call", character_id: "sample", active_branch_id: "main"};
  const actions = [];
  const asr = Promise.withResolvers();
  t.after(() => asr.resolve({json: {text: ""}}));
  const page = await openApp(t, {
    init: () => {
      window.EventSource = class {
        constructor() { window.emit = packet => this.onmessage?.({data: JSON.stringify(packet)}); }
        close() {}
      };
      navigator.mediaDevices.getUserMedia = async () => ({getTracks: () => [], getAudioTracks: () => []});
      window.AudioWorkletNode = class {
        constructor() { window.micPort = this.port = {close() {}}; }
        connect() { return this; }
        disconnect() {}
      };
      window.sources = [];
      window.audioTime = 0;
      window.AudioContext = class {
        sampleRate = 16000;
        state = "running";
        get currentTime() { return window.audioTime; }
        audioWorklet = {addModule: async () => {}};
        async resume() {}
        async close() {}
        createMediaStreamSource() { return {connect: target => target}; }
        createAnalyser() {
          return {context: this, frequencyBinCount: 128, connect() {}, getFloatTimeDomainData() {}, getByteFrequencyData() {}};
        }
        createGain() { return {gain: {value: 1}, connect() {}}; }
        decodeAudioData() { return {duration: 1, sampleRate: 16000, getChannelData: () => new Float32Array(16000)}; }
        createBufferSource() {
          return {
            connect() {}, disconnect() {},
            stop() { this.stopped = true; },
            start(when, offset) { this.offset = offset; window.sources.push(this); },
          };
        }
      };
      window.feed = (count, voiced) => {
        const data = Float32Array.from({length: 320}, (_, i) => voiced
          ? .15 * Math.sin(i * Math.PI / 40) + .03 * Math.sin(i * Math.PI / 20) : 0);
        for (let i = 0; i < count; i++) window.micPort.onmessage({data});
      };
    },
    api(url, request) {
      switch (url.pathname) {
        case "/api/sessions": return {json: {sessions: [session]}};
        case "/api/sessions/call": return {json: {session, active_branch_id: "main", messages: [], branches: []}};
        case "/api/voice/asr": actions.push("asr"); return asr.promise;
        case "/api/chat/abort": actions.push(["abort", request.postDataJSON().played_ratio]); return {json:{ok:true}};
        case "/api/chat/send":
          actions.push(["send", request.postDataJSON().text]);
          return Promise.resolve(reply).then(json => ({json:json ?? {skipped:true}}));
      }
    },
  });
  await page.getByRole("button", {name:"通话", exact:true}).click();
  await page.getByLabel("自由语音通话", {exact:true}).check();
  await page.waitForFunction(() => window.micPort?.onmessage && window.emit);
  await page.evaluate(beforeAudio => {
    const target = {turn_id: 42, message_id: "m", swipe_id: "s"};
    window.emit({...target, type: "turn_started", tts_expected: true});
    if (beforeAudio) return;
    window.emit({...target, type: "segment_ready", seg_idx: 1, pause_after_ms: 0, audio_url: "/api/audio/1"});
    window.emit({...target, type: "turn_completed", last_voice_seg_idx: 1});
  }, beforeAudio);
  if (!beforeAudio) await page.waitForFunction(() => window.sources.length === 1);
  await page.evaluate(sustained => {
    window.audioTime = .25;
    window.feed(22, true);
    if (sustained) window.feed(16, true);
    else {
      window.audioTime = 3;
      window.feed(50, false);
    }
  }, sustained);
  if (sustained) return {page, asr, actions};
  await t.waitFor(() => assert.ok(actions.includes("asr")));
  if (beforeAudio) return {page, asr, actions};
  assert.equal(await page.evaluate(() => window.sources[0].stopped), true);
  assert.deepEqual(actions, ["asr"]);
  await page.getByText("确认中", {exact:true}).waitFor();
  return {page, asr, actions};
}

for (const [kind, result] of [
  ["empty recognition", {json:{text:""}}],
  ["a filtered filler", {json:{text:"嗯。"}}],
  ["ASR failure", {status:503, json:{}}],
]) test(kind + " resumes playback at the exact offset without cutting or sending", async t => {
  const {page, asr, actions} = await openCall(t);
  asr.resolve(result);
  await page.waitForFunction(() => window.sources.length === 2);
  assert.equal(await page.evaluate(() => window.sources[1].offset), .25);
  assert.deepEqual(actions, ["asr"]);
});

for (const text of ["等一下，我还有话说", "停！"]) test("accepted speech commits the frozen cut before sending " + text, async t => {
  const {page, asr, actions} = await openCall(t);
  asr.resolve({json:{text}});
  await t.waitFor(() => assert.equal(actions.length, 3));
  assert.deepEqual(actions, ["asr", ["abort", .25], ["send", text]]);
  assert.equal(await page.evaluate(() => window.sources.length), 1);
});

test("hangup releases the paused reply and revokes the pending transcript", async t => {
  const {page, asr, actions} = await openCall(t);
  await page.getByLabel("自由语音通话", {exact:true}).uncheck();
  asr.resolve({json:{text:"迟到的转写"}});
  await page.waitForFunction(() => window.sources.length === 2);
  assert.equal(await page.evaluate(() => window.sources[1].offset), .25);
  assert.deepEqual(actions, ["asr"]);
});

test("a late transcript never interrupts a replacement turn in the same session", async t => {
  const {page, asr, actions} = await openCall(t);
  await page.evaluate(() => {
    const target = {turn_id: 43, message_id: "next", swipe_id: "s2"};
    window.emit({...target, type: "turn_started", tts_expected: true});
    window.emit({...target, type: "segment_ready", seg_idx: 1, pause_after_ms: 0, audio_url: "/api/audio/2"});
  });
  await page.waitForFunction(() => window.sources.length === 2);
  asr.resolve({json:{text:"迟到的转写"}});
  await page.getByText("通话中", {exact:true}).first().waitFor();
  assert.equal(await page.evaluate(() => !!window.sources[1].stopped), false);
  assert.deepEqual(actions, ["asr"]);
});

test("sustained strong voice can commit before ASR and never cuts the same turn twice", async t => {
  const {page, asr, actions} = await openCall(t, {sustained:true});
  await t.waitFor(() => assert.deepEqual(actions, [["abort", .25]]));
  asr.resolve({json:{text:"请继续"}});
  await page.evaluate(() => window.feed(50, false));
  await t.waitFor(() => assert.equal(actions.length, 3));
  assert.deepEqual(actions, [["abort", .25], "asr", ["send", "请继续"]]);
});

test("barge-in before any audio cannot target the next turn", async t => {
  const {page, asr, actions} = await openCall(t, {beforeAudio:true});
  await page.evaluate(() => {
    window.emit({type:"turn_started", turn_id:43, message_id:"new", swipe_id:"s2", tts_expected:true});
  });
  asr.resolve({json:{text:"过期插话"}});
  await page.getByText("通话中", {exact:true}).first().waitFor();
  assert.deepEqual(actions, ["asr"]);
});

test("a precommitted cut does not authorize sending into a replacement turn", async t => {
  const {page, asr, actions} = await openCall(t, {sustained:true});
  await t.waitFor(() => assert.deepEqual(actions, [["abort", .25]]));
  await page.evaluate(() => window.feed(50, false));
  await t.waitFor(() => assert.equal(actions.length, 2));
  await page.evaluate(() => {
    window.emit({type:"turn_started", turn_id:43, message_id:"new", swipe_id:"s2", tts_expected:true});
  });
  asr.resolve({json:{text:"过期插话"}});
  await page.getByText("通话中", {exact:true}).first().waitFor();
  assert.deepEqual(actions, [["abort", .25], "asr"]);
});

test("after soft pause expires a new admission without a turn id revokes old ASR", async t => {
  const admission = Promise.withResolvers();
  t.after(() => admission.resolve({skipped:true}));
  const {page, asr, actions} = await openCall(t, {reply:admission.promise});
  await page.waitForFunction(() => window.sources.length === 2);
  await page.locator(".composer-textarea").fill("新请求");
  await page.getByRole("button", {name:"发送消息"}).click();
  await t.waitFor(() => assert.equal(actions.length, 2));
  asr.resolve({json:{text:"过期插话"}});
  await page.getByText("通话中", {exact:true}).first().waitFor();
  admission.resolve({turn_id:43});
  await page.waitForTimeout(100);
  assert.deepEqual(actions, ["asr", ["send", "新请求"]]);
});

test("a sustained second utterance commits one cut without losing the first transcript", async t => {
  const {page, asr, actions} = await openCall(t);
  await page.evaluate(() => window.feed(40, true));
  await t.waitFor(() => assert.deepEqual(actions, ["asr", ["abort", .25]]));
  asr.resolve({json:{text:"第一句"}});
  await t.waitFor(() => assert.deepEqual(actions, ["asr", ["abort", .25], ["send", "第一句"]]));
});

test("the call waits through decode even when generation has already completed", async t => {
  const {page, asr} = await openCall(t, {reply: {turn_id: 43}});
  asr.resolve({json:{text:"换个话题"}});
  await page.getByText("等回复", {exact:true}).waitFor();
  await page.evaluate(() => {
    const decode = AudioContext.prototype.decodeAudioData;
    AudioContext.prototype.decodeAudioData = function() {
      return new Promise(resolve => { window.finishDecode = () => resolve(decode.call(this)); });
    };
    const target = {turn_id: 43, message_id: "next", swipe_id: "s2"};
    window.emit({...target, type: "turn_started", tts_expected: true});
    window.emit({...target, type: "segment_ready", seg_idx: 1, pause_after_ms: 0, audio_url: "/api/audio/2"});
    window.emit({...target, type: "turn_completed", last_voice_seg_idx: 1});
  });
  await page.waitForFunction(() => window.finishDecode);
  assert.equal(await page.getByText("等回复", {exact:true}).isVisible(), true);
  await page.evaluate(() => window.finishDecode());
  await page.waitForFunction(() => window.sources.length === 2);
  await page.getByText("通话中", {exact:true}).first().waitFor();
});
