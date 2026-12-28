import assert from "node:assert/strict";
import test from "node:test";
import { fileURLToPath } from "node:url";
import { build } from "esbuild";
import { openApp } from "./support/browser.mjs";

const button = (host, name) => host.getByRole("button", {name, exact: true});
const floor = (page, id) => page.locator(`[data-message-id="m${id}"]`);
const frames = page => page.evaluate(() => new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done))));

function message(seq, session = "a", branch = "main") {
  return {session_id:session, branch_id:branch, id:"m"+seq, seq, role:"assistant", active_swipe_index:0,
    swipes:[{id:"s"+seq, swipe_index:0, display_text:"历史样本 " + seq + " *点头* 正文", segments:[]}]};
}

async function setup(t, {layout="bubble", count=3, api, init, ready=true, prepare} = {}) {
  const sessions = ["a","b"].map(id => ({id, title:"会话"+id, active_branch_id:"main", character_id:"sample"}));
  const messages = sessions.map(({id}) => Array.from({length:count}, (_,i) => message(i+1,id)));
  prepare?.(messages, sessions);
  const config = {theme_settings:{chat_layout_mode:layout,avatar_adapter_id:"portrait_2d"},voice_settings:{}};
  const page = await openApp(t, {ready, init, api(url, req) {
    const custom = api?.(url.pathname, req);
    if (custom) return custom;
    if (url.pathname === "/api/config") {
      if (req.method() === "PATCH") Object.assign(config.theme_settings, req.postDataJSON().theme_settings);
      return {json:config};
    }
    if (url.pathname === "/api/sessions") return {json:{sessions}};
    const i = sessions.findIndex(s => url.pathname === "/api/sessions/" + s.id);
    if (i !== -1) return {json:{session:sessions[i], messages:messages[i], active_branch_id:sessions[i].active_branch_id, branches:[]}};
  }});
  return {page, messages, sessions};
}

function streams() {
  window.EventSource = class {
    constructor() {
      window.emit = (type, seq, packet = {}) => this.onmessage({data:JSON.stringify({
        type, message_id:"m"+seq, swipe_id:"s"+seq, turn_id:10, branch_id:"main", ...packet,
      })});
    }
    close() {}
  };
}

test("closed history does no historical parsing during content, thinking or typing; 2000 rows mount around the cursor in pages", async t => {
  const {page} = await setup(t, {layout:"galgame", count:2000, init:streams});
  await page.waitForFunction(() => window.emit && document.querySelector(".galgame-text"));
  await page.evaluate(() => {
    const exec = RegExp.prototype.exec;
    window.historyParses = 0;
    RegExp.prototype.exec = function(text) {
      if (typeof text === "string" && text.startsWith("历史样本 ") && this.source.includes("[^*")) window.historyParses++;
      return exec.call(this, text);
    };
    window.emit("turn_started",2000);
    for (let i=0; i<30; i++) {
      window.emit("content_delta",2000,{delta:"正在写"});
      window.emit("thought_delta",2000,{delta:"正在想"});
    }
  });
  await page.locator("#chat-composer-input").pressSequentially("abcdef");
  await page.waitForFunction(() => document.querySelector(".galgame-text")?.textContent === "正在写".repeat(30));
  assert.equal(await page.locator("dialog.galgame-history-dialog").count(), 1);
  assert.equal(await page.locator(".galgame-history-list").count(), 0);
  assert.equal(await page.evaluate(() => window.historyParses), 0);
  const first = await page.evaluate(() => new Promise(resolve => {
    const dialog = document.querySelector(".galgame-history-dialog");
    const started = performance.now();
    window.longTasks = [];
    window.longTaskObserver = new PerformanceObserver(list => {
      for (const task of list.getEntries()) {
        if (task.startTime >= started) window.longTasks.push(task.duration);
      }
    });
    window.longTaskObserver.observe({entryTypes:["longtask"]});
    const observer = new MutationObserver(() => {
      if (!dialog.open) return;
      observer.disconnect();
      const current = dialog.querySelector(".is-current");
      const box = current.getBoundingClientRect();
      const list = current.closest(".galgame-history-list").getBoundingClientRect();
      resolve({count:dialog.querySelectorAll(".galgame-history-item").length, seq:current.querySelector(".mono").textContent,
        visible:box.top >= list.top && box.bottom <= list.bottom+1, ms:performance.now()-started});
    });
    observer.observe(dialog,{subtree:true, childList:true, attributes:true});
    document.querySelector('[aria-label="历史记录"]').click();
  }));
  t.diagnostic("Initial 2000-message history mount " + JSON.stringify(first));
  assert.ok(first.count > 0 && first.count <= 32);
  assert.equal(first.seq,"#2000");
  assert.ok(first.visible);
  await page.waitForFunction(n => document.querySelectorAll(".galgame-history-item").length > n, first.count);
  await page.waitForFunction(() => document.querySelectorAll(".galgame-history-item").length === 2000);
  const results = await page.evaluate(() => {
    window.longTaskObserver.disconnect();
    const item = document.querySelector(".galgame-history-item.is-current");
    const box = item.getBoundingClientRect(), list = item.closest(".galgame-history-list").getBoundingClientRect();
    return {visible:box.top >= list.top && box.bottom <= list.bottom + 1, longTasks:window.longTasks};
  });
  t.diagnostic("After all deferred mounts " + JSON.stringify(results));
  assert.equal(results.visible,true);
  assert.ok(await page.evaluate(() => window.historyParses >= 1999));
  await page.locator(".galgame-history-item").nth(786).getByText("定位此句").click();
  await page.locator(".galgame-history-list").waitFor({state:"detached"});
  assert.match(await page.locator(".galgame-text").textContent(), /历史样本 787 /);
  await button(page,"历史记录").click();
  await page.locator(".galgame-history-item.is-current").waitFor();
  assert.equal(await page.locator(".galgame-history-item.is-current .mono").textContent(),"#787");
  await page.keyboard.press("Escape");
  await page.locator(".galgame-history-list").waitFor({state:"detached"});
});

