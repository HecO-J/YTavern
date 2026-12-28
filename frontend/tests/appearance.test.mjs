import test from "node:test";
import assert from "node:assert/strict";
import { openApp, selectSettingsTab } from "./support/browser.mjs";

test("first launch uses the light ephemera theme and respects saved reading preferences", async t => {
  const theme = {};
  const page = await openApp(t, { api(url, req) {
    if (url.pathname !== "/api/config") return;
    if (req.method() === "PATCH") Object.assign(theme, req.postDataJSON().theme_settings);
    return {json: {theme_settings: theme, voice_settings: {}}};
  }});
  const appearance = () => page.evaluate(() => {
    const {dataset, style} = document.documentElement;
    return [dataset.uiStyle, dataset.theme, dataset.accent, dataset.layout, dataset.topBar,
      ...["--chat-font-size", "--chat-max-width", "--bubble-radius", "--bubble-opacity"].map(k => style.getPropertyValue(k))];
  });
  assert.deepEqual(await appearance(), ["ephemera", "light", "apple_blue", "bubble", "pinned", "15px", "840px", "19px", "0.88"]);
  await page.getByRole("button", {name:"设置", exact:true}).click();
  assert.equal(await page.getByRole("button", {name:/素笺/}).getAttribute("aria-pressed"), "true");
  assert.equal(await page.getByRole("slider", {name:"正文字号"}).inputValue(), "15");
  assert.equal(await page.getByRole("slider", {name:"气泡圆角"}).inputValue(), "19");
  await page.getByRole("button", {name:/清朗/}).click();
  await t.waitFor(() => assert.equal(theme.ui_style, "classic"));
  Object.assign(theme, {appearance:"dark", accent_color_id:"sage", font_size_px:17, bubble_radius_px:22});
  await page.reload();
  await t.waitFor(async () => assert.deepEqual(await appearance(),
    ["classic", "dark", "sage", "bubble", "pinned", "17px", "840px", "22px", "0.88"]));
  assert.equal(await page.evaluate(() => localStorage.getItem("ytavern_ui_style")), "classic");
});

