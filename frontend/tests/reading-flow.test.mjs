import assert from "node:assert/strict";
import test from "node:test";
import { openApp } from "./support/browser.mjs";

test("a slow hardware check never holds up the conversation and the microphone appears when ready", async t => {
  let release;
  const deviceCheck = new Promise(done => { release = done; });
  const session = {id:"warmup", character_id:"sample", active_branch_id:"main", title:"热身测试"};
  const page = await openApp(t, {
    ready:false,
    async api({pathname}) {
      if (pathname === "/api/health") return deviceCheck;
      if (pathname === "/api/sessions") return {json:{sessions:[session]}};
      if (pathname === "/api/sessions/warmup") return {json:{session, active_branch_id:"main", messages:[], branches:[]}};
    },
  });
  try {
    await page.locator(".composer-textarea").fill("语音加载中也能打字");
    await page.locator(".send-circle-btn:enabled").waitFor({timeout:2800});
    assert.equal(await page.locator(".mic-hold-btn").count(), 0);
  } finally {
    release({json:{tts_ready:false, asr_ready:true, is_ascii_path:true}});
  }
  await page.locator(".mic-hold-btn").waitFor();
  assert.equal(await page.locator(".composer-textarea").inputValue(), "语音加载中也能打字");
});

test("the transcript identifies a stopped reply and a broken stream even after reopening", async t => {
  const session = {id:"history",character_id:"sample",active_branch_id:"main",title:"昨天"};
  const texts = ["写到这里。","没说完的半句","最后一句。","原回复。",""];
  const messages = texts.map((display_text, seq) => ({
    id:"m"+seq, seq, session_id:session.id, branch_id:"main", role:"assistant", active_swipe_index:0,
    swipes:[{id:"s"+seq, swipe_index:0, display_text, segments:[], cached_tokens:15360,
      prompt_tokens:18489, completion_tokens:212, reply_notice:"模型服务暂时不可用，请稍后重试。",
      reply_status:["stopped","interrupted",undefined,"retry_failed","failed"][seq]}],
  }));
  const page = await openApp(t, {viewport:{width:390,height:844}, api({pathname}) {
    if (pathname === "/api/sessions") return {json:{sessions:[session]}};
    if (pathname === "/api/sessions/history") return {json:{session,active_branch_id:"main",messages,branches:[]}};
  }});
  for (const [i, text] of texts.entries()) {
    const floor=page.locator(`[data-message-id="m${i}"]`);
    await floor.getByText(text || "模型服务暂时不可用，请稍后重试。",{exact:true}).waitFor();
    const meta=await floor.locator(".floor-meta").innerText();
    if (i === 0) assert.match(meta,/已停止/);
    if (i === 1) assert.match(meta,/回复中断/);
    if (i === 2) assert.doesNotMatch(meta,/已停止|回复中断/);
    if (i === 3) assert.match(meta,/重抽失败，已保留原回复/);
    assert.match(meta,/15360\/18489/);
    assert.equal(await floor.evaluate(el => el.scrollWidth <= el.clientWidth + 1),true);
  }
});

async function conversation(t, viewport, adapter, outfits = 0, count = 50, longMessageIndex = -1) {
  const session = {id: "chat", character_id: "sample", active_branch_id: "main", title: "阅读测试"};
  const messages = Array.from({length: count}, (_, i) => ({
    id: "m" + i, seq: i, session_id: session.id, branch_id: session.active_branch_id, role: i % 2 ? "assistant" : "user",
    active_swipe_index: 0, swipes: [{id: "s" + i, swipe_index: 0,
      display_text: i === longMessageIndex ? "很长的回复。".repeat(200) : "一段对话 " + i, segments: []}],
  }));
  const page = await openApp(t, {
    viewport, hasTouch: !!adapter,
    init: () => {
      const observer = new MutationObserver(() => {
        const rows = document.querySelectorAll(".message-floor");
        if (!rows.length) return;
        window.firstRows = {count:rows.length, last:rows[rows.length-1].dataset.messageId};
        observer.disconnect();
      });
      observer.observe(document, {subtree:true, childList:true});
      window.EventSource = class {
        constructor() {
          window.emit = (type, packet) => this.onmessage({data: JSON.stringify({
            type, message_id: "m49", swipe_id: "s49", turn_id: 11, ...packet,
          })});
        }
        close() {}
      };
    },
    api({pathname}) {
      if (outfits && pathname === "/api/avatars") return {json:{adapters:[], manifests:
        Array.from({length:outfits}, (_, i) => ({
          id:"outfit-"+i, adapter_id:adapter, available:true, name:"演出服装 "+(i+1),
        })),
      }};
      if (adapter && pathname === "/api/config") return {json:{
        theme_settings:{avatar_adapter_id:adapter, bg_mode:"studio"}, voice_settings:{},
      }};
      if (pathname === "/api/sessions") return {json: {sessions: [session]}};
      if (pathname === "/api/sessions/chat") return {json: {session, active_branch_id: "main", branches: [], messages}};
      if (pathname === "/api/world_info") return {json:{entries:[]}};
    },
  });
  await page.waitForFunction(n => window.emit && document.querySelectorAll(".message-floor").length === n, count);
  return page;
}

