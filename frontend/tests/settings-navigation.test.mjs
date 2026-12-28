import assert from "node:assert/strict";
import test from "node:test";
import {openApp, selectSettingsTab} from "./support/browser.mjs";

test("a local GSV weight pair without a runtime asks for the engine and stays disabled", async t => {
  const page = await openApp(t, {api(url) {
    if (url.pathname === "/api/health") return {json:{is_ascii_path:true, tts_ready:false,
      tts_engines:{cosyvoice3:{installed:false}, gsv:{installed:false, weights_available:true}}}};
  }});
  await page.getByRole("button", {name:"设置", exact:true}).click();
  await selectSettingsTab(page, "voice");
  const choice = page.getByRole("button", {name:/GPT-SoVITS/});
  await choice.waitFor();
  assert.match(await choice.innerText(), /待关联/);
  assert.equal(await choice.isDisabled(), true);
  await page.getByText(/已找到当前角色的 GPT-SoVITS 权重/).waitFor();
});

test("coarse pointer settings expose V2 4-group navigation directly, keep keyboard flow and zero overflow", async t => {
  const page = await openApp(t, {hasTouch: true, viewport: {width:390, height:844}});
  const errors = [];
  page.on("pageerror", err => errors.push(err.message));
  await page.getByRole("button", {name:"设置", exact:true}).tap();
  const dialog = page.getByRole("dialog", {name:"设置"});
  const nav = dialog.getByRole("tablist", {name:"设置分区"});
  await nav.waitFor();
  const groups = await nav.locator(".settings-mobile-v2-group-label").allTextContents();
  assert.deepEqual(groups, ["常用", "设定", "聊天", "系统"]);
  const tabs = nav.getByRole("tab");
  assert.equal(await tabs.count(), 17);
  await tabs.filter({hasText:"上下文工作台"}).tap();
  await dialog.getByRole("tabpanel", {name:"上下文工作台"}).waitFor();
  await tabs.filter({hasText:"对话模型"}).tap();
  await dialog.getByRole("tabpanel", {name:"对话模型"}).waitFor();
  await page.keyboard.press("ArrowRight");
  await dialog.getByRole("tabpanel", {name:"语音朗读"}).waitFor();
  await page.keyboard.press("End");
  await dialog.getByRole("tabpanel", {name:"关于"}).waitFor();
  assert.ok(await tabs.filter({hasText:"关于"}).evaluate(el => document.activeElement === el));
  for (const width of [390, 360, 768, 390]) {
    await page.setViewportSize({width, height: 844});
    const fit = await dialog.evaluate(el => ({
      docOverflow: document.documentElement.scrollWidth > window.innerWidth,
      dlgOverflow: el.scrollWidth > el.clientWidth + 1,
    }));
    assert.deepEqual(fit, {docOverflow: false, dlgOverflow: false}, `mobile settings overflow at ${width}px`);
  }
  await page.keyboard.press("Escape");
  await dialog.waitFor({state:"hidden"});
  assert.deepEqual(errors, []);
});

test("desktop settings expose all 4 groups and 17 categories without scrolling and retain keyboard focus in a short window", async t => {
  const page = await openApp(t);
  const opener = page.getByRole("button", {name:"设置", exact:true});
  await opener.click();
  const dialog = page.getByRole("dialog", {name:"设置"});
  const rail = dialog.getByRole("tablist", {name:"设置分区"});
  const groups = await rail.locator(".settings-nav-group-label").allTextContents();
  assert.deepEqual(groups, ["常用", "设定", "聊天", "系统"]);
  const tabs = await rail.getByRole("tab").allTextContents();
  assert.deepEqual(tabs, [
    "主题", "人物形象", "对话模型", "语音朗读", "音乐库",
    "预设", "角色档案", "世界设定", "我的人设",
    "高级交互", "对话管理", "记忆", "上下文工作台",
    "远程访问", "插件管理", "诊断", "关于",
  ]);
  const first = rail.getByRole("tab", {name:"主题"});
  const last = rail.getByRole("tab", {name:"关于"});
  for (const [width,height] of [[1440,900],[1024,768],[1920,900]]) {
    await page.setViewportSize({width,height});
    await rail.waitFor();
    const dimensions = await rail.evaluate(node => [node.clientHeight, node.scrollHeight, node.scrollTop]);
    assert.ok(dimensions[1] <= dimensions[0]+1, `section list is taller than its viewport at ${width}×${height}: ${dimensions}`);
    assert.equal(dimensions[2],0);
    assert.ok(await last.evaluate(el => {
      const r = el.getBoundingClientRect();
      return document.elementFromPoint(r.x+r.width/2,r.y+r.height/2)?.closest("button") === el;
    }));
  }
  await first.focus();
  await page.keyboard.press("End");
  await t.waitFor(async () => assert.equal(await last.getAttribute("aria-selected"), "true"));
  const chooser = dialog.getByRole("combobox", {name:"设置分区"});
  await page.setViewportSize({width:1280,height:600});
  await chooser.waitFor();
  assert.equal(await rail.count(),0);
  await t.waitFor(async () => assert.ok(await chooser.evaluate(el => el===document.activeElement)));
  assert.equal(await chooser.inputValue(),"about");
  await chooser.selectOption("character_visual");
  await page.setViewportSize({width:1440,height:900});
  const avatarCat = rail.getByRole("tab", {name:"人物形象"});
  await t.waitFor(async () => assert.ok(await avatarCat.evaluate(el => el===document.activeElement)));
  await page.keyboard.press("Home");
  await t.waitFor(async () => assert.equal(await first.getAttribute("aria-selected"), "true"));
  const field = dialog.getByRole("group",{name:"明暗模式"}).getByRole("button").first();
  await field.focus();
  await page.setViewportSize({width:390,height:844});
  await chooser.waitFor();
  assert.equal(await rail.count(),0);
  assert.ok(await field.evaluate(el => el===document.activeElement));
  await page.keyboard.press("Escape");
  await dialog.waitFor({state:"hidden"});
  assert.ok(await opener.evaluate(el => el===document.activeElement));
});

