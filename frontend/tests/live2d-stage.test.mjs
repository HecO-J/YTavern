import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import {
  decayLipSyncLevel,
  resolveActionReaction,
  resolveEmotionReaction,
  resolveGazeTarget,
  stepLipSyncLevel,
  resolvePoseGroups,
  speechShape,
  speechOverrides,
  REST_SHAPE,
  stepSpeechLevel,
  interpolateSpeechShape,
  live2DViewTransform,
} from "../src/avatar/live2dController.ts";
import { openApp } from "./support/browser.mjs";

test("pose labels preserve numeric slots and reject mismatched entry counts", () => {
  const groups = resolvePoseGroups([2, 3, 2], [
    { name: "coat", entries: ["on", "off"] },
    { name: "coat", entries: ["missing"] },
  ]);
  assert.deepEqual(groups[0].entries, ["on", "off"]);
  assert.deepEqual(groups.map((g) => g.entries.length), [2, 3, 2]);
  assert.equal(new Set(groups.map((g) => g.name)).size, 3);
  assert.deepEqual(resolvePoseGroups([]), []);
});

test("camera fits an upper crop and retains legacy framing without metadata", () => {
  assert.deepEqual(live2DViewTransform(undefined, 600, 800, 900, 1200), { zoom: 1, x: 0, y: 0 });
  const upper = live2DViewTransform({ name: "upper", box: [.25, 0, .5, .5] }, 600, 800, 900, 1200);
  assert.deepEqual(upper, { zoom: 2, x: 0, y: 400 });
});

test("a close-up renders beyond its framing box without moving or shrinking the subject", () => {
  const close = { name: "close", box: [.307, .058, .509, .393] };
  const project = (w, u) => {
    const view = live2DViewTransform(close, w, 820, 900, 1200, 720);
    const scale = Math.min(w / 900, 820 / 1200) * view.zoom;
    return view.x + (u - .5) * 900 * scale;
  };
  const sleeve = .247;
  assert.ok(project(720, sleeve) < -360);
  assert.ok(project(1008, sleeve) > -504);
  for (const x of [sleeve, .5, .79]) {
    assert.ok(Math.abs(project(720, x) - project(1008, x)) < 1e-6);
  }
});

test("different playback spectra affect rounding independently of amplitude", () => {
  const bins = new Uint8Array(512);
  bins.fill(200, 5, 10);
  bins.fill(133, 20, 28);
  const low = speechShape(bins, 48000, 0.12);
  bins.fill(189, 38, 56);
  const bright = speechShape(bins, 48000, 0.12);
  assert.ok(low.pucker > bright.pucker && low.form < bright.form);
  assert.equal(speechShape(bins, 48000, 0).pucker, 0);
  assert.equal(speechShape(undefined, 48000, 0.12).aperture, 1);
});

test("speech envelope and articulation use elapsed time across refresh rates", () => {
  const target = { ...REST_SHAPE, form: -0.2, pucker: 0.9, tongue: -0.3, aperture: 0.61 };
  function measure(hz) {
    let level = 0, shape = REST_SHAPE;
    for (let i = 0; i < hz / 10; i++) {
      level = stepSpeechLevel(level, 0.11, 0.25, 1.15, 1 / hz);
      shape = interpolateSpeechShape(shape, target, 1 / hz);
    }
    const mouth = speechOverrides(shape, level, 0.3, true);
    for (let i = 0; i < hz / 10; i++) level = stepSpeechLevel(level, 0, 0, 1.15, 1 / hz);
    assert.ok(level < 0.01);
    return mouth;
  }
  const baseline = measure(60);
  assert.ok(baseline.opening > 0.35 && baseline.opening < 0.65);
  assert.equal(baseline.weight, 1);
  for (const hz of [30, 120, 240]) {
    const actual = measure(hz);
    assert.ok(Math.abs(baseline.opening - actual.opening) < 1e-6);
    assert.ok(Math.abs(baseline.form - actual.form) < 1e-6);
  }
  assert.equal(speechOverrides(target, 0, 0.7, true).opening, 0);
  assert.equal(speechOverrides(target, 0.7, 0.7, false).weight, 0);
});