test("wallpaper shows through the chat column while message text keeps contrast", async t => {
  const wallpaper = "/assets/themes/check.svg";
  const session = {id: "sample-chat", character_id: "sample", active_branch_id: "main"};
  const messages = ["user", "assistant"].map((role, seq) => ({
    id: role, role, seq, active_swipe_index: 0, swipes: [{id: role, display_text: "测试消息", segments: []}],
  }));
  const config = {active_character_id: "sample", voice_settings: {}, theme_settings: {
    appearance: "system", bg_mode: "wallpaper", bg_image_url: wallpaper, bg_opacity: 1, scrim_opacity: .78,
  }};
  const page = await openApp(t, {init: () => {
    window.initialWallpaperFades = 0;
    document.addEventListener("transitionrun", event => {
      if (event.target.matches(".bg-canvas-layer img") && event.propertyName === "opacity") {
        window.initialWallpaperFades++;
      }
    }, true);
  }, api(url, req) {
    if (url.pathname === "/api/sessions") return {json: {sessions: [session]}};
    if (url.pathname === "/api/sessions/sample-chat") return {json: {session, messages, branches: [], active_branch_id: "main"}};
    if (url.pathname === "/api/config") {
      if (req.method() === "PATCH") Object.assign(config.theme_settings,req.postDataJSON().theme_settings);
      return {json: config};
    }
    if (url.pathname === wallpaper) return {contentType: "image/svg+xml", body:
      '<svg xmlns="http://www.w3.org/2000/svg" width="80" height="80"><rect width="80" height="80" fill="#254757"/><path d="M0 0L80 80H0" fill="#f2d9a8"/></svg>'};
  }});
  await page.locator(".role-assistant .bubble-text").waitFor();
  await page.locator(".bg-canvas-layer img").evaluate(img => img.decode());
  for (const colorScheme of ["light", "dark"]) {
    await page.emulateMedia({colorScheme});
    await page.waitForFunction(mode => document.documentElement.dataset.theme === mode, colorScheme);
    for (const viewport of [{width:1440, height:900}, {width:390, height:844}]) {
      await page.setViewportSize(viewport);
      const clip = {x: 6, y: Math.round(viewport.height * .48), width: 55, height: 30};
      const scene = await page.screenshot({clip});
      const onlyWallpaper = await page.addStyleTag({content: ".app-shell > :not(.bg-canvas-layer) {visibility:hidden!important}"});
      const bare = await page.screenshot({clip});
      await onlyWallpaper.evaluate(style => style.remove());
      assert.deepEqual(scene, bare, "The free space between bubbles must show the original wallpaper.");
      assert.equal(await page.evaluate(() => window.initialWallpaperFades), 0, "First paint uses the saved opacity");
    }
    const minimum = await page.evaluate(() => {
      const ctx = document.createElement("canvas").getContext("2d", {willReadFrequently:true});
      function luminance(...layers) {
        for (const color of layers) { ctx.fillStyle = color; ctx.fillRect(0,0,1,1); }
        const rgb = [...ctx.getImageData(0,0,1,1).data].slice(0,3).map(byte => {
          const value = byte / 255;
          return value <= .04045 ? value / 12.92 : ((value + .055) / 1.055) ** 2.4;
        });
        return .2126*rgb[0] + .7152*rgb[1] + .0722*rgb[2];
      }
      let lowest = {ratio: Infinity, field: ""};
      for (const uiStyle of ["classic","porcelain","starlight","ephemera"]) {
        document.documentElement.dataset.uiStyle = uiStyle;
        for (const accent of ["apple_blue","crimson","yousa_gold","sage","indigo"]) {
          document.documentElement.dataset.accent = accent;
          for (const bubble of document.querySelectorAll(".bubble")) {
            for (const wall of ["#fff", "#000"]) {
              const bg = luminance(wall, getComputedStyle(bubble).backgroundColor);
              for (const node of bubble.querySelectorAll(".bubble-text, .floor-meta span")) {
                const fg = luminance(getComputedStyle(node).color);
                const ratio = (Math.max(bg,fg)+.05) / (Math.min(bg,fg)+.05);
                if (ratio < lowest.ratio) lowest = {ratio, field: [uiStyle, accent, wall, node.textContent].join(" ")};
              }
            }
          }
        }
      }
      document.documentElement.dataset.uiStyle = "ephemera";
      document.documentElement.dataset.accent = "apple_blue";
      return lowest;
    });
    t.diagnostic(colorScheme + " minimum contrast " + minimum.ratio.toFixed(2) + " (" + minimum.field + ")");
    assert.ok(minimum.ratio >= 4.5);
  }
  await page.getByRole("button", {name:"设置",exact:true}).click();
  const opacity = page.getByRole("slider", {name:"气泡底色浓度"});
  await opacity.focus();
  await page.keyboard.press("End");
  await t.waitFor(() => assert.equal(config.theme_settings.scrim_opacity, .96));
  await page.reload();
  await page.waitForFunction(() => document.documentElement.style.getPropertyValue("--bubble-opacity") === "0.96");
});

