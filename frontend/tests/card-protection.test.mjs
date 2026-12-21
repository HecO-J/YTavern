import assert from "node:assert/strict";
import test from "node:test";
import {openApp, selectSettingsTab} from "./support/browser.mjs";

async function editor(t) {
  const writes = [];
  let card = {_meta:{can_undo:true, revision:"saved"}, data:{name:"星", nickname:"甲", post_history_instructions:"原指令",
    character_book:{entries:{first:{content:"隐藏设定", enabled:true, extensions:{unknown:42}}}}}};
  const page = await openApp(t, {api(url, req) {
    if (!url.pathname.startsWith("/api/character/") && url.pathname !== "/api/character") return;
    if (req.method() !== "GET") writes.push(url.pathname);
    if (req.method() === "PUT") card = req.postDataJSON();
    return {json:card};
  }});
  const open = async () => {
    await page.getByRole("button", {name:"设置", exact:true}).click();
    await selectSettingsTab(page, "card");
    await page.getByLabel("昵称", {exact:true}).waitFor();
  };
  await open();
  return {page, open, writes, read:()=>card.data};
}

test("card editor preserves embedded fields, saves explicitly on finish and restores a reload draft", async t => {
  const {page, open, read, writes} = await editor(t);
  await page.getByLabel("昵称", {exact:true}).fill("乙");
  await page.reload();
  await open();
  assert.equal(await page.getByLabel("昵称", {exact:true}).inputValue(), "乙");
  await page.getByText(/档案内的世界书/).first().click();
  await page.getByLabel("启用条目 1").uncheck();
  await page.getByLabel("对话后的附加指令").fill("新指令");
  await page.getByRole("button", {name:"保存并完成"}).click();
  await t.waitFor(()=>assert.equal(writes.length,1));
  assert.equal(read().post_history_instructions,"新指令");
  assert.deepEqual(read().character_book.entries.first, {enabled:false,disable:true,content:"隐藏设定",extensions:{unknown:42}});
});

test("edits during finish remain open and use the revision returned by the pending save", async t => {
  const first = Promise.withResolvers();
  const revisions = [];
  const page = await openApp(t, {api(url,req) {
    if (url.pathname !== "/api/character") return;
    if (req.method() === "PUT") {
      revisions.push(req.postDataJSON()._meta.revision);
      if (revisions.length === 1) return first.promise;
      return {json:req.postDataJSON()};
    }
    return {json:{data:{name:"星",nickname:"甲"},_meta:{revision:"one"}}};
  }});
  await page.getByRole("button",{name:"设置",exact:true}).click();
  await selectSettingsTab(page,"card");
  const nick=page.getByLabel("昵称",{exact:true});
  await nick.fill("乙");
  const finish=page.getByRole("button",{name:"保存并完成"});
  await finish.click();
  await t.waitFor(()=>assert.equal(revisions.length,1));
  await nick.fill("丙");
  first.resolve({json:{data:{name:"星",nickname:"乙"},_meta:{revision:"two"}}});
  await finish.click({timeout:3000});
  await t.waitFor(()=>assert.deepEqual(revisions,["one","two"]));
});

test("cancel reset and import leaves the current character intact", async t => {
  const {page, writes} = await editor(t);
  await page.getByRole("button", {name:"还原默认档案"}).click();
  await page.getByRole("button", {name:"取消", exact:true}).click();
  await page.locator('input[type=file][accept=".png,.json"]').setInputFiles({name:"new.json",mimeType:"application/json",buffer:Buffer.from("{}")});
  await page.getByRole("button", {name:"新建独立角色"}).waitFor();
  await page.keyboard.press("Escape");
  assert.deepEqual(writes,[]);
});

test("undo and reset have distinct confirmations and send different requests", async t => {
  const {page, writes} = await editor(t);
  const click = (name) => page.getByRole("button", {name, exact:true}).click({timeout:3000});
  await click("恢复上一版档案");
  await click("确认恢复上一版");
  await t.waitFor(() => assert.deepEqual(writes, ["/api/character/undo"]));
  await click("还原默认档案");
  await click("确认还原默认");
  await t.waitFor(() => assert.deepEqual(writes, ["/api/character/undo", "/api/character/reset_override"]));
});
