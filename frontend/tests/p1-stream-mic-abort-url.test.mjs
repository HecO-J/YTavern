import assert from "node:assert/strict";
import test from "node:test";
import { openApp } from "./support/browser.mjs";

test("a playback cut updates the visible swipe and ignores delayed completion", async t => {
  const session = { id: "s", active_branch_id: "b", character_id: "sample", title: "通话" };
  const page = await openApp(t, {
    init: () => {
      window.EventSource = class {
        constructor() { window.emit = pkt => this.onmessage?.({data: JSON.stringify(pkt)}); }
        close() {}
      };
    },
    api(url) {
      if (url.pathname === "/api/sessions") return { json: { sessions: [session] } };
      if (url.pathname === "/api/sessions/s") return { json: { session, active_branch_id: "b", branches: [],
        messages: [{id: "m", session_id: session.id, branch_id: session.active_branch_id, role: "assistant", seq: 1, active_swipe_index: 0,
          swipes: [{id: "w", swipe_index: 0, display_text: "first unheard", raw_content: "first unheard", segments: []}]}] } };
    },
  });
  await page.getByText("first unheard", {exact: true}).waitFor();
  await page.evaluate(() => {
    const target = {turn_id: 8, message_id: "m", swipe_id: "w"};
    window.emit({type: "turn_started", ...target});
    window.emit({type: "message_truncated", ...target, last_completed_seg_idx: 1, raw_content: "first", display_text: "first"});
    window.emit({type: "turn_completed", ...target, display_text: "first unheard"});
  });
  await page.getByText("first", {exact: true}).waitFor({timeout: 1500});
});

test("tts_error mid-stream keeps live text streaming and failed abort still unlocks busy state", async t => {
  const session = { id: "s1", active_branch_id: "b1", character_id: "sample", title: "测试" };
  let abortCalls = 0;
  const page = await openApp(t, {
    init: () => {
      window.EventSource = class {
        constructor() { window.emitSse = data => this.onmessage?.({ data: JSON.stringify(data) }); }
        close() {}
      };
    },
    api(url) {
      if (url.pathname === "/api/sessions") return { json: { sessions: [session] } };
      if (url.pathname === "/api/sessions/s1") {
        return {
          json: {
            session,
            branches: [{ id: "b1", name: "主线" }],
            active_branch_id: "b1",
            messages: [
              { id: "m0", seq: 0, role: "assistant", active_swipe_index: 0, swipes: [{ id: "sw0", swipe_index: 0, display_text: "你好", segments: [] }] },
              { id: "m1", seq: 1, role: "assistant", active_swipe_index: 0, swipes: [{ id: "sw1", swipe_index: 0, display_text: "…", segments: [] }] },
            ],
          },
        };
      }
      if (url.pathname === "/api/chat/abort") {
        abortCalls++;
        return { status: 503, json: { detail: "暂时不可用" } };
      }
    },
  });

  await page.waitForFunction(() => typeof window.emitSse === "function");
  await page.evaluate(() => {
    window.emitSse({ type: "turn_started", turn_id: 7, message_id: "m1" });
    window.emitSse({ type: "content_delta", turn_id: 7, message_id: "m1", delta: "正在流式输出前半句" });
    window.emitSse({ type: "tts_error", turn_id: 7, seg_idx: 0, error: "engine busy" });
    window.emitSse({ type: "content_delta", turn_id: 7, message_id: "m1", delta: "，继续输出后半句" });
  });

  await page.getByText("正在流式输出前半句，继续输出后半句").waitFor();
  const stopBtn = page.getByRole("button", { name: "停止", exact: true });
  await stopBtn.waitFor();

  // Clicking stop when /api/chat/abort returns 503 must still unlock the busy state.
  await stopBtn.click();
  await stopBtn.waitFor({ state: "hidden" });
  assert.equal(abortCalls, 1);
});

