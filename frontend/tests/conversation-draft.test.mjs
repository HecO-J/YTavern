import assert from "node:assert/strict";
import { test } from "node:test";
import { openApp } from "./support/browser.mjs";

async function openConversations(t, {send, init, upload} = {}) {
  let pack = "sample";
  const pages = [{id: "one", title: "第一段"}, {id: "two", title: "第二段"}];
  const attachment = {id: "file", kind: "text", name: "note.txt", mime: "text/plain", size: 4, url: "/uploads/file"};
  const page = await openApp(t, {init, api(url, req) {
    const sessions = pages.map(s => ({...s, character_id: pack, active_branch_id: "main"}));
    if (url.pathname === "/api/characters/active") return {json: {id: pack, display_name: pack, app_title: "测试酒馆"}};
    if (url.pathname === "/api/sessions") return {json: {sessions}};
    const session = sessions.find(s => url.pathname === "/api/sessions/" + s.id);
    if (session) return {json: {session, active_branch_id: "main", messages: [], branches: []}};
    if (url.pathname === "/api/chat/upload") return upload?.(url, req) ?? {json: attachment};
    if (url.pathname === "/api/chat/send") return send?.(req) ?? {json: {}};
  }});
  const input = page.locator("#chat-composer-input");
  const picker = page.getByRole("button", {name: "切换对话"});
  async function select(title) {
    await picker.click();
    await page.getByRole("option", {name: new RegExp(title)}).click();
    await t.waitFor(async () => assert.equal(await picker.innerText(), title));
  }
  return {page, input, select, setPack(id) { pack = id; }};
}

function textFile(name) {
  return {name, mimeType:"text/plain", buffer:Buffer.from("sample")};
}
function uploaded(name) {
  return {json:{id:name, name, kind:"text", mime:"text/plain", size:6, url:"/api/uploads/" + name}};
}

test("saving a scene note locks only that conversation and releases the editor on failure", async t => {
  const {page, select} = await openConversations(t);
  const pending = Promise.withResolvers();
  t.after(() => pending.resolve());
  await page.route("**/api/sessions/one", async route => {
    if (route.request().method() !== "PATCH") return route.fallback();
    await pending.promise;
    await route.fulfill({status:503, json:{}});
  });
  await page.locator("#composer-fn-trigger").click();
  await page.getByRole("menuitemcheckbox", {name:/场景导演便签/}).click();
  const note = page.locator(".author-note-bar input");
  const save = page.locator(".author-note-bar button");
  await note.fill("保留的文本");
  const saving = page.waitForRequest(r => r.method() === "PATCH" && r.url().endsWith("/sessions/one"));
  await save.click();
  await saving;
  assert.equal(await note.isEditable(), false);
  assert.equal(await save.isEnabled(), false);
  pending.resolve();
  await t.waitFor(async () => assert.ok(await note.isEditable() && await save.isEnabled()));
  assert.equal(await note.inputValue(), "保留的文本");
  await select("第二段");
  assert.equal(await note.inputValue(), "");
});

test("an existing profile can resume and clear its old draft without resurrecting it on reload", async t => {
  const {page, input} = await openConversations(t, {init: () => {
    if (sessionStorage.getItem("seeded")) return;
    sessionStorage.setItem("seeded", "1");
    localStorage.setItem("yousatavern.last-session.sample", "two");
    localStorage.setItem('yousatavern.draft.["sample","two"]', JSON.stringify({text:"原来的草稿", attachments:[]}));
  }});
  await t.waitFor(async () => assert.equal(await input.inputValue(), "原来的草稿"));
  await input.fill("更新后的草稿");
  await t.waitFor(async () => assert.equal(await page.evaluate(() =>
    JSON.parse(localStorage.getItem('ytavern.draft.["sample","two"]'))?.text), "更新后的草稿"));
  await input.fill("");
  await page.reload();
  await t.waitFor(async () => assert.equal(await page.getByRole("button", {name:"切换对话"}).innerText(), "第二段"));
  assert.equal(await input.inputValue(), "");
  assert.equal(await page.evaluate(() => localStorage.getItem("ytavern.last-session.sample")), "two");
});

