/** TDD unit tests for stream-chunk Web Audio scheduling in `frontend/src/services/audioQueue.ts`. */
import assert from "node:assert/strict";
import test from "node:test";
import { AudioQueuePlayer } from "../src/services/audioQueue.ts";
import { BgmAudioPlayer } from "../src/services/bgmPlayer.ts";
import { SongPlayer } from "../src/services/songPlayer.ts";

function encodeFloat32Base64(values) {
  const bytes = new Uint8Array(values.length * 4);
  const view = new DataView(bytes.buffer);
  for (let i = 0; i < values.length; i++) {
    view.setFloat32(i * 4, values[i], true);
  }
  return Buffer.from(bytes).toString("base64");
}

function createFakeAudioEnv(t) {
  let nowMs = 0;
  let nextTimerId = 1;
  const timers = new Map();
  const contexts = [];
  const fetchCalls = [];
  const envState = { analyserSampleValue: 0 };

  const fakeWindow = {
    setTimeout(fn, delay = 0) {
      const id = nextTimerId++;
      timers.set(id, { id, fn, runAt: nowMs + Math.max(0, Number(delay) || 0), interval: null });
      return id;
    },
    clearTimeout(id) {
      timers.delete(id);
    },
    setInterval(fn, delay = 0) {
      const id = nextTimerId++;
      const step = Math.max(1, Number(delay) || 1);
      timers.set(id, { id, fn, runAt: nowMs + step, interval: step });
      return id;
    },
    clearInterval(id) {
      timers.delete(id);
    },
    requestAnimationFrame(callback) {
      return fakeWindow.setTimeout(callback, 16);
    },
    cancelAnimationFrame(id) { fakeWindow.clearTimeout(id); },
  };

  class MockAudioBuffer {
    constructor(channels, length, sampleRate) {
      this.numberOfChannels = channels;
      this.length = length;
      this.sampleRate = sampleRate;
      this.duration = length / sampleRate;
      this._channels = Array.from({ length: channels }, () => new Float32Array(length));
    }
    getChannelData(channel) {
      return this._channels[channel];
    }
  }

  class MockAudioBufferSourceNode {
    constructor(ctx) {
      this.ctx = ctx;
      this.buffer = null;
      this.onended = null;
      this.connectedTo = [];
      this.startedAt = null;
      this.stopCount = 0;
      this.disconnected = false;
    }
    connect(target) {
      this.connectedTo.push(target);
    }
    disconnect() {
      this.disconnected = true;
    }
    start(when = 0, offset = 0) {
      this.startedAt = when;
      this.offset = offset;
    }
    stop() {
      this.stopCount += 1;
    }
    triggerEnded() {
      const cb = this.onended;
      this.onended = null;
      if (cb) cb();
    }
  }

  class MockAudioContext {
    constructor() {
      this.currentTime = 1.0;
      this.state = "running";
      this.destination = { kind: "destination" };
      this.sources = [];
      this.closed = false;
      contexts.push(this);
    }
    createAnalyser() {
      return {
        context: this,
        fftSize: 256,
        frequencyBinCount: 128,
        connect() {},
        getFloatTimeDomainData(arr) {
          arr.fill(envState.analyserSampleValue);
        },
        getByteFrequencyData(arr) {
          arr.fill(0);
        },
      };
    }
    createGain() {
      return {
        gain: { value: 1 },
        connect() {},
      };
    }
    createBuffer(channels, length, sampleRate) {
      return new MockAudioBuffer(channels, length, sampleRate);
    }
    createBufferSource() {
      const src = new MockAudioBufferSourceNode(this);
      this.sources.push(src);
      return src;
    }
    async decodeAudioData() {
      return new MockAudioBuffer(1, 12000, 24000);
    }
    async resume() {
      this.state = "running";
    }
    async close() {
      this.closed = true;
    }
  }

  fakeWindow.AudioContext = MockAudioContext;

  const prevWindow = globalThis.window;
  const prevFetch = globalThis.fetch;
  globalThis.window = fakeWindow;
  globalThis.fetch = async (url) => {
    fetchCalls.push(String(url));
    return {
      ok: true,
      async arrayBuffer() {
        return new ArrayBuffer(16);
      },
    };
  };

  t.after(() => {
    if (prevWindow === undefined) delete globalThis.window;
    else globalThis.window = prevWindow;
    if (prevFetch === undefined) delete globalThis.fetch;
    else globalThis.fetch = prevFetch;
  });

  function advanceTimers(ms) {
    const target = nowMs + ms;
    while (true) {
      let next = null;
      for (const entry of timers.values()) {
        if (entry.runAt <= target && (!next || entry.runAt < next.runAt)) {
          next = entry;
        }
      }
      if (!next) break;
      nowMs = next.runAt;
      if (next.interval !== null) {
        next.runAt += next.interval;
      } else {
        timers.delete(next.id);
      }
      next.fn();
    }
    nowMs = target;
  }

  async function flushMicrotasks() {
    for (let i = 0; i < 6; i++) {
      await Promise.resolve();
    }
  }

  return {
    contexts,
    fetchCalls,
    envState,
    advanceTimers,
    flushMicrotasks,
    get ctx() {
      return contexts[0] || null;
    },
  };
}

function createCallbacks() {
  const events = {
    active: [],
    speaking: [],
    rms: [],
    clock: [],
  };
  const callbacks = {
    onSegmentActive(seg) {
      events.active.push(seg);
    },
    onSpeakingStateChange(speaking, seg) {
      events.speaking.push({ speaking, seg });
    },
    onAudioRmsTick(rms, peak) {
      events.rms.push({ rms, peak });
    },
    onPlaybackClock(clip, position, rms, delivery) {
      events.clock.push({ clip, position, rms, delivery });
    },
  };
  return { callbacks, events };
}

