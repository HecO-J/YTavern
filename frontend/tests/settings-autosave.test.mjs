import assert from "node:assert/strict";
import test from "node:test";
import {openApp, selectSettingsTab} from "./support/browser.mjs";

async function settingsApp(t, beforeSave) {
  const config = {
    active_character_id: "sample",
    theme_settings: {avatar_adapter_id: "portrait_2d", bg_mode: "clean", cutout_scale: 70, cutout_opacity: 1},
    voice_settings: {tts_engine: "none", anchor_alpha_override: null, speed_multiplier: 1},
    memory_settings: {engine_version:"legacy",min_keep_turns: 8, max_keep_turns: 24},
  };
  const requests = [];
  const page = await openApp(t, {async api(url, req) {
    if (url.pathname === "/api/global_impressions") return {json: {impressions: []}};
    if (url.pathname === "/api/themes") return {json: {packs: [], shared: {},
      custom_portraits: [{id: "alternate", label: "备用立绘", url: "/alternate.png"}]}};
    if (url.pathname !== "/api/config") return;
    if (req.method() === "PATCH") {
      const patch = req.postDataJSON();
      requests.push(patch);
      await beforeSave?.(requests.length);
      if (patch.expected_character_id !== config.active_character_id) return {status: 409, json: {detail: "角色已切换"}};
      for (const key of ["theme_settings", "voice_settings", "memory_settings"]) {
        Object.assign(config[key], patch[key]);
      }
    }
    return {json: config};
  }});
  await page.getByRole("button", {name: "设置", exact: true}).click();
  return {page, config, requests};
}

for (const edit of [
  {tab: "memory", label: /至少保留几轮/, section: "memory_settings", key: "min_keep_turns", beforeLeave: 11, beforeClose: 13},
  {tab: "voice", label: /朗读速度/, section: "voice_settings", key: "speed_multiplier", beforeLeave: 1.08, beforeClose: 1.12},
  {tab: "avatar", label: /立绘大小缩放/, section: "theme_settings", key: "cutout_scale", beforeLeave: 83, beforeClose: 85},
]) {
  test(`pending ${edit.tab} edits persist when leaving the tab or pressing Escape`, async t => {
    const {page, config} = await settingsApp(t);
    const dialog = page.getByRole("dialog", {name: "设置"});
    for (const close of [false, true]) {
      await selectSettingsTab(page, edit.tab);
      if (edit.tab === "memory") {
        const summary = dialog.locator("summary").filter({hasText: "高级记忆设置"});
        if (!await summary.evaluate(el => el.closest("details").open)) await summary.click();
      }
      const field = dialog.getByLabel(edit.label);
      const value = close ? edit.beforeClose : edit.beforeLeave;
      await field.fill(String(value));
      if (close) {
        await page.keyboard.press("Escape");
        await dialog.waitFor({state: "hidden"});
      } else {
        await selectSettingsTab(page, "interface");
      }
      await t.waitFor(() => assert.equal(config[edit.section][edit.key], value), {timeout: 1200});
    }
  });
}

test("rapid portrait edits keep every changed slider while a previous PATCH is in flight", async t => {
  const first = Promise.withResolvers();
  const {page, config, requests} = await settingsApp(t, count => count === 1 && first.promise);
  await selectSettingsTab(page, "avatar");
  const scale = page.getByLabel(/立绘大小缩放/);
  await scale.fill("76");
  await t.waitFor(() => assert.equal(requests.length, 1));
  await scale.fill("84");
  await page.getByLabel(/立绘不透明度/).fill("0.65");
  await page.getByLabel(/水平位置偏移/).fill("12");
  first.resolve();
  await t.waitFor(() => assert.deepEqual(
    [config.theme_settings.cutout_scale, config.theme_settings.cutout_opacity, config.theme_settings.portrait_2d_x_pct],
    [84, 0.65, 12],
  ), {timeout: 1800});
});

