import assert from "node:assert/strict";
import test from "node:test";
import { openApp, selectSettingsTab } from "./support/browser.mjs";

test("the most recently selected branch owns its preview, and closing it cancels waiting requests", async t => {
  const session = {id:"chat",title:"春日",active_branch_id:"main",character_id:"sample"};
  const branches = [{id:"main",name:"初春"},{id:"later",name:"春末",parent_branch_id:"main"}];
  const old = Promise.withResolvers();
  const page = await openApp(t,{init:()=>{
    const fetchNow=window.fetch.bind(window);
    window.stopped=[];
    window.fetch=(url,init)=>{
      if(String(url).includes("/preview")) init?.signal?.addEventListener("abort",()=>window.stopped.push(String(url)));
      return fetchNow(url,init);
    };
  },api(url) {
    if(url.pathname==="/api/sessions") return {json:{sessions:[session]}};
    if(url.pathname==="/api/sessions/chat") return {json:{session,active_branch_id:"main",branches,messages:[]}};
    if(url.pathname.endsWith("/main/preview")) return old.promise;
    if(url.pathname.endsWith("/later/preview")) return {json:{recent:[{id:"second",role:"user",seq:12,display_text:"新的分支内容"}]}};
  }});
  await page.getByRole("button",{name:"设置",exact:true}).click();
  await selectSettingsTab(page,"sessions");
  const main=page.locator(".settings-record-row").filter({hasText:"初春"}).first();
  const later=page.locator(".settings-record-row").filter({hasText:"春末"});
  const pending=page.waitForRequest(r=>r.url().endsWith("/main/preview"));
  await main.getByRole("button",{name:"预览"}).click();
  await pending;
  await later.getByRole("button",{name:"预览"}).click();
  const body=page.getByText(/新的分支内容/);
  await body.waitFor();
  old.resolve({json:{recent:[{id:"old",role:"user",seq:1,display_text:"过期的预览"}]}});
  await t.waitFor(async()=>assert.equal(await page.evaluate(()=>window.stopped.filter(p=>p.endsWith("/main/preview")).length),1));
  assert.equal(await page.getByText(/过期的预览/).count(),0);
  assert.ok(await body.isVisible());
  await later.getByRole("button",{name:"收起",exact:true}).click();
  await body.waitFor({state:"hidden"});
});

test("a failed timeline opens an inline retry and reloading it refreshes the branch list", async t => {
  const session = {id:"chat",title:"当前对话",active_branch_id:"main",character_id:"sample"};
  const other = {...session,id:"second",title:"夜晚",branch_count:2};
  let reads=0;
  const page=await openApp(t,{viewport:{width:390,height:844},api(url){
    if(url.pathname==="/api/sessions")return {json:{sessions:[session,other]}};
    if(url.pathname==="/api/sessions/chat")return {json:{session,active_branch_id:"main",branches:[{id:"main",name:"聊天"}],messages:[]}};
    if(url.pathname.endsWith("/second/branches")) {
      if(++reads===1) return {status:503,json:{detail:"不应转发的正文"}};
      return {json:{active_branch_id:"main",branches:[{id:"main",name:reads===2?"晚饭":"睡前"}]}};
    }
  }});
  await page.getByRole("button",{name:"设置",exact:true}).click();
  await selectSettingsTab(page,"sessions");
  const row=page.locator(".settings-record-row").filter({hasText:"夜晚"});
  const toggle=row.getByRole("button",{name:/时间线/});
  await toggle.click();
  const retry=page.getByRole("button",{name:"重新读取时间线"});
  await retry.click({timeout:2500});
  await page.getByText(/晚饭/).first().waitFor();
  assert.equal(await page.getByText(/不应转发/).count(),0);
  await toggle.click();
  await toggle.click();
  await page.getByText(/睡前/).first().waitFor({timeout:2500});
  assert.ok(await page.getByRole("tabpanel").evaluate(el=>el.scrollWidth<=el.clientWidth+1));
  assert.equal(reads,3);
});