test("speech, music and song open one output and disconnect only their own nodes on dispose", async t => {
  const env = createFakeAudioEnv(t);
  const nodes = new Set();
  const node = () => {
    const n = { connect() {}, disconnect() { nodes.delete(n); } };
    nodes.add(n);
    return n;
  };
  const proto = window.AudioContext.prototype;
  const analyser = proto.createAnalyser;
  proto.createAnalyser = function() { return { ...analyser.call(this), ...node() }; };
  proto.createGain = () => Object.assign(node(), {
    gain: { value: 1, cancelScheduledValues(){}, setValueAtTime(){}, linearRampToValueAtTime(){} },
  });
  proto.createMediaElementSource = node;
  window.Audio = class {
    paused = true;
    currentTime = 0;
    async play() { this.paused = false; }
    pause() { this.paused = true; }
    load() {}
    removeAttribute() {}
  };
  const onError = e => assert.fail(e);
  const voice = new AudioQueuePlayer(createCallbacks().callbacks);
  const bgm = new BgmAudioPlayer({audioUrl:id=>"/"+id, onState(){}, onError});
  const song = new SongPlayer({onClock(){}, onEnd(){}, onState(){}, onError});
  t.after(() => { song.dispose(); bgm.dispose(); voice.dispose(); });
  voice.unlock();
  bgm.setPlaylist([{id:"piano"}]);
  await bgm.play("piano");
  await song.playCue({audio_url:"/song",mode:"full",start_s:0,end_s:40});
  assert.equal(env.contexts.length, 1);
  assert.equal(nodes.size, 7);
  voice.dispose();
  voice.dispose();
  assert.equal(nodes.size, 5);
  assert.equal(env.ctx.closed, false);
  song.dispose();
  assert.equal(nodes.size, 3);
  assert.equal(env.ctx.closed, false);
  bgm.dispose();
  assert.equal(nodes.size, 0);
  assert.equal(env.ctx.closed, true);
  const next = new AudioQueuePlayer(createCallbacks().callbacks);
  next.unlock();
  assert.equal(env.contexts.length, 2);
  next.dispose();
});

test("normal completion stays quiet and a failed Web Audio start is reported once", async t => {
  const env = createFakeAudioEnv(t);
  const errors = [];
  const { callbacks, events } = createCallbacks();
  const player = new AudioQueuePlayer({ ...callbacks, onAudioError: msg => errors.push(msg) });
  await player.playSingleUrl("/preview.wav");
  await env.flushMicrotasks();
  env.ctx.sources[0].triggerEnded();
  await env.flushMicrotasks();
  assert.deepEqual(errors, []);
  const makeSource = env.ctx.createBufferSource.bind(env.ctx);
  env.ctx.createBufferSource = () => Object.assign(makeSource(), {
    start() { throw new Error("device unavailable"); },
  });
  await player.playSingleUrl("/failed.wav");
  await env.flushMicrotasks();
  assert.equal(errors.length, 1);
  assert.doesNotMatch(errors[0], /device/);
  assert.equal(events.speaking.at(-1).speaking, false);
  assert.equal(env.ctx.sources.at(-1).disconnected, true);
  player.dispose();
});

test("leaving voice settings can stop its own preview without interrupting a newer live reply", async t => {
  const env = createFakeAudioEnv(t);
  const {callbacks, events} = createCallbacks();
  const player = new AudioQueuePlayer(callbacks);
  await player.playSingleUrl("/preview.wav");
  await env.flushMicrotasks();
  assert.equal(events.speaking.at(-1).speaking, true);
  player.stopAudition();
  assert.equal(events.speaking.at(-1).speaking, false);
  await player.playSequence([{url:"/a.wav"}, {url:"/b.wav"}]);
  await env.flushMicrotasks();
  const target = {turn_id:21,message_id:"next",swipe_id:"reply"};
  player.beginLivePlayback(target);
  player.enqueue({...target,seg_idx:1,emotion:"calm",pause_after_ms:0,audio_url:"/new.wav"});
  await env.flushMicrotasks();
  player.stopAudition();
  assert.equal(events.speaking.at(-1).seg.message_id, "next");
  assert.equal(player.getPlaybackCutState().turn_id, 21);
  player.dispose();
});

test("abort settles whole-sentence playback and cancels a prefetch while the response body is still loading", async t => {
  const env = createFakeAudioEnv(t);
  const player = new AudioQueuePlayer(createCallbacks().callbacks);
  const target = {turn_id: 18, message_id: "m", swipe_id: "s", emotion: "calm", pause_after_ms: 0};
  const first = { ...target, seg_idx: 1, audio_url: "/1.wav" };
  let ended = 0;
  const play = player.playNext.bind(player);
  player.playNext = () => play().finally(() => ended++);
  player.enqueue(first);
  await env.flushMicrotasks();
  let request;
  globalThis.fetch = async (_, {signal}) => {
    request = signal;
    return {ok:true, arrayBuffer: () => new Promise((_,reject) => signal.addEventListener("abort", () => reject(signal.reason)))};
  };
  player.enqueue({...target, seg_idx: 2, audio_url: "/2.wav"});
  await env.flushMicrotasks();
  env.ctx.sources[0].triggerEnded();
  await env.flushMicrotasks();
  player.abortAll();
  await env.flushMicrotasks();
  assert.equal(request.aborted, true);
  assert.equal(ended, 2);
  player.dispose();
});

test("stopping a source during playback frees its completion and never marks it heard", async t => {
  const env = createFakeAudioEnv(t);
  const player = new AudioQueuePlayer(createCallbacks().callbacks);
  const target = {turn_id: 16, message_id: "m", swipe_id: "s"};
  let heard = false;
  let ended = false;
  player.beginLivePlayback(target, () => {heard=true;});
  const play = player.playNext.bind(player);
  player.playNext = () => play().finally(() => {ended=true;});
  player.enqueue({...target, seg_idx: 1, emotion: "calm", pause_after_ms: 300, audio_url:"/1.wav"});
  await env.flushMicrotasks();
  player.abortAll();
  await env.flushMicrotasks();
  assert.equal(ended, true);
  assert.equal(heard, false);
  assert.equal(env.ctx.sources[0].disconnected, true);
  player.dispose();
});