test("the quick portrait menu keeps pending slider edits on artwork selection and close", async t => {
  const {page, config} = await settingsApp(t);
  await selectSettingsTab(page, "avatar");
  await page.getByRole("checkbox", {name: "显示立绘", exact: true}).check();
  await page.keyboard.press("Escape");
  await page.getByRole("button", {name: "2D 立绘自定义设置"}).click();
  const menu = page.getByRole("dialog", {name: "2D 立绘快捷设置"});
  // Input occurs while dragging, before the slider's final change event on pointer-up.
  await menu.getByLabel(/大小/).evaluate(field => {
    field.value = "86";
    field.dispatchEvent(new Event("input", {bubbles: true}));
  });
  await menu.getByRole("button", {name: "备用立绘"}).click();
  await t.waitFor(() => assert.deepEqual(
    [config.theme_settings.cutout_scale, config.theme_settings.portrait_2d_url], [86, "/alternate.png"]));
  await menu.getByLabel(/透明度/).evaluate(field => {
    field.value = "0.55";
    field.dispatchEvent(new Event("input", {bubbles: true}));
  });
  await page.keyboard.press("Escape");
  await menu.waitFor({state: "hidden"});
  await t.waitFor(() => assert.equal(config.theme_settings.cutout_opacity, 0.55));
});

test("an immediate memory or voice toggle submits the edited fields together", async t => {
  const {page, requests} = await settingsApp(t);
  await selectSettingsTab(page, "memory");
  await page.locator("summary").filter({hasText: "高级记忆设置"}).click();
  // Keep both actions inside the debounce window even on slow browser runners.
  const now = Date.now();
  await page.clock.install({time: now});
  await page.clock.pauseAt(now + 60_000);
  await page.getByLabel("至少保留几轮").fill("13");
  await page.getByLabel("自动整理旧对话").check();
  await t.waitFor(() => assert.equal(requests.length, 1));
  await selectSettingsTab(page, "voice");
  await page.getByLabel(/朗读速度/).fill("1.14");
  await page.getByRole("checkbox", {name: /句前换气/}).uncheck();
  await t.waitFor(() => assert.equal(requests.length, 2));
  await page.clock.fastForward(1000);
  await page.clock.resume();
  await t.waitFor(() => assert.deepEqual(requests, [
    {expected_character_id: "sample", memory_settings: {min_keep_turns: 13, auto_summarize: true}},
    {expected_character_id: "sample", voice_settings: {speed_multiplier: 1.14, natural_breath_enabled: false}},
  ]));
});

test("card and world book saves carry the character that supplied the editor", async t => {
  const writes = [];
  let active = "sample";
  const page = await openApp(t, {api(url, req) {
    if (!["/api/character", "/api/world_info"].includes(url.pathname)) return;
    if (req.method() === "PUT") {
      const target = url.searchParams.get("pack");
      writes.push([url.pathname, target]);
      if (target !== active) return {status: 409, json: {detail: "角色已切换，请刷新后再试。"}};
    }
    return {json: url.pathname === "/api/character" ? {data: {name: active}} : {name: active, entries: []}};
  }});
  await page.getByRole("button", {name: "设置", exact: true}).click();
  await selectSettingsTab(page, "card");
  await page.getByRole("button", {name: "保存角色档案"}).waitFor();
  await selectSettingsTab(page, "world_info");
  await page.getByRole("button", {name: "保存世界设定"}).waitFor();
  active = "second"; // A different browser switched the server while both editors were open.
  await page.getByRole("button", {name: "保存世界设定"}).click();
  await selectSettingsTab(page, "card");
  await page.getByRole("button", {name: "保存角色档案"}).click();
  await t.waitFor(() => assert.deepEqual(writes, [["/api/world_info", "sample"], ["/api/character", "sample"]]));
});

test("importing while the preset tab is loading keeps Save on the newly imported preset", async t => {
  const started = Promise.withResolvers();
  const oldDetail = Promise.withResolvers();
  const writes = [];
  const base = {id: "base", name: "原预设", temperature: 1, top_p: 1, max_tokens: 2048,
    soft_content_char_limit: 340, prompts: [], prompt_order: [{character_id: 100001, order: []}]};
  const added = {...base, id: "copy", name: "海风", max_tokens: 256};
  let imported = false;
  const config = {active_character_id: "sample", active_preset_id: "base", theme_settings: {}, voice_settings: {}};
  const page = await openApp(t, {api(url, req) {
    if (url.pathname === "/api/config") {
      if (req.method() === "PATCH") config.active_preset_id = req.postDataJSON().active_preset_id;
      return {json: config};
    }
    if (url.pathname === "/api/presets") return {json: {presets: imported ? [base, added] : [base]}};
    if (url.pathname === "/api/presets/import_st") {
      imported = true;
      return {json: added};
    }
    if (url.pathname === "/api/presets/base" && req.method() === "GET") {
      started.resolve();
      return oldDetail.promise;
    }
    if (url.pathname.startsWith("/api/presets/") && req.method() === "PUT") {
      writes.push(url.pathname);
      return {json: req.postDataJSON()};
    }
  }});
  await page.getByRole("button", {name: "设置", exact: true}).click();
  const loading = page.waitForRequest(r => new URL(r.url()).pathname === "/api/presets/base");
  await selectSettingsTab(page, "preset");
  const initialRequest = await loading;
  await started.promise;
  await page.locator("#settings-panel input[type=file]").setInputFiles({
    name: "海风.json", mimeType: "application/json", buffer: Buffer.from("{}"),
  });
  await t.waitFor(() => assert.equal(config.active_preset_id, "copy"));
  oldDetail.resolve({json: base});
  await (await initialRequest.response())?.finished();
  await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
  await page.getByRole("button", {name: "保存预设", exact: true}).click();
  await t.waitFor(() => assert.deepEqual(writes, ["/api/presets/copy"]));
});