test("typing anchors the eyes below the cursor even when the pointer crosses the top edge", () => {
  const upper = resolveGazeTarget(1, 1, true, "thinking_away");
  const lower = resolveGazeTarget(1, -1, true);
  assert.deepEqual(upper, lower);
  assert.ok(upper.y < -0.3 && upper.x > 0);
  assert.equal(Math.abs(resolveGazeTarget(1, 1, true, "user", 0).y), 0);
});

test("an expression-only binding keeps a spoken cue while an explicit null disables it", () => {
  const evt = { state: "speaking", emotion: "neutral", motion_cue: "head_tilt", mouth_form: 0.25 };
  const clips = ["idle", "tilt"];
  const cue = resolveEmotionReaction(evt, [], clips, { neutral: { expression: null } });
  assert.equal(cue.expression, null);
  assert.equal(cue.clip, "tilt");
  assert.equal(cue.params.ParamMouthForm, 0.25);
  const disabled = resolveEmotionReaction(evt, [], clips, { neutral: { clip: null, params: { ParamMouthForm: 0.1 } } });
  assert.equal(disabled.clip, null);
  assert.equal(disabled.params.ParamMouthForm, 0.1);
});

test("lip sync controller smooths audio energy and decays cleanly to zero", () => {
  assert.equal(stepLipSyncLevel(0, 0.002, 0.003), 0);
  const rising = stepLipSyncLevel(0, 0.14, 0.22, 1.15);
  assert.ok(rising > 0.25 && rising <= 1);
  const higher = stepLipSyncLevel(rising, 0.14, 0.22, 1.15);
  assert.ok(higher > rising);
  const decayed = decayLipSyncLevel(higher, 0.4);
  assert.equal(decayed, 0);
});

test("emotion, action and gaze resolvers stay character-neutral and bounded", () => {
  const custom = resolveEmotionReaction(
    {
      state: "speaking",
      emotion: "bright_smile",
      turn_id: 1,
      seg_idx: 0,
      gaze_target: "user",
      blink_suppress: false,
      motion_cue: "nod",
      mouth_form: 0.7,
    },
    ["smile_big", "shy_blush"],
    ["idle", "nod_head"],
    { bright_smile: { expression: "smile_big", clip: "nod_head", params: { ParamCheek: 0.6 } } },
  );
  assert.equal(custom.expression, "smile_big");
  assert.equal(custom.clip, "nod_head");
  assert.equal(custom.params.ParamCheek, 0.6);

  const fallback = resolveEmotionReaction(
    {
      state: "speaking",
      emotion: "angry_pout",
      turn_id: 2,
      seg_idx: 0,
      gaze_target: "shy_down",
      blink_suppress: false,
      motion_cue: "head_tilt",
      mouth_form: -0.2,
    },
    ["AngryFace", "HappyFace"],
    ["idle", "shake"],
  );
  assert.equal(fallback.expression, "AngryFace");
  assert.equal(fallback.clip, "shake");
  assert.equal(fallback.params.ParamMouthForm, -0.2);

  const act = resolveActionReaction("greet", ["Happy"], ["wave_hi", "idle"]);
  assert.equal(act.clip, "wave_hi");

  const gaze = resolveGazeTarget(2.5, -2.5, false, "user", 1.2);
  assert.ok(gaze.x > 0.45 && gaze.x <= 0.62);
  assert.ok(gaze.y < -0.35 && gaze.y >= -0.52);
  const thinking = resolveGazeTarget(0, 0, false, "thinking_away", 1.0);
  assert.ok(thinking.x > 0 && thinking.y > 0);
});