test("native find immediately reveals unmounted history and preserves selection", async t => {
  const {page} = await setup(t, {layout:"galgame",count:500});
  await button(page,"历史记录").click();
  const result = await page.evaluate(async () => {
    const list = document.querySelector(".galgame-history-list");
    const before = list.querySelectorAll(".galgame-history-item").length;
    const range = document.createRange();
    range.selectNodeContents(list.querySelector(".is-current .galgame-history-text"));
    getSelection().removeAllRanges();
    getSelection().addRange(range);
    const event = new KeyboardEvent("keydown", {key:"f",ctrlKey:true,bubbles:true,cancelable:true});
    document.dispatchEvent(event);
    await new Promise(done => requestAnimationFrame(done));
    return {before, after:list.querySelectorAll(".galgame-history-item").length, text:getSelection().toString(), prevented:event.defaultPrevented};
  });
  assert.ok(result.before < 500);
  assert.equal(result.after,500);
  assert.equal(result.prevented,false);
  assert.match(result.text,/历史样本 500/);
});

test("a late save cannot erase a different row's draft, and a failed save survives a layout change", async t => {
  const pending = Promise.withResolvers();
  let writes = 0;
  const {page} = await setup(t, {api(path,req) {
    if (path === "/api/messages/m2" && req.method() === "PATCH") {
      writes++;
      return pending.promise;
    }
  }});
  const edit = async id => {
    const row = floor(page,id);
    await button(row,"编辑").click();
    const field = row.locator("textarea").first();
    assert.ok(await field.evaluate(el => document.activeElement === el));
    return field;
  };
  await (await edit(3)).fill("三号未保存");
  await (await edit(2)).fill("二号未保存");
  try {
    await button(floor(page,2),"保存").click();
    await t.waitFor(() => assert.equal(writes,1));
    assert.equal(await button(floor(page,2),"取消").isDisabled(),true);
    assert.equal(await floor(page,2).getAttribute("aria-busy"),"true");
    assert.equal(await (await edit(3)).inputValue(),"三号未保存");
    await button(page,"切换剧场字幕").click();
    const field = page.locator(".galgame-edit-box textarea").first();
    await field.waitFor();
    pending.resolve({status:409,json:{detail:"消息版本或内容已变化，请先复制草稿，再重新打开编辑。"}});
    await page.getByText(/消息版本或内容已变化/).first().waitFor();
    assert.equal(await field.inputValue(),"三号未保存");
    await button(page.locator(".galgame-edit-box"),"取消").click();
    await t.waitFor(async () => assert.ok(await button(page,"更多操作").evaluate(el => el === document.activeElement)));
    await page.keyboard.press("Alt+g");
    assert.equal(await (await edit(2)).inputValue(),"二号未保存");
    assert.equal(await button(floor(page,2),"取消").isEnabled(),true);
    await button(floor(page,2),"取消").click();
    await t.waitFor(async () => assert.ok(await button(floor(page,2),"编辑").evaluate(el => el === document.activeElement)));
  } finally { pending.resolve({status:500,json:{}}); }
});

