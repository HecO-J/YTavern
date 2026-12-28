import assert from "node:assert/strict";
import test from "node:test";
import {openApp, selectSettingsTab} from "./support/browser.mjs";

async function memoryPage(t, permission, width, height, apiOverride) {
  const writes = [], reads = [], slots = [], items = [], promises = [];
  const session = {id:"main",title:"日常",character_id:"sample",active_branch_id:"branch"};
  const page = await openApp(t, {viewport:{width,height},api(url, req) {
    const path = url.pathname;
    const override = apiOverride?.(url,req);
    if (override) return override;
    if (path === "/api/remote/session") return {json:{remote:permission !== "local",authenticated:true,permission,device:null}};
    if (path === "/api/sessions") return {json:{sessions:[session]}};
    if (path === "/api/sessions/main") return {json:{session,active_branch_id:"branch",messages:[],branches:[]}};
    if (path === "/api/config") return {json:{theme_settings:{},voice_settings:{},memory_settings:{engine_version:"v2"}}};
    if (!path.startsWith("/api/memory/v2/")) return;
    assert.equal(url.searchParams.get("character_id"),"sample");
    const endpoint = path.slice("/api/memory/v2/".length);
    if (req.method() === "GET") {
      reads.push(endpoint);
      return {json:({status:{character_id:"sample",primary_session_id:session.id,primary_branch_id:"branch",pending_retry_count:0},
        profile:{slots}, items:{items},promises:{promises},backups:{backups:["tavern_2030-10-02.db"]}})[endpoint]};
    }
    const body = req.postDataJSON();
    writes.push({endpoint,body,method:req.method()});
    if (endpoint === "profile") {const slot = {...body,id:"fact",status:body.status ?? "active"};slots.push(slot); return {json:{slot}};}
    if (endpoint === "profile/fact") {Object.assign(slots[0],body);return {json:{slot:slots[0]}};}
    return {json:{ok:true,count:0,backups:["tavern_2030-10-02.db"]}};
  }});
  await page.getByRole("button",{name:"设置",exact:true}).click();
  await selectSettingsTab(page, "memory");
  return {page, writes, reads};
}

for (const [permission,width,height] of [["local",1440,900],["full_control",1024,768],
                                         ["chat_only",768,1024],["chat_only",390,844]]) {
  test(`living memory settings at ${width}×${height} respect ${permission} access`,async t => {
    const {page, writes, reads} = await memoryPage(t,permission,width,height);
    const tabs = page.getByRole("tablist",{name:"记忆管理"});
    await tabs.waitFor({timeout:3500});
    assert.equal(await tabs.getByRole("tab").count(),4);
    const canEdit = permission !== "chat_only";
    await page.getByRole("heading",{name:/已生效/}).waitFor();
    assert.equal(await page.getByRole("button",{name:"添加档案",exact:true}).count(),canEdit ? 1 : 0);
    if (canEdit) {
      await page.getByLabel("档案内容",{exact:true}).fill("记得提前预约");
      await page.getByRole("button",{name:"添加档案",exact:true}).click();
      await page.getByText("记得提前预约",{exact:true}).waitFor();
    }
    await tabs.getByRole("tab",{name:"活记忆与出厂记忆"}).click();
    await t.waitFor(() => assert.ok(reads.includes("items")));
    await tabs.getByRole("tab",{name:"挂念与提醒"}).click();
    await t.waitFor(() => assert.ok(reads.includes("promises")));
    await tabs.getByRole("tab",{name:"备份与迁移"}).click();
    await page.getByRole("heading",{name:"主陪伴对话",exact:true}).waitFor();
    if (permission === "local") await page.getByText("tavern_2030-10-02.db",{exact:true}).waitFor();
    else assert.equal(await page.getByRole("button",{name:/还原快照|恢复快照/}).count(),0);
    assert.equal(reads.includes("backups"),permission === "local");
    assert.equal(await page.getByRole("button",{name:"立即整理",exact:true}).count(),canEdit ? 1 : 0);
    assert.equal(writes.length,canEdit ? 1 : 0);
    const dialog = page.getByRole("dialog",{name:"设置"});
    assert.equal(await dialog.evaluate(el => el.scrollWidth <= el.clientWidth + 1), true);
  });
}

