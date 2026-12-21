import test from "node:test";
import assert from "node:assert/strict";
import {openApp, selectSettingsTab} from "./support/browser.mjs";

test("plugin consent, settings, assets, backups and removal stay inside settings", async t => {
  const row = {id:"demo", name:"示例面板", version:"1.0", description:"", enabled:false, needs_consent:true,
    permission_labels:["运行独立后台程序","保存插件设置与素材"], permissions:["runtime:subprocess","plugin:storage"],
    settings:{strength:0.5, greeting:false}, ui:{sections:[{id:"general",title:"控制",
      fields:[{type:"slider",key:"strength",label:"强度",min:0,max:1,step:0.1},{type:"toggle",key:"greeting",label:"问候"}],
      actions:[{id:"preview",label:"试演表情"}],asset_slots:[{id:"wall",kind:"wallpaper",label:"替换壁纸",accept:[".png"]}]}]}};
  const calls = [];
  let installed = true;
  const page = await openApp(t,{api(url,req){
    if (!url.pathname.startsWith("/api/plugins")) return;
    if (req.method()==="GET") return {json:{plugins:installed?[row]:[],safe_mode:false}};
    calls.push([url.pathname,req.method(),url.search,req.postData()]);
    if (url.pathname.endsWith("/enable")) row.enabled = true;
    if (url.pathname.endsWith("/disable_all")) row.enabled = false;
    if (url.pathname.endsWith("/settings")) Object.assign(row.settings,req.postDataJSON());
    if (req.method()==="DELETE") installed=false;
    if (url.pathname.endsWith("/export")) return {body:"archive",contentType:"application/zip"};
    return {json:{}};
  }});
  const button = name => page.getByRole("button",{name,exact:true});
  assert.equal(await page.getByRole("button",{name:/插件/}).count(),0);
  await button("设置").click();
  await selectSettingsTab(page, "plugins");
  await button("启用").click();
  await page.getByText("运行独立后台程序",{exact:true}).waitFor();
  assert.equal(calls.length,0);
  await button("确认权限并启用").click();
  await page.getByRole("checkbox",{name:"问候",exact:true}).check();
  await t.waitFor(()=>assert.ok(row.settings.greeting));
  const slider = page.getByRole("slider",{name:"强度"});
  await slider.focus();
  await slider.press("ArrowRight");
  await t.waitFor(()=>assert.equal(row.settings.strength,0.6));
  await button("试演表情").click();
  await page.getByLabel("替换壁纸",{exact:true}).setInputFiles({name:"wall.png",mimeType:"image/png",buffer:Buffer.from([137,80,78,71])});
  await t.waitFor(()=>assert.ok(calls.some(c=>c[0].endsWith("/assets/wall"))));
  for (const [width,height] of [[1440,900],[1024,768],[768,1024],[390,844]]) {
    await page.setViewportSize({width,height});
    assert.ok(await page.getByRole("tabpanel").evaluate(el=>el.scrollWidth<=el.clientWidth+1));
    assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth));
  }
  const download = page.waitForEvent("download");
  await button("导出含数据备份").click();
  assert.match((await download).suggestedFilename(),/^demo\.private-\d{8}T\d{9}Z\.ytplugin\.zip$/);
  const share = page.waitForEvent("download");
  await button("导出纯净插件").click();
  assert.equal((await share).suggestedFilename(), "demo.share.ytplugin.zip");
  await button("一键全部停用").click();
  await button("卸载插件").click();
  assert.equal(await page.getByRole("checkbox",{name:/同时删除/}).isChecked(), false);
  await button("取消").click();
  await button("卸载插件").click();
  assert.ok(!calls.some(c=>c[1]==="DELETE"));
  await button("确认卸载").click();
  await page.getByText("尚未安装 YTavern 插件。").waitFor();
  assert.ok(calls.some(c=>c[0].endsWith("/enable") && JSON.parse(c[3]).approve_permissions));
  assert.ok(calls.some(c=>c[0].endsWith("/actions/preview")));
  assert.ok(calls.some(c=>c[0].endsWith("/disable_all")));
  assert.ok(calls.some(c=>c[1]==="DELETE" && c[2]==="?purge_data=false"));
  await page.keyboard.press("Escape");
  assert.equal(await page.getByRole("button",{name:/插件/}).count(),0);
});

test("an automatic plugin fallback refreshes the character in an open chat", async t => {
  let character = {id:"sample", display_name:"测试角色", app_title:"测试酒馆"};
  const page = await openApp(t, {
    init: () => {
      window.EventSource = class {
        constructor() { window.notifySession = event => this.onmessage?.({data:JSON.stringify(event)}); }
        close() {}
      };
    },
    api(url) {
      const session = {id:character.id, character_id:character.id, active_branch_id:"main", title:"对话"};
      if (url.pathname === "/api/characters/active") return {json:character};
      if (url.pathname === "/api/sessions") return {json:{sessions:[session]}};
      if (url.pathname === "/api/sessions/" + character.id) return {json:{session,branches:[],messages:[]}};
    }
  });
  await page.waitForFunction(() => typeof window.notifySession === "function");
  character = {id:"base", display_name:"基础角色", app_title:"基础酒馆"};
  await page.evaluate(() => window.notifySession({type:"plugins_changed",active_character_id:"base"}));
  await page.waitForFunction(() => document.title === "基础酒馆", null, {timeout:4000});
  assert.equal(await page.getByRole("button",{name:/插件/}).count(),0);
});
