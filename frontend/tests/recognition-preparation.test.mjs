import assert from "node:assert/strict";
import test from "node:test";
import { openApp, selectSettingsTab } from "./support/browser.mjs";

async function open(t, {enabled = true, preload = true, safe = false, pending = false} = {}) {
  const session = {id:"voice", character_id:"sample", active_branch_id:"main"};
  const requests = [];
  let finish;
  const done = new Promise(resolve => { finish = resolve; });
  t.after(() => finish({json:{ready:true}}));
  const page = await openApp(t, {
    desktop:true,
    init: () => {
      window.micCalls = 0;
      navigator.mediaDevices.getUserMedia = async () => { window.micCalls++; throw Error("permission denied"); };
    },
    api(url, request) {
      if (url.pathname === "/api/config") return {json:{
        theme_settings:{avatar_adapter_id:"portrait_2d",bg_mode:"plain"},
        voice_settings:{asr_enabled:enabled, asr_preload:preload},
      }};
      if (url.pathname === "/api/health") return {json:{asr_ready:true, safe_mode:safe, tts_ready:false, is_ascii_path:true}};
      if (url.pathname === "/api/sessions") return {json:{sessions:[session]}};
      if (url.pathname === "/api/sessions/voice") return {json:{session,active_branch_id:"main",messages:[],branches:[]}};
      if (url.pathname === "/api/voice/prepare-asr" || url.pathname === "/api/voice/asr") {
        requests.push([url.pathname,url.searchParams.get("standby"),request.postData()]);
        return pending ? done : {json:{ready:true}};
      }
    },
  });
  await page.locator("#chat-composer-input:enabled").waitFor();
  return {page, requests, finish};
}

test("desktop standby prepares without audio and never blocks the composer", async t => {
  const {page, requests, finish} = await open(t,{pending:true});
  await t.waitFor(() => assert.equal(requests.length,1),{timeout:6000});
  assert.deepEqual(requests,[["/api/voice/prepare-asr","true",null]]);
  await page.fill("#chat-composer-input","继续用键盘聊天");
  await page.getByRole("button",{name:"通话",exact:true}).click();
  await page.getByText(/正在准备本地语音识别/).waitFor();
  assert.equal(requests.length,1);
  assert.equal(await page.evaluate(() => window.micCalls),0);
  finish({json:{ready:false}});
  await t.waitFor(() => assert.equal(requests.length,2));
  assert.deepEqual(requests[1],["/api/voice/prepare-asr",null,null]);
});

test("the desktop preload switch saves independently of voice input on a narrow screen", async t => {
  const voice = {asr_enabled:true, asr_auto_send:false};
  const changes = [];
  const saved = Promise.withResolvers();
  t.after(() => saved.resolve());
  const page = await openApp(t, {viewport:{width:390,height:844}, async api(url,request) {
    if (url.pathname === "/api/config") {
      if (request.method() === "PATCH") {
        const patch = request.postDataJSON().voice_settings;
        changes.push(patch);
        await saved.promise;
        Object.assign(voice,patch);
      }
      return {json:{voice_settings:voice, theme_settings:{}, providers:[], live_voice_settings:{}}};
    }
  }});
  await page.getByRole("button",{name:"设置",exact:true}).click();
  await selectSettingsTab(page,"call");
  const toggle = page.getByLabel("桌面端提前准备语音识别",{exact:true});
  assert.equal(await toggle.isChecked(),true);
  await toggle.uncheck();
  await t.waitFor(() => assert.deepEqual(changes,[{asr_preload:false}]));
  assert.equal(await toggle.isDisabled(),true);
  assert.equal(await toggle.isChecked(),false);
  saved.resolve();
  await t.waitFor(async () => assert.equal(await toggle.isEnabled(),true));
  assert.equal(await toggle.isChecked(),false);
  assert.equal(await page.getByLabel("启用语音识别",{exact:true}).isChecked(),true);
  assert.ok(await toggle.evaluate(el => el.closest(".settings-group").scrollWidth <= el.closest(".settings-group").clientWidth+1));
});

test("opening call controls warms on demand without permission, even if startup preload is off", async t => {
  const {page,requests,finish} = await open(t,{preload:false,pending:true});
  const call = page.getByRole("button",{name:"通话",exact:true});
  await call.click();
  await page.getByText(/正在准备本地语音识别/).waitFor({timeout:2300});
  await page.keyboard.press("Escape");
  await call.click();
  assert.deepEqual(requests,[["/api/voice/prepare-asr",null,null]]);
  assert.equal(await page.evaluate(() => window.micCalls),0);
  finish({status:503,json:{}});
  await page.getByText(/正在准备本地语音识别/).waitFor({state:"hidden"});
  assert.equal(await page.getByLabel("自由语音通话",{exact:true}).isEnabled(),true);
});

for (const options of [{enabled:false},{preload:false},{safe:true}]) {
  test("no automatic worker when disabled or safe "+JSON.stringify(options),async t=>{
    const {page,requests}=await open(t,options);
    if (options.enabled === false) await page.getByRole("button",{name:"通话",exact:true}).click();
    await page.waitForTimeout(3400);
    assert.deepEqual(requests,[]);
    assert.equal(await page.evaluate(() => window.micCalls),0);
  });
}