async function changeSession(page, id) {
  const picker = button(page,"切换对话");
  await picker.click();
  await page.getByRole("option",{name:new RegExp("会话"+id)}).click();
  await page.waitForFunction(title => document.querySelector('[aria-label="切换对话"]')?.innerText === title, "会话"+id);
  await frames(page);
}

test("a deferred restored editor leaves the composer focused at the live tail", async t => {
  const {page} = await setup(t, {count:512});
  const first = floor(page,1);
  await button(first,"编辑").click();
  const field = first.locator("textarea").first();
  assert.ok(await field.evaluate(el => el === document.activeElement));
  await field.fill("旧楼的草稿");
  await page.locator(".chat-scroll").evaluate(el => el.scrollTop = el.scrollHeight);
  await frames(page);
  await changeSession(page,"b");
  await page.evaluate(() => {
    const previous = document.querySelector(".chat-scroll");
    const observer = new MutationObserver(() => {
      const scroll = document.querySelector(".chat-scroll");
      if (!scroll || scroll === previous) return;
      observer.disconnect();
      window.mountedLater = !!scroll.querySelector(".history-space") && !scroll.querySelector('[data-message-id="m1"]');
      document.querySelector("#chat-composer-input").focus();
    });
    observer.observe(document.body, {childList:true,subtree:true});
  });
  await changeSession(page,"a");
  await field.waitFor({state:"attached"});
  assert.equal(await page.evaluate(() => window.mountedLater),true);
  assert.equal(await field.inputValue(),"旧楼的草稿");
  assert.equal(await page.evaluate(() => document.activeElement.id),"chat-composer-input");
  assert.ok(await page.locator(".chat-scroll").evaluate(el => el.scrollHeight-el.clientHeight-el.scrollTop <= 3));
});

test("a busy first frame recaptures a jumped-to placeholder on mount without another scroll", async t => {
  const {page} = await setup(t, {count:512, init:() => {
    // Simulate frames whose budget is already spent so the queue skips
    // mounting pages when the first reading measurement runs.
    const frame = window.requestAnimationFrame.bind(window);
    window.requestAnimationFrame = callback => frame(time => callback(time - 20));
    const observer = new MutationObserver(() => {
      const scroll = document.querySelector(".chat-scroll");
      const first = scroll?.querySelector(".chat-track > .history-space:first-child");
      if (!first) return;
      observer.disconnect();
      scroll.scrollTop = 0;
      scroll.dispatchEvent(new Event("scroll"));
      frame(() => { window.capturedSpacer = first.isConnected && scroll.scrollTop === 0; });
    });
    observer.observe(document, {childList:true,subtree:true});
  }});
  await floor(page,1).waitFor({state:"attached"});
  await frames(page);
  assert.equal(await page.evaluate(() => window.capturedSpacer),true);
  await page.keyboard.press("Alt+g");
  await page.locator(".galgame-text").waitFor();
  assert.match(await page.locator(".galgame-text").textContent(), /历史样本 1 /);
  await page.keyboard.press("Alt+g");
  await page.locator(".return-latest").click();
  await frames(page);
  await page.keyboard.press("Alt+g");
  await page.locator(".galgame-text").waitFor();
  assert.match(await page.locator(".galgame-text").textContent(), /历史样本 512 /);
});