test("a late fetch cannot release a replacement controller for the same URL, including its 20s timeout", async t => {
  const env = createFakeAudioEnv(t);
  const player = new AudioQueuePlayer(createCallbacks().callbacks);
  const requests = [];
  globalThis.fetch = (_, {signal}) => {
    const response = Promise.withResolvers();
    requests.push({signal, ...response});
    return response.promise;
  };
  const ok = {ok: true, arrayBuffer: async () => new ArrayBuffer(16)};
  await player.playSingleUrl("/repeat.wav");
  await player.playSingleUrl("/repeat.wav");
  assert.equal(requests[0].signal.aborted, true);
  requests[0].resolve(ok);
  await env.flushMicrotasks();
  assert.equal(requests[1].signal.aborted, false);
  player.abortAll();
  assert.equal(requests[1].signal.aborted, true);
  requests[1].resolve(ok);
  await player.playSingleUrl("/repeat.wav");
  env.advanceTimers(19999);
  assert.equal(requests[2].signal.aborted, false);
  env.advanceTimers(1);
  assert.equal(requests[2].signal.aborted, true);
  requests[2].resolve(ok);
  await env.flushMicrotasks();
  assert.equal(env.ctx.sources.length, 0);
  player.dispose();
});

test("duplicate and late PCM chunks cannot play twice, or restart a finished stream", t => {
  const env = createFakeAudioEnv(t);
  const player = new AudioQueuePlayer(createCallbacks().callbacks);
  const chunk = {turn_id: 22, seg_idx: 1, message_id: "m", swipe_id: "s", seq: 0,
    sample_rate: 24000, emotion: "calm", pcm_b64: encodeFloat32Base64(new Float32Array(24))};
  player.enqueueStreamChunk(chunk);
  player.enqueueStreamChunk(chunk);
  assert.equal(env.ctx.sources.length, 1);
  player.finishStreamSegment({...chunk, pause_after_ms: 0, audio_url: "/1.wav"}, false, 1);
  env.ctx.sources[0].triggerEnded();
  player.enqueueStreamChunk(chunk);
  assert.equal(env.ctx.sources.length, 1);
  player.dispose();
});

test("live playback cut uses the audio clock and ignores audition and replay", async t => {
  const env = createFakeAudioEnv(t);
  const player = new AudioQueuePlayer(createCallbacks().callbacks);
  const live = { turn_id: 7, message_id: "message", swipe_id: "swipe" };
  const first = { ...live, seg_idx: 1, emotion: "calm", pause_after_ms: 0, audio_url: "/1.wav" };
  player.beginLivePlayback(live);
  assert.equal(player.getPlaybackCutState().last_completed_seg_idx, 0);
  player.enqueue(first);
  assert.equal(player.getPlaybackCutState().played_ratio, 0);
  await env.flushMicrotasks();
  env.ctx.currentTime = env.ctx.sources[0].startedAt + .25;
  assert.equal(player.getPlaybackCutState().played_ratio, .5);
  env.ctx.sources[0].triggerEnded();
  await env.flushMicrotasks();
  assert.equal(player.getPlaybackCutState().last_completed_seg_idx, 1);
  assert.equal(player.getPlaybackCutState().active_seg_idx, null);
  player.abortAll();
  player.enqueue(first);
  assert.equal(player.getPlaybackCutState(), null);
});

test("soft pause freezes the heard prefix and mouth clock, then resumes the same clip and queue", async t => {
  const env = createFakeAudioEnv(t);
  const {callbacks, events} = createCallbacks();
  const player = new AudioQueuePlayer(callbacks);
  const heard = [];
  const target = {turn_id: 32, message_id: "m", swipe_id: "s"};
  player.beginLivePlayback(target, idx => heard.push(idx));
  for (const seg_idx of [1, 2]) player.enqueue({...target, seg_idx, emotion: "calm",
    pause_after_ms: 0, audio_url: "/" + seg_idx + ".wav"});
  await env.flushMicrotasks();
  const ctx = env.ctx;
  ctx.currentTime = 1.25;
  const staleEnd = ctx.sources[0].onended;
  player.softPause();
  assert.equal(ctx.state, "running");
  assert.equal(ctx.sources[0].stopCount, 1);
  ctx.currentTime = 4.25;
  env.advanceTimers(3000);
  assert.equal(player.getPlaybackCutState().played_ratio, .5);
  assert.equal(events.clock.at(-1).clip, null);
  assert.equal(events.rms.at(-1).rms, 0);
  player.resumeSoftPause();
  player.resumeSoftPause();
  staleEnd();
  await env.flushMicrotasks();
  assert.deepEqual(heard, []);
  assert.equal(ctx.sources.length, 2);
  assert.equal(ctx.sources[1].offset, .25);
  assert.equal(ctx.sources[1].buffer, ctx.sources[0].buffer);
  assert.equal(events.clock.at(-1).position, .25, "the mouth clock resumes immediately");
  ctx.currentTime += .125;
  env.advanceTimers(125);
  assert.equal(events.clock.at(-1).position, .375);
  ctx.sources[1].triggerEnded();
  await env.flushMicrotasks();
  assert.deepEqual(heard, [1]);
  assert.equal(events.active.at(-1).seg_idx, 2);
  assert.deepEqual(env.fetchCalls, ["/1.wav", "/2.wav"]);
  player.dispose();
});

test("a decode completed during confirmation cannot start sound or frame sampling until resumed", async t => {
  const env = createFakeAudioEnv(t);
  const {callbacks, events} = createCallbacks();
  const player = new AudioQueuePlayer(callbacks);
  player.enqueue({turn_id: 51, message_id: "m", swipe_id: "s", seg_idx: 1,
    audio_url: "/1.wav", emotion: "calm", pause_after_ms: 0});
  const hold = player.softPause();
  await env.flushMicrotasks();
  env.ctx.currentTime += 1;
  env.envState.analyserSampleValue = .5;
  env.advanceTimers(1000);
  assert.equal(env.ctx.sources.length, 0);
  assert.deepEqual(events.rms, [{rms: 0, peak: 0}]);
  assert.deepEqual(events.speaking, []);
  player.resumeSoftPause(hold);
  assert.equal(events.speaking.at(-1).speaking, true);
  assert.equal(env.ctx.sources[0].offset, 0);
  env.advanceTimers(32);
  assert.deepEqual(events.rms.slice(1), [{rms: .5, peak: .5}, {rms: .5, peak: .5}]);
  player.dispose();
});

