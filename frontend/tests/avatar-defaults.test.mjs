import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import test from "node:test";
import {openApp, selectSettingsTab} from "./support/browser.mjs";
import {sortUnityManifests} from "../src/types/avatar.ts";

test("chat-only stage holds the current portrait until a valid frame and reconnects locally", async t => {
  const writes = [];
  const page = await openApp(t, {
    viewport: {width: 390, height: 844},
    init: () => {
      sessionStorage.setItem("yousatavern_mobile_stage_enabled", "1");
      window.streams = [];
      window.WebSocket = class {
        static OPEN = 1;
        static CLOSED = 3;
        readyState = 1;
        constructor(url) {
          if (new URL(url).pathname === "/api/stage/stream") window.streams.push(this);
          queueMicrotask(() => this.onopen?.());
        }
        send() {}
        close() { this.readyState = 3; this.onclose?.(); }
      };
    },
    api(url, req) {
      if (url.pathname === "/api/stage/restart" || (url.pathname === "/api/config" && req.method() === "PATCH")) {
        writes.push(url.pathname);
      }
      if (url.pathname === "/api/remote/session") return {json: {remote:true, authenticated:true, permission:"chat_only"}};
      if (url.pathname === "/api/config") return {json: {active_character_id:"sample", voice_settings:{},
        theme_settings: {bg_mode:"studio", avatar_adapter_id:"unity_stage", portrait_2d_url:"/my-art.svg"}}};
      if (url.pathname === "/api/avatars") return {json: {adapters: [],
        manifests: [{id:"coat", name:"舞台服装", adapter_id:"unity_stage", available:true}]}};
      if (url.pathname === "/my-art.svg") return {contentType:"image/svg+xml",
        body:'<svg xmlns="http://www.w3.org/2000/svg" width="180" height="300"/>'};
    }
  });
  const canvas = page.locator(".unity-stage-canvas");
  await canvas.waitFor();
  const portrait = () => canvas.evaluate(c => getComputedStyle(c).backgroundImage);
  const frame = () => page.evaluate(() => window.streams.at(-1).onmessage({data:
    Uint8Array.of(113,111,105,102, 0,0,0,1, 0,0,0,1, 4,0, 255,12,34,56,78, 0,0,0,0,0,0,0,1)}));
  assert.match(await portrait(), /my-art\.svg/);
  await frame();
  assert.equal(await portrait(), "none");
  await page.evaluate(() => window.streams.at(-1).onmessage({data: '{"error":"offline"}'}));
  assert.match(await portrait(), /my-art\.svg/);
  await frame();
  assert.equal(await portrait(), "none");
  await page.evaluate(() => window.streams.at(-1).close());
  assert.match(await portrait(), /my-art\.svg/);
  const retry = page.getByRole("button", {name:"重新连接画面"});
  await retry.waitFor();
  assert.equal(await page.getByRole("button", {name:"重启 3D 舞台"}).count(), 0);
  assert.equal(await page.locator(".avatar-gear-btn").count(), 0);
  assert.equal(await page.locator(".avatar-stage-status-chip").getByRole("button", {name:"省流立绘"}).count(), 1);
  const attempts = await page.evaluate(() => window.streams.length);
  await retry.click();
  await page.waitForFunction(n => window.streams.length > n, attempts);
  await frame();
  assert.equal(await portrait(), "none");
  assert.equal(await page.locator(".avatar-stage-status-chip").count(), 0);
  assert.deepEqual(writes, []);
});

test("the recommended outfit stays first even when it is the reference model", () => {
  const other = {id: "other"};
  const ref = {id: "ref", is_reference: true};
  const preferred = {id: "hat", recommended: true, is_reference: true};
  assert.deepEqual(sortUnityManifests([ref, other, preferred]), [preferred, other, ref]);
});

