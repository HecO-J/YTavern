import assert from "node:assert/strict";
import test from "node:test";
import { openApp, selectSettingsTab } from "./support/browser.mjs";

const outfit = {id: "local-test", name: "试穿", available: true, adapter_id: "unity_stage", source: "user"};

function stageApi(url) {
  if (url.pathname === "/api/config") return {json: {theme_settings: {
    avatar_adapter_id: "unity_stage", avatar_manifest_id: outfit.id, show_studio_cutout: true,
  }, voice_settings: {}}};
  if (url.pathname === "/api/avatars") return {json: {adapters: [{id: "unity_stage", ready: true}], manifests: [outfit]}};
}
function desktopFixture() {
  const state = {mode: "main", always_on_top: false};
  window.pywebview = {api: {
    get_window_state: async () => state,
    toggle_mini_mode: async () => { state.mode = state.mode === "main" ? "mini" : "main"; return state; },
    set_always_on_top: async value => { state.always_on_top = value; return state; },
    minimize_to_tray: async () => ({ok: true}),
  }};
}

test("wardrobe waits for an explicit delete confirmation and can cancel it", async t => {
  let deleted = 0;
  const page = await openApp(t, {api(url, request) {
    if (request.method() === "DELETE") { deleted++; return {json: {ok: true, deleted_id: outfit.id}}; }
    return stageApi(url);
  }});
  await page.getByRole("button", {name: "设置", exact: true}).click();
  await selectSettingsTab(page, "stage");
  const row = page.locator('[data-outfit-id="local-test"]');
  await row.getByRole("button", {name: "删除", exact: true}).click();
  await page.waitForTimeout(2600);
  await row.getByRole("button", {name: "取消", exact: true}).click();
  assert.equal(deleted, 0);
  await row.getByRole("button", {name: "删除", exact: true}).click();
  await row.getByRole("button", {name: "确认删除", exact: true}).click();
  await t.waitFor(() => assert.equal(deleted, 1));
});

test("shortcuts respect text entry and IME, mini centers the 16:9 canvas", async t => {
  const page = await openApp(t, {desktop: true, init: desktopFixture, viewport: {width: 380, height: 540}, api: stageApi});
  const mode = () => page.locator("html").getAttribute("data-desktop-mode");
  const input = page.locator("#chat-composer-input");
  await input.focus();
  await page.keyboard.press("Alt+m");
  await page.keyboard.press("Alt+t");
  assert.equal(await mode(), "main");
  await page.evaluate(() => {
    document.activeElement.blur();
    for (const key of ["m", "t"]) window.dispatchEvent(new KeyboardEvent("keydown", {key, altKey: true, isComposing: true}));
    window.dispatchEvent(new KeyboardEvent("keydown", {key: "m", altKey: true, keyCode: 229}));
  });
  assert.equal(await mode(), "main");
  assert.equal(await page.locator("html").getAttribute("data-always-on-top"), "false");
  await page.keyboard.press("Alt+m");
  await page.waitForFunction(() => document.documentElement.dataset.desktopMode === "mini");
  await page.getByRole("button", {name: "还原大窗"}).waitFor();
  await page.getByRole("button", {name: "缩到托盘"}).waitFor();
  await page.keyboard.press("Alt+t");
  await page.waitForFunction(() => document.documentElement.dataset.alwaysOnTop === "true");
  const rect = await page.locator(".unity-stage-canvas").boundingBox();
  assert.ok(Math.abs(rect.width / rect.height - 16 / 9) < .01);
  assert.ok(Math.abs(rect.x + rect.width / 2 - 190) < 1);
  await page.getByRole("button", {name: "还原大窗"}).click();
  await page.keyboard.press("Control+,");
  await page.getByRole("dialog", {name:"设置"}).waitFor();
  await page.keyboard.press("Escape");
  await page.getByRole("dialog", {name:"设置"}).waitFor({state:"hidden"});
});

