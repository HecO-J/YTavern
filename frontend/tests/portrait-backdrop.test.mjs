import assert from "node:assert/strict";
import test from "node:test";
import {openApp} from "./support/browser.mjs";

test("compact screens skip the hidden avatar and request a bounded portrait", async t => {
  const urls = [];
  const page = await openApp(t, {viewport:{width:360,height:740},api(url) {
    if (url.pathname === "/api/characters/active") return {json:{id:"sample", display_name:"测试角色",app_title:"测试酒馆",
      cover_image_url:"/api/character/cover/sample",cutout_image_url:"/assets/pack/themes/shared/test.png"}};
    if (url.pathname === "/api/config") return {json:{active_character_id:"sample",voice_settings:{},
      theme_settings:{avatar_adapter_id:"portrait_2d",bg_mode:"studio",show_studio_cutout:true}}};
    if (url.pathname.includes("cover/sample") || url.pathname.endsWith("test.png")) {
      urls.push(url);
      return {contentType:"image/svg+xml",body:'<svg xmlns="http://www.w3.org/2000/svg" width="300" height="400"/>'};
    }
  }});
  await page.locator(".portrait-stage-img").evaluate(img=>img.decode());
  assert.equal(urls.some(u=>u.pathname.includes("cover/sample")), false);
  assert.equal(urls.find(u=>u.pathname.endsWith("test.png")).searchParams.get("preview"),"1152");
  await page.setViewportSize({width:390,height:844});
  await t.waitFor(()=>assert.ok(urls.some(u=>u.pathname.includes("cover/sample") && u.searchParams.get("preview")==="128")));
  await page.setViewportSize({width:1440,height:900});
  await t.waitFor(()=>assert.ok(urls.some(u=>u.pathname.endsWith("test.png") && !u.searchParams.has("preview"))));
  for (const viewport of [{width:844,height:390}, {width:768,height:1024}]) {
    await page.setViewportSize(viewport);
    await t.waitFor(async () => {
      const src = await page.locator(".portrait-stage-img").evaluate(img => img.src);
      assert.equal(new URL(src).searchParams.get("preview"), "1152");
    });
  }
});

test("narrow mini window reserves the face and two lines of input", async t => {
  const session = {id:"chat",title:"日常",character_id:"sample",active_branch_id:"main"};
  const page = await openApp(t, {viewport:{width:304,height:432}, desktop:true, init: () => {
    window.pywebview = {api:{get_window_state: async () => ({mode:"mini", always_on_top:false})}};
  },api(url) {
    if (url.pathname === "/api/sessions") return {json:{sessions:[session]}};
    if (url.pathname === "/api/sessions/chat") return {json:{session,messages:[],branches:[],active_branch_id:"main"}};
    if (url.pathname === "/api/config") return {json:{theme_settings:{avatar_adapter_id:"portrait_2d",bg_mode:"studio",
      show_studio_cutout:true},voice_settings:{}}};
  }});
  await page.locator('html[data-desktop-mode="mini"]').waitFor();
  await page.getByRole("button",{name:"2D 立绘自定义设置"}).waitFor();
  assert.equal(await page.locator(".avatar-mode-slider").isVisible(),false);
  const edit = page.locator(".composer-textarea");
  await edit.fill("这是一行文字\n这里还有第二行");
  assert.ok(await edit.evaluate(el=>el.clientHeight >= el.scrollHeight - 1));
  assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth <= innerWidth));
  await page.setViewportSize({width:380,height:540});
  await page.locator(".avatar-mode-slider").waitFor();
  await page.setViewportSize({width:260,height:240});
  await t.waitFor(async () => {
    assert.ok(await page.locator(".top-bar").evaluate(el => el.getBoundingClientRect().height <= 52));
    assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth <= innerWidth));
  });
  await page.getByRole("button", {name:"还原大窗"}).waitFor();
});

test("the default 2D portrait fills the backdrop, keeps the face clear and resets after customization", async t => {
  const cfg = {active_character_id: "sample", theme_settings: {
    avatar_adapter_id: "portrait_2d", bg_mode: "studio", show_studio_cutout: true, cutout_scale: 70,
  }, voice_settings: {}};
  const page = await openApp(t, {api(url, req) {
    if (url.pathname === "/api/config") {
      if (req.method() === "PATCH") Object.assign(cfg.theme_settings, req.postDataJSON().theme_settings);
      return {json: cfg};
    }
    if (url.pathname === "/api/themes") return {json: {packs: [], shared: {cutout_url: "/portrait.svg"},
      custom_portraits: [{id: "custom", label: "我的立绘", url: "/custom.svg"}]}};
    if (url.pathname.endsWith(".svg")) return {contentType: "image/svg+xml", body:
      '<svg xmlns="http://www.w3.org/2000/svg" width="3500" height="3766"><circle cx="1680" cy="460" r="240"/></svg>'};
  }});
  const art = page.locator(".portrait-stage-img");
  await art.evaluate(img => img.decode());
  for (const [width, height] of [[2048,1079], [1440,900], [1024,768], [844,390], [768,1024]]) {
    await page.setViewportSize({width, height});
    const box = await art.boundingBox();
    const track = await page.locator(".chat-track").boundingBox();
    const top = await page.locator(".top-bar").boundingBox();
    assert.ok(box.width > width * .7, "The artwork extends beneath the reading column");
    assert.ok(box.x < track.x + track.width);
    assert.ok(box.x + box.width * .38 > track.x + track.width, "The face stays clear of messages");
    assert.ok(box.y >= top.y + top.height && box.y < height * .3);
    if (width > height) assert.ok(box.y + box.height > height, "Crop below the viewport on landscape screens");
    assert.equal(await art.evaluate(img => getComputedStyle(img).pointerEvents), "none");
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth), width);
  }
  await page.setViewportSize({width: 390, height: 844});
  assert.ok((await art.boundingBox()).height <= 844 * .46);
  await page.setViewportSize({width: 380, height: 540});
  await page.evaluate(() => { document.documentElement.dataset.desktopMode = "mini"; });
  await t.waitFor(async () => {
    const box = await art.boundingBox();
    const bar = await page.locator(".top-bar").boundingBox();
    assert.ok(box.y >= bar.y + bar.height, "The mini window header leaves the head visible");
    assert.ok(Math.abs(box.x + box.width / 2 - 190) < 1);
  });
  await page.evaluate(() => { delete document.documentElement.dataset.desktopMode; });
  await page.setViewportSize({width: 1440, height: 900});
  const original = await art.boundingBox();
  await page.getByRole("button", {name: "2D 立绘自定义设置"}).click();
  const menu = page.getByRole("dialog", {name: "2D 立绘快捷设置"});
  await menu.getByLabel(/大小/).fill("45");
  await t.waitFor(async () => assert.ok((await art.boundingBox()).height < 900));
  await menu.getByRole("button", {name: "我的立绘"}).click();
  await t.waitFor(async () => {
    assert.equal(await art.getAttribute("src"), "/custom.svg");
    assert.equal((await art.boundingBox()).height, 405);
  });
  await menu.getByRole("button", {name: "重置 2D"}).click();
  await t.waitFor(async () => {
    assert.equal(await art.getAttribute("src"), "/portrait.svg");
    assert.deepEqual(await art.boundingBox(), original);
  });
});