test("portrait themes apply costume, background and palette together; manual choices and the original stay available", async t => {
  const asset = name => "/assets/themes/" + name + ".svg?pack=sample";
  const packs = ["light", "dark"].map(mode => ({id: mode, name: mode, themeMode: mode, wallpaper_url: asset(mode),
    alt_wallpapers: [], focalPoint: "50% 45%"}));
  const theme = {id: "harbour", name: "海港灯火", outfit_name: "海港制服", portrait_url: asset("uniform"),
    wallpaper_url: asset("port"), thumbnail_url: asset("preview"), themeMode: "dark", accent_color_id: "indigo", focalPoint: "72% 46%"};
  const cfg = {active_character_id: "sample", active_theme_id: "light", theme_settings: {appearance: "system",
    avatar_adapter_id: "portrait_2d", avatar_manifest_id: "last-3d", bg_mode: "clean"}, voice_settings: {}};
  const page = await openApp(t, {viewport: {width: 390, height: 844}, api(url, req) {
    if (url.pathname === "/api/config") {
      if (req.method() === "PATCH") {
        const patch = req.postDataJSON();
        Object.assign(cfg.theme_settings, patch.theme_settings);
        if (patch.active_theme_id) cfg.active_theme_id = patch.active_theme_id;
      }
      return {json: cfg};
    }
    if (url.pathname === "/api/themes") return {json: {packs, shared: {cutout_url: asset("original")},
      portrait_themes: [theme], custom_portraits: [{id:"sketch",label:"自定义立绘",url:asset("sketch")}]}};
    if (url.pathname.startsWith("/assets/themes/")) return {contentType:"image/svg+xml",
      body:'<svg xmlns="http://www.w3.org/2000/svg" width="200" height="380"><rect width="200" height="380" fill="tan"/></svg>'};
  }});
  const settings = page.getByRole("button", {name:"设置",exact:true});
  await settings.click();
  const choice = page.getByRole("button", {name:/海港灯火 海港制服/});
  let received, resume;
  const uploadStarted = new Promise(resolve => { received = resolve; });
  const uploadReleased = new Promise(resolve => { resume = resolve; });
  await page.route("**/api/themes/upload?**", async route => {
    received(new URL(route.request().url()).searchParams.get("pack"));
    await uploadReleased;
    await route.fulfill({json: {url: asset("uploaded"), label: "uploaded"}});
  });
  await selectSettingsTab(page, "background");
  await page.locator(".wallpaper-upload input").setInputFiles({
    name: "wall.png", mimeType: "image/png", buffer: Buffer.from("image fixture"),
  });
  assert.equal(await uploadStarted, "sample");
  await selectSettingsTab(page, "avatar");
  const sets = page.locator("summary").filter({hasText:"立绘套装"});
  assert.equal(await choice.count(),0);
  const position = page.getByRole("slider",{name:/水平位置偏移/});
  assert.ok(await position.evaluate((el,summaryText) => [...document.querySelectorAll("summary")].some(summary =>
    summary.textContent.includes(summaryText) && !!(el.compareDocumentPosition(summary) & Node.DOCUMENT_POSITION_FOLLOWING)), "立绘套装"));
  await sets.focus();
  await page.keyboard.press("Enter");
  await choice.focus();
  await page.keyboard.press("Enter");
  const art = page.locator(".portrait-stage-img");
  await t.waitFor(async () => {
    assert.equal(await art.getAttribute("src"), theme.portrait_url);
    assert.equal(await page.locator(".bg-canvas-layer img").getAttribute("src"), theme.wallpaper_url);
    assert.equal(await choice.getAttribute("aria-pressed"), "true");
  });
  assert.equal(cfg.theme_settings.avatar_manifest_id, "last-3d");
  resume();
  await page.getByText("壁纸已上传", {exact:true}).waitFor();
  assert.equal(cfg.theme_settings.bg_image_url, theme.wallpaper_url);
  assert.equal(await page.locator("html").getAttribute("data-accent"), "indigo");
  assert.equal(await page.locator("html").getAttribute("data-theme"), "dark");
  assert.ok((await art.boundingBox()).height <= 844 * .46 + 1);
  await page.evaluate(() => { document.documentElement.dataset.desktopMode = "mini"; });
  await t.waitFor(async () => {
    const box = await art.boundingBox();
    assert.ok(Math.abs(box.x + box.width / 2 - 195) < 2);
    assert.ok(box.height <= 844 * .65 + 1);
  });
  await page.reload();
  await art.waitFor();
  assert.equal(await art.getAttribute("src"), theme.portrait_url);
  await settings.click();
  await page.getByRole("button", {name:"海棠红",exact:true}).click();
  await selectSettingsTab(page, "avatar");
  await sets.click();
  await t.waitFor(async () => assert.equal(await choice.getAttribute("aria-pressed"), "false"));
  assert.equal(await art.getAttribute("src"), theme.portrait_url);
  await selectSettingsTab(page, "avatar");
  await page.getByRole("combobox",{name:"单独选择立绘"}).selectOption({label:"自定义立绘"});
  await t.waitFor(async () => assert.equal(await art.getAttribute("src"), asset("sketch")));
  await selectSettingsTab(page, "interface");
  await page.getByRole("button", {name:"跟随系统", exact:true}).click();
  await selectSettingsTab(page, "avatar");
  if (!await sets.evaluate(el => el.closest("details").open)) {
    await sets.focus();
    await page.keyboard.press("Space");
  }
  await page.getByRole("button", {name:"恢复默认套装", exact:true}).press("Enter");
  await t.waitFor(async () => assert.equal(await art.getAttribute("src"), asset("original")));
  assert.equal(cfg.theme_settings.appearance, "system");
  assert.equal(cfg.theme_settings.bg_image_url, "");
  assert.equal(cfg.theme_settings.accent_color_id, "apple_blue");
});