test("portrait layout controls have their own space above the scrollable transcript", async t => {
  const page = await conversation(t, {width:390,height:844}, "unity_stage", 1);
  const switcher = page.getByRole("group", {name:"竖屏 3D 布局"});
  await switcher.waitFor();
  for (const [width, height] of [[390,844], [768,1024], [390,505]]) {
    await page.setViewportSize({width,height});
    const start = await switcher.boundingBox();
    for (const name of ["字幕", "全屏对话", "分屏"]) {
      const button = switcher.getByRole("button", {name,exact:true});
      await button.tap();
      await page.waitForFunction(label => [...document.querySelectorAll(".portrait-stage-layout-bar button")]
        .some(el => el.textContent === label && el.getAttribute("aria-pressed") === "true"), name);
      const bar = await switcher.boundingBox();
      const chat = await page.locator(".chat-scroll").boundingBox();
      assert.ok(bar.y + bar.height <= chat.y + .5, `${width}×${height} ${name} covers history`);
      assert.ok(chat.height >= 100, `cannot scroll the latest reply in ${name}`);
      assert.deepEqual(bar, start, "tapping one mode must not move the other two buttons");
    }
  }
});

test("the portrait shortcut panel takes keyboard focus and returns it on Escape", async t => {
  const page = await conversation(t, {width:390,height:844}, "portrait_2d");
  const gear = page.locator(".avatar-gear-btn");
  await gear.press("Enter");
  const panel = page.locator(".avatar-gear-popover");
  await panel.waitFor();
  assert.ok(await panel.evaluate(el => el.contains(document.activeElement)));
  await page.keyboard.press("Tab");
  assert.ok(await panel.evaluate(el => el.contains(document.activeElement)));
  await page.keyboard.press("Escape");
  await panel.waitFor({state:"hidden"});
  assert.ok(await gear.evaluate(el => document.activeElement === el));
});

test("touch wardrobe fits two complete rows and can reach every outfit", async t => {
  const page = await conversation(t, {width:390,height:844}, "unity_stage", 10);
  await page.locator(".avatar-gear-btn").tap();
  const grid = page.locator(".avatar-wardrobe-pop-grid");
  const choices = grid.locator(".avatar-wardrobe-pop-item");
  await choices.last().waitFor();
  await grid.evaluate(el => Promise.all(el.closest("[role=dialog]").getAnimations().map(a => a.finished)));
  assert.equal(await choices.count(), 10);
  for (const [width,height] of [[390,844],[768,1024],[1024,768]]) {
    await page.setViewportSize({width,height});
    const names = await grid.evaluate(el => {
      el.scrollTop = 0;
      const rect = el.getBoundingClientRect();
      return [...el.querySelectorAll(".avatar-wardrobe-pop-name")].filter(item => {
        const box = item.getBoundingClientRect();
        return box.top >= rect.top && box.bottom <= rect.bottom;
      }).length;
    });
    assert.ok(names >= 6, `only ${names} complete options at ${width}px`);
    await choices.first().focus();
    await choices.last().focus();
    await page.waitForFunction(() => {
      const el = document.querySelector(".avatar-wardrobe-pop-grid");
      return el.lastElementChild.getBoundingClientRect().bottom <= el.getBoundingClientRect().bottom + 1;
    });
  }
});

