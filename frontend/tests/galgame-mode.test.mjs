import assert from "node:assert/strict";
import test from "node:test";
import { openApp } from "./support/browser.mjs";

for (const layout of ["bubble", "galgame"]) {
  test(layout + " editor locks cancellation in flight and retains the draft on conflict", async t => {
    const session = {id:"chat", character_id:"sample", active_branch_id:"main", title:"试聊"};
    const active = {id:"v5", swipe_index:5, raw_content:"[动作]第一稿", display_text:"第一稿", thought_text:"想法", segments:[]};
    const messages = [{id:"m", seq:1, role:"assistant", session_id:session.id, branch_id:session.active_branch_id, active_swipe_index:5,
      swipes:[{id:"v0", swipe_index:0, display_text:"备选", segments:[]}, active]}];
    const writes = [];
    let release;
    const delayed = new Promise(done => {release = done;});
    const page = await openApp(t, {async api({pathname}, req) {
      if (pathname === "/api/config") return {json:{theme_settings:{chat_layout_mode:layout,avatar_adapter_id:"portrait_2d"},voice_settings:{}}};
      if (pathname === "/api/sessions") return {json:{sessions:[session]}};
      if (pathname === "/api/sessions/chat") return {json:{session,active_branch_id:"main",branches:[],messages}};
      if (pathname === "/api/messages/m" && req.method() === "PATCH") {
        writes.push(req.postDataJSON());
        if (writes.length === 1) {
          await delayed;
          active.raw_content = active.display_text = "第二稿";
          return {json:{ok:true}};
        }
        return {status:409,json:{detail:"消息版本或内容已变化，请先复制草稿，再重新打开编辑。"}};
      }
    }});
    const button = name => page.getByRole("button", {name,exact:true});
    const fields = page.locator(layout === "bubble" ? ".message-edit-fields" : ".galgame-edit-box");
    const text = fields.locator("textarea").first();
    const edit = async () => {
      await button("更多操作").click();
      await button(layout === "bubble" ? "编辑" : "编辑台词").click();
    };
    try {
      await edit();
      await text.fill("第二稿");
      const sent = page.waitForRequest(req => req.url().endsWith("/api/messages/m") && req.method() === "PATCH");
      await fields.getByText("保存", {exact:true}).click();
      await sent;
      assert.equal(await fields.getByText("取消", {exact:true}).isDisabled(), true);
      assert.equal(await text.evaluate(el => el.readOnly), true);
      const refreshed = page.waitForResponse(r => new URL(r.url()).pathname === "/api/sessions/chat");
      release();
      await (await refreshed).finished();
      await page.evaluate(() => new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done))));
      await fields.waitFor({state:"hidden"});
      await t.waitFor(async () => assert.ok(await button(layout === "bubble" ? "编辑" : "更多操作")
        .evaluate(el => el === document.activeElement)));
      await edit();
      assert.equal(await text.inputValue(), "第二稿");
      await text.fill("第三稿");
      await fields.getByText("保存", {exact:true}).click();
      await page.getByText(/消息版本或内容已变化/).first().waitFor();
      assert.equal(await text.inputValue(), "第三稿");
      assert.deepEqual(writes, ["第二稿", "第三稿"].map((raw_content,i) => ({
        raw_content, thought_text:"想法", expected_swipe_id:"v5", expected_text:i ? "第二稿" : "[动作]第一稿", expected_thought:"想法",
      })));
    } finally { release(); }
  });
}