test("reading inside the latest theatre line survives restoration and pauses advancement on a new reply", async t => {
  const {page,messages} = await setup(t, {layout:"galgame",init:streams,prepare([rows]) {
    rows.at(-1).swipes[0].display_text = "正在读的长回复。\n".repeat(80);
  }});
  const body = page.locator(".galgame-body");
  await body.evaluate(el => el.scrollTop = el.scrollHeight);
  await frames(page);
  await body.evaluate(el => el.scrollTop = 137);
  await frames(page);
  await changeSession(page,"b");
  await changeSession(page,"a");
  assert.equal(await body.evaluate(el => el.scrollTop),137);
  await body.evaluate(el => el.scrollTop = 91);
  await frames(page);
  messages[0].push(message(4));
  await page.evaluate(() => window.emit("turn_started",4));
  const pill = page.getByRole("button",{name:/有新回复/});
  await pill.waitFor();
  assert.match(await body.textContent(),/正在读的长回复/);
  assert.equal(await body.evaluate(el => el.scrollTop),91);
  await pill.click();
  await page.locator(".galgame-seq").getByText(/#4 /).waitFor();
});

test("theatre takes over a partial latest bubble and resumes advancing when the reader reaches the bottom", async t => {
  const {page,messages} = await setup(t,{init:streams,prepare([rows]) {
    rows.at(-1).swipes[0].display_text = "很长的一条消息。\n".repeat(80);
  }});
  await page.emulateMedia({reducedMotion:"reduce"});
  const offset = await floor(page,3).evaluate(el => {
    const scroll = el.closest(".chat-scroll");
    scroll.scrollTop += el.getBoundingClientRect().top - scroll.getBoundingClientRect().top + 127;
    return scroll.getBoundingClientRect().top - el.getBoundingClientRect().top;
  });
  await page.locator(".return-latest").waitFor();
  await frames(page);
  await page.keyboard.press("Alt+g");
  const body = page.locator(".galgame-body");
  assert.ok(Math.abs(await body.evaluate(el => el.scrollTop) - offset) < 2);
  await body.evaluate(el => el.scrollTop = el.scrollHeight);
  await frames(page);
  messages[0].push(message(4));
  await page.evaluate(() => window.emit("turn_started",4));
  await page.locator(".galgame-seq").getByText(/#4 /).waitFor();
  assert.equal(await page.getByRole("button",{name:/有新回复/}).count(),0);
});

test("an older bubble and pixel offset survive a session round trip and theatre keeps the reader there during a new reply", async t => {
  const {page,messages} = await setup(t, {count:260,init:streams});
  const row = floor(page,67);
  await row.waitFor({state:"attached"});
  await row.evaluate(el => {
    el.scrollIntoView({block:"start", behavior:"instant"});
    const scroll = el.closest(".chat-scroll");
    scroll.scrollTop += el.getBoundingClientRect().top - scroll.getBoundingClientRect().top + 8;
  });
  await page.locator(".return-latest").waitFor();
  await frames(page);
  const offset = () => row.evaluate(el => el.getBoundingClientRect().top - el.closest(".chat-scroll").getBoundingClientRect().top);
  const before = await offset();
  await changeSession(page,"b");
  assert.equal(await page.locator(".return-latest").count(),0);
  await changeSession(page,"a");
  await t.waitFor(async () => assert.ok(Math.abs(await offset()-before) < 2));
  await page.keyboard.press("Alt+g");
  await page.locator(".galgame-text").waitFor();
  assert.match(await page.locator(".galgame-text").textContent(),/历史样本 67 /);
  messages[0].push(message(261));
  await page.evaluate(() => {
    window.emit("turn_started",261);
    window.emit("content_delta",261,{delta:"最新文本"});
  });
  await page.getByRole("button",{name:/有新回复/}).waitFor();
  assert.match(await page.locator(".galgame-text").textContent(),/历史样本 67 /);
  await page.keyboard.press("Alt+g");
  await t.waitFor(async () => assert.ok(Math.abs(await offset()-before) < 2));
  await page.keyboard.press("Alt+g");
  await page.getByRole("button",{name:/回到最新/}).click();
  await page.locator(".galgame-text").getByText("最新文本").waitFor();
});

for (const layout of ["bubble","galgame"]) {
  test(layout + " honors read-only capabilities, preserves copy/quote and never overwrites a failure banner", async t => {
    const {page} = await setup(t, {layout, init:streams, prepare([rows]) {
      const locked = rows.at(-1);
      locked.capabilities = {can_edit:false,can_regen:false,can_delete:false,can_switch_swipe:false,reason:"已整理，仅可查看"};
      locked.swipes.push({...locked.swipes[0],id:"alternative",swipe_index:1});
      rows[0].capabilities = {can_edit:true,can_regen:true,can_delete:true,can_switch_swipe:false,reason:""};
    }});
    const view = layout === "bubble" ? floor(page,3) : page.locator(".galgame-dialogue-box");
    await view.getByText("已整理，仅可查看").waitFor();
    assert.equal(await page.getByText("部分操作不可用").count(),0);
    await page.evaluate(() => {
      Object.defineProperty(navigator,"clipboard",{value:{writeText:async () => { throw new Error("denied"); }}});
      document.execCommand = name => {
        if (name !== "copy") return false;
        window.copied = document.activeElement.value;
        return true;
      };
      window.emit("turn_started",1);
      window.emit("turn_error",1,{code:"limit",notice:"服务繁忙，稍后再试。"});
    });
    const warning = page.locator(".badge-warn");
    await warning.waitFor();
    const before = await warning.innerText();
    const composer = page.locator("#chat-composer-input");
    await composer.fill("保留原稿");
    await button(view,"更多操作").click();
    for (const label of ["编辑","编辑台词","重新生成","重抽","上一版本","下一版本","删除此楼","屏蔽此楼"]) {
      assert.equal(await button(view,label).count(),0,label);
    }
    await button(view,"复制文本").click();
    await button(view,"✓ 已复制").waitFor();
    assert.match(await page.evaluate(() => window.copied),/历史样本 3/);
    assert.equal(await warning.innerText(),before);
    await button(view,"引用到输入框").click();
    assert.equal(await composer.inputValue(),"保留原稿\n> 历史样本 3 *点头* 正文\n");
    assert.ok(await composer.evaluate(el => document.activeElement === el));
  });

  test(layout + " completes split action markers without reparsing old paragraphs or losing final text", async t => {
    const {page,messages} = await setup(t,{layout,init:streams});
    const text = layout === "bubble" ? floor(page,3).locator(".bubble-text") : page.locator(".galgame-text");
    await text.waitFor();
    await page.waitForFunction(() => !!window.emit);
    await page.evaluate(() => {
      window.emit("turn_started",3);
      window.emit("content_delta",3,{delta:"*起身*  " + "相同段落。\n".repeat(100) + "*未闭"});
    });
    await t.waitFor(async () => assert.match(await text.textContent(),/\*未闭$/));
    assert.equal(await text.locator("em.is-leading").textContent(),"起身");
    await page.evaluate(async () => {
      const exec = RegExp.prototype.exec;
      window.parsed = [];
      RegExp.prototype.exec = function(text) {
        if (typeof text === "string" && text.startsWith("*起身*") && this.source.includes("[^*")) window.parsed.push(this.lastIndex);
        return exec.call(this,text);
      };
      for (const delta of ["合","*","正","文"]) {
        window.emit("content_delta",3,{delta});
        await Promise.resolve();
      }
    });
    await t.waitFor(async () => assert.equal(await text.locator("em").count(),2));
    assert.equal(await text.locator("em").last().textContent(),"未闭合");
    const scans = await page.evaluate(() => window.parsed);
    assert.equal(scans.length,2); // one match, then the end of the string
    assert.ok(scans[0]>400);
    messages[0][2].swipes[0].display_text = "完成*挥手*最后一个字";
    await page.evaluate(display_text => {
      window.emit("content_delta",3,{delta:"待刷新"});
      window.emit("turn_completed",3,{display_text});
    }, messages[0][2].swipes[0].display_text);
    await t.waitFor(async () => assert.equal(await text.textContent(),"完成挥手最后一个字"));
    await frames(page);
    assert.equal(await text.textContent(),"完成挥手最后一个字");
  });
}

test("pending swipe, visibility and delete block repeated mutations on just that row", async t => {
  let pending;
  const calls = [];
  const {page} = await setup(t,{prepare([rows]) {
    rows.at(-1).swipes.push({id:"other",swipe_index:1,display_text:"备用",segments:[]});
  },api(path,req) {
    if (path.startsWith("/api/messages/m3")) {
      calls.push(req.method());
      return pending.promise;
    }
  }});
  const row = floor(page,3);
  for (const [label, action] of [["切换版本中","下一版本"],["更新可见性中","屏蔽此楼"],["删除中","删除此楼"]]) {
    pending = Promise.withResolvers();
    try {
      if (action !== "下一版本") await button(row,"更多操作").click();
      if (action === "删除此楼") await button(row,action).click();
      const target = button(row,action === "删除此楼" ? "确认删除此楼？" : action);
      await target.evaluate(el => {el.click(); el.click();});
      await row.getByText(label+"…").waitFor();
      assert.equal(await button(row,"编辑").isDisabled(),true);
      assert.equal(await button(floor(page,2),"编辑").isEnabled(),true);
    } finally {
      pending.resolve({json:{ok:true}});
    }
    await row.getByText(label+"…").waitFor({state:"hidden"});
  }
  assert.deepEqual(calls,["POST","PATCH","DELETE"]);
});

test("booting an existing history never flashes an invitation to start a conversation", async t => {
  const pending = Promise.withResolvers();
  const {page} = await setup(t, {ready:false, api:path => path === "/api/sessions/a" ? pending.promise : undefined});
  try {
    await page.getByText("正在加载对话…").waitFor();
    assert.equal(await page.getByText(/写下第一句话/).count(),0);
  } finally {
    pending.resolve({json:{session:{id:"a",character_id:"sample",active_branch_id:"main"},messages:[message(1)],branches:[]}});
  }
  await floor(page,1).waitFor();
});

test("draft identity includes session, branch and swipe even with repeated message IDs", async t => {
  const {page,messages,sessions} = await setup(t,{prepare([rows]) {
    rows[0].swipes.push({id:"other",swipe_index:1,display_text:"另一版本",segments:[]});
  }});
  const row = floor(page,1);
  const field = row.locator("textarea").first();
  await button(row,"编辑").click();
  await field.fill("主线草稿");
  await changeSession(page,"b");
  assert.equal(await field.count(),0);
  await button(row,"编辑").click();
  await field.fill("另一个会话");
  sessions[0].active_branch_id = "fork";
  messages[0].forEach(m => m.branch_id = "fork");
  await changeSession(page,"a");
  assert.equal(await field.count(),0);
  await button(row,"编辑").click();
  await field.fill("分支草稿");
  await changeSession(page,"b");
  assert.equal(await field.inputValue(),"另一个会话");
  sessions[0].active_branch_id = "main";
  messages[0].forEach(m => m.branch_id = "main");
  messages[0][0].active_swipe_index = 1;
  await changeSession(page,"a");
  assert.equal(await field.count(),0);
  await button(row,"编辑").click();
  assert.equal(await field.inputValue(),"另一版本");
  await field.fill("另一版本的草稿");
  await changeSession(page,"b");
  messages[0][0].active_swipe_index = 0;
  await changeSession(page,"a");
  await button(row,"编辑").click();
  assert.equal(await field.inputValue(),"主线草稿");
});

test("inherited rows keep independent anchors and drafts for each active branch and character", async t => {
  const page = await isolatedHistory(t);
  const messages = [message(1),message(2),message(3)];
  const switchTo = async (character, branch) => {
    // Every row still belongs to main. Only the effective timeline changes.
    const session = {id:"a",character_id:character,active_branch_id:branch};
    await page.evaluate(({session,messages}) => {
      window.testHistory(true,{messages,canManageHistory:true},session);
    },{session,messages});
    await frames(page);
  };
  await switchTo("sample","main");
  const edit = async () => {
    await button(page,"更多操作").click();
    await button(page,"编辑台词").click();
  };
  const field = page.locator(".galgame-edit-box textarea").first();
  await button(page,"上一条对话").click();
  await edit();
  await field.fill("主线第二条");
  // Leave the draft suspended and the reading anchor at the first line.
  await button(page,"历史记录").click();
  await button(page,"定位此句").first().click();
  for (const [character, branch] of [["sample","fork"],["other","main"]]) {
    await switchTo(character,branch);
    assert.match(await page.locator(".galgame-text").textContent(),/历史样本 3 /);
    await button(page,"上一条对话").click();
    await edit();
    assert.match(await field.inputValue(),/历史样本 2 /);
    await field.fill(character+branch);
  }
  await switchTo("sample","main");
  assert.match(await page.locator(".galgame-text").textContent(),/历史样本 1 /);
  await button(page,"下一条对话").click();
  await edit();
  assert.equal(await field.inputValue(),"主线第二条");
});

test("locating the current latest line keeps its editor pinned across a new turn", async t => {
  const {page,messages} = await setup(t,{layout:"galgame",init:streams});
  await button(page,"更多操作").click();
  await button(page,"编辑台词").click();
  const field = page.locator(".galgame-edit-box textarea").first();
  await field.fill("定位后继续编辑");
  await button(page,"历史记录").click();
  await button(page.locator(".galgame-history-item.is-current"),"定位此句").click();
  await page.locator(".galgame-history-list").waitFor({state:"detached"});
  messages[0].push(message(4));
  await page.evaluate(() => window.emit("turn_started",4));
  await page.getByRole("button",{name:/有新回复/}).waitFor();
  assert.equal(await field.inputValue(),"定位后继续编辑");
});

test("pristine editors close on teardown, failed deletes keep drafts and confirmed truncation removes them", async t => {
  let success = false;
  const {page} = await setup(t,{api(path,req) {
    if (path === "/api/messages/m2" && req.method() === "DELETE") {
      return success ? {json:{ok:true}} : {status:409,json:{detail:"删除失败"}};
    }
  }});
  const edit = async id => {
    await button(floor(page,id),"编辑").click();
    return floor(page,id).locator("textarea").first();
  };
  const truncate = async () => {
    const row = floor(page,2);
    await button(row,"更多操作").click();
    await button(row,"删此楼及之后").click();
    const response = page.waitForResponse(r => r.request().method() === "DELETE");
    await button(row,"确认清除此楼及后续？").click();
    await (await response).finished();
    await t.waitFor(async () => assert.equal(await row.getAttribute("aria-busy"),"false"));
  };
  await (await edit(2)).fill("第二条待恢复");
  await (await edit(3)).fill("第三条待恢复");
  await edit(1);
  await changeSession(page,"b");
  await changeSession(page,"a");
  assert.equal(await page.locator(".message-edit-fields").count(),0);
  await truncate();
  assert.equal(await (await edit(2)).inputValue(),"第二条待恢复");
  assert.equal(await (await edit(3)).inputValue(),"第三条待恢复");
  await edit(1);
  success = true;
  await truncate();
  // The fixture intentionally reuses the deleted IDs on refresh.
  for (const id of [2,3]) assert.match(await (await edit(id)).inputValue(),new RegExp("历史样本 "+id+" "));
});

test("abandoned draft LRU keeps the active editor and the most recently revisited dirty edits", async t => {
  const {page} = await setup(t,{count:35});
  await floor(page,35).waitFor();
  const result = await page.evaluate(async () => {
    const edit = async (id, value) => {
      const row = document.querySelector('[data-message-id="m'+id+'"]');
      Array.from(row.querySelectorAll(".floor-actions button")).find(el => el.textContent === "编辑").click();
      await new Promise(done => requestAnimationFrame(done));
      const field = row.querySelector("textarea");
      const before = field.value;
      if (value) {
        field.value = value;
        field.dispatchEvent(new Event("input",{bubbles:true}));
      }
      return before;
    };
    // Fill 32 inactive slots plus the active editor. Reopening the oldest
    // draft must protect it before the current editor becomes inactive.
    for (let i=1; i<=33; i++) await edit(i,"草稿"+i);
    const oldest = await edit(1);
    await edit(34,"草稿34");
    await edit(35,"草稿35");
    return [oldest, await edit(2), await edit(1), await edit(33), await edit(35)];
  });
  assert.deepEqual(result,["草稿1","历史样本 2 *点头* 正文","草稿1","草稿33","草稿35"]);
});

test("only a completed history snapshot can purge a missing row's draft", async t => {
  const page = await isolatedHistory(t);
  const session = {id:"a",character_id:"sample",active_branch_id:"main"};
  const show = async (messages, status = {}) => {
    await page.evaluate(({session,messages,status}) => {
      window.testHistory(true,{messages,canManageHistory:true,...status},session);
    },{session,messages,status});
    await frames(page);
  };
  const edit = async () => {
    await button(page,"更多操作").click();
    await button(page,"编辑台词").click();
  };
  const field = page.locator(".galgame-edit-box textarea").first();
  await show([message(1)]);
  await edit();
  await field.fill("刷新时保留");
  await show([],{loading:true});
  await show([],{error:"暂时无法读取对话"});
  await show([message(1)]);
  assert.equal(await field.inputValue(),"刷新时保留");
  await show([message(2)]);
  await show([message(1)]);
  assert.equal(await field.count(),0);
  await edit();
  assert.match(await field.inputValue(),/历史样本 1 /);
});

test("theatre pins an editor during a new turn; a deliberate jump retains its draft", async t => {
  const {page,messages} = await setup(t,{layout:"galgame",init:streams});
  await button(page,"更多操作").click();
  await button(page,"编辑台词").click();
  const field = page.locator(".galgame-edit-box textarea").first();
  await field.fill("正在编辑第三条");
  messages[0].push(message(4));
  await page.evaluate(() => {
    window.emit("turn_started",4);
    window.emit("content_delta",4,{delta:"第四条回复"});
  });
  const latest = page.getByRole("button",{name:/有新回复/});
  await latest.waitFor();
  assert.equal(await field.inputValue(),"正在编辑第三条");
  assert.ok(await field.evaluate(el => el === document.activeElement));
  await latest.click();
  await page.locator(".galgame-text").getByText("第四条回复").waitFor();
  await button(page,"上一条对话").click();
  await button(page,"更多操作").click();
  await button(page,"编辑台词").click();
  assert.equal(await field.inputValue(),"正在编辑第三条");
});

test("compact edit restores the menu trigger and scroll bursts produce one measurement per frame", async t => {
  const {page} = await setup(t);
  await page.setViewportSize({width:390,height:844});
  const row = floor(page,3);
  const trigger = button(row,"更多操作");
  await trigger.click();
  const panel = row.locator(".floor-dropdown");
  await panel.waitFor();
  await frames(page);
  const count = await trigger.evaluate(async el => {
    let reads = 0;
    const measure = el.getBoundingClientRect.bind(el);
    el.getBoundingClientRect = () => { reads++; return measure(); };
    const scroll = el.closest(".chat-scroll");
    for (let i=0; i<30; i++) scroll.dispatchEvent(new Event("scroll"));
    const immediate = reads;
    await new Promise(done => requestAnimationFrame(done));
    return [immediate, reads];
  });
  assert.deepEqual(count,[0,1]);
  await button(panel,"编辑").click();
  await button(row,"取消").click();
  await t.waitFor(async () => assert.ok(await trigger.evaluate(el => el === document.activeElement)));
});

async function isolatedHistory(t) {
  const {page} = await setup(t,{count:0});
  const {outputFiles} = await build({
    stdin: {resolveDir:fileURLToPath(new URL("../src/",import.meta.url)),loader:"tsx",contents:`
      import { render } from "preact";
      import { MessageList } from "./components/MessageList";
      import { GalgameStageView } from "./components/GalgameStageView";
      import { activeCharacterSignal, activeSessionSignal } from "./state/appStore";
      const root = document.createElement("div");
      root.id = "isolated-history";
      root.style.cssText = "position:fixed;inset:0;display:grid;z-index:1000";
      document.body.appendChild(root);
      window.testHistory = (theatre, state, session) => {
        if (session) {
          activeCharacterSignal.value = {id:session.character_id};
          activeSessionSignal.value = session;
        }
        const View = theatre ? GalgameStageView : MessageList;
        render(<View messages={[]} onRetry={() => window.testHistory(theatre, {loading:false})} {...state}/>,root);
      };
    `}, jsx:"automatic", jsxImportSource:"preact", bundle:true, write:false, format:"iife",
  });
  await page.addScriptTag({content:outputFiles[0].text});
  return page;
}

test("both layouts can show loading, retryable error and true empty states independently of the app shell", async t => {
  const page = await isolatedHistory(t);
  for (const theatre of [false,true]) {
    const root = page.locator("#isolated-history");
    await page.evaluate(theatre => window.testHistory(theatre, {loading:true}),theatre);
    assert.match(await root.textContent(),/正在加载对话/);
    assert.doesNotMatch(await root.textContent(),/写下第一句话/);
    await page.evaluate(theatre => window.testHistory(theatre, {error:"历史暂时不可用"}),theatre);
    assert.match(await root.getByRole("alert").textContent(),/历史暂时不可用/);
    await button(root,"重试").evaluate(el => el.click());
    assert.match(await root.textContent(),/写下第一句话/);
  }
});

test("a newly consolidated message retains a selectable read-only draft with save disabled", async t => {
  const {page,messages} = await setup(t,{layout:"galgame",init:streams});
  await button(page,"更多操作").click();
  await button(page,"编辑台词").click();
  const field = page.locator(".galgame-edit-box textarea").first();
  await field.fill("整理前输入的草稿");
  messages[0][2].capabilities = {can_edit:false,can_delete:false,can_regen:false,can_switch_swipe:false,reason:"已整理，仅可查看"};
  messages[0].push(message(4));
  await page.evaluate(() => window.emit("turn_started",4));
  await page.getByText(/可复制草稿/).waitFor();
  assert.equal(await field.inputValue(),"整理前输入的草稿");
  assert.equal(await field.evaluate(el => el.readOnly),true);
  assert.equal(await button(page,"保存").isDisabled(),true);
  assert.equal(await button(page,"取消").isEnabled(),true);
});

test("both layouts recover a suspended draft after consolidation, even on a different swipe", async t => {
  const {page,messages} = await setup(t);
  const row = floor(page,3);
  await button(row,"编辑").click();
  await row.locator("textarea").first().fill("整理前的台词");
  await row.locator("summary").click();
  await row.locator("textarea").last().fill("整理前的思考");
  await button(floor(page,2),"编辑").click();
  await floor(page,2).locator("textarea").first().fill("另一条仍在编辑");
  await changeSession(page,"b");
  const locked = messages[0][2];
  locked.capabilities = {can_edit:false,can_delete:false,can_regen:false,can_switch_swipe:false};
  locked.swipes.push({...locked.swipes[0],id:"changed",swipe_index:1,display_text:"另一版本"});
  locked.active_swipe_index = 1;
  await changeSession(page,"a");
  for (const host of [row, page.locator(".galgame-dialogue-box")]) {
    await button(host,"更多操作").click();
    await button(host,"查看未保存草稿").click();
    const viewer = page.getByRole("dialog",{name:"未保存草稿"});
    await viewer.waitFor();
    assert.deepEqual(await viewer.locator("textarea").evaluateAll(fields => fields.map(f => [f.value,f.readOnly])),
      [["整理前的台词",true],["整理前的思考",true]]);
    assert.equal(await button(viewer,"保存").count(),0);
    await button(viewer,"关闭").click();
    if (host === row) {
      assert.equal(await floor(page,2).locator("textarea").first().inputValue(),"另一条仍在编辑");
      await button(floor(page,2),"取消").click();
      await page.keyboard.press("Alt+g");
    }
  }
});