test("switching tabs while saving never replaces a newer card or book edit", async t => {
  const card = {data:{name:"示例",nickname:"初稿"}};
  const book = {entries:[{uid:0, content:"初稿", constant:true}]};
  const stores = new Map([["/api/character",card],["/api/world_info",book]]);
  const writes = new Map();
  const page = await openApp(t, {api(url, req) {
    if (!stores.has(url.pathname)) return;
    if (req.method() === "PUT") {
      const pending = Promise.withResolvers();
      writes.set(url.pathname,pending);
      return pending.promise;
    }
    return {json:stores.get(url.pathname)};
  }});
  await page.getByRole("button",{name:"设置",exact:true}).click();
  for (const [tab,path,title] of [["card","/api/character","保存角色档案"],["world_info","/api/world_info","保存世界设定"]]) {
    await selectSettingsTab(page,tab);
    const save=page.getByRole("button",{name:title,exact:true});
    await save.click();
    await t.waitFor(()=>assert.ok(writes.has(path)));
    await selectSettingsTab(page,"interface");
    await selectSettingsTab(page,tab);
    const field=tab==="card" ? page.getByLabel("昵称",{exact:true}) : page.getByRole("tabpanel").locator("textarea").first();
    await field.fill("新的内容");
    writes.get(path).resolve({json:stores.get(path)});
    await page.getByRole("status").filter({hasText:/已保存/}).first().waitFor();
    await t.waitFor(async()=>assert.equal(await save.isDisabled(),false));
    assert.equal(await field.inputValue(),"新的内容");
    assert.match(await page.locator(".settings-status-actions").innerText(),/未保存/);
  }
});

test("a malformed book is recoverable and editing legacy keywords preserves regex commas and a newer draft", async t => {
  const saving = Promise.withResolvers();
  const saved = [];
  const errors = [];
  let read = 0;
  const page = await openApp(t, {api(url, req) {
    if (url.pathname !== "/api/world_info") return;
    if (req.method() === "PUT") {
      saved.push(req.postDataJSON());
      return saving.promise;
    }
    return {json: ++read === 1 ? {} : {name:"天气", entries:[
      {uid:"rain", enabled:false, key:"雨天，/风{2,3}/", keysecondary:["白天"], content:"带伞", other:47}
    ]}};
  }});
  page.on("pageerror", e => errors.push(e.message));
  await page.getByRole("button", {name:"设置", exact:true}).click();
  await selectSettingsTab(page,"world_info");
  await page.getByRole("button",{name:"重新读取世界设定"}).click({timeout:2500});
  const keys = page.getByPlaceholder(/主触发关键词/);
  assert.equal(await keys.inputValue(),"雨天, /风{2,3}/");
  const enabled = page.getByRole("tabpanel").getByRole("checkbox").first();
  assert.equal(await enabled.isChecked(),false);
  await enabled.check();
  await keys.press("End");
  await keys.pressSequentially(", ABC");
  assert.equal(await keys.inputValue(),"雨天, /风{2,3}/, ABC");
  const secondary = page.getByRole("textbox",{name:"次触发关键词"});
  await secondary.fill("");
  await page.keyboard.insertText("夜晚");
  assert.equal(await secondary.inputValue({timeout:1500}),"夜晚");
  await page.getByRole("button",{name:"保存世界设定"}).click();
  await t.waitFor(()=>assert.equal(saved.length,1));
  const entry = saved[0].entries[0];
  assert.deepEqual(entry.key,["雨天","/风{2,3}/","ABC"]);
  assert.deepEqual(entry.keysecondary,["夜晚"]);
  assert.equal(entry.enabled,true);
  assert.equal(entry.other,47);
  await keys.fill("小雨");
  saving.resolve({json:saved[0]});
  await page.getByRole("status").filter({hasText:/已保存/}).first().waitFor();
  assert.equal(await keys.inputValue(),"小雨");
  await page.getByRole("button",{name:"新增词条"}).click();
  assert.equal(await keys.count(),2);
  assert.doesNotMatch(await page.getByRole("tabpanel").innerText(),/NaN/);
  await page.keyboard.press("Escape");
  await page.getByRole("dialog",{name:"设置"}).waitFor({state:"hidden"});
  assert.deepEqual(errors,[]);
});

