import assert from "node:assert/strict";
import test from "node:test";
import {openApp, selectSettingsTab} from "./support/browser.mjs";

async function setup(t, {remote = false, mini = false, existing = false, first = true, emptyReply = false,
  firstSaveFails = false, profileId, loopback = false, portrait = false, fetchFails = false, health, local} = {}) {
  const session = {id:"one", character_id:"sample", active_branch_id:"main", profile_id:"cloud"};
  if (profileId) session.profile_id = profileId;
  const turn = (id, role, seq, text) => ({id, role, seq, session_id:session.id, branch_id:session.active_branch_id, active_swipe_index:0,
    swipes:[{id:id+"-swipe", swipe_index:0, display_text:text, raw_content:text, segments:[]}]});
  const messages = [turn("intro", "assistant", 0, "开场")];
  if (existing) messages.push(turn("reply", "user", 1, "你好"));
  if (emptyReply) messages.push(turn("empty", "assistant", 2, ""));
  const providers = [
    {id:"cloud", name:"云端服务", base_url:"https://example.test", requires_key:true, has_api_key:false,
      protocol:"openai_compat", enabled:true, models:[{id:"chat", name:"对话", enabled:true}]},
    {id:"local", name:"本地服务", base_url:"http://localhost:1000", requires_key:false,
      protocol:"openai_compat", enabled:false, models:[], ...local},
  ];
  if (loopback) providers[0].base_url = "http://127.0.0.1:8000/v1";
  const config = {theme_settings:{bg_mode:portrait ? "studio":"plain", avatar_adapter_id:"portrait_2d"}, voice_settings:{},
    show_model_setup:first, active_provider_id:"cloud", active_model_id:"chat", providers};
  const checks = [];
  const turns = [];
  let fail = true;
  const page = await openApp(t, {
    desktop:mini, init:mini ? () => {
      window.pywebview = {api:{get_window_state:async () => ({mode:"mini", always_on_top:false})}};
    } : undefined,
    api(url, req) {
      const path = url.pathname;
      if (path === "/api/health" && health) return {json:health};
      if (path === "/api/chat/send" || path === "/api/chat/regenerate") {
        turns.push(req.postDataJSON());
        return {json:{turn_id:1}};
      }
      if (path === "/api/remote/session" && remote)
        return {json:{remote:true, authenticated:true, permission:"full_control"}};
      if (path === "/api/config") {
        if (req.method() === "PATCH") Object.assign(config, req.postDataJSON(), {show_model_setup:false});
        return {json:config};
      }
      if (path === "/api/sessions") return {json:{sessions:[session]}};
      if (path === "/api/sessions/one") {
        if (req.method() === "PATCH") Object.assign(session, req.postDataJSON());
        return {json:{session, branches:[], messages, active_branch_id:"main"}};
      }
      if (path === "/api/providers") {
        if (req.method() === "POST") {
          if (firstSaveFails) {
            firstSaveFails = false;
            return {status:503, json:{detail:"保存失败，请稍后重试。"}};
          }
          const {api_key, model_changes = [], ...provider} = req.postDataJSON();
          const saved = providers.find(p => p.id === provider.id);
          Object.assign(saved, provider, api_key ? {has_api_key:true} : {});
          for (const change of model_changes) {
            const model = saved.models.find(m => m.id === change.id);
            Object.assign(model, change);
            if (change.context_window_override === null) delete model.context_window_override;
          }
        }
        return {json:{providers}};
      }
      if (path === "/api/providers/local/fetch_models") {
        if (fetchFails) return {status:400, json:{detail:"HTTP 404: secretShouldNotBeDisplayed"}};
        providers[1].models = [{id:"local-model", name:"本地模型", enabled:true}];
        return {json:{fetched_count:1}};
      }
      if (path.endsWith("/test")) {
        const {model_id} = req.postDataJSON();
        checks.push(model_id);
        if (fail && model_id === "chat") {
          fail = false;
          return {json:{ok:false, notice:"请检查密钥权限。"}};
        }
        return {json:{ok:true, model_id, latency_ms:18}};
      }
    },
  });
  return {page, checks, session, config, turns};
}

test("a Unicode install path keeps the first model connection available for text and working speech", async t => {
  for (const status of [
    {tts_requested_engine:"none",tts_ready:false},
    {tts_requested_engine:"auto",tts_ready:false},
    {tts_requested_engine:"gsv",tts_engine:"gsv",tts_ready:true},
  ]) {
    const {page} = await setup(t,{health:{is_ascii_path:false,...status}});
    const connect = page.getByRole("button", {name:"接入模型"});
    await connect.waitFor({timeout:2000});
    assert.equal(await page.getByRole("button", {name:"关闭路径提示"}).count(),0);
    await connect.click({timeout:2000});
    await page.getByRole("button", {name:"获取模型"}).waitFor();
  }
});