test("a missing Live2D catalog can be refreshed from the portrait status", async t => {
  let available = false;
  const page = await openApp(t,{api(url) {
    if (url.pathname === "/api/config") return {json:{
      active_character_id:"sample", voice_settings:{}, theme_settings:{
        bg_mode:"studio",show_studio_cutout:true,avatar_adapter_id:"live2d_web",
      },
    }};
    if (url.pathname === "/api/avatars") return {json:{adapters:[],manifests:available ? [{
      id:"recovered",adapter_id:"live2d_web",available:true,name:"Sample",model_url:"/rig",
    }] : []}};
    if (url.pathname === "/rig") return {status:503,body:""};
  }});
  const chip = page.locator(".avatar-stage-status-chip");
  await chip.getByText(/暂无可用的舞台模型/).waitFor();
  available = true;
  const requested = page.waitForRequest("**/rig");
  await chip.getByRole("button",{name:"重试加载"}).click();
  await requested;
  await page.locator(".avatar-mode-slider.has-live2d").waitFor();
});

test("broken Live2D shows the actual portrait, retries the rig and lets the user keep 2D", async (t) => {
  let attempts = 0;
  const config = {
    active_character_id: "sample",
    voice_settings: {},
    theme_settings: {
      appearance: "light",
      bg_mode: "studio",
      show_studio_cutout: true,
      avatar_adapter_id: "live2d_web",
      avatar_manifest_id: "broken_demo",
    },
  };
  const page = await openApp(t, {
    api(url, req) {
      if (url.pathname === "/api/config") {
        if (req.method() === "PATCH") Object.assign(config.theme_settings, req.postDataJSON().theme_settings);
        return { json: config };
      }
      if (url.pathname === "/api/avatars") {
        return {
          json: {
            adapters: [
              { id: "portrait_2d", name: "2D", kind: "portrait_2d", enabled: true, ready: true },
              { id: "live2d_web", name: "Live2D", kind: "live2d_web", enabled: true, ready: true },
            ],
            manifests: [
              {
                id: "broken_demo",
                adapter_id: "live2d_web",
                name: "Broken Sample",
                version: "1.0",
                model_url: "/api/live2d/models/broken_demo/rig",
                builtin: false,
                available: true,
                vram_budget_mb: 80,
                format: "p2lrt",
              },
            ],
          },
        };
      }
      if (url.pathname === "/live2d/p2l_runtime.wasm") {
        return { contentType: "application/wasm", body: readFileSync(new URL("../public/live2d/p2l_runtime.wasm", import.meta.url)) };
      }
      if (url.pathname === "/api/live2d/models/broken_demo/rig") {
        attempts++;
        return { status: 200, contentType: "application/octet-stream", body: Buffer.from("NOT_A_VALID_RIG") };
      }
    },
  });

  await page.locator(".avatar-mode-slider.has-live2d").waitFor();
  await page.locator(".studio-cutout-layer .portrait-stage-img").waitFor();
  const chip = page.locator(".avatar-stage-status-chip");
  await chip.getByText(/模型文件无法读取/).waitFor();
  const slider = page.locator(".avatar-mode-slider");
  assert.equal(await slider.getAttribute("data-mode"), "2d");
  assert.equal(attempts, 1);
  const requested = page.waitForRequest("**/broken_demo/rig");
  await chip.getByRole("button", { name: "重试加载" }).click();
  await requested;
  await chip.getByText(/模型文件无法读取/).waitFor();
  assert.equal(attempts, 2);

  // The three-mode switch uses more space than the old 2D/3D pair.
  for (const width of [390, 380, 768]) {
    await page.setViewportSize({ width, height: 844 });
    const dock = await page.locator(".avatar-dock-row").boundingBox();
    const settings = await page.locator(".top-settings").boundingBox();
    assert.ok(settings.x + settings.width <= dock.x || settings.y + settings.height <= dock.y,
      `settings button overlaps the avatar switch at ${width}px`);
  }
  await page.getByRole("button", { name: "立绘与 Live2D 恢复设置" }).click();
  const gear = page.getByRole("dialog", { name: "立绘与 Live2D 恢复设置" });
  await gear.getByText("当前显示 2D 立绘").waitFor();
  await gear.getByRole("button", { name: "保留立绘" }).click();
  await chip.waitFor({ state: "detached" });
  assert.equal(config.theme_settings.avatar_adapter_id, "portrait_2d");
  assert.equal(await slider.getAttribute("data-mode"), "2d");
});