test("leaving a slow theme save for the portrait picker preserves the newer portrait and the theme background", async t => {
  const cfg = {active_character_id: "sample", theme_settings: {bg_mode: "clean", avatar_adapter_id: "portrait_2d"}, voice_settings: {}};
  const pack = {id: "light", themeMode: "light", alt_wallpapers: [], wallpaper_url: "/base"};
  const theme = {id: "garden", name: "花园", portrait_url: "/blossom", wallpaper_url: "/garden", themeMode: "light", accent_color_id: "sage"};
  let receive, release;
  const firstStarted = new Promise(resolve => { receive = resolve; });
  const held = new Promise(resolve => { release = resolve; });
  const patches = [];
  const page = await openApp(t, {api: async (url, req) => {
    if (url.pathname === "/api/config") {
      if (req.method() === "PATCH") {
        const patch = req.postDataJSON().theme_settings;
        patches.push(patch);
        if (patches.length === 1) { receive(); await held; }
        Object.assign(cfg.theme_settings, patch);
      }
      return {json: cfg};
    }
    if (url.pathname === "/api/themes") return {json:{packs:[pack], portrait_themes:[theme],
      shared:{cutout_url:"/original", pet_waist_url:"/waist"}}};
  }});
  await page.getByRole("button",{name:"设置",exact:true}).click();
  await selectSettingsTab(page, "avatar");
  await page.locator("summary").filter({hasText:"立绘套装"}).click();
  await page.getByRole("group",{name:"选择立绘套装"}).getByRole("button",{name:"花园",exact:true}).click();
  await firstStarted;
  await selectSettingsTab(page, "background");
  await selectSettingsTab(page, "avatar");
  await page.getByRole("combobox",{name:"单独选择立绘"}).selectOption({label:"半身 Q 版立绘"});
  release();
  await t.waitFor(() => assert.equal(cfg.theme_settings.portrait_2d_url, "/waist"));
  assert.equal(cfg.theme_settings.bg_image_url, "/garden");
  assert.equal(cfg.theme_settings.accent_color_id, "sage");
  assert.deepEqual(patches[1], {portrait_2d_url:"/waist", show_studio_cutout:true});
});

