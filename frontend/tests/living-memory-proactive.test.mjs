import assert from "node:assert/strict";
import test from "node:test";
import { openApp, selectSettingsTab } from "./support/browser.mjs";

for (const engine of ["v2", "legacy"]) {
  test(`desktop ${engine} proactive loop with the remote listener off`, async t => {
    let presence = 0;
    let sends = 0;
    const session = { id: "main", character_id: "sample", active_branch_id: "branch" };
    const config = {
      theme_settings: {}, voice_settings: {}, memory_settings: { engine_version: engine },
      live_voice_settings: { proactive_enabled: true, proactive_interval_min: 1, proactive_max_unanswered: 2 },
    };
    const page = await openApp(t, {
      init: () => {
        window.addEventListener("error", event => { window.testError = event.message; });
        window.EventSource = class { constructor() { window.sessionConnected = true; } close() {} };
        const set = window.setInterval.bind(window);
        const clear = window.clearInterval.bind(window);
        const clock = Date.now.bind(Date);
        const intervals = new Map();
        let offset = 0;
        Date.now = () => clock() + offset;
        window.setInterval = (fn, delay, ...args) => {
          const id = set(fn, delay, ...args);
          if (delay === 1000 || delay === 45000) intervals.set(id, fn);
          return id;
        };
        window.clearInterval = id => { intervals.delete(id); clear(id); };
        window.advanceMinute = () => { offset += 61000; for (const fn of intervals.values()) fn(); };
      },
      api(url, req) {
        if (url.pathname === "/api/config") return { json: config };
        if (url.pathname === "/api/health") return { json: { remote_enabled: false, is_ascii_path: true } };
        if (url.pathname === "/api/sessions") return { json: { sessions: [session] } };
        if (url.pathname === "/api/sessions/main") return { json: { session, messages: [], branches: [] } };
        if (url.pathname === "/api/remote/local_presence") presence++;
        if (url.pathname === "/api/chat/send" && req.postDataJSON()?.turn_source === "proactive") sends++;
      },
    });
    await page.waitForFunction(() => {
      if (window.testError) throw new Error(window.testError);
      return window.sessionConnected;
    });
    await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
    await page.evaluate(() => window.advanceMinute());
    if (engine === "legacy") {
      await t.waitFor(() => assert.equal(sends, 1));
    } else {
      await t.waitFor(() => assert.ok(presence >= 2, "the desktop sends heartbeats without a remote listener"));
      assert.equal(sends, 0, "due promises are scheduled by the backend");
    }
  });
}

test("the v2 daily reminder limit can be saved from call settings", async t => {
  let settings = { proactive_enabled: true, proactive_daily_limit: 2 };
  const page = await openApp(t, { api(url, req) {
    if (url.pathname === "/api/config") {
      if (req.method() === "PATCH") settings = {...settings, ...req.postDataJSON().live_voice_settings};
      return {json: {theme_settings: {}, voice_settings: {}, memory_settings: {engine_version: "v2"},
        providers: [], live_voice_settings: settings}};
    }
  }});
  await page.getByRole("button", { name: "设置", exact: true }).click();
  await selectSettingsTab(page, "call");
  const daily = page.getByRole("slider", {name: "每天最多提醒"});
  await daily.press("Home");
  await t.waitFor(() => assert.equal(settings.proactive_daily_limit, 1));
  assert.equal(await page.getByRole("slider", { name: "空闲多久后主动搭话" }).count(), 0);
});
