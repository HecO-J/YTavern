import assert from "node:assert/strict";
import test from "node:test";
import { openApp, selectSettingsTab } from "./support/browser.mjs";

function fixture(count) {
  const sessions = Array.from({length:count}, (_, i) => ({
    id: "room" + i, title: i === 0 ? "山间散步" : "夜航第" + i + "次",
    active_branch_id:"main", character_id:"sample", message_count:i,
    last_interaction_at:"2026-04-03T15:26:21.345+00:00",
  }));
  return url => {
    if (url.pathname === "/api/sessions") return {json:{sessions}};
    const session = sessions.find(item => url.pathname === "/api/sessions/" + item.id);
    if (session) return {json:{session, active_branch_id:"main", branches:[], messages:[]}};
  };
}

test("a large conversation picker can jump to the end or filter before the last page is painted", async t => {
  const page = await openApp(t, {api:fixture(1301), init:() => {
    const observer = new MutationObserver(() => {
      const choices = document.querySelectorAll(".top-bar [role=option]");
      if (!choices.length) return;
      window.firstOptions = choices.length;
      observer.disconnect();
    });
    observer.observe(document,{childList:true,subtree:true});
  }});
  const trigger = page.getByRole("button", {name:"切换对话"});
  await trigger.focus();
  await page.keyboard.press("ArrowDown");
  const search = page.getByRole("combobox", {name:"搜索对话"});
  await search.waitFor({timeout:2000});
  assert.ok(await page.evaluate(()=>window.firstOptions > 0 && window.firstOptions < 100));
  assert.equal(await search.evaluate(el=>el === document.activeElement), true);
  await page.keyboard.press("End");
  const state = await search.evaluate(el => {
    const list = document.getElementById(el.getAttribute("aria-controls")).getBoundingClientRect();
    const item = document.getElementById(el.getAttribute("aria-activedescendant"));
    const rect = item.getBoundingClientRect();
    return [item.getAttribute("aria-posinset"),item.getAttribute("aria-setsize"),
      rect.top >= list.top - 1 && rect.bottom <= list.bottom + 1];
  });
  assert.deepEqual(state, ["1301","1301",true]);
  await page.keyboard.press("Enter");
  await t.waitFor(async()=>assert.equal(await trigger.innerText(),"夜航第1300次"));
  await trigger.click();
  await search.fill("白天");
  await page.getByText(/没有匹配的对话/).waitFor({timeout:2000});
  await search.fill("第1次");
  assert.equal(await page.getByRole("option").count(),1);
  await page.keyboard.press("Enter");
  await t.waitFor(async()=>assert.equal(await trigger.innerText(),"夜航第1次"));
  assert.equal(await trigger.evaluate(el=>el === document.activeElement),true);
});

test("touch selection leaves the keyboard closed until requested, then survives a shorter viewport", async t => {
  const page = await openApp(t, {api:fixture(33), hasTouch:true, viewport:{width:390,height:844}});
  const trigger = page.getByRole("button", {name:"切换对话"});
  await trigger.tap();
  const search = page.getByRole("combobox", {name:"搜索对话"});
  await search.waitFor({timeout:2000});
  assert.ok(await search.evaluate(el=>el !== document.activeElement));
  await search.tap();
  await page.setViewportSize({width:390,height:460});
  await search.fill("第32次",{timeout:1600});
  const item = page.getByRole("option", {name:/第32次/});
  const rect = await item.boundingBox();
  assert.ok(rect.x >= 0 && rect.x + rect.width <= 390 && rect.y + rect.height <= 460);
  await page.keyboard.press("Escape");
  assert.equal(await trigger.getAttribute("aria-expanded"),"false");
  assert.equal(await trigger.innerText(),"山间散步");
  await trigger.tap();
  assert.equal(await search.inputValue(),"");
  await item.tap();
  await t.waitFor(async()=>assert.equal(await trigger.innerText(),"夜航第32次"));
});

test("changing the selection cancels a slow history read, even when returning to the current title",async t=>{
  const data = fixture(3);
  const slow = Promise.withResolvers();
  const path = "/api/sessions/room1";
  const page = await openApp(t, {init:() => {
    const original = window.fetch;
    window.fetch = (url, opts) => {
      if (String(url).endsWith("/sessions/room1")) opts?.signal?.addEventListener("abort",()=>window.canceled=true);
      return original(url,opts);
    };
  }, api(url) {
    if (url.pathname === path) return slow.promise;
    return data(url);
  }});
  const picker = page.getByRole("button",{name:"切换对话"});
  const draft = page.locator("#chat-composer-input");
  await draft.fill("留在这里");
  const request = page.waitForRequest(req=>req.url().endsWith(path));
  await picker.click();
  await page.getByRole("option",{name:/第1次/}).click();
  await request;
  const busy = await picker.getAttribute("aria-busy");
  const send = page.getByRole("button",{name:"发送消息"});
  const blocked = await send.isDisabled();
  await picker.click();
  await page.getByRole("option",{name:/山间散步/}).click();
  const aborted = await page.evaluate(()=>window.canceled);
  slow.resolve(data({pathname:path}));
  assert.equal(busy,"true");
  assert.equal(aborted,true);
  assert.equal(blocked,true);
  assert.equal(await send.isEnabled(),true);
  assert.equal(await draft.inputValue(),"留在这里");
  await page.waitForFunction(()=>document.querySelector(".top-bar [aria-label=切换对话]").getAttribute("aria-busy") !== "true");
  assert.equal(await picker.innerText(),"山间散步");
});

test("a failed read from conversation management never claims it switched or discards the current draft",async t=>{
  const data = fixture(2);
  const page = await openApp(t,{api(url) {
    if (url.pathname.endsWith("/sessions/room1")) return {status:503,json:{detail:"private"}};
    return data(url);
  }});
  const input = page.locator("#chat-composer-input");
  await input.fill("山风吹来");
  await page.getByRole("button",{name:"设置",exact:true}).click();
  await selectSettingsTab(page,"sessions");
  const dialog = page.getByRole("dialog",{name:"设置"});
  await dialog.getByRole("button",{name:"打开",exact:true}).click();
  await dialog.getByText(/切换对话失败/).waitFor({timeout:2200});
  assert.doesNotMatch(await dialog.innerText(),/已切换|private/);
  await page.keyboard.press("Escape");
  assert.equal(await input.inputValue(),"山风吹来");
});