test("thought stays hidden inline by default, avoids blank pending bubbles, and opens via overflow dialog", async t => {
  const session = {id:"chat", character_id:"sample", active_branch_id:"main", title:"隐藏思考"};
  let savedThought = "";
  const messages = [{
    id:"m49", seq:1, session_id:session.id, branch_id:"main", role:"assistant", active_swipe_index:0,
    swipes:[{id:"s49", swipe_index:0, display_text:"旧话", thought_text:"", segments:[]}],
  }];
  const page = await openApp(t, {
    viewport: {width: 390, height: 844},
    init: () => {
      window.EventSource = class {
        constructor() {
          window.emit = (type, packet) => this.onmessage({data: JSON.stringify({
            type, message_id: "m49", swipe_id: "s49", turn_id: 11, ...packet,
          })});
        }
        close() {}
      };
    },
    api({pathname}) {
      if (pathname === "/api/sessions") return {json:{sessions:[session]}};
      if (pathname === "/api/sessions/chat") {
        messages[0].swipes[0].thought_text = savedThought;
        return {json:{session, active_branch_id:"main", branches:[], messages}};
      }
    },
  });
  await page.waitForFunction(() => !!window.emit);
  const disclosure = page.locator(".thought-disclosure");
  const regenerate = page.locator(".message-floor").last().getByRole("button", {name:"重抽", includeHidden:true, exact:true});
  assert.equal(await regenerate.isEnabled(), true);
  await page.evaluate(() => {
    window.emit("turn_started", {tts_expected: true});
    window.emit("thought_delta", {delta:"先想想…"});
  });
  await page.locator(".reply-pending").waitFor();
  assert.equal(await disclosure.count(), 0);
  assert.match(await page.locator(".reply-pending").innerText(), /正在输入/);
  assert.doesNotMatch(await page.locator(".capsule-live-dot").innerText(), /思考中/);
  assert.equal(await regenerate.isDisabled(), true);
  await page.evaluate(() => window.emit("content_delta", {delta: "第一句。"}));
  await page.getByText("第一句。", {exact:true}).waitFor();
  assert.equal(await disclosure.count(), 0);
  savedThought = "先想想…";
  await page.evaluate(() => window.emit("turn_completed", {display_text:"第一句。第二句。", thought_text:"先想想…"}));
  assert.equal(await regenerate.isEnabled(), true);
  await page.locator(".message-floor").last().locator(".message-more").click();
  await page.getByRole("button", {name:"查看思考记录", exact:true}).click();
  const dialog = page.getByRole("dialog", {name:"思考记录"});
  await dialog.waitFor();
  assert.match(await dialog.innerText(), /先想想…/);
  await dialog.getByRole("button", {name:"关闭", exact:true}).click();
  await dialog.waitFor({state:"hidden"});
});

test("inline thought disclosure works when explicitly enabled in preset advanced settings", async t => {
  const session = {id:"chat", character_id:"sample", active_branch_id:"main", title:"思考测试"};
  const messages = [{
    id:"m49", seq:1, session_id:session.id, branch_id:"main", role:"assistant", active_swipe_index:0,
    swipes:[{id:"s49", swipe_index:0, display_text:"旧话", segments:[]}],
  }];
  const page = await openApp(t, {
    viewport: {width: 390, height: 844},
    init: () => {
      window.EventSource = class {
        constructor() {
          window.emit = (type, packet) => this.onmessage({data: JSON.stringify({
            type, message_id: "m49", swipe_id: "s49", turn_id: 11, ...packet,
          })});
        }
        close() {}
      };
    },
    api({pathname}) {
      if (pathname === "/api/config") return {json:{theme_settings:{show_thought_inline:true, auto_collapse_thought:true}, voice_settings:{}}};
      if (pathname === "/api/sessions") return {json:{sessions:[session]}};
      if (pathname === "/api/sessions/chat") return {json:{session, active_branch_id:"main", branches:[], messages}};
    },
  });
  const disclosure = page.locator(".thought-disclosure");
  await page.waitForFunction(() => !!window.emit);
  await page.evaluate(() => {
    window.emit("turn_started", {tts_expected: true});
    window.emit("thought_delta", {delta:"先想想…"});
  });
  await disclosure.waitFor();
  assert.equal(await disclosure.evaluate(d => d.open), true);
  await page.evaluate(() => window.emit("content_delta", {delta: "第一句。"}));
  await page.getByText("第一句。", {exact:true}).waitFor();
  assert.equal(await disclosure.evaluate(d => d.open), false);
  await disclosure.locator("summary").click();
  await page.evaluate(() => window.emit("content_delta", {delta: "第二句。"}));
  await page.getByText("第一句。第二句。", {exact:true}).waitFor();
  assert.equal(await disclosure.evaluate(d => d.open), true);
  await disclosure.locator("summary").press("Enter");
  assert.equal(await disclosure.evaluate(d => d.open), false);
});