test("a local GPT-SoVITS startup failure on a Unicode path still explains where to check", async t => {
  const {page} = await setup(t,{health:{is_ascii_path:false,tts_requested_engine:"gsv",tts_ready:false,tts_error:"fail"}});
  await page.getByRole("button",{name:"关闭路径提示"}).click();
  await page.getByRole("button",{name:"接入模型"}).waitFor();
});

test("setup on phones sits below the conversation and an unconnected target stays labelled after dismissal", async t => {
  const {page} = await setup(t, {portrait:true});
  const prompt = page.locator('.app-shell[data-portrait="true"] .model-setup-prompt');
  await prompt.waitFor();
  for (const [width,height] of [[390,844],[320,540]]) {
    await page.setViewportSize({width,height});
    await t.waitFor(async () => {
      const banner = await prompt.boundingBox();
      const scroll = await page.locator(".chat-scroll").boundingBox();
      assert.ok(banner.y >= scroll.y+scroll.height-1, JSON.stringify({banner,scroll}));
      assert.ok(banner.y+banner.height < (await page.locator("#chat-composer-input").boundingBox()).y);
    });
  }
  await page.getByRole("button", {name:"跳过"}).click();
  await page.locator(".corner-model-tag").getByText("未连接").click();
  assert.equal(await page.getByRole("button", {name:"保存设置"}).isDisabled(), true);
  const url = page.locator('.provider-fields input[type="text"]').last();
  await url.fill("https://api.deepseek.com");
  assert.equal(await page.locator(".model-setup-guide a").getAttribute("href"), "https://platform.deepseek.com/api_keys");
  await url.fill("https://api.deepseek.com.example.test");
  assert.equal(await page.locator(".model-setup-guide a").count(), 0);
});

test("model catalogue errors offer manual entry and never reflect the raw response", async t => {
  const {page} = await setup(t, {fetchFails:true});
  await page.getByRole("button", {name:"接入模型"}).click();
  await page.getByRole("button", {name:"本地服务"}).click();
  await page.getByRole("button", {name:"获取模型"}).click();
  const failure = page.locator('.model-test-result[role="alert"]');
  assert.match(await failure.innerText(), /未找到模型列表接口.*手动添加/);
  assert.doesNotMatch(await failure.innerText(), /secretShouldNotBeDisplayed/);
});

test("missing credentials preserve the first draft and save-and-finish survives a failed save on mobile", async t => {
  const {page, config, turns} = await setup(t, {firstSaveFails:true});
  await page.setViewportSize({width:390, height:844});
  const input = page.locator("#chat-composer-input");
  const send = page.getByRole("button", {name:"发送消息"});
  await input.fill("等我回来继续");
  await send.click();
  await page.getByText(/当前对话使用的.*还缺少密钥/).waitFor();
  const field = page.locator('.provider-fields input[type="password"]');
  const secret = crypto.randomUUID();
  await field.fill(secret);
  const finish = page.getByRole("button", {name:"保存并完成"});
  await finish.click();
  await page.locator(".settings-status-actions").getByText(/保存失败|保存模型设置失败/).waitFor();
  for (const width of [390,320]) {
    await page.setViewportSize({width, height:844});
    const status = await page.locator(".settings-status-actions [role=status]").boundingBox();
    assert.ok(status.width >= 170 && status.height < 80);
  }
  assert.equal(await field.inputValue(), secret);
  await finish.click();
  await page.locator("dialog.apple-settings-dialog").waitFor({state:"hidden"});
  assert.equal(config.providers[0].has_api_key, true);
  assert.equal(await input.inputValue(), "等我回来继续");
  assert.equal(await page.evaluate(value => JSON.stringify([localStorage,sessionStorage]).includes(value), secret), false);
  assert.deepEqual(turns, []);
  await send.click();
  await t.waitFor(() => assert.deepEqual(turns.map(turn => turn.text), ["等我回来继续"]));
});