test("stream cut waits for final duration and excludes silence between chunks", t => {
  const env = createFakeAudioEnv(t);
  const player = new AudioQueuePlayer(createCallbacks().callbacks);
  const live = { turn_id: 9, message_id: "m", swipe_id: "s" };
  player.beginLivePlayback(live);
  const chunk = { ...live, seg_idx: 1, sample_rate: 1000, pcm_b64: encodeFloat32Base64(new Float32Array(100)), emotion: "calm" };
  player.enqueueStreamChunk({ ...chunk, seq: 0 });
  env.ctx.currentTime = 3;
  assert.equal(player.getPlaybackCutState().played_ratio, 0);
  player.enqueueStreamChunk({ ...chunk, seq: 1 });
  player.finishStreamSegment({ ...live, seg_idx: 1, emotion: "calm", audio_url: "/1.wav", pause_after_ms: 0 });
  assert.equal(player.getPlaybackCutState().played_ratio, .5);
});

test("soft pause keeps pending PCM and new chunks gapless, and an old resume cannot revive an aborted turn", t => {
  const env = createFakeAudioEnv(t);
  const {callbacks, events} = createCallbacks();
  const player = new AudioQueuePlayer(callbacks);
  const target = {turn_id: 33, message_id: "m", swipe_id: "s"};
  player.beginLivePlayback(target);
  const chunk = {...target, seg_idx: 1, sample_rate: 16000, emotion: "calm",
    pcm_b64: encodeFloat32Base64(new Float32Array(4000))};
  player.enqueueStreamChunk({...chunk, seq: 0});
  player.enqueueStreamChunk({...chunk, seq: 1});
  const ctx = env.ctx;
  ctx.currentTime = ctx.sources[0].startedAt + .125;
  const hold = player.softPause();
  ctx.currentTime += 2;
  player.enqueueStreamChunk({...chunk, seq: 2});
  player.finishStreamSegment({...chunk, audio_url: "/1.wav", pause_after_ms: 0}, false, 3);
  assert.equal(ctx.sources.length, 2);
  assert.ok(Math.abs(player.getPlaybackCutState().played_ratio - 1/6) < 1e-6);
  player.resumeSoftPause(hold);
  const [first, second, third] = ctx.sources.slice(2);
  assert.ok(Math.abs(first.offset - .125) < 1e-6);
  assert.ok(Math.abs(second.startedAt - ctx.currentTime - .125) < 1e-6);
  assert.equal(third.startedAt, second.startedAt + .25);
  env.advanceTimers(125);
  assert.ok(Math.abs(events.clock.at(-1).position - .125) < 1e-6);
  const stale = player.softPause();
  player.abortAll();
  player.enqueueStreamChunk({...chunk, turn_id: 34, seq: 0});
  const fresh = player.softPause();
  player.resumeSoftPause(stale);
  assert.equal(ctx.sources.length, 6);
  player.resumeSoftPause(fresh);
  assert.equal(ctx.sources.length, 7);
  player.dispose();
});

test("a lost last chunk cannot mark the sentence fully heard", t => {
  const env = createFakeAudioEnv(t);
  const player = new AudioQueuePlayer(createCallbacks().callbacks);
  const live = { turn_id: 13, message_id: "m", swipe_id: "s" };
  player.beginLivePlayback(live);
  player.enqueueStreamChunk({ ...live, seg_idx: 1, seq: 0, sample_rate: 1000,
    pcm_b64: encodeFloat32Base64(new Float32Array(100)), emotion: "calm" });
  player.finishStreamSegment({ ...live, seg_idx: 1, emotion: "calm", audio_url: "/1.wav", pause_after_ms: 0 }, false, 2);
  env.ctx.sources[0].triggerEnded();
  assert.equal(player.getPlaybackCutState().last_completed_seg_idx, 0);
});

for (const plan of [[2], [1, 2]]) {
  test("only planned audio counts toward completion for plan " + plan.join(","), async t => {
    const env = createFakeAudioEnv(t);
    const player = new AudioQueuePlayer(createCallbacks().callbacks);
    const target = {turn_id: 92, message_id: "m", swipe_id: "s"};
    const receipts = [];
    player.beginLivePlayback(target, i => receipts.push(i));
    player.enqueue({...target, seg_idx: 2, emotion: "calm", pause_after_ms: 0, audio_url: "/2.wav"});
    await env.flushMicrotasks();
    env.ctx.sources[0].triggerEnded();
    await env.flushMicrotasks();
    player.finishLiveTurn(92, 2, plan);
    assert.deepEqual(receipts, plan.length === 1 ? [2] : []);
    assert.equal(player.getPlaybackCutState() === null, plan.length === 1);
  });
}

test("a completed Web Audio window counts even before onended is dispatched", async t => {
  const env = createFakeAudioEnv(t);
  const player = new AudioQueuePlayer(createCallbacks().callbacks);
  const live = {turn_id: 88, message_id: "m", swipe_id: "s"};
  player.beginLivePlayback(live);
  player.enqueue({...live, seg_idx: 1, emotion: "calm", audio_url: "/1.wav", pause_after_ms: 0});
  await env.flushMicrotasks();
  env.ctx.currentTime = env.ctx.sources[0].startedAt + .51;
  const cut = player.getPlaybackCutState();
  assert.equal(cut.last_completed_seg_idx, 1);
  assert.equal(cut.active_seg_idx, null);
});