test("day and night follows local boundaries and keeps manual choices after wake or reload", async t => {
  const theme = {appearance:"light", bg_mode:"wallpaper", bg_image_url:""};
  const packs = ["light","dark"].map(mode => ({
    id:mode, themeMode:mode, wallpaper_url:`/assets/themes/${mode}.svg?pack=sample`,
    wallpaper_label:mode+"默认壁纸", alt_wallpapers:[], focalPoint:mode === "light" ? "68% 46%" : "50% 45%",
  }));
  const custom = "/assets/custom_themes/mine.svg?pack=sample";
  const writes = [];
  const page = await openApp(t, {viewport:{width:390,height:844}, api(url,req) {
    if (url.pathname === "/api/config") {
      if (req.method()==="PATCH") {
        const patch = req.postDataJSON().theme_settings;
        writes.push(patch);
        Object.assign(theme,patch);
      }
      return {json:{active_character_id:"sample", theme_settings:theme, voice_settings:{}}};
    }
    if (url.pathname === "/api/themes") return {json:{packs,shared:{},custom_wallpapers:[{id:"mine",label:"我的壁纸",url:custom}]}};
    if (url.pathname.endsWith(".svg")) return {contentType:"image/svg+xml",body:'<svg xmlns="http://www.w3.org/2000/svg" width="24" height="24"/>'};
  }});
  const local = (hour,minute=0) => page.evaluate(([h,m])=>new Date(2026,5,3,h,m).getTime(), [hour,minute]);
  await page.emulateMedia({colorScheme:"dark", reducedMotion:"reduce"});
  await page.clock.install({time:await local(6,58)});
  await page.clock.pauseAt(await local(6,59));
  const settings=page.getByRole("button",{name:"设置",exact:true});
  const modes=page.getByRole("group",{name:"明暗模式"});
  const clock=modes.getByRole("button",{name:"昼夜氛围",exact:true});
  const wall=page.locator(".bg-canvas-layer img");
  async function check(mode, url=packs.find(p=>p.id===mode).wallpaper_url) {
    await t.waitFor(async()=>{
      assert.equal(await page.locator("html").getAttribute("data-theme"),mode);
      assert.equal(await wall.getAttribute("src"),url);
    });
  }
  await check("light");
  await settings.click();
  await clock.click();
  await check("dark");
  assert.equal(await clock.getAttribute("aria-pressed"),"true");
  assert.ok(await modes.evaluate(el=>el.scrollWidth<=el.clientWidth+1));
  await selectSettingsTab(page,"background");
  await page.clock.fastForward(60_000);
  await check("light");
  assert.equal(await page.getByRole("button",{name:"light默认壁纸"}).getAttribute("aria-pressed"),"true");
  await page.clock.fastForward(12*60*60_000);
  await check("dark");
  assert.equal(await page.getByRole("button",{name:"dark默认壁纸"}).getAttribute("aria-pressed"),"true");
  assert.deepEqual(writes,[{appearance:"day_night"}]);
  await page.getByRole("button",{name:"我的壁纸"}).click();
  await check("dark",custom);
  await page.clock.setSystemTime(await local(12));
  await page.evaluate(()=>window.dispatchEvent(new Event("desktopvisibilitychange")));
  await check("light",custom);
  await page.clock.resume();
  await page.reload();
  await check("light",custom);
  assert.equal(theme.appearance,"day_night");
  const toggle=page.locator(".theme-toggle");
  assert.match(await toggle.getAttribute("title"),/昼夜氛围/);
  await toggle.click();
  await t.waitFor(()=>assert.equal(theme.appearance,"dark"));
  await check("dark",custom);
  await page.clock.fastForward(20*60*60_000);
  await check("dark",custom);
  await settings.click();
  await clock.click();
  await check("light",custom);
  await modes.getByRole("button",{name:"跟随系统"}).click();
  await check("dark",custom);
  assert.equal(theme.bg_image_url,custom);
});