test("Esc and changing tabs protect an unsaved key, and opening setup alone never dismisses onboarding", async t => {
  const {page, config} = await setup(t);
  const setupButton = page.getByRole("button", {name:"接入模型"});
  await setupButton.click();
  const field = page.locator('.provider-fields input[type="password"]');
  const secret = crypto.randomUUID();
  await field.fill(secret);
  await page.keyboard.press("Escape");
  const dialog = page.locator(".unsaved-changes");
  await dialog.getByRole("button", {name:"取消"}).click();
  assert.equal(await field.inputValue(), secret);
  await selectSettingsTab(page,"card");
  await dialog.getByRole("button", {name:"放弃修改"}).click();
  await page.locator("#active-character-pack").waitFor();
  await page.getByRole("button", {name:"完成",exact:true}).click();
  await page.reload();
  await setupButton.click();
  assert.equal(await field.inputValue(), "");
  assert.equal(config.providers[0].has_api_key, false);
});

test("a previously empty reply opens the missing provider and retries only the original message", async t => {
  const {page, turns} = await setup(t, {existing:true, emptyReply:true, first:false});
  await page.reload();
  const bubble = page.locator(".empty-reply");
  await bubble.getByRole("button", {name:"模型设置"}).click();
  await page.locator('.provider-fields input[type="password"]').fill(crypto.randomUUID());
  await page.getByRole("button", {name:"保存并完成"}).click();
  assert.deepEqual(turns, []);
  await bubble.getByRole("button", {name:"重试回复"}).click();
  await t.waitFor(() => assert.deepEqual(turns.map(turn => turn.message_id), ["empty"]));
});

test("offline slash commands, loopback and keyless conversation overrides still send", async t => {
  for (const [options,text] of [[{},"/时间"], [{loopback:true},"本机"], [{profileId:"local::chat",local:{enabled:true}},"本地"]]) {
    const {page, turns} = await setup(t, {first:false,...options});
    await page.locator("#chat-composer-input").fill(text);
    await page.getByRole("button", {name:"发送消息"}).click();
    await t.waitFor(() => assert.deepEqual(turns.map(turn => turn.text), [text]));
  }
});

test("the composer shows the conversation's own selection, including names with double colons", async t => {
  const {page} = await setup(t, {first:false, profileId:"local::team::small",local:{enabled:true}});
  assert.equal(await page.locator(".corner-model-tag span").innerText(), "team::small");
});

for (const local of [
  {template:"ollama",revision:"new"},
  {template:"custom",revision:"new",catalog_emptied:false,requires_key:true,base_url:"https://example.test"},
]) {
  test(local.template+" sends with a manual ID before a catalogue is published", async t=>{
    const {page,turns}=await setup(t,{first:false,profileId:"local::manual",local:{...local,enabled:true,models:[]}});
    assert.equal(await page.locator(".corner-model-tag span").innerText(),"manual");
    await page.locator("#chat-composer-input").fill("手动模型");
    await page.getByRole("button",{name:"发送消息"}).click();
    await t.waitFor(()=>assert.deepEqual(turns.map(turn=>turn.text),["手动模型"]));
  });
}

for (const models of [undefined,[]]) {
  for (const enabled of [true,false]) {
    const state=enabled ? "explicitly emptied" : "disabled";
    test(state+" keyless provider preserves the draft with "+(models ? "empty" : "omitted")+" models", async t=>{
      const {page,turns}=await setup(t,{first:false,profileId:"local::chat",local:{enabled,models,catalog_emptied:enabled}});
      const input=page.locator("#chat-composer-input");
      await input.fill("保留本地草稿");
      await page.getByRole("button",{name:"发送消息"}).click();
      assert.equal(await page.locator(".corner-model-tag span").innerText(),"重新选择模型");
      await page.getByText("原对话模型已不可用，请为这段对话重新选择模型。",{exact:true}).first().waitFor({timeout:3000});
      assert.equal(await input.inputValue(),"保留本地草稿");
      assert.deepEqual(turns,[]);
    });
  }
}

test("a removed conversation provider keeps the draft and asks for a new selection", async t => {
  const {page, turns} = await setup(t, {first:false, loopback:true, profileId:"removed::old"});
  const input = page.locator("#chat-composer-input");
  await input.fill("保留这条草稿");
  await page.getByRole("button", {name:"发送消息"}).click();
  assert.equal(await page.locator(".corner-model-tag span").innerText(), "重新选择模型");
  await page.getByText("原对话模型已不可用，请为这段对话重新选择模型。", {exact:true}).first().waitFor({timeout:3000});
  assert.equal(await input.inputValue(), "保留这条草稿");
  assert.deepEqual(turns, []);
});

