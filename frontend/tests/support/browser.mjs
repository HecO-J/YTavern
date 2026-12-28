import { once } from "node:events";
import { createRequire } from "node:module";
import { createServer } from "node:net";
import { availableParallelism, tmpdir } from "node:os";
import { join } from "node:path";
import { after } from "node:test";
import { setTimeout as delay } from "node:timers/promises";
import { fileURLToPath } from "node:url";
import { build } from "esbuild";

const frontend = new URL("../../", import.meta.url);
const require = createRequire(import.meta.url);

// node --test runs files in separate processes. Starting a Chrome per CPU at once
// can starve pointer events in the stage tests. IPC slots belong to this run only.
async function reserveBrowser() {
  const slots = Math.max(1, Math.min(5, Math.floor(availableParallelism() / 3)));
  const directory = process.platform === "win32" ? "//./pipe" : tmpdir();
  const server = createServer(socket => socket.destroy());
  const deadline = Date.now() + 180_000;
  while (Date.now() < deadline) {
    for (let i = 0; i < slots; i++) {
      const name = `tavern-qa-${process.ppid}-${(process.pid + i) % slots}`;
      try {
        await once(server.listen(join(directory, name)), "listening");
        return server;
      } catch (err) {
        if (err.code !== "EADDRINUSE") throw err;
      }
    }
    await delay(150);
  }
  throw new Error("Timed out waiting for a Chrome test slot");
}

let resources;
async function launch() {
  const slot = await reserveBrowser();
  try {
    const { chromium } = require(require.resolve("playwright-core", {
      paths: [fileURLToPath(new URL("../.runtime/web-preview-qa/", frontend)), fileURLToPath(frontend)],
    }));
    const bundle = await build({
      absWorkingDir: fileURLToPath(frontend), entryPoints: ["src/main.tsx"], bundle: true,
      outdir: "test-output", format: "iife", write: false, jsx: "automatic", jsxImportSource: "preact",
    });
    // Keep Chromium's playback clock running even on hosts without an output device.
    const browser = await chromium.launch({ channel: "chrome", headless: true, args: ["--disable-audio-output"] });
    return { browser, bundle, slot };
  } catch (err) {
    slot.close();
    throw err;
  }
}

after(async () => {
  if (!resources) return;
  const { browser, slot } = await resources;
  try { await browser.close(); } finally { slot.close(); }
});

export async function openLocalTool(t, url) {
  const { browser } = await (resources ??= launch());
  const context = await browser.newContext({offline: true, viewport: {width: 1120, height: 940}});
  t.after(() => context.close());
  const page = await context.newPage();
  page.setDefaultTimeout(10000);
  await page.goto(url.href);
  return page;
}

// Share the immutable bundle and Chrome process, with a fresh profile for every app.
export async function openApp(t, { api = () => undefined, init, viewport, ready = true, desktop = false, hasTouch = false } = {}) {
  const { browser, bundle } = await (resources ??= launch());
  const context = await browser.newContext({ viewport: viewport ?? { width: 1440, height: 900 }, hasTouch });
  t.after(() => context.close());
  const page = await context.newPage();
  page.setDefaultTimeout(10000);
  if (init) await page.addInitScript(init);
  const pack = { id: "sample", display_name: "测试角色", app_title: "测试酒馆" };
  const defaults = {
    "/api/bgm": {tracks: []},
    "/api/characters/active": pack, "/api/characters": {characters: [pack]},
    "/api/config": { theme_settings: { avatar_adapter_id: "portrait_2d", bg_mode: "plain" }, voice_settings: {} },
    "/api/health": {tts_ready: false, is_ascii_path: true}, "/api/themes": {packs: [], shared: {}},
    "/api/remote/session": {remote: false, authenticated: true, permission: "local", device: null},
    "/api/sessions": {sessions: []}, "/api/avatars": {adapters: [], manifests: []},
  };
  await page.route("http://127.0.0.1:18888/**", async route => {
    const url = new URL(route.request().url());
    if (url.pathname === "/") return route.fulfill({contentType: "text/html", body:
      '<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><link rel="stylesheet" href="/main.css"><div id="app"></div><script src="/main.js"></script>'});
    const file = bundle.outputFiles.find(f => f.path.endsWith(url.pathname.slice(1)));
    if (file) return route.fulfill({contentType: url.pathname.endsWith(".js") ? "text/javascript" : "text/css", body: file.text});
    const response = await api(url, route.request());
    return route.fulfill(response ?? {json: defaults[url.pathname] ?? {}});
  });
  await page.goto("http://127.0.0.1:18888/" + (desktop ? "?desktop=1" : ""));
  if (ready) await page.waitForFunction(() => document.title === "测试酒馆");
  return page;
}

const LEAF_TO_CATEGORY = {
  interface: "theme",
  background: "theme",
  avatar: "character_visual",
  stage: "character_visual",
  model: "model",
  voice: "voice",
  bgm: "music_library",
  songs: "music_library",
  preset: "preset",
  card: "card",
  world_info: "world_info",
  persona: "persona",
  call: "advanced_interaction",
  vision: "advanced_interaction",
  sessions: "dialogue_management",
  quick: "dialogue_management",
  memory: "memory",
  remote: "remote",
  plugins: "plugins",
  diagnostics: "diagnostics",
};

const MULTI_LEAF_CATEGORIES = new Set([
  "theme",
  "character_visual",
  "music_library",
  "advanced_interaction",
  "dialogue_management",
]);

export async function selectSettingsTab(page, leafId) {
  const catId = LEAF_TO_CATEGORY[leafId] || leafId;
  const dialog = page.getByRole("dialog", { name: "设置" });
  await dialog.waitFor();
  const nav = dialog.locator(`#settings-cat-${catId}:visible, #settings-touch-${catId}:visible, .settings-mobile-nav select:visible`).first();
  await nav.waitFor();
  const chooser = dialog.getByRole("combobox", { name: "设置分区" });
  if (await chooser.isVisible()) {
    await chooser.selectOption(catId);
  } else {
    await nav.click();
  }
  if (MULTI_LEAF_CATEGORIES.has(catId)) {
    const subTab = dialog.locator(`#settings-subtab-${leafId}`);
    if (leafId !== "call" && leafId !== "diagnostics") {
      await subTab.click();
    } else if (await subTab.isVisible()) {
      await subTab.click();
    }
  }
}