test("mode switches restore the selected outfit and independent static and Live2D placements after reload", async t => {
  const theme = {bg_mode: "studio", avatar_adapter_id: "portrait_2d", avatar_manifest_id: "rig",
    unity_manifest_id: "coat", live2d_manifest_id: "rig", cutout_scale: 46, cutout_opacity: .65,
    portrait_2d_x_pct: -12, portrait_2d_url: "/custom.svg",
    live2d_models: {rig: {cutout_scale: 82, portrait_2d_x_pct: 7}}};
  const manifests = [
    {id: "first", adapter_id: "unity_stage", recommended: true},
    {id: "coat", adapter_id: "unity_stage", tuning: {camera_preset: "full", offset_x_pct: 13}},
    {id: "basic", adapter_id: "live2d_web", recommended: true},
    {id: "rig", adapter_id: "live2d_web", model_url: "/rig"},
  ].map(m => ({...m, available: true, name: m.id}));
  // Placement is editable while the rig loads. Finish each load with a
  // controlled failure to check that the slider reflects the actual portrait.
  let rig = Promise.withResolvers();
  const failRig = () => rig.resolve({status: 503, body: ""});
  t.after(failRig);
  const page = await openApp(t, {api(url, req) {
    if (url.pathname === "/rig") return rig.promise;
    if (url.pathname === "/live2d/p2l_runtime.wasm") return {contentType: "application/wasm",
      body: readFileSync(new URL("../public/live2d/p2l_runtime.wasm", import.meta.url))};
    if (url.pathname === "/api/config") {
      if (req.method() === "PATCH") {
        const {live2d_models, ...patch} = req.postDataJSON().theme_settings;
        Object.assign(theme, patch);
        for (const [id, model] of Object.entries(live2d_models || {})) {
          Object.assign(theme.live2d_models[id] ??= {}, model);
        }
      }
      return {json: {active_character_id: "sample", theme_settings: theme, voice_settings: {}}};
    }
    if (url.pathname === "/api/avatars") return {json: {adapters: [], manifests}};
    if (url.pathname === "/custom.svg") return {contentType: "image/svg+xml",
      body: '<svg xmlns="http://www.w3.org/2000/svg" width="200" height="360"/>'};
  }});
  const button = name => page.getByRole("button", {name, exact: true});
  const gear = page.locator(".avatar-gear-btn");
  await button("3D").click();
  const canvas = page.locator(".unity-stage-canvas");
  await canvas.waitFor();
  assert.equal(theme.avatar_manifest_id, "coat");
  assert.equal((await canvas.boundingBox()).height, 630);
  assert.equal(await canvas.evaluate(c => getComputedStyle(c).opacity), "1");
  assert.equal(await canvas.evaluate(c => c.style.getPropertyValue("--unity-offset-x")), "13%");
  await gear.click();
  assert.equal(await button("全身").getAttribute("aria-pressed"), "true");
  await page.keyboard.press("Escape");
  await button("Live2D").click();
  await page.locator('[data-mode="live2d"]').waitFor();
  assert.equal(theme.avatar_manifest_id, "rig");
  await gear.click();
  const menu = page.getByRole("dialog", {name: "动态 2D 快捷设置"});
  assert.equal(await menu.getByLabel(/大小/).inputValue(), "82");
  await button("右移").click();
  await t.waitFor(() => assert.equal(theme.live2d_models.rig.portrait_2d_x_pct, 8));
  await page.keyboard.press("Escape");
  failRig();
  await page.locator('.avatar-mode-slider[data-mode="2d"]').waitFor();
  assert.equal(theme.avatar_adapter_id, "live2d_web");
  await button("2D").click();
  await t.waitFor(() => assert.equal(theme.avatar_adapter_id, "portrait_2d"));
  rig = Promise.withResolvers();
  await page.reload();
  const art = page.locator(".portrait-stage-img");
  await art.evaluate(img => img.decode());
  assert.equal(await art.getAttribute("src"), "/custom.svg");
  assert.equal(await art.evaluate(img => img.style.getPropertyValue("--portrait-offset-x")), "-12vw");
  assert.equal((await art.boundingBox()).height, 414);
  await button("Live2D").click();
  await page.locator('[data-mode="live2d"]').waitFor();
  await gear.click();
  assert.equal(await menu.getByLabel(/左右 /).inputValue(), "8");
  await button("复位姿态").click();
  await t.waitFor(() => assert.equal(theme.live2d_models.rig.cutout_scale, 70));
  assert.equal(theme.cutout_scale, 46);
  failRig();
  await page.locator('.avatar-mode-slider[data-mode="2d"]').waitFor();
});