test("the first launch prompt leaves the composer usable, can be skipped and reopened from settings", async t => {
  const {page, checks} = await setup(t);
  const prompt = page.locator(".model-setup-prompt");
  await prompt.waitFor();
  for (const [width, height] of [[1440,900], [768,1024], [844,390], [390,844], [320,540]]) {
    await page.setViewportSize({width, height});
    const rect = await prompt.boundingBox();
    assert.ok(rect.x >= 0 && rect.x + rect.width <= width);
    assert.equal(await prompt.evaluate(el => el.scrollWidth <= el.clientWidth + 1), true);
    assert.ok((await page.locator("#chat-composer-input").boundingBox()).y > rect.y + rect.height);
  }
  await page.locator("#chat-composer-input").fill("草稿");
  await page.getByRole("button", {name:"跳过"}).click();
  assert.equal(await page.locator("#chat-composer-input").inputValue(), "草稿");
  await page.reload();
  await page.waitForFunction(() => document.title === "测试酒馆");
  assert.equal(await prompt.count(), 0);
  await page.getByRole("button", {name:"设置", exact:true}).click();
  await selectSettingsTab(page, "model");
  await page.getByText("模型接入指引").waitFor();
  assert.deepEqual(checks, []);
});

test("manual capacity for an unknown model is local and reversible", async t => {
  const {page, config, checks} = await setup(t, {first:false});
  await page.getByRole("button", {name:"设置", exact:true}).click();
  await selectSettingsTab(page, "model");
  await page.getByText("窗口未知", {exact:false}).first().click({timeout:2500});
  const field = page.getByRole("spinbutton", {name:"模型容量"});
  await field.fill("1048576");
  await page.getByRole("button", {name:"保存容量"}).click();
  await t.waitFor(() => assert.equal(config.providers[0].models[0].context_window_override, 1048576));
  await field.fill("");
  await page.getByRole("button", {name:"保存容量"}).click();
  await t.waitFor(() => assert.equal(config.providers[0].models[0].context_window_override, undefined));
  assert.deepEqual(checks, []);
});

test("cloud setup waits for an explicit test, keeps failure guidance and never stores the key in browser storage", async t => {
  const {page, checks} = await setup(t);
  await page.getByRole("button", {name:"接入模型"}).click();
  await page.getByText(/请勿把密钥发到聊天框/).waitFor();
  const verify = page.getByRole("button", {name:"测试连接"});
  assert.equal(await verify.isDisabled(), true);
  const field = page.locator('.provider-fields input[type="password"]');
  const fake = crypto.randomUUID();
  await field.fill(fake);
  await page.getByRole("button", {name:"保存设置"}).click();
  await t.waitFor(async () => assert.ok(await verify.isEnabled()));
  assert.deepEqual(checks, []);
  assert.equal(await field.inputValue(), "");
  await verify.click();
  await page.locator('.model-test-result[role="alert"]').getByText("请检查密钥权限。").waitFor();
  await verify.click();
  await page.locator(".model-test-result").getByText(/点「完成」即可聊天/).waitFor();
  assert.deepEqual(checks, ["chat","chat"]);
  assert.equal(await page.evaluate(value =>
    JSON.stringify([localStorage,sessionStorage,document.body.textContent]).includes(value), fake), false);
  await page.getByRole("button", {name:"完成",exact:true}).click();
  assert.equal(await page.locator(".model-setup-prompt").count(), 0);
});

test("a keyless service can fetch, test and explicitly activate a model for this conversation", async t => {
  const {page, checks, config, session} = await setup(t);
  await page.getByRole("button", {name:"接入模型"}).click();
  await page.getByRole("button", {name:"本地服务"}).click();
  await page.getByText(/无需密钥时可留空/).waitFor();
  const verify = page.getByRole("button", {name:"测试连接"});
  assert.equal(await verify.isDisabled(), true);
  await page.getByRole("button", {name:"获取模型"}).click();
  await verify.click();
  await page.getByRole("button", {name:"用此模型对话"}).click();
  await page.locator(".model-test-result").getByText(/点「完成」即可聊天/).waitFor();
  assert.deepEqual(checks, ["local-model"]);
  assert.equal(config.providers[1].enabled, true);
  assert.equal(config.active_provider_id, "local");
  assert.equal(config.active_model_id, "local-model");
  assert.equal(session.profile_id, "local::local-model");
});

test("no startup prompt for existing workspaces, active chats, remote clients or mini mode", async t => {
  for (const opts of [{first:false}, {existing:true}, {remote:true}, {mini:true}]) {
    const {page, checks} = await setup(t, opts);
    assert.equal(await page.locator(".model-setup-prompt").count(), 0, JSON.stringify(opts));
    assert.deepEqual(checks, []);
  }
});