test("settings categories, sub-tabs, usage guide and mobile viewports keep zero horizontal overflow", async t => {
  const edits = [];
  const page = await openApp(t,{api(url,req) {
    if (url.pathname==="/api/config" && req.method()==="PATCH") edits.push(req.postDataJSON());
    if (url.pathname==="/api/songs") return {json:{songs:[]}};
    if (url.pathname==="/api/themes") return {json:{packs:[],shared:{cutout_url:"/portrait.svg"}}};
    if (url.pathname==="/portrait.svg") return {contentType:"image/svg+xml",body:'<svg xmlns="http://www.w3.org/2000/svg" width="64" height="96"/>'};
  }});
  const open = page.getByRole("button",{name:"设置",exact:true});
  const dialog = page.getByRole("dialog",{name:"设置"});
  const pane = dialog.getByRole("tabpanel");
  let reopened = false;
  for (const [width,height] of [[1440,900],[1024,768],[1920,900],[768,1024],[390,844],[360,844],[844,390]]) {
    await page.setViewportSize({width,height});
    await open.click();
    const small = width<=768 || height<=760;
    const chooser = dialog.getByRole("combobox",{name:"设置分区"});
    const select = async (id,name) => {
      await selectSettingsTab(page, id);
      await t.waitFor(async () => assert.equal(await pane.getAttribute("aria-label"),name));
      assert.ok(await pane.evaluate(el=>el.scrollWidth <= el.clientWidth+1), `${id} overflowed at ${width}×${height}`);
    };
    if (reopened) {
      // During an exit transition showModal can focus the already-mounted search button.
      await t.waitFor(async () => assert.ok(await dialog.evaluate(el =>
        el.contains(document.activeElement) && document.activeElement.matches(":enabled:focus") &&
        document.activeElement.offsetWidth > 0)));
    } else {
      await t.waitFor(async () => assert.ok(await (small ? chooser : dialog.getByRole("tab",{name:"主题"}))
        .evaluate(el=>el===document.activeElement)));
    }
    assert.equal(await pane.getAttribute("aria-label"), reopened ? "演唱曲库" : "外观与阅读");
    assert.ok(await pane.evaluate(el=>el.scrollWidth <= el.clientWidth+1), `open overflowed at ${width}×${height}`);
    if (reopened) await select("interface","外观与阅读");
    reopened = true;
    assert.equal(await pane.getByRole("group",{name:"选择壁纸"}).count(),0);
    // Usage guide starts collapsed and expands cleanly on click
    const guideBtn = pane.getByRole("button",{name:"使用说明"});
    assert.equal(await guideBtn.getAttribute("aria-expanded"),"false");
    await guideBtn.click();
    assert.equal(await guideBtn.getAttribute("aria-expanded"),"true");
    assert.ok(await pane.evaluate(el=>el.scrollWidth <= el.clientWidth+1), `guide overflowed at ${width}×${height}`);
    await guideBtn.click();
    assert.equal(await guideBtn.getAttribute("aria-expanded"),"false");

    await select("background","背景壁纸");
    await pane.getByRole("group",{name:"选择壁纸"}).waitFor();
    await select("stage","3D 形象");
    await pane.getByText("导入 VRM 服装",{exact:true}).waitFor();
    await pane.evaluate(el=>{el.scrollTop=el.scrollHeight;});
    await select("avatar","2D 立绘");
    assert.equal(await pane.evaluate(el=>el.scrollTop),0);
    await pane.getByRole("combobox",{name:"单独选择立绘"}).waitFor();
    await select("bgm","背景音乐");
    await pane.getByRole("region",{name:"背景音乐"}).waitFor();
    assert.equal(await pane.getByText("语音引擎",{exact:true}).count(),0);
    // Switching sub-tabs dynamically switches the formal usage guide content
    await pane.getByRole("button",{name:"使用说明"}).click();
    await pane.getByRole("region",{name:"背景音乐使用说明"}).waitFor();
    assert.match(await pane.locator(".settings-guide-panel").innerText(), /导入音乐/);
    await select("songs","演唱曲库");
    await pane.getByRole("region",{name:"演唱曲库",exact:true}).waitFor();
    await pane.getByRole("region",{name:"演唱曲库使用说明",exact:true}).waitFor();
    assert.match(await pane.locator(".settings-guide-panel").innerText(), /字字对轴/);
    await pane.getByRole("button",{name:"使用说明"}).click();
    await page.keyboard.press("Escape");
    await dialog.waitFor({state:"hidden"});
    assert.ok(await open.evaluate(el=>el===document.activeElement));
  }
  assert.deepEqual(edits,[]);
});