test("a newer canonical draft wins when both generations exist", async t => {
  const {input} = await openConversations(t, {init: () => {
    for (const [key, text] of [["yousatavern", "旧"], ["ytavern", "新"]]) {
      localStorage.setItem(key + '.draft.["sample","one"]', JSON.stringify({text, attachments:[]}));
    }
  }});
  await t.waitFor(async () => assert.equal(await input.inputValue(), "新"));
});

test("discard checks other drafts before releasing a never-sent attachment", async t => {
  const descriptor = {...uploaded("note.txt").json, stored_name:"att_abc_note.txt",draft_token:"a".repeat(32)};
  const {page} = await openConversations(t,{upload:()=>({json:descriptor})});
  const discarded=[];
  await page.route("**/api/chat/discard-draft-upload", route=>{
    discarded.push(route.request().postDataJSON());
    return route.fulfill({json:{removed:true}});
  });
  const files = page.locator(".composer-capsule input[type=file]").last();
  const remove = page.getByRole("button",{name:"移除 note.txt"});
  await files.setInputFiles(textFile("note.txt"));
  const key = 'yousatavern.draft.["sample","two"]';
  await page.evaluate(([key,d])=>localStorage.setItem(key,JSON.stringify({text:"",attachments:[d]})),[key,descriptor]);
  await remove.click();
  await files.setInputFiles(textFile("note.txt"));
  await remove.waitFor();
  assert.equal(discarded.length,0);
  await page.evaluate(key=>localStorage.removeItem(key),key);
  await remove.click();
  await t.waitFor(()=>assert.deepEqual(discarded,[{character_id:"sample",stored_name:descriptor.stored_name,
    draft_token:descriptor.draft_token}]));
});

test("the keyboard leaves the send button and conversation reachable with six files, a note and a long draft", async t => {
  const {page, input} = await openConversations(t, {upload: u => uploaded(u.searchParams.get("filename"))});
  await page.setViewportSize({ width:390, height:844 });
  await page.locator("#composer-fn-trigger").click();
  await page.getByRole("menuitemcheckbox", {name:/场景导演便签/}).click();
  const files = Array.from({length:7}, (_, i) => textFile("周末出门计划和旅行笔记版本" + i + ".txt"));
  await page.locator(".composer-capsule input[type=file]").last().setInputFiles(files);
  await page.waitForFunction(() => document.querySelectorAll(".attachment-chip:not(.upload-progress)").length === 6);
  const plus = page.getByRole("button", {name:"添加图片或文档"});
  assert.equal(await plus.innerText(), "6");
  assert.equal(await plus.getAttribute("aria-description"), "已添加 6 个附件");
  await page.locator(".composer-notice").waitFor();
  const draft = "今天要去散步吗？\n".repeat(30);
  await input.fill(draft);
  for (const height of [505, 440, 844]) {
    await page.setViewportSize({ width:390, height });
    const state = await page.evaluate(() => {
      const send = document.querySelector(".send-circle-btn");
      const {x, y, width, height, bottom} = send.getBoundingClientRect();
      const chat = document.querySelector(".chat-scroll");
      return {visible:bottom <= innerHeight && send.contains(document.elementFromPoint(x+width/2, y+height/2)),
        room: chat.clientHeight, fits:document.documentElement.scrollWidth === innerWidth &&
          [...document.querySelectorAll(".composer-inner,.composer-capsule")].every(el => el.scrollWidth <= el.clientWidth)};
    });
    assert.ok(state.visible && state.fits && state.room >= 60, JSON.stringify({height,...state}));
    assert.equal(await input.inputValue(), draft);
  }
  await page.getByRole("button",{name:"移除 " + files[5].name}).click();
  assert.equal(await page.locator(".attachment-chip").count(), 5);
  assert.equal(await plus.innerText(), "5");
});