test("large session lists show the newest page first, search all titles and use local time", async t => {
  const sessions=Array.from({length:481},(_,idx)=>({
    id:"case"+idx, title:"对话编号"+idx, character_id:"sample", active_branch_id:"main",
    last_interaction_at:"2026-04-03T15:26:21.345+00:00",
  }));
  const page=await openApp(t,{init:()=>{
    const observer=new MutationObserver(()=>{
      if(!document.querySelector("input[type=search][placeholder*=对话]"))return;
      window.firstRows=document.querySelectorAll(".settings-record-row").length;
      observer.disconnect();
    });
    observer.observe(document,{subtree:true,childList:true});
  },api(url){
    if(url.pathname==="/api/sessions")return {json:{sessions}};
    if(url.pathname==="/api/sessions/case0")return {json:{session:sessions[0],active_branch_id:"main",branches:[],messages:[]}};
  }});
  await page.getByRole("button",{name:"设置",exact:true}).click();
  await selectSettingsTab(page,"sessions");
  const first=await page.evaluate(()=>window.firstRows);
  assert.ok(first>0 && first<100, "initial mounted sessions: " + first);
  const search = page.getByPlaceholder("搜索对话标题…");
  await search.fill("对话编号480");
  const target=page.locator(".settings-record-row").filter({hasText:"对话编号480"});
  await target.waitFor();
  const expected = await page.evaluate(stamp=>{
    const date=new Date(stamp);
    return [date.getFullYear(), date.getMonth()+1, date.getDate(), date.getHours(), date.getMinutes()];
  },sessions[0].last_interaction_at);
  assert.deepEqual((await target.locator("time").innerText({timeout:1500})).match(/\d+/g).map(Number),expected);
  await search.fill("");
  await t.waitFor(async()=>assert.equal(await page.locator(".settings-record-row").count(),sessions.length));
  await page.keyboard.press("Control+f");
  assert.equal(await target.count(),1);
});

test("a checkpoint can be previewed and continued on a new writable branch", async t => {
  const session = { id: "chat", title: "测试对话", active_branch_id: "main", character_id: "sample" };
  const branches = [
    { id: "main", name: "当前时间线", is_checkpoint: 0 },
    { id: "saved", name: "谈话备忘", is_checkpoint: 1, parent_branch_id: "main" },
  ];
  const writes = [];
  const detail = () => ({ session, branches, active_branch_id: session.active_branch_id, messages: [] });
  const page = await openApp(t, { api(url, req) {
    if (url.pathname === "/api/sessions") return { json: { sessions: [session] } };
    if (url.pathname === "/api/sessions/chat") {
      if (req.method() === "PATCH") writes.push(req.postDataJSON());
      return { json: detail() };
    }
    if (url.pathname === "/api/sessions/chat/branches/saved/preview") {
      return { json: { recent: [{ id: "one", seq: 1, role: "user", display_text: "保存时的消息" }] } };
    }
    if (url.pathname === "/api/sessions/chat/branches") {
      if (req.method() === "POST") {
        const payload = req.postDataJSON();
        writes.push(payload);
        branches.push({ id: "continued", name: payload.name, is_checkpoint: 0, parent_branch_id: payload.source_branch_id });
        session.active_branch_id = "continued";
      }
      return { json: detail() };
    }
  } });
  await page.getByRole("button", { name: "设置", exact: true }).click();
  await selectSettingsTab(page, "sessions");
  const panel = page.getByRole("tabpanel");
  const checkpoint = panel.locator(".settings-record-row").filter({ hasText: "只读检查点" });
  assert.equal(await checkpoint.getByRole("button", { name: "切换", exact: true }).count(), 0);
  for (const [width, height] of [[1440, 900], [1024, 768], [768, 1024], [390, 844]]) {
    await page.setViewportSize({ width, height });
    const fork = checkpoint.getByRole("button", { name: "从此创建分支" });
    await fork.scrollIntoViewIfNeeded();
    assert.ok(await fork.isVisible());
    assert.ok(await panel.evaluate(el => el.scrollWidth <= el.clientWidth + 1));
  }
  await checkpoint.getByRole("button", { name: "预览" }).click();
  await panel.getByText(/保存时的消息/).waitFor();
  assert.deepEqual(writes, []);
  await checkpoint.getByRole("button", { name: "从此创建分支" }).click();
  await t.waitFor(() => assert.equal(session.active_branch_id, "continued"));
  assert.equal(writes.length, 1);
  assert.equal(writes[0].source_branch_id, "saved");
  assert.ok(writes[0].name);
  await panel.getByText(writes[0].name, { exact: false }).first().waitFor();
});