test("test_stream_chunks_schedule_gaplessly_in_order", async (t) => {
  const env = createFakeAudioEnv(t);
  const { callbacks, events } = createCallbacks();
  const player = new AudioQueuePlayer(callbacks);

  const sampleRate = 24000;
  // 2400 samples = 0.1s, 4800 samples = 0.2s, 3600 samples = 0.15s
  const chunk0Samples = new Float32Array(2400).fill(0.25);
  const chunk1Samples = new Float32Array(4800).fill(-0.25);
  const chunk2Samples = new Float32Array(3600).fill(0.5);

  player.enqueueStreamChunk({
    turn_id: 1,
    message_id: "m1",
    swipe_id: "sw1",
    seg_idx: 1,
    seq: 0,
    sample_rate: sampleRate,
    pcm_b64: encodeFloat32Base64(chunk0Samples),
    emotion: "happy",
  });
  player.enqueueStreamChunk({
    turn_id: 1,
    message_id: "m1",
    swipe_id: "sw1",
    seg_idx: 1,
    seq: 1,
    sample_rate: sampleRate,
    pcm_b64: encodeFloat32Base64(chunk1Samples),
    emotion: "happy",
  });
  player.enqueueStreamChunk({
    turn_id: 1,
    message_id: "m1",
    swipe_id: "sw1",
    seg_idx: 1,
    seq: 2,
    sample_rate: sampleRate,
    pcm_b64: encodeFloat32Base64(chunk2Samples),
    emotion: "happy",
  });

  assert.ok(env.ctx, "AudioContext should be created");
  assert.equal(env.ctx.sources.length, 3, "Three AudioBufferSourceNodes should be scheduled");

  const [s0, s1, s2] = env.ctx.sources;
  assert.ok(Math.abs(s0.startedAt - 1.12) < 1e-6, `chunk 0 should start at currentTime + 0.12 (1.12), got ${s0.startedAt}`);
  assert.ok(Math.abs(s1.startedAt - (s0.startedAt + 0.1)) < 1e-6, `chunk 1 should start gaplessly at 1.22, got ${s1.startedAt}`);
  assert.ok(Math.abs(s2.startedAt - (s1.startedAt + 0.2)) < 1e-6, `chunk 2 should start gaplessly at 1.42, got ${s2.startedAt}`);

  // Verify decoded float32 PCM copied accurately
  assert.ok(Math.abs(s0.buffer.getChannelData(0)[0] - 0.25) < 1e-6);
  assert.ok(Math.abs(s1.buffer.getChannelData(0)[0] - -0.25) < 1e-6);
  assert.ok(Math.abs(s2.buffer.getChannelData(0)[0] - 0.5) < 1e-6);

  assert.equal(events.speaking.length, 0, "PCM lead time is still silent");
  env.ctx.currentTime = s0.startedAt;
  env.advanceTimers(125);
  const trueSpeakingEvents = events.speaking.filter((e) => e.speaking === true);
  assert.equal(trueSpeakingEvents.length, 1, "onSpeakingStateChange(true) should fire once");
  const streamClockEvents = events.clock.filter((e) => e.clip !== null);
  assert.ok(streamClockEvents.length >= 1, "onPlaybackClock should emit synthetic stream clip URL for 3D stage lip-sync");
  assert.equal(streamClockEvents[0].clip, "/api/audio/stream_1_1.wav");
  assert.equal(streamClockEvents[0].delivery?.emotion, "happy");
});

test("test_segment_2_waits_until_streamed_segment_1_finishes", async (t) => {
  const env = createFakeAudioEnv(t);
  const { callbacks, events } = createCallbacks();
  const player = new AudioQueuePlayer(callbacks);

  const pcm = encodeFloat32Base64(new Float32Array(2400).fill(0.1));
  player.enqueueStreamChunk({
    turn_id: 2,
    message_id: "m2",
    swipe_id: "sw2",
    seg_idx: 1,
    seq: 0,
    sample_rate: 24000,
    pcm_b64: pcm,
    emotion: "warm",
  });

  // Whole-sentence seg_idx=2 arrives while streamed seg_idx=1 is still active
  player.enqueue({
    turn_id: 2,
    message_id: "m2",
    swipe_id: "sw2",
    seg_idx: 2,
    emotion: "warm",
    pause_after_ms: 0,
    audio_url: "/api/audio/seg2.wav",
  });
  await env.flushMicrotasks();

  // Prefetch may have fetched seg2, but seg2 must NOT have started playing yet
  assert.equal(env.ctx.sources.length, 1, "seg 2 must not start while seg 1 stream node is active");
  assert.equal(env.fetchCalls.includes("/api/audio/seg2.wav"), true, "seg 2 should prefetch in background");

  // Stream node ends BEFORE finishStreamSegment arrives -> seg 2 must STILL wait
  env.ctx.sources[0].triggerEnded();
  await env.flushMicrotasks();
  assert.equal(env.ctx.sources.length, 1, "seg 2 must still wait until finishStreamSegment arrives");

  // finishStreamSegment arrives with pause_after_ms = 240
  player.finishStreamSegment({
    turn_id: 2,
    message_id: "m2",
    swipe_id: "sw2",
    seg_idx: 1,
    emotion: "warm",
    pause_after_ms: 240,
    audio_url: "/api/audio/seg1.wav",
  });
  await env.flushMicrotasks();

  // Before pause_after_ms elapses, seg 2 must not start
  env.advanceTimers(200);
  await env.flushMicrotasks();
  assert.equal(env.ctx.sources.length, 1, "seg 2 must wait for pause_after_ms (240ms)");

  // After remaining 40ms elapses, seg 2 starts playing
  env.advanceTimers(40);
  await env.flushMicrotasks();
  assert.equal(env.ctx.sources.length, 2, "seg 2 should start after seg 1 finishes + pause_after_ms");
  assert.equal(events.active.at(-1)?.seg_idx, 2);
});

test("test_abort_all_stops_active_stream_nodes_and_drops_stale_chunks", async (t) => {
  const env = createFakeAudioEnv(t);
  const { callbacks, events } = createCallbacks();
  const player = new AudioQueuePlayer(callbacks);

  const pcm = encodeFloat32Base64(new Float32Array(2400).fill(0.2));
  player.enqueueStreamChunk({
    turn_id: 7,
    message_id: "m7",
    swipe_id: "sw7",
    seg_idx: 1,
    seq: 0,
    sample_rate: 24000,
    pcm_b64: pcm,
    emotion: "neutral",
  });
  player.enqueueStreamChunk({
    turn_id: 7,
    message_id: "m7",
    swipe_id: "sw7",
    seg_idx: 1,
    seq: 1,
    sample_rate: 24000,
    pcm_b64: pcm,
    emotion: "neutral",
  });
  assert.equal(env.ctx.sources.length, 2);

  player.abortAll();

  assert.equal(env.ctx.sources[0].stopCount, 1, "stream node 0 stop() must be called on abortAll");
  assert.equal(env.ctx.sources[1].stopCount, 1, "stream node 1 stop() must be called on abortAll");
  assert.equal(env.ctx.sources[0].disconnected, true);
  assert.equal(env.ctx.sources[1].disconnected, true);
  assert.equal(events.speaking.at(-1)?.speaking, false, "onSpeakingStateChange(false) must fire on abortAll");

  // Late chunk for aborted turn_id=7 must be ignored
  const speakingCountAfterAbort = events.speaking.length;
  player.enqueueStreamChunk({
    turn_id: 7,
    message_id: "m7",
    swipe_id: "sw7",
    seg_idx: 1,
    seq: 2,
    sample_rate: 24000,
    pcm_b64: pcm,
    emotion: "neutral",
  });
  assert.equal(env.ctx.sources.length, 2, "stale chunk for aborted turn_id must not create a new source node");
  assert.equal(events.speaking.length, speakingCountAfterAbort, "stale chunk must not emit speaking state change");
});