test("push-to-talk stops recording when pointer releases outside button or window blurs", async t => {
  const session = { id: "s1", active_branch_id: "b1", character_id: "sample", title: "测试" };
  const page = await openApp(t, {
    init: () => {
      window.trackStops = 0;
      window.recorderStops = 0;
      const fakeStream = { getTracks: () => [{ stop: () => { window.trackStops++; } }] };
      Object.defineProperty(navigator, "mediaDevices", {
        configurable: true,
        value: { getUserMedia: async () => fakeStream },
      });
      window.MediaRecorder = class {
        static isTypeSupported() { return true; }
        constructor() { this.state = "inactive"; this.mimeType = "audio/webm"; }
        start() { this.state = "recording"; }
        stop() { this.state = "inactive"; window.recorderStops++; this.onstop?.(); }
      };
    },
    api(url) {
      if (url.pathname === "/api/health") return { json: { tts_ready: false, asr_ready: true, is_ascii_path: true } };
      if (url.pathname === "/api/config") return { json: { theme_settings: { avatar_adapter_id: "portrait_2d", bg_mode: "plain" }, voice_settings: { asr_enabled: true } } };
      if (url.pathname === "/api/sessions") return { json: { sessions: [session] } };
      if (url.pathname === "/api/sessions/s1") return { json: { session, branches: [], active_branch_id: "b1", messages: [] } };
    },
  });

  const micBtn = page.getByRole("button", { name: "按住说话（松手转写）" });
  await micBtn.waitFor();
  const box = await micBtn.boundingBox();
  await page.mouse.move(box.x + box.width / 2, box.y + box.height / 2);
  await page.mouse.down();
  await page.waitForFunction(() => document.querySelector(".mic-hold-btn.is-recording") !== null);
  // Drag well outside the button and release
  await page.mouse.move(10, 10);
  await page.mouse.up();
  await page.waitForFunction(() => document.querySelector(".mic-hold-btn.is-recording") === null);
  assert.ok((await page.evaluate(() => window.trackStops)) >= 1);
});

test("unsafe attachment URLs are neutralized in message bubbles and localStorage drafts", async t => {
  const session = { id: "s1", active_branch_id: "b1", character_id: "sample", title: "测试" };
  const page = await openApp(t, {
    init: () => {
      localStorage.setItem(
        'yousatavern.draft.["sample","s1"]',
        JSON.stringify({
          text: "保留草稿",
          attachments: [
            { id: "bad", name: "evil.html", kind: "text", url: "javascript:alert(1)" },
            { id: "good", name: "ok.txt", kind: "text", url: "/api/uploads/att_123_ok.txt" },
          ],
        })
      );
    },
    api(url) {
      if (url.pathname === "/api/sessions") return { json: { sessions: [session] } };
      if (url.pathname === "/api/sessions/s1") {
        return {
          json: {
            session,
            branches: [{ id: "b1", name: "主线" }],
            active_branch_id: "b1",
            messages: [
              {
                id: "m1",
                seq: 0,
                role: "user",
                active_swipe_index: 0,
                swipes: [{
                  id: "sw1",
                  swipe_index: 0,
                  display_text: "看附件",
                  segments: [],
                  attachments: [
                    { id: "a1", name: "xss.html", kind: "text", url: "javascript:alert(1)" },
                    { id: "a2", name: "remote.png", kind: "image", url: "https://evil.example/pixel.png" },
                    { id: "a3", name: "safe.txt", kind: "text", url: "/api/uploads/att_abc_safe.txt" },
                  ],
                }],
              },
            ],
          },
        };
      }
    },
  });

  await page.getByText("看附件").waitFor();
  const unsafeLinks = await page.locator('a[href^="javascript:"], img[src^="https://evil.example"]').count();
  assert.equal(unsafeLinks, 0);
  assert.equal(await page.locator('a[href="/api/uploads/att_abc_safe.txt"]').count(), 1);
  // Draft kept safe attachment and dropped unsafe one
  assert.equal(await page.locator(".attachment-chip", { hasText: "ok.txt" }).count(), 1);
  assert.equal(await page.locator(".attachment-chip", { hasText: "evil.html" }).count(), 0);
});