test("a keyboard resizing just the visual viewport keeps chat and settings reachable without locking pinch zoom", async t => {
  const {page, input} = await openConversations(t);
  await page.setViewportSize({width:390, height:844});
  await input.fill("春天的第一场雨\n".repeat(18));
  const viewport = (height, top, scale = 1) => page.evaluate(async ({height,top,scale}) => {
    const view = window.visualViewport;
    for (const [key, value] of Object.entries({height, offsetTop:top, scale})) {
      Object.defineProperty(view, key, {value, configurable:true});
    }
    view.dispatchEvent(new Event("resize"));
    view.dispatchEvent(new Event("scroll"));
    await new Promise(requestAnimationFrame);
  }, {height,top,scale});
  await viewport(460, 90);
  const send = await page.locator(".send-circle-btn").boundingBox();
  assert.ok(send.y + send.height <= 550 && send.y >= 90);
  await page.getByRole("button", {name:"设置", exact:true}).click();
  const drawer = page.getByRole("dialog", {name:"设置"});
  await drawer.waitFor();
  await drawer.evaluate(el => Promise.all(el.getAnimations().map(a => a.finished)));
  const box = await drawer.boundingBox();
  assert.equal(box.y, 90);
  assert.equal(box.height, 460);
  for (const [height, top, scale] of [[420,20,2], [844,0,1]]) {
    await viewport(height,top,scale);
    const full = await drawer.boundingBox();
    assert.equal(full.y, 0);
    assert.equal(full.height, 844);
  }
});

test("mixed uploads keep successful files, continue after a failure and explain the limit", async t => {
  const seen = [];
  const {page} = await openConversations(t, {upload(url) {
    const name = url.searchParams.get("filename");
    seen.push([name, url.searchParams.get("pack")]);
    return name === "bad.txt" ? {status:400, json:{detail:"文件无法读取"}} : uploaded(name);
  }});
  const files = page.locator(".composer-capsule input[type=file]").last();
  await files.setInputFiles(["a.txt","bad.txt","b.txt"].map(textFile));
  const notice = page.locator(".composer-notice");
  await notice.waitFor();
  await page.getByRole("button",{name:"移除 b.txt"}).waitFor({timeout:3200});
  assert.match(await notice.innerText(), /bad.txt/);
  assert.equal(await page.locator(".attachment-chip").count(), 2);
  await files.setInputFiles(["c.txt","d.txt","e.txt","f.txt","g.txt"].map(textFile));
  await page.getByRole("button",{name:"移除 f.txt"}).waitFor();
  assert.match(await notice.innerText(), /6/);
  assert.equal(await page.locator(".attachment-chip").count(), 6);
  assert.deepEqual(seen.map(row=>row[0]),["a.txt","bad.txt","b.txt","c.txt","d.txt","e.txt","f.txt"]);
  assert.ok(seen.every(row=>row[1]==="sample"));
});