test("test_empty_stream_chunk_ignored_safely", async (t) => {
  const env = createFakeAudioEnv(t);
  const { callbacks, events } = createCallbacks();
  const player = new AudioQueuePlayer(callbacks);

  assert.doesNotThrow(() => {
    player.enqueueStreamChunk({
      turn_id: 9,
      message_id: "m9",
      swipe_id: "sw9",
      seg_idx: 1,
      seq: 0,
      sample_rate: 24000,
      pcm_b64: "",
      emotion: "neutral",
    });
  });

  assert.equal(env.ctx?.sources.length ?? 0, 0, "empty pcm_b64 must not create any AudioBufferSourceNode");
  assert.equal(events.speaking.length, 0, "empty pcm_b64 must not trigger speaking state");
});

test("test_finish_before_last_node_ends_waits_then_goes_idle_when_queue_empty", async (t) => {
  const env = createFakeAudioEnv(t);
  const { callbacks, events } = createCallbacks();
  const player = new AudioQueuePlayer(callbacks);

  const pcm = encodeFloat32Base64(new Float32Array(2400).fill(0.15));
  player.enqueueStreamChunk({
    turn_id: 11,
    message_id: "m11",
    swipe_id: "sw11",
    seg_idx: 1,
    seq: 0,
    sample_rate: 24000,
    pcm_b64: pcm,
    emotion: "warm",
  });
  player.enqueueStreamChunk({
    turn_id: 11,
    message_id: "m11",
    swipe_id: "sw11",
    seg_idx: 1,
    seq: 1,
    sample_rate: 24000,
    pcm_b64: pcm,
    emotion: "warm",
  });

  // finishStreamSegment arrives while both nodes are still active
  player.finishStreamSegment({
    turn_id: 11,
    message_id: "m11",
    swipe_id: "sw11",
    seg_idx: 1,
    emotion: "warm",
    pause_after_ms: 200,
    audio_url: "/api/audio/seg11.wav",
  });
  await env.flushMicrotasks();
  env.ctx.currentTime = env.ctx.sources.at(-1).startedAt;
  env.advanceTimers(125);
  assert.equal(events.speaking.at(-1)?.speaking, true, "must remain speaking while stream nodes are active");

  // First node finishes -> still speaking because second node is active
  env.ctx.sources[0].triggerEnded();
  await env.flushMicrotasks();
  assert.equal(events.speaking.at(-1)?.speaking, true, "must remain speaking until last stream node ends");

  // Last node finishes -> queue is empty so player goes idle immediately
  env.ctx.sources[1].triggerEnded();
  await env.flushMicrotasks();
  assert.equal(events.speaking.at(-1)?.speaking, false, "must transition to idle when last node ends and queue is empty");
  assert.equal(events.active.at(-1), null);
});

test("test_replay_abort_does_not_poison_future_stream_turn_id", async (t) => {
  const env = createFakeAudioEnv(t);
  const { callbacks, events } = createCallbacks();
  const player = new AudioQueuePlayer(callbacks);

  // Simulate frontend message replay using turn_id=1 (collides with backend TurnEpochGuard._turn_seq=1)
  player.enqueue({
    turn_id: 1,
    message_id: "m_replay",
    swipe_id: "sw_replay",
    seg_idx: 1,
    emotion: "warm",
    pause_after_ms: 0,
    audio_url: "/api/audio/replay.wav",
  });
  await env.flushMicrotasks();
  assert.equal(env.ctx.sources.length, 1, "replay should start playing");

  // Replay finishes, then abortAll() is called (e.g. before a new turn or stop)
  env.ctx.sources[0].triggerEnded();
  await env.flushMicrotasks();
  player.abortAll();

  // Also verify aborting MID-replay does not blacklist non-stream turn_id=1
  player.enqueue({
    turn_id: 1,
    message_id: "m_replay2",
    swipe_id: "sw_replay2",
    seg_idx: 1,
    emotion: "warm",
    pause_after_ms: 0,
    audio_url: "/api/audio/replay2.wav",
  });
  await env.flushMicrotasks();
  assert.equal(env.ctx.sources.length, 2);
  player.abortAll();

  // Now backend streams turn_id=1, seg_idx=1 -> MUST play normally
  const pcm = encodeFloat32Base64(new Float32Array(2400).fill(0.2));
  player.enqueueStreamChunk({
    turn_id: 1,
    message_id: "m_live",
    swipe_id: "sw_live",
    seg_idx: 1,
    seq: 0,
    sample_rate: 24000,
    pcm_b64: pcm,
    emotion: "happy",
  });

  assert.equal(env.ctx.sources.length, 3, "backend stream with turn_id=1 must not be poisoned by prior non-stream replay abort");
  env.ctx.currentTime = env.ctx.sources.at(-1).startedAt;
  env.advanceTimers(125);
  assert.equal(events.speaking.at(-1)?.speaking, true);
  assert.equal(events.active.at(-1)?.message_id, "m_live");
});

