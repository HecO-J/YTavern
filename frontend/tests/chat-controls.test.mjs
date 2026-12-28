import assert from "node:assert/strict";
import test from "node:test";
import { openApp, selectSettingsTab } from "./support/browser.mjs";

test("bulk quick replies reject invalid backups as a whole and preserve label-only entries and extensions", async t => {
  const writes = [], errors = [];
  const config = {active_character_id:"sample", theme_settings:{avatar_adapter_id:"portrait_2d"},
    voice_settings:{}, quick_replies:["原有回复"]};
  const page = await openApp(t, {api(url, req) {
    if (url.pathname !== "/api/config") return;
    if (req.method() === "PATCH") {
      config.quick_replies = req.postDataJSON().quick_replies;
      writes.push(config.quick_replies);
    }
    return {json:config};
  }});
  page.on("pageerror", err => errors.push(err.message));
  await page.locator(".top-settings").click();
  await selectSettingsTab(page, "quick");
  await page.getByRole("button", {name:"批量编辑", exact:true}).click();
  const box = page.getByPlaceholder("每行写一条回复，也可以粘贴备份内容");
  const save = page.getByRole("button", {name:"保存回复", exact:true});
  for (const data of [["不能部分写入", null], [{}], [{text:"正文", extensions:[]}], []]) {
    await box.fill(JSON.stringify(data));
    await save.click();
  }
  const extensions = {example:{level:1}};
  await box.fill(JSON.stringify([{label:"仅标题"}, {text:"正文", extensions}, "纯文本"]));
  await save.click();
  await page.getByText("批量快捷回复已保存", {exact:true}).waitFor();
  assert.deepEqual(errors, []);
  assert.equal(writes.length, 1);
  assert.deepEqual(writes[0].map(item => item.text), ["仅标题", "正文", "纯文本"]);
  assert.deepEqual(writes[0][1].extensions, extensions);
});

test("saving a quick reply does not overwrite a newer edit while the write is in flight", async t => {
  const pending = Promise.withResolvers(), writes = [];
  t.after(() => pending.resolve());
  const config = {active_character_id:"sample", theme_settings:{avatar_adapter_id:"portrait_2d"},
    voice_settings:{}, quick_replies:[{id:"one", label:"问候", text:"第一稿"}]};
  const page = await openApp(t, {async api(url, req) {
    if (url.pathname !== "/api/config") return;
    if (req.method() === "PATCH" && req.postDataJSON().quick_replies) {
      const list = req.postDataJSON().quick_replies;
      writes.push(list[0].text);
      await pending.promise;
      config.quick_replies = list;
    }
    return {json:config};
  }});
  await page.locator(".top-settings").click();
  await selectSettingsTab(page, "quick");
  const body = page.getByTitle("实际发送内容", {exact:true});
  const save = page.getByRole("button", {name:"保存修改",exact:true});
  await body.fill("第二稿");
  await save.click();
  await t.waitFor(() => assert.deepEqual(writes, ["第二稿"]));
  await body.fill("第三稿");
  pending.resolve();
  await page.getByText(/新修改还未保存/).waitFor();
  await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
  assert.equal(await body.inputValue(), "第三稿");
  await save.click();
  await t.waitFor(() => assert.deepEqual(writes, ["第二稿", "第三稿"]));
});

async function conversation(t, {width = 390, height = 844, voiceError = false, items} = {}) {
  const session = {id:"chat", title:"刚刚的谈话", character_id:"sample", active_branch_id:"main"};
  const config = {theme_settings:{avatar_adapter_id:"portrait_2d", bg_mode:"studio", show_studio_cutout:true},
    active_character_id:"sample", voice_settings:{}, quick_replies:items};
  return openApp(t, {viewport:{width,height}, hasTouch:width < 700, api({pathname}) {
    if (pathname === "/api/sessions") return {json:{sessions:[session]}};
    if (pathname === "/api/sessions/chat") return {json:{session, messages:[], branches:[], active_branch_id:"main"}};
    if (pathname === "/api/themes") return {json:{packs:[],shared:{cutout_url:"/art.svg",avatar_url:"/art.svg"}}};
    if (pathname === "/art.svg") return {contentType:"image/svg+xml",body:'<svg xmlns="http://www.w3.org/2000/svg" width="100" height="200"/>'};
    if (pathname === "/api/health") return {json:{tts_ready:!voiceError, tts_error:voiceError ? "unavailable" : "", is_ascii_path:true}};
    if (pathname === "/api/config") return {json:config};
  }});
}

test("expanded replies show their exact wording and repeated draft clicks are coalesced", async t => {
  const items = [
    {id:"first",label:"今天有点累",text:"今天有点累，陪我说说话吧。",send_mode:"send"},
    {id:"next",label:"往下说",text:"再说一句",send_mode:"fill"},
  ];
  const page = await conversation(t,{items});
  const input = page.locator("#chat-composer-input");
  await input.fill("原稿");
  await page.getByRole("button",{name:items[0].label,exact:true}).click();
  await page.getByRole("group",{name:"快捷回复预览"}).getByText(items[0].text).waitFor();
  assert.equal(await input.inputValue(),"原稿");
  await page.getByRole("button",{name:"填入草稿"}).click();
  await page.getByRole("button",{name:items[1].label,exact:true}).dblclick();
  assert.equal(await input.inputValue(),"原稿 " + items[0].text + " " + items[1].text);
});