test("stream follows new lines, preserves the reader's position and offers a return to the tail", async t => {
  const page = await conversation(t, {width: 1440, height: 900});
  const atBottom = () => page.waitForFunction(() => {
    const el = document.querySelector(".chat-scroll");
    return Math.abs(el.scrollHeight - el.scrollTop - el.clientHeight) < 2;
  });
  await atBottom();
  await page.evaluate(() => {
    window.emit("turn_started");
    window.emit("content_delta", {delta: "新的一行。\n".repeat(24)});
  });
  await page.getByText("新的一行。", {exact:false}).first().waitFor();
  await atBottom();
  const y = await page.locator(".chat-scroll").evaluate(el => {
    el.scrollTop -= 600;
    return el.scrollTop;
  });
  const jump = page.getByRole("button", {name: "回到最新消息"});
  await jump.waitFor({timeout: 3000});
  await page.evaluate(() => window.emit("content_delta", {delta: "继续输入。\n".repeat(16) + "末尾。"}));
  await page.getByText("末尾。", {exact:false}).first().waitFor();
  assert.equal(await page.locator(".chat-scroll").evaluate(el => el.scrollTop), y);
  await jump.click();
  await atBottom();
  await jump.waitFor({state:"hidden"});
});

test("touch-sized message menus dismiss on Escape and outside press without retaining delete confirmation", async t => {
  const page = await conversation(t, {width: 390, height: 844});
  const more = page.getByRole("button", { name: "更多操作" }).last();
  await more.click();
  await page.getByRole("button", {name:"删除此楼", exact:true}).click();
  await page.keyboard.press("Escape");
  assert.equal(await more.getAttribute("aria-expanded"), "false");
  assert.equal(await more.evaluate(el => document.activeElement === el), true);
  await more.click();
  await page.getByRole("button", {name:"删除此楼", exact:true}).waitFor();
  await page.locator(".composer-textarea").click();
  assert.equal(await more.getAttribute("aria-expanded"), "false");
});

test("a long reply opens its actions in the visible transcript without moving the reading position", async t => {
  const page = await conversation(t, {width:390, height:844}, "portrait_2d", 0, 50, 5);
  const row = page.locator('[data-message-id="m5"]');
  const trigger = row.locator(".message-more");
  const popup = row.locator(".floor-dropdown");
  for (const [width, height] of [[390,844],[844,390],[1440,900]]) {
    await page.setViewportSize({width,height});
    await trigger.evaluate(el => el.scrollIntoView({block:"center"}));
    await page.locator(".return-latest").waitFor();
    const anchor = (await row.boundingBox()).y;
    if (width === 390) await trigger.tap();
    else await trigger.press("Enter");
    await popup.waitFor();
    const bounds = await popup.evaluate(el => {
      const rect = el.getBoundingClientRect();
      const scroll = el.closest(".chat-scroll").getBoundingClientRect();
      return { inside: rect.top >= scroll.top && rect.bottom <= scroll.bottom + 1 &&
        rect.left >= scroll.left && rect.right <= scroll.right + 1, top:rect.top, bottom:rect.bottom };
    });
    assert.ok(bounds.inside, JSON.stringify({width, ...bounds}));
    assert.ok(Math.abs((await row.boundingBox()).y - anchor) < 2);
    if (width === 390) {
      assert.equal(await popup.getByRole("button", {name:"编辑", exact:true}).isVisible(), true);
    } else {
      assert.equal(await popup.evaluate(el => el.contains(document.activeElement)), true);
    }
    await page.keyboard.press("Escape");
    await popup.waitFor({state:"hidden"});
    assert.equal(await trigger.evaluate(el => document.activeElement === el), true);
    assert.ok(Math.abs((await row.boundingBox()).y - anchor) < 2);
  }
});

test("long transcripts keep offscreen rows searchable and their menus usable while streaming", async t => {
  const page = await conversation(t, {width:390, height:844}, undefined, 0, 500);
  const first = await page.evaluate(() => window.firstRows);
  assert.equal(first.last, "m499");
  assert.ok(first.count >= 16 && first.count < 120);
  const old = page.locator('[data-message-id="m49"]');
  await page.waitForFunction(() => {
    const scroll = document.querySelector(".chat-scroll");
    return scroll.scrollTop > 100 && scroll.scrollHeight - scroll.scrollTop - scroll.clientHeight < 2;
  });
  assert.equal(await old.evaluate(el => getComputedStyle(el.closest(".history-page")).contentVisibility), "auto");
  await page.waitForFunction(() => !document.querySelector('[data-message-id="m49"] .bubble-text')
    .checkVisibility({contentVisibilityAuto:true}), null, {timeout:3000});
  assert.equal(await old.locator(".bubble-text").textContent(), "一段对话 49");
  await old.evaluate(el => el.scrollIntoView({block:"center"}));
  const jump = page.locator(".return-latest");
  await jump.waitFor({timeout:3000});
  assert.equal(await old.locator(".bubble-text").evaluate(el => {
    const range = document.createRange();
    range.selectNodeContents(el);
    const selection = getSelection();
    selection.removeAllRanges();
    selection.addRange(range);
    return selection.toString();
  }), "一段对话 49");
  await old.locator(".message-more").click();
  await old.locator(".floor-dropdown").waitFor();
  const position = (await old.boundingBox()).y;
  await page.evaluate(() => {
    window.emit("turn_started", {message_id:"m499", swipe_id:"s499"});
    window.emit("content_delta", {message_id:"m499", swipe_id:"s499", delta:"雨停了。\n".repeat(25)});
  });
  await page.waitForFunction(() => document.querySelector('[data-message-id="m499"]').textContent.includes("雨停了。"));
  assert.ok(Math.abs((await old.boundingBox()).y - position) < 2);
  await page.keyboard.press("Escape");
  await jump.click();
  await page.waitForFunction(() => {
    const scroll = document.querySelector(".chat-scroll");
    return scroll.scrollHeight - scroll.scrollTop - scroll.clientHeight < 2;
  });
});