test("four standard windows and 2K keep settings and the composer in bounds", async t => {
  const page = await openApp(t);
  for (const [width,height] of [[2560,1440],[1440,900],[1024,768],[768,1024],[390,844]]) {
    await page.setViewportSize({width,height});
    const composer = await page.locator("#chat-composer-input").boundingBox();
    assert.ok(composer.x >= 0 && composer.y + composer.height <= height);
    await page.getByRole("button", {name:"设置", exact:true}).click();
    const dialog = page.getByRole("dialog", {name:"设置"});
    const box = await dialog.boundingBox();
    assert.ok(box.x >= 0 && box.x + box.width <= width + 1);
    assert.ok(await dialog.locator(".settings-content-pane").evaluate(el => el.scrollWidth <= el.clientWidth + 1));
    await page.keyboard.press("Escape");
    await dialog.waitFor({state:"hidden"});
  }
});

test("settings use plain labels, stable model names, and save the selected picture quality", async t => {
  const template = {template:"demo", name:"DeepSeek", protocol:"openai_compat", default_models:[]};
  const providers = [];
  let quality;
  const page = await openApp(t, {api(url, req) {
    if (url.pathname === "/api/providers/templates") return {json:{templates:[template]}};
    if (url.pathname === "/api/providers") {
      if (req.method() === "POST") providers.push(req.postDataJSON());
      return {json:{providers}};
    }
    if (url.pathname === "/api/llm/protocols") return {json:{protocols:[]}};
    if (url.pathname === "/api/config" && req.method() === "PATCH") {
      quality = req.postDataJSON().theme_settings.stage_quality_preset;
      return {json:req.postDataJSON()};
    }
    return stageApi(url);
  }});
  await page.getByRole("button",{name:"设置",exact:true}).click();
  await page.getByRole("tab",{name:/模型|AI接入/}).click();
  for (const name of ["DeepSeek","DeepSeek 2"]) {
    await page.locator("button[aria-haspopup=listbox]").first().click();
    await page.getByRole("option",{name:/DeepSeek/}).click();
    await t.waitFor(() => assert.equal(providers.at(-1)?.name,name));
  }
  assert.notEqual(providers[0].id,providers[1].id);
  await page.getByLabel("接口类型").click();
  assert.doesNotMatch(await page.getByRole("tabpanel").innerText(), /Authorization|x-api-key|streamGenerateContent/);
  await selectSettingsTab(page, "stage");
  const panel = page.getByRole("tabpanel");
  assert.match(await panel.innerText(), /Unity/);
  await panel.getByLabel("互动轻音效",{exact:true}).waitFor();
  assert.equal(await panel.getByRole("link",{name:"只看透明角色"}).getAttribute("href"),"?stage=character");
  await page.getByLabel("舞台画质",{exact:true}).click();
  await page.getByRole("option",{name:/省电模式 30 帧/}).click();
  await t.waitFor(() => assert.equal(quality,"eco30"));
});

test("startup errors keep private details out of the banner and link directly to diagnostics", async t => {
  const page = await openApp(t, {ready: false, api(url) {
    if (url.pathname === "/api/config") return {status:503,json:{detail:"test-private-location/traceback"}};
    if (url.pathname.endsWith("/sources")) return {json:{sources:[],services:{backend:"ready",voice:"stopped",stage:{status:"stopped",fps:null}}}};
    if (url.pathname.endsWith("/entries")) return {json:{entries:[]}};
  }});
  const alert = page.getByRole("alert");
  assert.doesNotMatch(await alert.innerText(), /private-location|traceback|Error:/);
  await alert.getByRole("button",{name:"查看日志"}).click();
  await page.getByRole("searchbox").waitFor();
});

test("everyday settings keep protocol details and build instructions out of user labels", async () => {
  const {readFile} = await import("node:fs/promises");
  for (const tab of ["AvatarTab", "ModelTab", "VoiceTab", "MemoryTab", "PresetTab", "QuickRepliesTab", "SessionBranchTree"]) {
    const source = await readFile(new URL("../src/components/settings/" + tab + ".tsx", import.meta.url), "utf8");
    assert.doesNotMatch(source, /RAG Token|兼容回退模式|导出 JSONL|导出 Schema|跃迁矩阵|x-api-key|Authorization/);
  }
});