for (const available of [true, false]) {
  test(`reset restores the pack appearance with the stage ${available ? "installed" : "unavailable"}`, async t => {
    const pack = {id: "sample", app_title: "测试酒馆", default_stage_outfit_id: "hat", cutout_image_url: "/portrait.png"};
    const theme = {bg_mode: "studio", avatar_adapter_id: "unity_stage", avatar_manifest_id: "coat"};
    const outfits = ["coat", "hat"].map(id => ({
      id, name: id, adapter_id: "unity_stage", available, has_override: true,
      default_tuning: {offset_x_pct: 22, camera_preset: "stream_bust"},
      tuning: {offset_x_pct: 8, camera_preset: "full"},
    }));
    const writes = [], resets = [];
    const page = await openApp(t, {api(url, req) {
      if (url.pathname === "/api/characters/active") return {json: pack};
      if (url.pathname === "/api/avatars") return {json: {
        adapters: [{id: "unity_stage", ready: available, enabled: available}], manifests: outfits,
      }};
      if (url.pathname === "/api/config") {
        if (req.method() === "PATCH") {
          writes.push(req.postDataJSON());
          Object.assign(theme, writes.at(-1).theme_settings);
        }
        return {json: {active_character_id: pack.id, theme_settings: theme, voice_settings: {}}};
      }
      if (req.method() === "DELETE" && url.pathname.endsWith("/overrides")) {
        resets.push([url.pathname, url.searchParams.get("pack")]);
        const outfit = outfits.find(item => url.pathname.includes("/" + item.id + "/"));
        return {json: {outfit: {...outfit, has_override: false, tuning: outfit.default_tuning}}};
      }
    }});
    const mode = () => page.locator(".avatar-mode-slider").getAttribute("data-mode");
    assert.equal(await mode(), available ? "3d" : "2d");
    assert.deepEqual(writes, [], "display fallback must not overwrite the saved outfit");
    await page.getByRole("button", {name: "设置", exact: true}).click();
    await selectSettingsTab(page, "background");
    await page.getByRole("button", {name: "背景样式"}).click();
    await page.getByRole("option", {name: available ? "只看壁纸" : "纯色"}).click();
    await page.locator(".studio-cutout-layer").waitFor({state: "detached"});
    await selectSettingsTab(page, "stage");
    await page.getByRole("button", {name: "重置全部形象设置"}).click();
    await t.waitFor(() => assert.equal(writes.length, 2));
    assert.equal(theme.bg_mode, available ? "studio" : "cutout");
    assert.equal(theme.show_studio_cutout, true);
    assert.deepEqual([theme.avatar_adapter_id, theme.avatar_manifest_id],
      available ? ["unity_stage", "hat"] : ["portrait_2d", "built_in_portrait_2d"]);
    if (available) {
      await t.waitFor(() => assert.deepEqual(resets, [["/api/stage/outfits/hat/overrides", pack.id]]));
      await page.locator('[data-outfit-id="hat"].is-active').waitFor();
      await page.waitForFunction(() =>
        document.querySelector(".unity-stage-canvas")?.style.getPropertyValue("--unity-offset-x") === "22%");
      const {width, height} = page.viewportSize();
      const canvas = await page.locator(".unity-stage-canvas").boundingBox();
      assert.ok(Math.abs(canvas.x + canvas.width / 2 - width * .76) < 1);
      assert.ok(Math.abs(canvas.height - height * .70) < 1);
      assert.ok(Math.abs(canvas.y + canvas.height - height) < 1);
    } else {
      assert.deepEqual(resets, []);
      assert.equal(await mode(), "2d");
      assert.equal(await page.locator(".unity-stage-canvas").count(), 0);
    }
  });
}