test("test_stream_start_preempts_active_whole_sentence_playback_cleanly", async (t) => {
  const env = createFakeAudioEnv(t);
  const { callbacks, events } = createCallbacks();
  const player = new AudioQueuePlayer(callbacks);

  // Start whole-sentence playback
  player.enqueue({
    turn_id: 5,
    message_id: "m_whole",
    swipe_id: "sw_whole",
    seg_idx: 1,
    emotion: "neutral",
    pause_after_ms: 0,
    audio_url: "/api/audio/whole.wav",
  });
  await env.flushMicrotasks();
  assert.equal(env.ctx.sources.length, 1);
  const wholeSource = env.ctx.sources[0];

  const speakingBeforeStream = events.speaking.length;
  const pcm = encodeFloat32Base64(new Float32Array(2400).fill(0.3));
  player.enqueueStreamChunk({
    turn_id: 6,
    message_id: "m_stream",
    swipe_id: "sw_stream",
    seg_idx: 1,
    seq: 0,
    sample_rate: 24000,
    pcm_b64: pcm,
    emotion: "happy",
  });
  await env.flushMicrotasks();

  assert.equal(wholeSource.stopCount, 1, "active whole-sentence source must be stopped when stream starts");
  assert.equal(wholeSource.disconnected, true, "active whole-sentence source must be disconnected");
  assert.equal(env.ctx.sources.length, 2, "stream chunk source must be scheduled");
  assert.ok(Math.abs(env.ctx.sources[1].startedAt - 1.12) < 1e-6);

  env.ctx.currentTime = env.ctx.sources.at(-1).startedAt;
  env.advanceTimers(125);
  // Ensure no premature speaking=false was emitted after stream took over
  const speakingAfterStream = events.speaking.slice(speakingBeforeStream);
  assert.equal(
    speakingAfterStream.some((e) => e.speaking === false),
    false,
    "preempting whole-sentence playback with a stream must not prematurely fire onSpeakingStateChange(false)",
  );
  assert.equal(events.speaking.at(-1)?.speaking, true);
  assert.equal(events.active.at(-1)?.turn_id, 6);
});

test("test_stream_playback_clock_emits_synthetic_clip_and_stops_on_finish_and_abort", async (t) => {
  const env = createFakeAudioEnv(t);
  const { callbacks, events } = createCallbacks();
  const player = new AudioQueuePlayer(callbacks);

  env.envState.analyserSampleValue = 0.25;
  const pcm = encodeFloat32Base64(new Float32Array(2400).fill(0.25));
  player.enqueueStreamChunk({
    turn_id: 3,
    message_id: "m3",
    swipe_id: "sw3",
    seg_idx: 1,
    seq: 0,
    sample_rate: 24000,
    pcm_b64: pcm,
    emotion: "happy",
    intent: "greet",
  });

  assert.equal(events.clock.length, 1, "initial clock tick should emit immediately on first stream chunk");
  assert.equal(events.clock[0].clip, "/api/audio/stream_3_1.wav");
  assert.equal(events.clock[0].delivery?.emotion, "happy");
  assert.equal(events.clock[0].delivery?.intent, "greet");
  assert.ok(Math.abs(events.clock[0].rms - 0.25) < 1e-6);

  // Advance audio time past startAt (1.12) and fire interval tick
  env.ctx.currentTime = 1.245;
  env.advanceTimers(125);
  assert.equal(events.clock.length, 2);
  assert.equal(events.clock[1].clip, "/api/audio/stream_3_1.wav");
  assert.ok(Math.abs(events.clock[1].position - 0.125) < 1e-6);

  // Finish stream -> must emit null stop and halt interval timer
  player.finishStreamSegment({
    turn_id: 3,
    message_id: "m3",
    swipe_id: "sw3",
    seg_idx: 1,
    emotion: "happy",
    intent: "greet",
    pause_after_ms: 0,
    audio_url: "/api/audio/seg3.wav",
  });
  env.ctx.sources[0].triggerEnded();
  await env.flushMicrotasks();

  assert.equal(events.clock.at(-1)?.clip, null, "stream finish must emit onPlaybackClock(null, 0, 0)");
  const clockCountAfterFinish = events.clock.length;
  env.advanceTimers(250);
  assert.equal(events.clock.length, clockCountAfterFinish, "clock interval must stop after stream finishes");

  // Second stream aborted mid-flight -> must also emit null stop and halt timer
  player.enqueueStreamChunk({
    turn_id: 4,
    message_id: "m4",
    swipe_id: "sw4",
    seg_idx: 1,
    seq: 0,
    sample_rate: 24000,
    pcm_b64: pcm,
    emotion: "warm",
  });
  assert.equal(events.clock.at(-1)?.clip, "/api/audio/stream_4_1.wav");

  player.abortAll();
  assert.equal(events.clock.at(-1)?.clip, null, "abortAll must emit onPlaybackClock(null, 0, 0)");
  const clockCountAfterAbort = events.clock.length;
  env.advanceTimers(250);
  assert.equal(events.clock.length, clockCountAfterAbort, "clock interval must stop after abortAll");
});

test("test_stream_chunk_underrun_recovery_schedules_monotonically", async (t) => {
  const env = createFakeAudioEnv(t);
  const { callbacks } = createCallbacks();
  const player = new AudioQueuePlayer(callbacks);

  const pcm = encodeFloat32Base64(new Float32Array(2400).fill(0.2)); // 0.1s at 24kHz
  player.enqueueStreamChunk({
    turn_id: 12,
    message_id: "m12",
    swipe_id: "sw12",
    seg_idx: 1,
    seq: 0,
    sample_rate: 24000,
    pcm_b64: pcm,
    emotion: "neutral",
  });
  assert.ok(Math.abs(env.ctx.sources[0].startedAt - 1.12) < 1e-6);

  // Advance ctx.currentTime past chunk 0 end (1.22) to simulate an underrun
  env.ctx.currentTime = 1.5;
  player.enqueueStreamChunk({
    turn_id: 12,
    message_id: "m12",
    swipe_id: "sw12",
    seg_idx: 1,
    seq: 1,
    sample_rate: 24000,
    pcm_b64: pcm,
    emotion: "neutral",
  });
  assert.ok(
    Math.abs(env.ctx.sources[1].startedAt - 1.515) < 1e-6,
    `underrun chunk seq=1 must recover to currentTime + 0.015 (1.515), got ${env.ctx.sources[1].startedAt}`,
  );

  // Subsequent chunk seq=2 should chain gaplessly from 1.515 + 0.1 = 1.615
  player.enqueueStreamChunk({
    turn_id: 12,
    message_id: "m12",
    swipe_id: "sw12",
    seg_idx: 1,
    seq: 2,
    sample_rate: 24000,
    pcm_b64: pcm,
    emotion: "neutral",
  });
  assert.ok(
    Math.abs(env.ctx.sources[2].startedAt - 1.615) < 1e-6,
    `chunk seq=2 after underrun must chain monotonically at 1.615, got ${env.ctx.sources[2].startedAt}`,
  );
});