test("an empty saved reply is distinguishable from a pending generation and offers a retry", async t => {
  const session = {id:"empty",character_id:"sample",active_branch_id:"main",title:"空回复"};
  const messages = [{id:"reply",seq:2,session_id:session.id,branch_id:session.active_branch_id,role:"assistant",
    active_swipe_index:0,swipes:[{id:"swipe",swipe_index:0,display_text:"",raw_content:"",segments:[]}]}];
  const page = await openApp(t, {viewport:{width:390,height:844},api({pathname}){
    if(pathname==="/api/sessions")return {json:{sessions:[session]}};
    if(pathname==="/api/sessions/empty")return {json:{session,active_branch_id:"main",messages,branches:[]}};
  }});
  const bubble = page.locator(".message-floor .bubble");
  assert.match(await bubble.innerText(),/没有.*正文/);
  const req = page.waitForRequest(r=>new URL(r.url()).pathname==="/api/chat/regenerate");
  await bubble.getByRole("button",{name:"重新生成"}).click();
  assert.equal((await req).postDataJSON().message_id,"reply");
});

test("rule timeouts open the matching editor and still fit a narrow screen", async t => {
  const page = await conversation(t, {width:390, height:844});
  for (const [turn_id, code, name] of [[11, "world_rule", "世界设定"], [12, "preset_rule", "预设"]]) {
    await page.evaluate(({turn_id,code}) => {
      window.emit("turn_started", {turn_id});
      window.emit("turn_error", {turn_id, code, notice:"匹配规则耗时过长，请简化关键词后重试。"});
    }, {turn_id,code});
    const button = page.locator(".badge-warn").getByRole("button", {name});
    await button.waitFor({timeout:2500});
    const rect = await button.boundingBox();
    assert.ok(rect.x >= 0 && rect.x + rect.width <= 390);
    await button.click();
    await page.getByRole("dialog",{name:"设置"}).getByRole("heading", {name}).first().waitFor({timeout:2500});
    await page.keyboard.press("Escape");
    await page.locator(".badge-warn").getByRole("button",{name:"关闭提示"}).click();
  }
});

test("model errors show a recovery action on the affected turn without displaying the upstream body", async t => {
  const page = await conversation(t, {width:390, height:844});
  await page.evaluate(() => {
    window.emit("turn_started");
    window.emit("turn_error", {code:"key_missing", notice:"还没填写当前模型的密钥，请在模型设置中保存。", error:"不展示的原文"});
  });
  const status = page.locator(".badge-warn");
  await status.getByRole("button",{name:"模型设置"}).click({timeout:2500});
  await page.getByRole("heading",{name:"对话模型"}).first().waitFor();
  await page.keyboard.press("Escape");
  assert.doesNotMatch(await status.innerText(), /不展示的原文/);
  await status.getByRole("button",{name:"关闭提示"}).click();
  await status.waitFor({state:"hidden"});
  await page.evaluate(() => {
    window.emit("turn_started",{turn_id:12});
    window.emit("turn_error", {turn_id:12, code:"limit", notice:"模型服务正忙，请稍后重试。"});
  });
  await status.getByRole("button",{name:"重试回复"}).waitFor();
  const box = await status.boundingBox();
  assert.ok(box.x >= 0 && box.x + box.width <= 391 && box.height < 120);
  const req = page.waitForRequest(r=>new URL(r.url()).pathname === "/api/chat/regenerate");
  await status.getByRole("button",{name:"重试回复"}).click();
  assert.equal((await req).postDataJSON().message_id, "m49");
});
