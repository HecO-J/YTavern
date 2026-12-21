import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import test from "node:test";
import {openApp, selectSettingsTab} from "./support/browser.mjs";

const frameworkTitle = "YTavern";

test("the initial page and the installed web app identify the framework", () => {
  const html = readFileSync(new URL("../index.html", import.meta.url), "utf8");
  const manifest = JSON.parse(readFileSync(new URL("../public/manifest.json", import.meta.url), "utf8"));
  assert.ok(html.includes(`<title>${frameworkTitle}</title>`));
  assert.equal(manifest.name, frameworkTitle);
  assert.equal(manifest.short_name, frameworkTitle);
});

test("the framework title stays unchanged on narrow screens regardless of the nickname", async t => {
  const pack = {id:"sample", display_name:"示例", character_nickname:"阿星", app_title:frameworkTitle};
  const page = await openApp(t, {ready:false, viewport:{width:390,height:844}, api(url) {
    if (url.pathname === "/api/characters/active") return {json:pack};
  }});
  await page.waitForFunction(() => document.querySelector(".brand-chop-seal.is-leading")?.textContent === "星");
  for (const width of [390, 320, 1440]) {
    await page.setViewportSize({width,height:844});
    assert.equal(await page.title(), frameworkTitle);
    const title = page.locator(".brand-title");
    assert.equal(await title.innerText(), frameworkTitle);
    assert.ok(await title.evaluate(el => el.scrollWidth <= el.clientWidth + 1), "clipped title at " + width);
  }
});

test("a compact branded title keeps the pack name and its own nickname seal", async t => {
  const pack = {id:"sample", display_name:"示例", character_nickname:"阿星", app_title:"星光酒馆 · YTavern"};
  const page = await openApp(t, {ready:false, viewport:{width:390,height:844}, api(url) {
    if (url.pathname === "/api/characters/active") return {json:pack};
  }});
  await page.waitForFunction(title => document.title === title, pack.app_title);
  assert.equal(await page.locator(".brand-title").innerText(), "星光酒馆");
  assert.equal(await page.locator(".brand-chop-seal.is-leading").textContent(), "星");
});

async function setup(t, {saveFailure = false, switchFailure = false} = {}) {
  const packs = ["A","B"].map(id => ({id, display_name:"角色" + id, app_title:id === "A" ? "测试酒馆" : ""}));
  const descriptions = {A:"原文 A", B:"原文 B"};
  const writes = [];
  let active = packs[0];
  const allowSwitch = Promise.withResolvers();
  const health = () => ({tts_ready:false, tts_loading:active.id === "B", is_ascii_path:true});
  const page = await openApp(t, {api:async (url, req) => {
    if (url.pathname === "/api/characters") return {json:{characters:packs}};
    if (url.pathname === "/api/health") return {json:health()};
    if (url.pathname === "/api/characters/active") {
      if (req.method() === "POST") {
        const id = req.postDataJSON().character_id;
        writes.push(["switch", id]);
        await allowSwitch.promise;
        if (switchFailure) return {status:503, json:{detail:"切换失败"}};
        active = packs.find(p => p.id === id);
        return {json:{ok:true, character:active, health:health()}};
      }
      return {json:active};
    }
    if (url.pathname === "/api/character") {
      if (req.method() === "PUT") {
        const id = url.searchParams.get("pack");
        writes.push(["save", id, active.id]);
        if (saveFailure) return {status:503, json:{detail:"保存失败"}};
        descriptions[id] = req.postDataJSON().data.description;
      }
      return {json:{data:{description:descriptions[active.id], first_mes:"你好", name:active.id}, _meta:{}}};
    }
    const session = {id:"session"+active.id, character_id:active.id, title:"测试", active_branch_id:"main"};
    if (url.pathname === "/api/sessions") return {json:{sessions:[session]}};
    if (url.pathname === "/api/sessions/"+session.id)
      return {json:{session, active_branch_id:"main", messages:[], branches:[]}};
  }});
  t.after(() => allowSwitch.resolve());
  await page.getByRole("button",{name:"设置", exact:true}).click();
  await selectSettingsTab(page,"card");
  const description = page.locator("#settings-panel textarea").first();
  await description.fill("新描述");
  const choice = page.locator("#active-character-pack");
  const dialog = page.locator(".unsaved-changes");
  return {page, choice, description, writes, dialog, allowSwitch};
}

test("switching asks only for dirty cards, saves to A before activating B and shows progress", async t => {
  const {page, choice, description, writes, dialog, allowSwitch} = await setup(t);
  await choice.selectOption("B");
  await dialog.getByRole("button", {name:"取消"}).click();
  assert.equal(await description.inputValue(), "新描述");
  assert.equal(await choice.inputValue(), "A");
  assert.deepEqual(writes, []);
  await choice.selectOption("B");
  await dialog.getByRole("button", {name:"保存并切换"}).click();
  await page.getByText(/正在切换到「角色B」/).waitFor();
  await t.waitFor(() => assert.deepEqual(writes, [["save","A","A"],["switch","B"]]));
  allowSwitch.resolve();
  await page.getByText(/正在准备角色B的语音/).waitFor();
  await t.waitFor(async () => assert.equal(await description.inputValue(), "原文 B"));
  assert.equal(await page.title(), frameworkTitle);
  assert.equal(await page.locator(".brand-long").textContent(), frameworkTitle);
  assert.equal(await page.locator(".brand-short").textContent(), frameworkTitle);
  await choice.selectOption("A");
  await t.waitFor(async () => assert.equal(await description.inputValue(), "新描述"));
  assert.equal(await page.title(), "测试酒馆");
  assert.equal(await page.locator(".brand-long").textContent(), "测试酒馆");
  assert.deepEqual(writes, [["save","A","A"],["switch","B"],["switch","A"]]);
});

test("a failed card save retains the original character and unsaved edits", async t => {
  const {page, choice, description, writes, dialog} = await setup(t, {saveFailure:true});
  await choice.selectOption("B");
  await dialog.getByRole("button", {name:"保存并切换"}).click();
  await page.locator(".settings-status-actions").getByText(/保存.*失败/).waitFor();
  assert.equal(await description.inputValue(), "新描述");
  assert.equal(await choice.inputValue(), "A");
  assert.deepEqual(writes, [["save","A","A"]]);
});

test("discarding skips writes and a failed switch reports the actual current character", async t => {
  const {page, choice, writes, dialog, allowSwitch} = await setup(t, {switchFailure:true});
  allowSwitch.resolve();
  await choice.selectOption("B");
  await dialog.getByRole("button", {name:"放弃修改"}).click();
  await page.getByText(/切换未完成，当前为角色A/).waitFor();
  assert.equal(await choice.inputValue(), "A");
  assert.deepEqual(writes, [["switch","B"]]);
});