test("Galgame mode switches via TopBar and Alt+G, centers character, keeps upper stage touch-through, and reuses composer", async t => {
  const session = {id: "g1", title: "剧场测试", character_id: "sample", active_branch_id: "main"};
  const messages = [
    {id: "m1", seq: 1, role: "user", active_swipe_index: 0, swipes: [{id: "s1", swipe_index: 0, display_text: "晚上好呀", segments: []}]},
    {id: "m2", seq: 2, role: "assistant", active_swipe_index: 5, swipes: [{
      id: "s0", swipe_index: 0, display_text: "初稿", segments: [],
    }, {
      id: "s2", swipe_index: 5, display_text: "晚上好，今天窗外风很轻。", thought_text: "打个温暖的招呼",
      segments: [{seg_idx: 0, emotion_id: "soft", duration_ms: 2100, audio_url: "/api/audio/a.wav"}],
    }]},
  ];
  const cfg = {
    active_character_id: "sample",
    theme_settings: {
      appearance: "light",
      ui_style: "classic",
      chat_layout_mode: "bubble",
      avatar_adapter_id: "unity_stage",
      avatar_manifest_id: "outfit-1",
      show_studio_cutout: true,
    },
    voice_settings: {},
  };
  const page = await openApp(t, {
    desktop: true,
    viewport: {width: 1280, height: 800},
    init: () => {
      const state = {mode: "main", always_on_top: false};
      window.pywebview = {api: {
        get_window_state: async () => state,
        toggle_mini_mode: async () => { state.mode = state.mode === "main" ? "mini" : "main"; return state; },
      }};
    },
    api(url, req) {
      if (url.pathname === "/api/config") {
        if (req.method() === "PATCH") Object.assign(cfg.theme_settings, req.postDataJSON().theme_settings);
        return {json: cfg};
      }
      if (url.pathname === "/api/avatars") return {json: {adapters: [{id: "unity_stage", ready: true}], manifests: [{id: "outfit-1", adapter_id: "unity_stage", available: true, name: "测试衣装"}]}};
      if (url.pathname === "/api/sessions") return {json: {sessions: [session]}};
      if (url.pathname === "/api/sessions/g1") return {json: {session, active_branch_id: "main", branches: [], messages}};
    },
  });

  await page.locator(".role-assistant .bubble-text").waitFor();
  assert.equal(await page.locator(".role-assistant .floor-actions .mono").textContent(), "2/2");
  const layoutBtn = page.getByRole("button", {name: "切换剧场字幕", exact: true});
  await layoutBtn.click();
  await page.locator(".galgame-dialogue-box").waitFor();
  assert.equal(await page.locator(".galgame-swipe-count").textContent(), "2/2");
  assert.equal(await page.locator("html").getAttribute("data-layout"), "galgame");
  assert.equal(cfg.theme_settings.chat_layout_mode, "galgame");
  // Singleton composer remains mounted with exact #chat-composer-input id
  assert.equal(await page.locator("#chat-composer-input").count(), 1);
  // Upper stage passes through pointer events to .chat-stage-full (Warudo BACKGROUND)
  const hitUpper = await page.evaluate(() => {
    const el = document.elementFromPoint(Math.round(innerWidth / 2), Math.round(innerHeight * 0.35));
    return el?.className || "";
  });
  assert.match(hitUpper, /chat-stage-full|app-shell/);
  // Voice capsule inside Galgame shows no emotion labels
  assert.doesNotMatch(await page.locator(".galgame-dialogue-box").innerText(), /soft|默认亲切/);

  // History native <dialog> opens and jumps to turn #1
  await page.locator(".galgame-dialogue-box").getByRole("button", {name: "历史记录", exact: true}).click();
  const historyDlg = page.getByRole("dialog", {name: "剧场历史记录"});
  await historyDlg.waitFor();
  await historyDlg.getByRole("button", {name: "定位此句"}).first().click();
  await historyDlg.waitFor({state: "hidden"});
  assert.match(await page.locator(".galgame-dialogue-box").innerText(), /晚上好呀/);

  // Step forward to turn #2 and view thought record in native <dialog>
  await page.locator(".galgame-dialogue-box").getByRole("button", {name: "下一条对话"}).click();
  assert.match(await page.locator(".galgame-dialogue-box").innerText(), /今天窗外风很轻/);
  await page.locator(".galgame-dialogue-box").getByRole("button", {name: "更多操作"}).click();
  await page.getByRole("button", {name: "查看思考记录", exact: true}).click();
  const thoughtDlg = page.getByRole("dialog", {name: "思考记录"});
  await thoughtDlg.waitFor();
  assert.match(await thoughtDlg.innerText(), /打个温暖的招呼/);
  await page.keyboard.press("Escape");
  await thoughtDlg.waitFor({state: "hidden"});

  // Mini window suppresses Galgame automatically and restores it on main window
  await page.keyboard.press("Alt+m");
  await page.waitForFunction(() => document.documentElement.dataset.desktopMode === "mini");
  assert.equal(await page.locator("html").getAttribute("data-layout"), "bubble");
  assert.equal(await page.locator(".galgame-dialogue-box").count(), 0);
  await page.keyboard.press("Alt+m");
  await page.waitForFunction(() => document.documentElement.dataset.desktopMode === "main");
  await page.locator(".galgame-dialogue-box").waitFor();

  // Alt+G toggles back to bubble mode
  await page.keyboard.press("Alt+g");
  await page.waitForFunction(() => document.documentElement.dataset.layout === "bubble");
  assert.equal(await page.locator(".galgame-dialogue-box").count(), 0);
});