test("activating and hiding the portrait via the unified switch preserves the wallpaper choice", async t => {
  const config = {theme_settings:{avatar_adapter_id:"portrait_2d",bg_mode:"wallpaper",show_studio_cutout:false},voice_settings:{}};
  const page=await openApp(t,{api(url,req) {
    if (url.pathname==="/api/config") {
      if (req.method()==="PATCH") Object.assign(config.theme_settings,req.postDataJSON().theme_settings);
      return {json:config};
    }
  }});
  await page.getByRole("button",{name:"设置",exact:true}).click();
  await selectSettingsTab(page, "avatar");
  const visible = page.getByRole("checkbox",{name:"显示立绘",exact:true});
  assert.equal(await visible.isChecked(), false);
  await visible.check();
  await t.waitFor(()=>assert.equal(config.theme_settings.bg_mode,"studio"));
  await t.waitFor(async()=>assert.ok(await visible.isChecked()));
  await visible.uncheck();
  await t.waitFor(()=>assert.equal(config.theme_settings.bg_mode,"wallpaper"));
});

test("glossary term tips open on click without toggling enclosing checkboxes and dismiss cleanly", async t => {
  const config = {
    theme_settings: { avatar_adapter_id: "portrait_2d", bg_mode: "plain" },
    voice_settings: { auto_play: true, cosyvoice_breath_enabled: false, natural_breath_enabled: true },
    active_preset_id: "default",
    active_provider_id: "deepseek",
    active_model_id: "deepseek-chat",
  };
  const page = await openApp(t, {
    api(url) {
      if (url.pathname === "/api/config") return { json: config };
      if (url.pathname === "/api/presets") return { json: { presets: [{ id: "default", name: "默认预设", prompt_count: 1 }] } };
      if (url.pathname === "/api/presets/default") {
        return {
          json: {
            id: "default",
            name: "默认预设",
            temperature: 0.8,
            top_p: 0.95,
            max_tokens: 1024,
            squash_system_messages: false,
            prompts: [{ identifier: "main", name: "主指令", content: "hi" }],
            prompt_order: [{ character_id: 100001, order: [{ identifier: "main", enabled: true }] }],
          },
        };
      }
    },
  });
  await page.getByRole("button", { name: "设置", exact: true }).click();
  await selectSettingsTab(page, "preset");
  const pane = page.getByRole("dialog", { name: "设置" }).getByRole("tabpanel");
  const squashCheckbox = pane.getByRole("checkbox", { name: "合并相邻指令" });
  await squashCheckbox.waitFor();
  assert.equal(await squashCheckbox.isChecked(), false);

  const termBtn = pane.locator(".term-tip-trigger", { hasText: "合并相邻指令" });
  await termBtn.click();
  const popoverId = await termBtn.getAttribute("aria-controls");
  assert.ok(popoverId);
  const tip = page.locator(`#${popoverId}`);
  await tip.waitFor({ state: "visible" });
  assert.match(await tip.innerText(), /系统说明/);
  assert.equal(await squashCheckbox.isChecked(), false, "Clicking inline TermTip inside <label> must not toggle checkbox");

  await page.keyboard.press("Escape");
  await tip.waitFor({ state: "hidden" });
});