test("the preset editor can turn off an imported rule without losing its syntax or other fields", async t => {
  const rule = {scriptName:"替换雨声", findRegex:"/rain/gi", replaceString:"小雨", placement:[2], disabled:false};
  const preset = {id:"sample_rule", name:"雨声", prompts:[], prompt_order:[], regex_rules:[rule]};
  let saved;
  const page = await openApp(t, {api(url, req) {
    if (url.pathname === "/api/config") return {json:{active_preset_id:preset.id,theme_settings:{},voice_settings:{}}};
    if (url.pathname === "/api/presets") return {json:{presets:[preset]}};
    if (url.pathname === "/api/presets/sample_rule") {
      if (req.method()==="PUT") saved=req.postDataJSON();
      return {json:saved || preset};
    }
  }});
  await page.getByRole("button",{name:"设置",exact:true}).click();
  await selectSettingsTab(page,"preset");
  await page.getByText(/正则替换规则/).first().click({timeout:2500});
  await page.getByRole("checkbox",{name:/替换雨声/}).uncheck();
  await page.getByRole("button",{name:"保存预设",exact:true}).click();
  await t.waitFor(()=>assert.ok(saved));
  assert.deepEqual(saved.regex_rules,[{...rule,disabled:true}]);
});

test("the preset editor displays an unlimited soft reply length as a valid zero", async t => {
  const preset = {id: "sample_rule", name: "无字数上限", soft_content_char_limit: 0, max_tokens: 256,
    temperature: 1, top_p: 1, prompts: [], prompt_order: []};
  const page = await openApp(t, {api(url) {
    if (url.pathname === "/api/config") return {json: {
      active_character_id: "sample", active_preset_id: preset.id, theme_settings: {}, voice_settings: {},
    }};
    if (url.pathname === "/api/presets") return {json: {presets: [preset]}};
    if (url.pathname === "/api/presets/sample_rule") return {json: preset};
  }});
  await page.getByRole("button", {name: "设置", exact: true}).click();
  await selectSettingsTab(page, "preset");
  const limit = page.getByLabel(/口语字数上限/);
  assert.deepEqual(await limit.evaluate(field => [field.value, field.validity.valid]), ["0", true]);
});

test("resetting the portrait overrides a pending drag and a late upload", async t => {
  const {page, config} = await settingsApp(t);
  const upload = Promise.withResolvers();
  await page.route("**/api/themes/upload?**", async route => {
    await upload.promise;
    return route.fulfill({json: {url: "/late.png", label: "Late image"}});
  });
  await selectSettingsTab(page, "avatar");
  const started = page.waitForRequest(r => new URL(r.url()).pathname === "/api/themes/upload");
  await page.locator("#settings-panel input[type=file]").setInputFiles({
    name: "portrait.png", mimeType: "image/png", buffer: Buffer.from("wire fixture"),
  });
  await started;
  await page.getByLabel(/立绘大小缩放/).evaluate(input => {
    input.value = "90";
    input.dispatchEvent(new Event("input", {bubbles: true}));
    [...input.closest("[role=tabpanel]").querySelectorAll("button")].find(b => b.textContent === "重置全部形象设置").click();
  });
  upload.resolve();
  await page.getByText("自定义 2D 立绘已上传", {exact: true}).waitFor();
  // Leaving flushes pending writes. The following PATCH acts as a barrier on the config queue.
  await selectSettingsTab(page, "memory");
  await page.getByLabel("自动整理旧对话").check();
  await t.waitFor(() => assert.equal(config.memory_settings.auto_summarize, true));
  assert.deepEqual([config.theme_settings.cutout_scale, config.theme_settings.portrait_2d_url], [70, ""]);
});

