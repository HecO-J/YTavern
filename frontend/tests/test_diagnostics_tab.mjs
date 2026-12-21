import assert from "node:assert/strict";
import test from "node:test";
import { openApp, selectSettingsTab } from "./support/browser.mjs";

test("uncaught browser errors are reported once, with a bounded UTF-8 body", async t => {
  const reports = [];
  const page = await openApp(t, {api(url, req) {
    if (url.pathname === "/api/logs/client") reports.push(req.postData());
  }});
  await page.evaluate(() => {
    for (let i = 0; i < 40; i++) window.dispatchEvent(new ErrorEvent("error", {message: "坏".repeat(5000)}));
    window.dispatchEvent(new PromiseRejectionEvent("unhandledrejection", {reason: new Error("测试断线"), promise: Promise.resolve()}));
  });
  await t.waitFor(() => assert.ok(reports.length >= 2), {timeout: 2000});
  assert.equal(reports.length, 2);
  assert.ok(reports.every(raw => Buffer.byteLength(raw) <= 8192 && JSON.parse(raw).module));
  assert.match(reports[1], /测试断线/);
});

test("settings show live services, filter entries, restart the stage and download a ZIP", async t => {
  const calls = [];
  const page = await openApp(t, {api(url, req) {
    calls.push([url, req.method()]);
    if (url.pathname.endsWith("/sources")) return {json: {
      sources: [{id: "stage", name: "3D 舞台"}],
      services: {backend: "ready", voice: "stopped", stage: {status: "ready", fps: 59.7}},
    }};
    if (url.pathname.endsWith("/entries")) return {json: {entries: [
      {source: "stage", timestamp: "2026-01-01T10:00:00Z", level: "ERROR", message: "画面断开"},
    ]}};
    if (url.pathname.endsWith("/export")) return {contentType: "application/zip", body: "PK"};
  }});
  await page.getByRole("button", {name: "设置", exact: true}).click();
  await selectSettingsTab(page, "diagnostics");
  await page.getByText(/59.7/).waitFor();
  await page.getByLabel("日志来源").selectOption("stage");
  await page.getByLabel("仅看报错").check();
  await page.getByRole("searchbox").fill("断开");
  await t.waitFor(() => assert.ok(calls.some(([u]) => u.pathname.endsWith("/entries") &&
    u.searchParams.get("source") === "stage" && u.searchParams.get("level") === "ERROR" && u.searchParams.get("q") === "断开")));
  await page.getByRole("button", {name: "复制", exact: true}).waitFor();
  await page.getByRole("button", {name: "重启 3D 舞台"}).click();
  await t.waitFor(() => assert.ok(calls.some(([u, method]) => u.pathname === "/api/stage/restart" && method === "POST")));
  const download = page.waitForEvent("download");
  await page.getByRole("button", {name: /导出排查包/}).click();
  assert.equal((await download).suggestedFilename(), "ytavern-diagnostics.zip");
  assert.ok(calls.some(([u, method]) => u.pathname.endsWith("/export") && method === "POST"));
});

test("diagnostics omit sensitive fields and authorization data before posting to the local server", async t => {
  const reports = [];
  const page = await openApp(t, {api(url, req) {
    if (url.pathname === "/api/logs/client") reports.push(req.postData());
  }});
  const sample = crypto.randomUUID();
  await page.evaluate(secret => {
    for (const message of [
      JSON.stringify({api_key: secret}), "Authorization: Bearer " + secret,
      "https://model.invalid/?key=" + secret, "prompt: " + secret,
      "data:image/png;base64," + secret, "token=" + secret,
    ]) window.dispatchEvent(new ErrorEvent("error", {message, error:new Error(message)}));
  }, sample);
  await t.waitFor(()=>assert.ok(reports.length >= 5));
  assert.ok(reports.every(raw=>!raw.includes(sample)), "credentials or a prompt reached the transport");
});

test("performance samples only while diagnostics are visible; log filtering leaves the sampling timer alone", async t => {
  let reads = 0;
  const page = await openApp(t, {api(url) {
    if (url.pathname === "/api/logs/performance") {
      reads++;
      return {json: {sampled_at: 100 + reads * 4, cpu_percent: 24, cpu_available: true,
        memory: {used_bytes: 2 ** 30, total_bytes: 4 * 2 ** 30}, disk: null, gpus: []}};
    }
    if (url.pathname.endsWith("/sources")) return {json: {sources: [], services: {backend:"ready", voice:"stopped", stage:{status:"stopped"}}}};
    if (url.pathname.endsWith("/entries")) return {json: {entries: []}};
  }});
  await page.clock.install();
  assert.equal(reads, 0);
  await page.getByRole("button", {name:"设置", exact:true}).click();
  await selectSettingsTab(page, "diagnostics");
  await page.getByText("1 / 4 GiB").waitFor();
  assert.equal(reads, 1);
  await page.getByRole("searchbox").fill("测试");
  await page.clock.runFor(500);
  assert.equal(reads, 1);
  await page.evaluate(() => {
    Object.defineProperty(document, "hidden", {value: true, configurable: true});
    document.dispatchEvent(new Event("visibilitychange"));
  });
  await page.clock.fastForward(9000);
  assert.equal(reads, 1);
  await page.evaluate(() => {
    delete document.hidden;
    document.dispatchEvent(new Event("visibilitychange"));
  });
  await t.waitFor(() => assert.equal(reads, 2));
  await page.evaluate(() => {
    document.documentElement.setAttribute("data-desktop-hidden", "");
    window.dispatchEvent(new Event("desktopvisibilitychange"));
  });
  await page.clock.fastForward(9000);
  assert.equal(reads, 2);
  await page.evaluate(() => {
    document.documentElement.removeAttribute("data-desktop-hidden");
    window.dispatchEvent(new Event("desktopvisibilitychange"));
  });
  await t.waitFor(() => assert.equal(reads, 3));
  await selectSettingsTab(page, "interface");
  await page.clock.fastForward(9000);
  assert.equal(reads, 3);
});