test("default, solid and custom wallpaper selections agree with the canvas across system appearance changes", async t => {
  let cfg = {active_character_id: "sample", active_theme_id: "light", theme_settings: {
    appearance: "system", bg_image_url: "", bg_mode: "wallpaper", avatar_adapter_id: "portrait_2d",
  }, voice_settings: {}};
  const full = key => "/assets/themes/" + key + ".webp?pack=sample";
  const theme = mode => ({id: mode, name: mode, themeMode: mode, wallpaper_url: full(mode), wallpaper_label: mode + "默认壁纸",
    alt_wallpapers: mode === "dark" ? [{id: "river", label: "河岸", url: full("light")}] : [], focalPoint: "68% 46%"});
  const page = await openApp(t, {api(url,req) {
    if (url.pathname === "/api/config") {
      if (req.method() === "PATCH") cfg = {...cfg, theme_settings: {...cfg.theme_settings, ...req.postDataJSON().theme_settings}};
      return {json: cfg};
    }
    if (url.pathname === "/api/themes") return {json: {packs: [theme("light"), theme("dark")], shared: {},
      custom_wallpapers:[{id:"custom",label:"我的壁纸",url:full("custom")}] }};
  }});
  await page.emulateMedia({colorScheme: "light"});
  await page.getByRole("button",{name:"设置",exact:true}).click();
  await selectSettingsTab(page, "background");
  const gallery = page.getByRole("group",{name:"选择壁纸"});
  assert.equal(await gallery.getByRole("button",{name:"light默认壁纸"}).getAttribute("aria-pressed"),"true");
  assert.equal(await page.locator(".bg-canvas-layer img").evaluate(el => getComputedStyle(el).objectPosition), "68% 46%");
  await page.emulateMedia({colorScheme:"dark"});
  await page.waitForFunction(()=>document.querySelector(".bg-canvas-layer img")?.src.includes("dark.webp"));
  assert.equal(await gallery.getByRole("button",{name:"dark默认壁纸"}).getAttribute("aria-pressed"),"true");
  await gallery.getByRole("button",{name:"河岸"}).click();
  await page.waitForFunction(()=>document.querySelector(".bg-canvas-layer img")?.src.includes("light.webp"));
  assert.equal(await gallery.getByRole("button",{name:"河岸"}).getAttribute("aria-pressed"),"true");
  await gallery.getByRole("button",{name:"纯色"}).click();
  await page.waitForFunction(()=>!document.querySelector(".bg-canvas-layer"));
  await gallery.getByRole("button",{name:"我的壁纸"}).click();
  await page.waitForFunction(()=>document.querySelector(".bg-canvas-layer img")?.src.includes("custom.webp"));
  await page.emulateMedia({colorScheme:"light"});
  await page.waitForFunction(()=>document.documentElement.dataset.theme==="light");
  assert.match(await page.locator(".bg-canvas-layer img").getAttribute("src"), /custom.webp/);

  const picker=page.getByRole("button",{name:"壁纸大小"});
  await picker.focus(); await page.keyboard.press("ArrowDown"); await page.keyboard.press("End");
  await page.keyboard.press("Enter");
  await t.waitFor(()=>assert.equal(cfg.theme_settings.bg_fit,"contain"));
  assert.ok(await picker.evaluate(el=>el===document.activeElement));
  await picker.click(); await page.keyboard.press("Escape");
  assert.equal(await picker.getAttribute("aria-expanded"),"false");
  assert.ok(await page.getByRole("dialog",{name:"设置"}).isVisible());
});

test("a legacy Unity scene can switch between wallpaper only and character only", async t => {
  let cfg = {theme_settings: {appearance: "light", avatar_adapter_id: "unity_stage", bg_mode: "wallpaper",
    bg_image_url: "/assets/themes/river.webp", show_studio_cutout: true}, voice_settings: {}};
  const page = await openApp(t, {api(url, req) {
    if (url.pathname === "/api/config") {
      if (req.method() === "PATCH") cfg = {...cfg, theme_settings:{...cfg.theme_settings, ...req.postDataJSON().theme_settings}};
      return {json: cfg};
    }
  }});
  await page.locator(".studio-cutout-layer").waitFor({state:"attached"});
  await page.getByRole("button",{name:"设置",exact:true}).click();
  await selectSettingsTab(page, "background");
  const picker = page.getByRole("button",{name:"背景样式"});
  await picker.click(); await page.getByRole("option",{name:"只看壁纸"}).click();
  await page.locator(".studio-cutout-layer").waitFor({state:"detached"});
  assert.equal(cfg.theme_settings.show_studio_cutout,false);
  await picker.click(); await page.getByRole("option",{name:"只看立绘"}).click();
  await page.locator(".bg-canvas-layer").waitFor({state:"detached"});
  assert.equal(await page.locator(".studio-cutout-layer").count(),1);
  await picker.click(); await page.getByRole("option",{name:"只看壁纸"}).click();
  await page.locator(".bg-canvas-layer img").waitFor({state:"attached"});
  assert.equal(await page.locator(".studio-cutout-layer").count(),0);
});
