import assert from "node:assert/strict";
import test from "node:test";
import { BgmAudioPlayer } from "../src/services/bgmPlayer.ts";

const playlist = ["a", "b", "c"].map(id => ({id, title: id, mood_tag: ""}));

function setup(t) {
  t.mock.timers.enable({apis: ["setTimeout", "Date"], now: 1000});
  const states = [];
  const errors = [];
  const gains = [];
  const audio = {
    currentTime: 0, paused: true, plays: 0, src: "",
    async play() {
      this.plays++;
      if (this.blocked) throw new DOMException("Requires interaction", "NotAllowedError");
      this.paused = false;
    },
    pause() { this.paused = true; },
    load() {},
    removeAttribute() { this.src = ""; },
  };
  class Gain {
    value = 1;
    ramps = [];
    cancelAndHoldAtTime() {}
    linearRampToValueAtTime(value, endTime) { this.ramps.push([value, endTime]); }
  }
  class AudioContext {
    destination = {};
    state = "running";
    get currentTime() { return Date.now() / 1000; }
    createMediaElementSource() { return {connect() {}}; }
    createGain() {
      const gain = new Gain();
      gains.push(gain);
      return {gain, connect() {}};
    }
    async resume() { this.state = "running"; }
    async close() { this.state = "closed"; }
  }
  const previous = globalThis.window;
  globalThis.window = {AudioContext, Audio: class {constructor() {return audio;}}};
  const player = new BgmAudioPlayer({
    audioUrl: id => "/music/" + id,
    onState: state => states.push(state),
    onError: message => errors.push(message),
  });
  player.setPlaylist(playlist);
  t.after(() => {
    player.dispose();
    if (previous === undefined) delete globalThis.window;
    else globalThis.window = previous;
  });
  return {player, states, gains, audio, errors};
}

test("speech ducks music over 250 ms and only releases after 400 ms of continuous silence", async t => {
  const {player, gains} = setup(t);
  await player.play();
  player.setDucking(true);
  const duck = gains.find(g => g.ramps.some(([value]) => value === 0.25));
  assert.deepEqual(duck.ramps.at(-1), [0.25, 1.25]);
  player.setDucking(false);
  t.mock.timers.tick(200);
  player.setDucking(true);
  t.mock.timers.tick(400);
  assert.equal(duck.ramps.some(([value]) => value === 1), false);
  player.setDucking(false);
  t.mock.timers.tick(399);
  assert.equal(duck.ramps.some(([value]) => value === 1), false);
  t.mock.timers.tick(1);
  assert.deepEqual(duck.ramps.at(-1), [1, 2.6]);
});

test("tray and singing share a fade-out and resume only when both clear", async t => {
  const {player, states, audio, gains} = setup(t);
  await player.play();
  audio.currentTime = 8;
  player.setExternalPause("singing", true);
  player.setExternalPause("tray", true);
  assert.ok(gains.some(g => g.ramps.some(([target, end]) => target === 0 && end > 1)));
  t.mock.timers.tick(300);
  assert.equal(audio.paused, true);
  assert.deepEqual(states.at(-1), {trackId: "a", wantsPlayback: true, playing: false});
  player.setExternalPause("tray", false);
  assert.equal(audio.paused, true);
  player.setExternalPause("singing", false);
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(states.at(-1).playing, true);
  assert.equal(audio.currentTime, 8);
  player.setExternalPause("tray", true);
  player.pause();
  player.setExternalPause("tray", false);
  assert.equal(audio.paused, true);
  assert.equal(states.at(-1).wantsPlayback, false);
});

test("autoplay refusal keeps the request for the next gesture without throwing", async t => {
  const {player, states, audio, errors} = setup(t);
  audio.blocked = true;
  await player.play("b");
  assert.deepEqual(states.at(-1), {trackId: "b", wantsPlayback: true, playing: false});
  assert.deepEqual(errors, []);
  audio.blocked = false;
  await player.unlock();
  assert.deepEqual(states.at(-1), {trackId: "b", wantsPlayback: true, playing: true});
});

test("removing the active track stops its stream and selects a valid replacement", async t => {
  const {player, states, audio} = setup(t);
  await player.play("b");
  player.setPlaylist(playlist.filter(track => track.id !== "b"));
  assert.equal(audio.paused, true);
  assert.equal(audio.src, "");
  assert.equal(states.at(-1).trackId, "c");
  assert.equal(states.at(-1).wantsPlayback, false);
  player.setPlaylist([]);
  await player.next();
  assert.equal(states.at(-1).trackId, "");
});

test("list wraps in both directions, single repeats and natural endings follow loop mode", async t => {
  const {player, states, audio} = setup(t);
  player.select("c");
  await player.next();
  assert.deepEqual(states.at(-1), {trackId: "a", wantsPlayback: false, playing: false});
  await player.prev();
  assert.equal(states.at(-1).trackId, "c");
  await player.play();
  audio.onended();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(states.at(-1).trackId, "a");
  player.setLoopMode("single");
  audio.currentTime = 8;
  audio.onended();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(audio.currentTime, 0);
  assert.equal(audio.src, "/music/a");
  await player.next();
  await player.prev();
  assert.equal(states.at(-1).trackId, "a");
  assert.equal(states.at(-1).playing, true);
});

test("stale play completions cannot restore playback after a manual pause", async t => {
  const {player, states, audio} = setup(t);
  let finish;
  audio.play = () => new Promise(resolve => { finish = resolve; });
  const pending = player.play();
  player.pause();
  finish();
  await pending;
  assert.deepEqual(states.at(-1), {trackId: "a", wantsPlayback: false, playing: false});
});
