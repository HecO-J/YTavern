import test from "node:test";
import assert from "node:assert/strict";
import {openApp, selectSettingsTab} from "./support/browser.mjs";

const main = {id:"first", title:"初见", character_id:"sample", active_branch_id:"main", is_primary_companion:1};
const trial = {...main, id:"trial", title:"临时问答", is_primary_companion:0, is_test_session:1};
const archived = {...trial, id:"old", title:"去年", library_state:"archived"};

test("a stalled or failed soundboard cannot block chat, and retry leaves the draft alone", async t => {
  const pending = Promise.withResolvers();
  let sounds = 0, reads = 0;
  const page = await openApp(t, {ready:false,api(url) {
    if (url.pathname === "/api/sessions") return {json:{sessions:[main]}};
    if (url.pathname === "/api/sessions/first") {
      reads++;
      return {json:{session:main,messages:[],branches:[]}};
    }
    if (url.pathname === "/api/soundboard") return ++sounds === 1 ? pending.promise : {json:{clips:{},pack_id:"sample"}};
  }});
  try {
    await page.getByRole("button",{name:"切换对话"}).waitFor({timeout:2400});
    await page.locator("#chat-composer-input").fill("正在写");
  } finally {
    pending.resolve({status:503,json:{detail:"unavailable"}});
  }
  const retry = page.getByRole("button",{name:"重试音效"});
  await retry.click({timeout:2600});
  await retry.waitFor({state:"hidden"});
  assert.equal(await page.locator("#chat-composer-input").inputValue(),"正在写");
  assert.deepEqual([sounds, reads],[2,1]);
});

test("only explicitly selected temporary chats can enter the bin, then be restored", async t => {
  let moved = false;
  const writes = [];
  const page = await openApp(t, {viewport:{width:390,height:844}, api(url,req) {
    if (url.pathname === "/api/sessions") return {json:{sessions:moved ? [main,archived] : [main,archived,trial]}};
    if (url.pathname === "/api/sessions/first") return {json:{session:main,messages:[],branches:[]}};
    if (url.pathname === "/api/sessions/test/trash") return {json:{sessions:moved ? [trial] : []}};
    if (url.pathname.startsWith("/api/sessions/test/")) {
      writes.push([req.method(),url.pathname,req.postDataJSON()]);
      moved = req.method() === "DELETE";
      return {json:{ok:true,moved:1}};
    }
  }});
  assert.match(await page.getByRole("button",{name:"切换对话"}).innerText(), /主陪伴/);
  await page.locator(".top-settings").click();
  await selectSettingsTab(page,"sessions");
  const area = page.locator(".session-library");
  const btn = name => area.getByRole("button",{name,exact:true});
  assert.equal(await area.getByRole("checkbox").count(),1);
  await area.getByRole("checkbox",{name:/临时问答/}).check();
  await btn("移入回收站 (1)").click();
  assert.deepEqual(writes,[]);
  await btn("确认移入").click();
  await area.getByRole("checkbox").waitFor({state:"detached"});
  await btn("回收站").click();
  await btn("恢复").click();
  await t.waitFor(()=>assert.deepEqual(writes,[
    ["DELETE","/api/sessions/test/batch",{character_id:"sample", session_ids:["trial"]}],
    ["POST","/api/sessions/test/restore",{character_id:"sample",session_id:trial.id}],
  ]));
});