for (const delayed of ["selection", "import"]) {
  test(`the last preset choice wins when an earlier ${delayed} finishes late`, async t => {
    const hold = Promise.withResolvers(), started = Promise.withResolvers();
    const rule = (id, name) => ({id, name, max_tokens: 256, soft_content_char_limit: 120,
      temperature: 1, top_p: 1, prompts: [], prompt_order: [], prompt_count: 0});
    const base = rule("base", "初始预设"), slow = rule("slow", "另一个预设"), copy = rule("copy", "海风");
    const config = {active_character_id: "sample", active_preset_id: "base", theme_settings: {}, voice_settings: {}};
    const session = {id: "session", character_id: "sample", preset_id: "base", active_branch_id: "branch"};
    let imported = false;
    const sessionEdits = [], configEdits = [];
    const page = await openApp(t, {async api(url, req) {
      if (url.pathname === "/api/config") {
        if (req.method() === "PATCH") configEdits.push(config.active_preset_id = req.postDataJSON().active_preset_id);
        return {json: config};
      }
      if (url.pathname === "/api/sessions") return {json: {sessions: [session]}};
      if (url.pathname === "/api/sessions/session") {
        if (req.method() === "PATCH") sessionEdits.push(session.preset_id = req.postDataJSON().preset_id);
        return {json: {session, active_branch_id: "branch", messages: [], branches: []}};
      }
      if (url.pathname === "/api/presets") return {json: {presets: imported ? [base, slow, copy] : [base, slow]}};
      if (url.pathname === "/api/presets/base") return {json: base};
      if (!["/api/presets/slow", "/api/presets/import_st"].includes(url.pathname)) return;
      const action = url.pathname.endsWith("slow") ? "selection" : "import";
      if (action === delayed) { started.resolve(); await hold.promise; }
      if (action === "import") imported = true;
      return {json: action === "import" ? copy : slow};
    }});
    await page.getByRole("button", {name: "设置", exact: true}).click();
    await selectSettingsTab(page, "preset");
    await page.getByRole("button", {name: "保存预设", exact: true}).waitFor();
    const select = async () => {
      await page.getByRole("button", {name: "当前启用预设"}).click();
      await page.getByRole("option", {name: /另一个预设/}).click();
    };
    const upload = () => page.locator("#settings-panel input[type=file]").setInputFiles({
      name: "海风.json", mimeType: "application/json", buffer: Buffer.from("{}"),
    });
    const later = delayed === "selection" ? copy : slow;
    await (delayed === "selection" ? select() : upload());
    await started.promise;
    await (delayed === "selection" ? upload() : select());
    await t.waitFor(() => assert.equal(config.active_preset_id, later.id));
    const resumed = page.waitForResponse(r => new URL(r.url()).pathname === (delayed === "selection" ? "/api/presets/slow" : "/api/presets/import_st"));
    hold.resolve();
    await (await resumed).finished();
    await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
    assert.equal(await page.locator("#settings-panel .apple-select-label").first().textContent(), later.name);
    assert.deepEqual(sessionEdits, [later.id]);
    assert.deepEqual(configEdits, [later.id]);
    if (delayed === "import") {
      await page.getByRole("button", {name: "当前启用预设"}).click();
      await page.getByRole("option", {name: /海风/}).waitFor();
    }
  });
}

test("closing the wardrobe saves the last slider change to its originating outfit", async t => {
  const outfit = {id: "coat", adapter_id: "unity_stage", name: "测试服装", available: true, default_tuning: {}};
  const writes = [];
  const page = await openApp(t, {api(url, req) {
    if (url.pathname === "/api/config") return {json: {active_character_id: "sample", voice_settings: {},
      theme_settings: {avatar_adapter_id: "unity_stage", avatar_manifest_id: "coat", bg_mode: "studio"}}};
    if (url.pathname === "/api/avatars") return {json: {adapters: [], manifests: [outfit]}};
    if (url.pathname === "/api/stage/outfits/coat/overrides" && req.method() === "PATCH") {
      writes.push([url.searchParams.get("pack"), req.postDataJSON()]);
      return {json: {outfit: {...outfit, tuning: req.postDataJSON()}}};
    }
  }});
  await page.getByRole("button", {name: "3D 形象与彩蛋设置"}).click();
  await page.getByRole("button", {name: /管理衣橱/}).click();
  await page.getByLabel(/左右位置/).fill("13");
  await page.keyboard.press("Escape");
  await page.getByRole("dialog", {name: "设置", exact: true}).waitFor({state: "hidden"});
  await t.waitFor(() => assert.deepEqual(writes, [["sample", {offset_x_pct: 13}]]), {timeout: 1800});
});
