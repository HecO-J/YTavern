import assert from "node:assert/strict";
import test from "node:test";
import { fileURLToPath } from "node:url";
import { build } from "esbuild";
import { openApp } from "./support/browser.mjs";

const root = fileURLToPath(new URL("../", import.meta.url));
const harness = async () => (await build({
  stdin: {resolveDir: root, contents: `
    import {h, render} from "preact";
    import {useVisionCompanion} from "./src/hooks/useVisionCompanion";
    const el = document.createElement("div");
    document.body.append(el);
    const settings = {screen_target: "window-11-22", on_demand_capture: true,
      timed_screen_watch: true, timed_camera_watch:true, watch_interval_s:15,
      watch_cooldown_s:60, watch_diff_threshold:.12, camera_diff_threshold:.22};
    window.observations = []; window.captureErrors = [];
    function Harness({scope}) {
      window.sensor = useVisionCompanion({settings,scope,canWatch:()=>true,
        onWatch:async frames=>window.observations.push(frames.map(f=>f.source)),
        onError:e=>window.captureErrors.push(e)});
      return null;
    }
    window.bindScope = scope=>render(h(Harness,{scope}),el);
    window.bindScope("a");
  `}, bundle: true, format: "iife", write: false,
})).outputFiles[0].text;

test("capture requires fresh permission and stopping discards an in-flight screen response", async t => {
  let screenReads = 0;
  let unblock;
  let markStarted;
  const started = new Promise(resolve => { markStarted = resolve; });
  const page = await openApp(t, {api: async (url, req) => {
    if (url.pathname !== "/api/vision/frame") return;
    screenReads++;
    assert.equal(req.postDataJSON().target, "window-11-22");
    assert.equal(req.headers()["x-tavern-vision"], "1");
    await new Promise(resolve => { unblock = resolve; markStarted(); });
    return {json: {source:"screen", mime:"image/jpeg", b64_jpeg:"test",width:48,height:24}};
  }});
  await page.addScriptTag({content: await harness()});
  assert.equal((await page.evaluate(() => sensor.captureActiveFrames())).visionFrames.length, 0);
  assert.equal(screenReads, 0);
  await page.evaluate(() => {sensor.setScreenEnabled(true); window.pending = sensor.captureActiveFrames();});
  await started;
  assert.equal(screenReads, 1);
  await page.evaluate(() => sensor.stopVision());
  unblock();
  assert.equal((await page.evaluate(() => pending)).visionFrames.length, 0);
  assert.equal(await page.evaluate(() => sensor.screenActive), false);
});

test("a camera permission result arriving after a scope change immediately releases the device", async t => {
  const page = await openApp(t);
  await page.addScriptTag({content: await harness()});
  await page.evaluate(() => {
    window.stream = document.createElement("canvas").captureStream(1);
    Object.defineProperty(navigator.mediaDevices, "getUserMedia", {value: () => new Promise(resolve => {
      window.allow = () => resolve(stream);
    })});
    window.requesting = sensor.setCameraEnabled(true);
    bindScope("b");
  });
  await page.evaluate(() => { allow(); return requesting; });
  assert.deepEqual(await page.evaluate(() => [sensor.cameraActive, sensor.cameraPending, stream.getTracks()[0].readyState]),
    [false, false, "ended"]);
});

test("two transient sources share a cooldown, and static or uniformly brighter scenes never call the model", async t => {
  let screenChanged = false;
  let checks = 0;
  const frame = {source:"screen", mime:"image/jpeg", b64_jpeg:"test",width:64,height:32};
  const page = await openApp(t, {api(url) {
    if (url.pathname === "/api/vision/frame") return {json:frame};
    if (url.pathname === "/api/vision/check_screen_change") {
      checks++;
      return {json:{changed:screenChanged, gray:"baseline", frame:screenChanged ? frame : null}};
    }
  }});
  // Use a real canvas image source while faking only the camera device and the 15s clock.
  await page.evaluate(() => {
    const native = document.createElement.bind(document);
    const canvas = native("canvas");
    canvas.width = 1600;
    canvas.height = 900;
    Object.assign(canvas, {videoWidth:1600, videoHeight:900, readyState:4, play:async()=>{}, pause:()=>{}});
    document.createElement = (tag, ...args) => tag === "video" ? canvas : native(tag, ...args);
    window.paint = (left,right) => {
      const ctx = canvas.getContext("2d");
      ctx.fillStyle = left; ctx.fillRect(0,0,800,900);
      ctx.fillStyle = right; ctx.fillRect(800,0,800,900);
    };
    paint("#222","#222");
    Object.defineProperty(navigator.mediaDevices, "getUserMedia", {value:async()=>canvas.captureStream(0)});
    const schedule = window.setTimeout.bind(window);
    const cancel = window.clearTimeout.bind(window);
    const clock = new Map();
    let id = -1, now = Date.now();
    Date.now = () => now;
    window.setTimeout = (fn, ms, ...args) => {
      if (ms !== 15000) return schedule(fn, ms, ...args);
      clock.set(--id, fn);
      return id;
    };
    window.clearTimeout = key => { clock.delete(key); cancel(key); };
    window.cycle = async () => {
      now += 15000;
      for (const [key, fn] of Array.from(clock)) { clock.delete(key); await fn(); }
    };
  });
  await page.addScriptTag({content: await harness()});
  await page.evaluate(async () => { sensor.setScreenEnabled(true); await sensor.setCameraEnabled(true); });
  await page.waitForFunction(() => sensor.cameraActive && sensor.screenActive);
  const frames = (await page.evaluate(()=>sensor.captureActiveFrames())).visionFrames;
  assert.deepEqual(frames.map(f=>f.source), ["screen", "camera"]);
  assert.deepEqual([frames[1].width,frames[1].height], [1024,576]);
  assert.ok(frames[1].b64_jpeg.startsWith("/9j/"));
  await page.evaluate(async () => { await cycle(); paint("#777","#777"); await cycle(); });
  assert.equal(checks,2);
  assert.deepEqual(await page.evaluate(()=>observations),[]);
  screenChanged = true;
  await page.evaluate(()=>cycle());
  assert.deepEqual(await page.evaluate(()=>observations),[["screen"]]);
  screenChanged = false;
  await page.evaluate(async () => { paint("black","white"); await cycle(); await cycle(); await cycle(); });
  assert.deepEqual(await page.evaluate(()=>observations),[["screen"]]);
  await page.evaluate(()=>cycle());
  assert.deepEqual(await page.evaluate(()=>observations),[["screen"],["camera"]]);
});