test("a second file selection cannot unlock send early or leak late uploads after switching twice", async t => {
  const first = Promise.withResolvers(), second = Promise.withResolvers();
  const starts = [];
  const {page,input,select} = await openConversations(t, {
    init: () => {
      const send = window.fetch.bind(window);
      window.cancelledUploads = 0;
      window.fetch = (url, options) => {
        if(String(url).includes("/chat/upload")) options?.signal?.addEventListener("abort",()=>window.cancelledUploads++);
        return send(url, options);
      };
    },
    upload(url) {
      const name = url.searchParams.get("filename");
      starts.push(name);
      return name === "a.txt" ? first.promise : second.promise;
    },
  });
  const files = page.locator(".composer-capsule input[type=file]").last();
  await input.fill("草稿");
  await files.setInputFiles(textFile("a.txt"));
  await files.setInputFiles(textFile("b.txt"));
  first.resolve(uploaded("a.txt"));
  await t.waitFor(()=>assert.deepEqual(starts, ["a.txt","b.txt"]));
  await page.getByRole("button",{name:"移除 a.txt"}).waitFor();
  assert.equal(await page.locator(".send-circle-btn").isDisabled(),true);
  await select("第二段");
  await input.fill("第二份草稿");
  assert.equal(await page.locator(".send-circle-btn").isEnabled(),true);
  await select("第一段");
  second.resolve(uploaded("b.txt"));
  await t.waitFor(async()=>assert.equal(await page.evaluate(()=>window.cancelledUploads),1));
  assert.equal(await input.inputValue(),"草稿");
  assert.equal(await page.locator(".attachment-chip").count(),1);
  assert.equal(await page.getByRole("button",{name:"移除 b.txt"}).count(),0);
});
test("text and attachments survive changing conversations, reloading and revisiting a character", async t => {
  const {page, input, select, setPack} = await openConversations(t);
  const text = "第一行\n  第二行 🌙 ";
  await input.fill(text);
  await page.locator(".composer-capsule input[type=file]").last().setInputFiles({name: "note.txt", mimeType: "text/plain", buffer: Buffer.from("note")});
  const attachment = page.getByRole("button", {name:"移除 note.txt"});
  await attachment.waitFor();
  await select("第二段");
  assert.equal(await input.inputValue(), "");
  assert.equal(await attachment.count(), 0);
  await input.fill("自己的第二份草稿");
  await page.reload();
  await t.waitFor(async () => assert.equal(await input.inputValue(), "自己的第二份草稿"));
  await select("第一段");
  assert.equal(await input.inputValue(), text);
  await attachment.waitFor();
  setPack("other");
  await page.reload();
  await page.waitForFunction(() => document.title === "测试酒馆");
  assert.equal(await input.inputValue(), "");
  assert.equal(await attachment.count(), 0);
  await input.fill("另一个角色");
  setPack("sample");
  await page.reload();
  await t.waitFor(async () => assert.equal(await input.inputValue(), text));
  await attachment.click();
  await input.fill("");
  await page.reload();
  await page.waitForFunction(() => document.title === "测试酒馆");
  assert.equal(await input.inputValue(), "");
  assert.equal(await attachment.count(), 0);
});

test("a failed send keeps the draft, an accepted send preserves newer typing and clears only its conversation", async t => {
  let result = {status: 503, json: {detail:"暂时不可用"}};
  let onRequest = () => {};
  const {page, input, select} = await openConversations(t, {send(req) { onRequest(req.postDataJSON()); return result; }});
  const submit = page.getByRole("button", {name: "发送消息"});
  await input.fill("第一次发送");
  await submit.click();
  await page.locator(".badge-warn").waitFor();
  await page.reload();
  await t.waitFor(async () => assert.equal(await input.inputValue(), "第一次发送"));
  let started = new Promise(resolve => { onRequest = resolve; });
  let accept;
  result = new Promise(resolve => { accept = () => resolve({json: {}}); });
  await submit.click();
  assert.equal((await started).text, "第一次发送");
  await input.fill("等回执时另写的内容");
  const sent = page.waitForResponse(res => res.url().endsWith("/api/chat/send"));
  accept();
  await sent;
  await page.reload();
  await t.waitFor(async () => assert.equal(await input.inputValue(), "等回执时另写的内容"));
  started = new Promise(resolve => { onRequest = resolve; });
  result = new Promise(resolve => { accept = () => resolve({json: {}}); });
  await submit.click();
  assert.equal((await started).session_id, "one");
  await select("第二段");
  await input.fill("留在第二段的草稿");
  assert.equal(await submit.isEnabled(), true);
  const finished = page.waitForResponse(res => res.url().endsWith("/api/chat/send"));
  accept();
  await finished;
  assert.equal(await input.inputValue(), "留在第二段的草稿");
  await select("第一段");
  assert.equal(await input.inputValue(), "");
  await select("第二段");
  assert.equal(await input.inputValue(), "留在第二段的草稿");
});

test("disabled storage preserves drafts within the window and explains the limitation", async t => {
  const {page, input, select} = await openConversations(t, {init: () => {
    Storage.prototype.setItem = () => { throw new DOMException("quota", "QuotaExceededError"); };
  }});
  await input.fill("仍可在窗口内找回");
  await page.getByText("草稿暂时只能保留在当前窗口，关闭前请复制留存。").waitFor();
  await select("第二段");
  assert.equal(await input.inputValue(), "");
  await select("第一段");
  assert.equal(await input.inputValue(), "仍可在窗口内找回");
});
