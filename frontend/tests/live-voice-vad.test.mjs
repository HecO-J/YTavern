import assert from "node:assert/strict";
import test from "node:test";
import { LocalUtterance, measureSpeech, ProactiveClock } from "../src/utils/localVad.ts";

// Feed the same frame-end timestamps and 20 ms PCM blocks as the mic worklet.
function capture(levels, {speaking = false, settings = {}, frequency = 200, frameMs = 20, pure = false} = {}) {
  const utterance = new LocalUtterance();
  const events = [];
  const blocks = [...Array(400 / frameMs).fill(0), ...levels, ...Array(1000 / frameMs).fill(0)];
  for (const [i, rms] of blocks.entries()) {
    const pcm = Float32Array.from({length: 16 * frameMs}, (_, j) => {
      const phase = 2 * Math.PI * frequency * (i * 16 * frameMs + j) / 16000;
      // Give synthetic voiced input a second harmonic while preserving RMS.
      return Math.SQRT2 * rms * (pure ? Math.sin(phase) :
        (Math.sin(phase) + .2 * Math.sin(phase * 2)) / Math.sqrt(1.04));
    });
    const measured = measureSpeech(pcm, 16000);
    const time = (i + 1) * frameMs;
    const result = utterance.feed(pcm, measured.rms, measured.speechProb, time, speaking, settings);
    if (result.event !== "idle") events.push([result.event, time]);
  }
  return events;
}

test("unmodulated device tones cannot interrupt speech, voiced harmonics still can", () => {
  for (const frequency of [110, 200, 440, 877, 2100]) {
    for (const barge_in_mode of ["speaker_safe", "headset"]) {
      const opts = {frequency, speaking:true, settings:{barge_in_mode}};
      const levels = Array(30).fill(.08 / Math.SQRT2);
      assert.deepEqual(capture(levels, {...opts, pure:true}), []);
      assert.equal(capture(levels, opts)[0][0], "barge_in");
    }
  }
});

test("four voiced 20 ms blocks are a full 80 ms short answer including the first block", () => {
  assert.deepEqual(capture([.046, .042, .039, .027]), [["speech_start", 480], ["speech_end", 1380]]);
  assert.deepEqual(capture(Array(7).fill(.04), {frameMs: 10}), []);
  assert.deepEqual(capture(Array(8).fill(.04), {frameMs: 10}), [["speech_start", 480], ["speech_end", 1380]]);
});

test("a soft voiced ending can complete a short answer, without lowering the onset or silence gates", () => {
  assert.deepEqual(capture([.023, .021, .020, .013, ...Array(30).fill(.013)]),
    [["speech_start", 480], ["speech_end", 1380]]);
  assert.deepEqual(capture(Array(15).fill(.013)), []);
  assert.deepEqual(capture([.024, .018, .013, .012]), []);
  assert.deepEqual(capture([.08, .08, .08, 0, .08, .08]), []);
  assert.deepEqual(capture([.08, .08, .08, .008]), []);
  assert.deepEqual(capture(Array(10).fill(.08), {frequency: 5000}), []);
});

test("a single click stays silent and pauses separate two short answers only after 900 ms", () => {
  const click = new Float32Array(320);
  click[120] = 1;
  assert.equal(measureSpeech(click, 16000).speechProb, 0);
  const word = [.045, .028, .021, .018];
  assert.deepEqual(capture([...word, ...Array(44).fill(0), ...word]),
    [["speech_start", 480], ["speech_end", 2340]]);
  assert.deepEqual(capture([...word, ...Array(45).fill(0), ...word]),
    [["speech_start", 480], ["speech_end", 1380], ["speech_start", 1460], ["speech_end", 2360]]);
});

test("short answer handling never shortens speaker, headset or disabled interruption protection", () => {
  const levels = Array(4).fill(.08);
  assert.deepEqual(capture(levels, {speaking:true}), []);
  assert.deepEqual(capture(levels, {speaking:true, settings:{barge_in_mode:"headset"}}), []);
  assert.deepEqual(capture([...levels,.013], {speaking:true, settings:{barge_in_mode:"headset"}}), []);
  assert.deepEqual(capture([...levels,.08], {speaking:true, settings:{barge_in_mode:"headset"}}),
    [["barge_in", 500], ["speech_end", 1400]]);
  assert.deepEqual(capture(Array(50).fill(.08), {speaking:true, settings:{barge_in_enabled:false}}), []);
});

test("an utterance includes audio before confirmed speech and ends after the silence interval", () => {
  const utterance = new LocalUtterance();
  let startedAt, recording;
  for (let t = 0; t <= 1700; t += 20) {
    const talking = t >= 400 && t <= 800;
    const result = utterance.feed(new Float32Array([t]), talking ? .1 : 0, talking ? 1 : 0, t, false, {});
    if (result.event === "speech_start") startedAt = t;
    if (result.frames) {
      assert.equal(t, 1700);
      recording = result.frames;
    }
  }
  assert.ok(startedAt > 400);
  assert.ok(recording[0][0] <= 120 && recording.some(frame => frame[0] === 400));
});

test("speaker protection ignores a short spike then keeps the opening words of an interruption", () => {
  const utterance = new LocalUtterance();
  const interruptions = [];
  let recording;
  for (let t = 0; t <= 2300; t += 20) {
    const talking = t <= 140 || (t >= 800 && t <= 1400);
    const result = utterance.feed(new Float32Array([t]), talking ? .1 : 0, talking ? 1 : 0, t, true, {});
    if (result.event === "barge_in") interruptions.push(t);
    if (result.frames) recording = result.frames;
  }
  assert.deepEqual(interruptions, [1160]);
  assert.ok(recording.some(frame => frame[0] === 800));
});

test("idle prompts wait while typing and stop after two unanswered messages until a user replies", () => {
  const clock = new ProactiveClock();
  let unanswered = 0;
  const check = (now, blocked = false, lastUser = 0) => clock.due(now, lastUser, 1000, 2, unanswered, blocked);
  assert.equal(check(0), false);
  assert.equal(check(1000, true), false);
  assert.equal(check(1500), false);
  assert.equal(check(2500), true);
  unanswered++;
  assert.equal(check(2600), false);
  assert.equal(check(3500), true);
  unanswered++;
  assert.equal(check(4500), false);
  unanswered = 0;
  assert.equal(check(5000, false, 5000), false);
  assert.equal(check(6000, false, 5000), true);
});

test("failed or skipped prompts cool down and can be retried when no assistant message was saved", () => {
  const clock = new ProactiveClock();
  const due = t => clock.due(t, 0, 1000, 2, 0, false);
  assert.equal(due(0), false);
  assert.equal(due(1000), true);
  assert.equal(due(1999), false);
  assert.equal(due(2000), true);
  assert.equal(due(3000), true);
});