test("test_fail_stream_segment_unblocks_queued_seg2_and_recovers_idle_on_empty_queue", async (t) => {
  const env = createFakeAudioEnv(t);
  const { callbacks, events } = createCallbacks();
  const player = new AudioQueuePlayer(callbacks);

  const pcm = encodeFloat32Base64(new Float32Array(2400).fill(0.2));

  // Case 1: mid-stream failure with queued seg_idx=2 -> seg_idx=2 must play once chunk 0 ends
  player.enqueueStreamChunk({
    turn_id: 20,
    message_id: "m20",
    swipe_id: "sw20",
    seg_idx: 1,
    seq: 0,
    sample_rate: 24000,
    pcm_b64: pcm,
    emotion: "warm",
  });
  player.enqueue({
    turn_id: 20,
    message_id: "m20",
    swipe_id: "sw20",
    seg_idx: 2,
    emotion: "warm",
    pause_after_ms: 0,
    audio_url: "/api/audio/seg20_2.wav",
  });
  await env.flushMicrotasks();
  assert.equal(env.ctx.sources.length, 1);

  // Unrelated failStreamSegment must be a no-op
  player.failStreamSegment(999, 1);
  assert.equal(env.ctx.sources.length, 1);

  // Mid-stream error arrives for active turn 20 seg 1 while chunk 0 is still playing
  player.failStreamSegment(20, 1);
  await env.flushMicrotasks();
  assert.equal(env.ctx.sources.length, 1, "seg 2 should still wait for chunk 0 to finish playing");

  // Chunk 0 finishes -> stream playback clock stops, seg 2 immediately starts (pause_after_ms = 0)
  env.ctx.sources[0].triggerEnded();
  await env.flushMicrotasks();
  assert.equal(env.ctx.sources.length, 2, "queued seg 2 must play after mid-stream failure finishes chunk 0");
  assert.equal(events.active.at(-1)?.seg_idx, 2);

  // Finish seg 2 to return to idle
  env.ctx.sources[1].triggerEnded();
  await env.flushMicrotasks();
  assert.equal(events.speaking.at(-1)?.speaking, false);

  // Case 2: mid-stream failure with empty queue -> stops playback clock and returns cleanly to idle
  player.enqueueStreamChunk({
    turn_id: 21,
    message_id: "m21",
    swipe_id: "sw21",
    seg_idx: 1,
    seq: 0,
    sample_rate: 24000,
    pcm_b64: pcm,
    emotion: "neutral",
  });
  assert.equal(events.clock.at(-1)?.clip, "/api/audio/stream_21_1.wav");

  env.ctx.currentTime = env.ctx.sources.at(-1).startedAt;
  env.advanceTimers(125);
  // Chunk 0 already ended before tts_error arrived
  env.ctx.sources[2].triggerEnded();
  await env.flushMicrotasks();
  assert.equal(events.speaking.at(-1)?.speaking, true, "still waiting before failStreamSegment");

  player.failStreamSegment(21, 1);
  await env.flushMicrotasks();
  assert.equal(events.clock.at(-1)?.clip, null, "failStreamSegment must stop playback clock");
  assert.equal(events.speaking.at(-1)?.speaking, false, "failStreamSegment with empty queue must return to idle");
  assert.equal(events.active.at(-1), null);

  const clockCountAfterIdle = events.clock.length;
  env.advanceTimers(250);
  assert.equal(events.clock.length, clockCountAfterIdle, "playback clock interval must not leak after failStreamSegment");
});

test("a failed PCM start detaches its clip and cannot strand the next segment", async t => {
  const env = createFakeAudioEnv(t);
  const {callbacks, events} = createCallbacks();
  const errors = [];
  const player = new AudioQueuePlayer({...callbacks, onAudioError: error => errors.push(error)});
  player.unlock();
  const makeSource = env.ctx.createBufferSource.bind(env.ctx);
  const failStart = () => Object.assign(makeSource(), {
    start() { throw new Error("device unavailable"); },
  });
  env.ctx.createBufferSource = failStart;
  const chunk = {turn_id:71, message_id:"m", swipe_id:"s", seg_idx:1, seq:0,
    emotion:"calm", sample_rate:16000, pcm_b64:encodeFloat32Base64(new Float32Array(1600))};
  player.enqueueStreamChunk(chunk);
  assert.equal(errors.length, 1);
  assert.equal(env.ctx.sources[0].disconnected, true);
  assert.equal(env.ctx.sources[0].onended, null);
  assert.equal(player.timeline.pending, false);
  assert.equal(events.speaking.some(event => event.speaking), false);
  env.ctx.createBufferSource = makeSource;
  player.enqueueStreamChunk({...chunk, seg_idx:2});
  player.enqueue({...chunk, seg_idx:3, audio_url:"/3.wav", pause_after_ms:0});
  env.ctx.createBufferSource = failStart;
  player.enqueueStreamChunk({...chunk, seg_idx:2, seq:1});
  assert.equal(errors.length, 2);
  assert.equal(env.ctx.sources[2].disconnected, true);
  assert.equal(player.timeline.pending, true, "the earlier valid clip is still queued");
  env.ctx.createBufferSource = makeSource;
  player.finishStreamSegment({...chunk, seg_idx:2, audio_url:"/2.wav", pause_after_ms:0});
  env.ctx.sources[1].triggerEnded();
  await env.flushMicrotasks();
  assert.equal(events.active.at(-1).seg_idx, 3);
  player.dispose();
});

test("fetch and decode stay pending until a whole sentence starts", async t => {
  const env = createFakeAudioEnv(t);
  const {callbacks, events} = createCallbacks();
  const player = new AudioQueuePlayer(callbacks);
  const decoded = Promise.withResolvers();
  player.unlock();
  env.ctx.decodeAudioData = () => decoded.promise;
  player.enqueue({turn_id:72, message_id:"m", swipe_id:"s", seg_idx:1,
    emotion:"calm", audio_url:"/1.wav", pause_after_ms:0});
  assert.deepEqual(events.speaking, []);
  await env.flushMicrotasks();
  assert.equal(player.pendingSpeech, true);
  assert.deepEqual(events.active, []);
  assert.deepEqual(events.speaking, []);
  decoded.resolve(env.ctx.createBuffer(1, 1600, 16000));
  await env.flushMicrotasks();
  assert.equal(env.ctx.sources[0].startedAt, env.ctx.currentTime);
  assert.equal(events.speaking.at(-1).speaking, true);
  assert.equal(player.pendingSpeech, false);
  player.dispose();
});