test("memory reads can be retried and an unconfirmed device cannot act on displayed records", async t => {
  let reads = 0;
  let probes = 0;
  const slot = {id:"draft",content:"周末徒步",slot_type:"reflection",status:"draft",user_locked:0};
  const {page,writes} = await memoryPage(t,"local",390,844,(url,req) => {
    // Bootstrap requires a verified session. Fail the memory panel's own recheck.
    if (url.pathname === "/api/remote/session" && ++probes > 1) return {status:503,json:{detail:"服务忙"}};
    if (url.pathname === "/api/memory/v2/profile" && req.method() === "GET") {
      return ++reads === 1 ? {status:503,json:{detail:"稍后重试"}} : {json:{slots:[slot]}};
    }
  });
  const detail = page.locator("#memory-detail");
  await detail.getByRole("button",{name:"重新读取"}).click();
  await detail.getByText(slot.content,{exact:true}).waitFor();
  assert.ok(probes > 1);
  assert.equal(await detail.getByRole("button",{name:/解锁|锁定|转正|添加档案|删除/}).count(),0);
  const tabs = page.getByRole("tablist",{name:"记忆管理"});
  await tabs.getByRole("tab",{name:"核心档案"}).focus();
  await page.keyboard.press("End");
  assert.equal(await tabs.getByRole("tab",{name:"备份与迁移"}).getAttribute("aria-selected"),"true");
  assert.equal(writes.length,0);
});

test("phone memory browsing shows the first result above the fold and opens the editor on demand", async t => {
  const {page} = await memoryPage(t,"full_control",390,844,(url,req) => {
    if (url.pathname.endsWith("/items") && req.method() === "GET") return {json:{items:[{
      id:"walk",source_type:"live",category:"background_fact",text_full:"周末去公园散步",cue_tags:[],user_locked:0,
    }]}};
  });
  await page.getByRole("tab",{name:"活记忆与出厂记忆"}).click();
  const result = page.getByText("周末去公园散步",{exact:true});
  await result.waitFor();
  assert.ok(await result.evaluate(el => el.getBoundingClientRect().bottom <= window.innerHeight));
  assert.equal(await page.getByLabel("记忆内容",{exact:true}).count(),0);
  await page.getByRole("button",{name:"新建活记忆",exact:true}).click();
  await page.getByLabel("记忆内容",{exact:true}).fill("记得提前订票");
  await page.getByRole("button",{name:"取消编辑",exact:true}).click();
  assert.equal(await page.getByLabel("记忆内容",{exact:true}).count(),0);
});

for (const kind of ["profile","promises"]) {
  test(kind+" keeps the retry token through a lost receipt and reload, but a second intentional create is new", async t => {
    const {page} = await memoryPage(t,"local",360,740);
    const tokens = [];
    await page.route("**/api/memory/v2/"+kind+"?*", async route => {
      const request = route.request();
      if (request.method() !== "POST") return route.fallback();
      tokens.push(request.headers()["idempotency-key"]);
      if (tokens.length === 1) return route.abort("failed");
      return route.fallback();
    });
    const reminder = kind === "promises";
    const content = page.getByLabel(reminder ? "挂念内容" : "档案内容", {exact:true});
    const add = page.getByRole("button",{name:reminder ? "添加挂念" : "添加档案",exact:true});
    const fill = async () => {
      await content.fill("纸飞机");
      if (reminder) await page.getByLabel("提醒时间（本地时间）").fill("2099-10-20T09:40");
      await add.click();
    };
    if (reminder) await page.getByRole("tab",{name:"挂念与提醒"}).click();
    await fill();
    const warning = page.getByRole("alert").filter({hasText:"未收到保存结果"});
    await warning.waitFor({timeout:4000});
    assert.equal(await content.inputValue(),"纸飞机");
    assert.ok(await warning.evaluate(el=>el.getBoundingClientRect().bottom<=window.innerHeight+1));
    await page.reload();
    await page.getByRole("button",{name:"设置",exact:true}).click();
    await selectSettingsTab(page,"memory");
    if (reminder) await page.getByRole("tab",{name:"挂念与提醒"}).click();
    await fill();
    await t.waitFor(async()=>assert.equal(await content.inputValue(),""));
    await fill();
    await t.waitFor(()=>assert.equal(tokens.length,3));
    assert.match(tokens[0],/^[a-f0-9]{32}$/);
    assert.equal(tokens[1],tokens[0]);
    assert.notEqual(tokens[2],tokens[1]);
  });
}

test("temporary conversation distinguishes profile scope and warns before forgetting a fact", async t => {
  const {page,writes} = await memoryPage(t,"local",390,844,(url,req)=>{
    if (url.pathname.endsWith("/memory/v2/status")) return {json:{primary_session_id:"original",pending_retry_count:0}};
    if (url.pathname.endsWith("/memory/v2/profile") && req.method()==="GET") return {json:{slots:[
      {id:"fact",content:"提前订票",slot_type:"hard_fact",status:"active"},
    ]}};
  });
  await page.getByRole("button",{name:"回到主陪伴对话"}).waitFor();
  await page.getByRole("heading",{name:/主线已生效/}).waitFor();
  await page.getByRole("button",{name:"删除",exact:true}).click();
  await page.getByText(/原聊天、摘要和其他记忆仍可能被引用/).waitFor();
  await page.getByRole("button",{name:"取消",exact:true}).click();
  assert.equal(writes.length,0);
});