test("quick replies never show half a button and the full list can fill a draft without sending", async t => {
  const items = ["继续说吧", "给我推荐一首歌", "和我聊聊今天的趣事", "讲个故事", "有空出去走走吗"].map(
    (label, i) => ({id:String(i), label, text:label, send_mode:i===4 ? "fill" : "send"}));
  const page = await conversation(t, {items});
  const input = page.locator("#chat-composer-input");
  await input.fill("好呀");
  const more = page.getByRole("button",{name:"更多快捷回复"});
  for (const [width,height] of [[320,640],[390,844],[844,390]]) {
    await page.setViewportSize({width,height});
    await more.waitFor();
    await t.waitFor(async () => assert.ok(await page.locator(".quick-replies-strip").evaluate(row => {
      const rect = row.getBoundingClientRect();
      return [...row.querySelectorAll("button")].filter(b=>getComputedStyle(b).visibility==="visible").every(b=>{
        const box=b.getBoundingClientRect();
        return box.left >= rect.left && box.right <= rect.right + .5 && box.bottom <= rect.bottom;
      });
    })));
    await more.click();
    const menu = page.locator("#quick-replies-menu");
    await menu.waitFor();
    await t.waitFor(async () => {
      const box = await menu.boundingBox();
      assert.ok(box.x >= 0 && box.y >= 0 && box.x+box.width <= width && box.y+box.height <= height,JSON.stringify(box));
    });
    await page.keyboard.press("Escape");
    await menu.waitFor({state:"hidden"});
  }
  await more.focus();
  await page.keyboard.press("Enter");
  await page.locator("#quick-replies-menu button").last().click();
  assert.equal(await input.inputValue(),"好呀 有空出去走走吗");
  assert.equal(await input.evaluate(el=>el===document.activeElement), true);
  await page.setViewportSize({width:1920,height:1080});
  await more.waitFor({state:"hidden"});
  assert.equal(await page.locator(".quick-chip:visible").count(),items.length);
});

test("an extended conversation title cannot push settings under the three-mode dock", async t => {
  const session = {id:"one", character_id:"sample", title:"一个很长的标题，模拟命名后的日常对话", active_branch_id:"main"};
  const page = await openApp(t, {desktop:true, init:() => {
    window.pywebview = {api:{get_window_state:async()=>({mode:"main",always_on_top:false})}};
  }, api({pathname}) {
    if (pathname === "/api/sessions") return {json:{sessions:[session]}};
    if (pathname === "/api/sessions/one") return {json:{session,messages:[],branches:[],active_branch_id:"main"}};
    if (pathname === "/api/config") return {json:{theme_settings:{avatar_adapter_id:"portrait_2d",bg_mode:"studio",show_studio_cutout:true},voice_settings:{}}};
    if (pathname === "/api/themes") return {json:{packs:[],shared:{cutout_url:"/art.svg",avatar_url:"/art.svg"}}};
    if (pathname === "/art.svg") return {contentType:"image/svg+xml",body:'<svg xmlns="http://www.w3.org/2000/svg" width="100" height="200"/>'};
    if (pathname === "/api/avatars") return {json:{adapters:[], manifests:["unity_stage","live2d_web"].map(
      id=>({id, name:id, adapter_id:id, recommended:true, available:true}))}};
  }});
  await page.locator(".avatar-mode-slider.has-live2d").waitFor();
  await page.getByRole("button",{name:"迷你窗",exact:true}).waitFor();
  for (const width of [651,680,768,844,960,1024]) {
    await page.setViewportSize({width,height:width===844 ? 390 : 768});
    await t.waitFor(async () => assert.deepEqual(await page.locator(".top-bar").evaluate(bar =>
      [...bar.querySelectorAll("button")].filter(button => {
        const r = button.getBoundingClientRect();
        return r.width && !button.contains(document.elementFromPoint(r.x+r.width/2,r.y+r.height/2));
      }).map(b=>b.getAttribute("aria-label"))),[],String(width)));
  }
});

test("composer height is adjustable from the keyboard and can return to automatic sizing", async t => {
  const page = await conversation(t,{width:1440,height:900});
  const button = page.getByRole("button",{name:"调节输入框高度"});
  const input = page.locator("#chat-composer-input");
  const original = (await input.boundingBox()).height;
  await button.press("ArrowUp");
  await t.waitFor(async () => assert.ok((await input.boundingBox()).height > original));
  await button.press("Home");
  await t.waitFor(async () => assert.equal((await input.boundingBox()).height,original));
});

test("compact headers keep the voice recovery action visible and clear of the stage dock", async t => {
  const page = await conversation(t,{voiceError:true});
  const retry = page.getByRole("button",{name:/语音启动失败/});
  await retry.waitFor();
  for (const [width,height] of [[390,844],[768,1024],[844,390],[961,720],[1024,768]]) {
    await page.setViewportSize({width,height});
    await t.waitFor(async () => {
      assert.ok((await page.locator(".top-bar").boundingBox()).height <= 96, String(width));
      assert.ok(await retry.evaluate(button => {
        const box = button.getBoundingClientRect();
        return box.width > 36 && button.contains(document.elementFromPoint(box.x+box.width/2,box.y+box.height/2));
      }), String(width));
    });
  }
  await retry.click();
  await page.locator("#settings-cat-voice[aria-selected=true]:visible, #settings-touch-voice[aria-selected=true]:visible").waitFor();
});
