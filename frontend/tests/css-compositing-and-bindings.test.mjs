import assert from "node:assert/strict";
import { readFileSync, readdirSync } from "node:fs";
import { fileURLToPath } from "node:url";
import test from "node:test";
import { build } from "esbuild";
import { openApp } from "./support/browser.mjs";

const styles = new URL("../src/styles/", import.meta.url);
const css = readdirSync(styles).filter(name => name.endsWith(".css"))
  .map(name => readFileSync(new URL(name, styles), "utf8")).join("\n");

test("glass keyframes and interactive transitions never animate shadows, paints or layout", () => {
  const animations = [...css.matchAll(/@keyframes\s+([\w-]+)\s*\{((?:[^{}]|\{[^{}]*\})*)\}/g)];
  assert.ok(animations.some(([, name]) => name === "starlightDotGlow"));
  for (const [, name, frames] of animations) {
    assert.doesNotMatch(frames, /box-shadow\s*:/, name);
  }
  for (const [transition] of css.matchAll(/\btransition(?:-property)?\s*:[^;{}]+/g)) {
    assert.doesNotMatch(transition, /\b(all|block-size|width|height|padding|border-radius|background|color|box-shadow)\b/);
  }
  assert.match(css, /\.brand-online-dot::after\s*\{[^}]*box-shadow:[^}]*13px[^}]*20px/);
  assert.doesNotMatch(css, /--spot-[xy]|data-vt-radial/);
  assert.match(css, /html\.character-only #app\s*\{[^}]*background: transparent/);
});

function glassConfig({pathname}) {
  if (pathname === "/api/config") return {json: {theme_settings: {
    ui_style: "starlight", avatar_adapter_id: "portrait_2d", bg_mode: "plain",
  }, voice_settings: {}}};
  if (pathname === "/api/themes") return {json: {packs: [], shared: {avatar_url: "/test-cover.svg"}}};
}

test("all four themes keep focus rings, finished surfaces and the frosted glass panels", async t => {
  const page = await openApp(t, {api: glassConfig});
  await page.locator(".top-settings").press("Enter");
  await page.locator("dialog.apple-settings-dialog[open]").waitFor();
  assert.deepEqual(await page.locator(".ui-style-card").evaluateAll(cards =>
    cards.map(card => card.className.split(" ")[1]).sort()),
    ["is-classic", "is-ephemera", "is-porcelain", "is-starlight"]);
  for (const style of ["classic", "ephemera", "porcelain", "starlight"]) {
    const stats = await page.evaluate(style => {
      document.documentElement.dataset.uiStyle = style;
      const panel = document.createElement("div");
      const bar = document.createElement("div");
      panel.className = "galgame-panel";
      bar.className = "singing-bar";
      document.body.append(panel, bar);
      const filters = [document.querySelector(".top-bar"), document.querySelector(".composer-capsule"),
        panel, bar, document.querySelector(".apple-settings-dialog")].map(el => getComputedStyle(el).backdropFilter);
      panel.remove();
      bar.remove();
      const card = document.querySelector(".ui-style-card");
      card.focus();
      return {filters, focus: card.matches(":focus-visible"), ring: getComputedStyle(card).outlineWidth};
    }, style);
    assert.ok(stats.focus && parseFloat(stats.ring) >= 2, style);
    if (["porcelain", "starlight"].includes(style)) {
      for (const filter of stats.filters.slice(0, 4)) assert.match(filter, /blur\(2\dpx\) saturate\(/, style);
    }
    if (style === "starlight") assert.match(stats.filters[4], /blur\(28px\)/);
  }
});

test("view transition observes delayed rejections, never blocks capture on a save and skips unsafe states", async t => {
  const page = await openApp(t);
  const bundle = await build({
    stdin: {resolveDir: fileURLToPath(new URL("../src/", import.meta.url)), contents: `
      import { runSafeViewTransition } from "./utils/viewTransition";
      import { isBusySignal, isSingingSignal } from "./state/appStore";
      window.effects = { runSafeViewTransition, isBusySignal, isSingingSignal };
    `}, bundle: true, write: false, format: "iife",
  });
  await page.addScriptTag({content: bundle.outputFiles[0].text});
  const result = await page.evaluate(async () => {
    const { runSafeViewTransition: run, isBusySignal, isSingingSignal } = window.effects;
    const errors = [];
    window.addEventListener("unhandledrejection", e => errors.push(String(e.reason)));
    const wait = ms => new Promise(done => setTimeout(done, ms));
    let started = 0, applied = 0;
    let update;
    document.startViewTransition = cb => {
      started++;
      update = Promise.resolve().then(cb);
      return {ready: Promise.reject(Error("skipped")), updateCallbackDone: update,
        finished: update.then(() => { throw Error("interrupted"); })};
    };
    let rejectWrite;
    run(() => {
      applied++;
      return new Promise((_, reject) => { rejectWrite = reject; });
    }, {x: 10, y: 20});
    const asyncStart = applied === 0;
    const captured = await Promise.race([update.then(() => true), wait(150).then(() => false)]);
    rejectWrite(Error("write failed"));
    await wait(0);
    const apply = async () => { applied++; throw Error("fallback failed"); };
    isBusySignal.value = true;
    run(apply);
    isBusySignal.value = false;
    isSingingSignal.value = true;
    run(apply);
    isSingingSignal.value = false;
    Object.defineProperty(document, "visibilityState", {configurable: true, value: "hidden"});
    run(apply);
    delete document.visibilityState;
    const match = window.matchMedia;
    window.matchMedia = () => ({matches: true});
    run(apply);
    window.matchMedia = match;
    run(apply);
    await wait(40);
    return {asyncStart, captured, started, applied, errors};
  });
  assert.deepEqual(result, {asyncStart: true, captured: true, started: 2, applied: 6, errors: []});
});

for (const fallback of [true, false]) {
  test(`Escape dismisses one layer and restores focus before aborting a turn (${fallback ? "legacy" : "native"})`, async t => {
    const session = {id: "chat", active_branch_id: "main", character_id: "sample", title: "快捷键"};
    let aborts = 0;
    const page = await openApp(t, {
      init: () => {
        window.EventSource = class {
          constructor() { window.emitTurn = () => this.onmessage({data: JSON.stringify({
            type: "turn_started", turn_id: 7, message_id: "m1",
          })}); }
          close() {}
        };
      },
      api({pathname}) {
        if (pathname === "/api/config") return glassConfig({pathname});
        if (pathname === "/api/sessions") return {json: {sessions: [session]}};
        if (pathname === "/api/sessions/chat") return {json: {session, active_branch_id: "main", branches: [], messages: []}};
        if (pathname === "/api/chat/abort") { aborts++; return {json: {ok: true}}; }
      },
    });
    const errors = [];
    page.on("pageerror", e => errors.push(e.message));
    if (fallback) {
      await page.addInitScript(() => {
        window.probes = 0;
        for (const [proto, name] of [[Document.prototype, "querySelector"], [Element.prototype, "matches"]]) {
          const original = proto[name];
          proto[name] = function(selector) {
            if (selector.includes(":popover-open")) {
              window.probes++;
              throw new DOMException("unsupported selector", "SyntaxError");
            }
            return original.call(this, selector);
          };
        }
      });
      await page.reload();
    }
    await page.waitForFunction(() => !!window.emitTurn);
    await page.evaluate(() => window.emitTurn());
    await page.locator(".capsule-stop-btn").waitFor();
    const trigger = page.locator("#composer-plus-trigger");
    const menu = page.locator("#composer-plus-menu");
    await trigger.press("Enter");
    await menu.waitFor({state: "visible"});
    const item = menu.locator("button").first();
    await item.click({trial: true});
    await item.focus();
    await page.keyboard.press("Escape");
    await menu.waitFor({state: "hidden"});
    assert.equal(await trigger.getAttribute("aria-expanded"), "false");
    assert.ok(await trigger.evaluate(el => document.activeElement === el));
    const settings = page.locator(".top-settings");
    await settings.press("Enter");
    const dialog = page.locator("dialog.apple-settings-dialog[open]");
    const term = dialog.locator(".term-tip-trigger").first();
    const tip = page.locator("#" + await term.getAttribute("aria-controls"));
    // TermTip creates the target in a passive effect after the trigger mounts.
    await tip.waitFor({state: "attached"});
    await term.press("Enter");
    await tip.waitFor({state: "visible"});
    await page.keyboard.press("Escape");
    await tip.waitFor({state: "hidden"});
    assert.ok(await dialog.isVisible());
    assert.ok(await term.evaluate(el => document.activeElement === el));
    await page.keyboard.press("Escape");
    await dialog.waitFor({state: "hidden"});
    assert.ok(await settings.evaluate(el => document.activeElement === el));
    assert.equal(aborts, 0);
    await page.keyboard.press("Escape");
    await t.waitFor(() => assert.equal(aborts, 1));
    assert.deepEqual(errors, []);
    if (fallback) assert.equal(await page.evaluate(() => window.probes), 1);
  });
}

test("glass sheen coalesces pointer work and tears down on motion changes, leave and host removal", async t => {
  const page = await openApp(t, {api: glassConfig, init: () => {
    const media = window.matchMedia("(prefers-reduced-motion: reduce)");
    const match = window.matchMedia.bind(window);
    window.matchMedia = query => query === media.media ? media : match(query);
    const listeners = new Set();
    const add = media.addEventListener.bind(media), remove = media.removeEventListener.bind(media);
    media.addEventListener = (type, fn, ...rest) => { listeners.add(fn); add(type, fn, ...rest); };
    media.removeEventListener = (type, fn, ...rest) => { listeners.delete(fn); remove(type, fn, ...rest); };
    window.listenerCount = () => listeners.size;
  }});
  const header = page.locator(".top-bar");
  await page.locator(".brand-online-dot").waitFor();
  const initial = await page.evaluate(() => window.listenerCount());
  const move = () => header.evaluate(async el => {
    const rect = el.getBoundingClientRect();
    let reads = 0;
    el.getBoundingClientRect = () => { reads++; return rect; };
    for (let x = 1; x <= 120; x++) el.dispatchEvent(new PointerEvent("pointermove", {
      pointerType: "mouse", clientX: rect.left + x, clientY: rect.top + 20, bubbles: true,
    }));
    await new Promise(requestAnimationFrame);
    delete el.getBoundingClientRect;
    return {reads, transforms: [...el.querySelectorAll(".glass-sheen.is-lit > span:first-child, .glass-sheen.is-lit .glass-sheen-rim > span")]
      .map(spot => spot.style.transform)};
  });
  const expected = {reads: 1, transforms: Array(2).fill("translate3d(120px, 20px, 0px)")};
  assert.deepEqual(await move(), expected);
  assert.equal(await page.evaluate(() => window.listenerCount()), initial + 1);
  await page.emulateMedia({reducedMotion: "reduce"});
  await page.waitForFunction(n => window.listenerCount() === n, initial);
  assert.deepEqual(await move(), {reads: 0, transforms: []});
  assert.equal(await page.locator(".brand-online-dot").evaluate(el => getComputedStyle(el).animationName), "none");
  await page.emulateMedia({reducedMotion: "no-preference"});
  assert.deepEqual(await move(), expected);
  await header.dispatchEvent("pointerleave", {pointerType: "mouse"});
  assert.equal(await page.evaluate(() => window.listenerCount()), initial);
  assert.equal(await header.locator(".glass-sheen.is-lit").count(), 0);
  // Remove the host after its last frame, with no pointerleave or further mouse input.
  assert.deepEqual(await move(), expected);
  const detached = await header.evaluate(async el => {
    el.remove();
    await new Promise(requestAnimationFrame);
    return {lit: !!el.querySelector(".glass-sheen.is-lit"), listeners: window.listenerCount()};
  });
  assert.deepEqual(detached, {lit: false, listeners: initial});
});

// Mount the production player with a paused cue so geometry and hit tests are
// independent of audio devices, loading latency and lyric timing.
async function mountPlayer(page, anchor) {
  const bundle = await build({
    stdin: {resolveDir: fileURLToPath(new URL("../src/", import.meta.url)), contents: `
      import { h, render } from "preact";
      import { SingingSubtitleBar } from "./components/SingingSubtitleBar";
      import { currentSong, songLyrics, songPaused } from "./services/singingControls";
      currentSong.value = {title: "布局", mode: "full", start_s: 0, end_s: 60};
      songPaused.value = true;
      const text = "逐字换行测试".repeat(32);
      const words = [...text].map((text, i) => ({text, start_s: i / 10, end_s: (i + 1) / 10}));
      songLyrics.value = [{text, time_s: 0, words}, {text: "下一行", time_s: 30}];
      const fragment = document.createDocumentFragment();
      render(h(SingingSubtitleBar, {anchor: ${JSON.stringify(anchor)}, onAnchorChange() {}}), fragment);
      document.querySelector(".composer-dock-floating").before(fragment);
    `}, bundle: true, write: false, format: "iife", jsx: "automatic", jsxImportSource: "preact",
  });
  await page.addScriptTag({content: bundle.outputFiles[0].text});
  await page.locator(".singing-bar-rail").waitFor();
}

test("compact player buttons win the bottom 2px during the entrance fade in every theme", async t => {
  const page = await openApp(t);
  await page.emulateMedia({reducedMotion: "no-preference"});
  await mountPlayer(page, "top_center");
  const errors = await page.locator(".singing-bar").evaluate(bar => {
    const layout = bar.querySelector(".singing-bar-layout");
    const rail = bar.querySelector(".singing-bar-rail");
    const errors = [];
    for (const style of ["classic", "porcelain", "starlight", "ephemera"]) {
      document.documentElement.dataset.uiStyle = style;
      bar.classList.remove("is-compact-island");
      layout.getAnimations({subtree: true});
      bar.classList.add("is-compact-island");
      const fades = layout.getAnimations({subtree: true}).filter(a => a.animationName === "surfaceFadeIn");
      if (!fades.length) errors.push([style, "fade missing"]);
      for (const fade of fades) {
        fade.pause();
        fade.currentTime = fade.effect.getTiming().duration / 2;
      }
      for (const btn of layout.querySelectorAll("button")) {
        const b = btn.getBoundingClientRect();
        const hit = document.elementFromPoint(b.left + b.width / 2, b.bottom - 2);
        if (!btn.contains(hit)) errors.push([style, btn.textContent, hit?.className]);
      }
      const track = rail.getBoundingClientRect();
      for (const offset of [-11, 11]) {
        const hit = document.elementFromPoint(track.left + track.width / 2, track.top + track.height / 2 + offset);
        if (!rail.contains(hit)) errors.push([style, "seek", offset, hit?.className]);
      }
    }
    return errors;
  });
  assert.deepEqual(errors, []);
});

test("legacy composer menu receives clicks where it overlaps bottom-left lyrics", async t => {
  const page = await openApp(t, {api: glassConfig, viewport: {width: 390, height: 844},
    init: () => { delete HTMLElement.prototype.showPopover; }});
  await mountPlayer(page, "bottom_left");
  const trigger = page.locator("#composer-plus-trigger");
  const menu = page.locator("#composer-plus-menu.is-open");
  await trigger.click();
  await menu.waitFor();
  const hits = await menu.locator("button").evaluateAll(buttons => {
    const bar = document.querySelector(".singing-bar").getBoundingClientRect();
    return buttons.map(button => {
      const r = button.getBoundingClientRect();
      const x = r.left + r.width / 2, y = r.top + r.height / 2;
      return {overlap: x > bar.left && x < bar.right && y > bar.top && y < bar.bottom,
        clickable: button.contains(document.elementFromPoint(x, y))};
    });
  });
  assert.ok(hits.some(hit => hit.overlap));
  assert.ok(hits.every(hit => hit.clickable), JSON.stringify(hits));
  const [chooser] = await Promise.all([page.waitForEvent("filechooser"), menu.locator("button").first().click()]);
  assert.match(await chooser.element().getAttribute("accept"), /^image\//);
  assert.equal(await menu.count(), 0);
  assert.ok(await page.evaluate(() => Number(getComputedStyle(document.querySelector(".composer-dock-floating")).zIndex)
    < Number(getComputedStyle(document.querySelector(".singing-bar")).zIndex)));
});

async function openPortrait(t) {
  const session = {id: "chat", active_branch_id: "main", character_id: "sample", title: "布局"};
  const page = await openApp(t, {viewport: {width: 390, height: 844}, api({pathname}) {
    if (pathname === "/api/sessions") return {json: {sessions: [session]}};
    if (pathname === "/api/sessions/chat") return {json: {session, active_branch_id: "main", branches: [], messages: []}};
    if (pathname === "/api/avatars") return {json: {adapters: [], manifests: [
      {id: "outfit", adapter_id: "unity_stage", available: true, name: "演出服装"},
    ]}};
    if (pathname === "/api/config") return {json: {theme_settings: {
      avatar_adapter_id: "unity_stage", bg_mode: "studio",
    }, voice_settings: {}}};
  }});
  await page.locator(".portrait-stage-layout-bar").waitFor();
  await page.emulateMedia({reducedMotion: "reduce"});
  await page.locator(".composer-textarea").fill("第一行\n第二行\n第三行");
  return page;
}

test("a 390 × 360 keyboard viewport keeps Send reachable with multiline lyrics and a three-line draft", async t => {
  const page = await openPortrait(t);
  await mountPlayer(page, "composer");
  const errors = [];
  // Cover both a resized layout and a keyboard that only shrinks visualViewport.
  for (const height of [360, 844]) {
    await page.setViewportSize({width: 390, height});
    if (height === 844) await page.evaluate(() => {
      Object.defineProperty(visualViewport, "height", {value: 360});
      visualViewport.dispatchEvent(new Event("resize"));
    });
    errors.push(...await page.evaluate(async () => {
      await new Promise(requestAnimationFrame);
      const bar = document.querySelector(".singing-bar");
      const send = document.querySelector(".send-circle-btn");
      const lyrics = bar.querySelector(".singing-bar-lyrics");
      const errors = [];
      for (const style of ["classic", "porcelain", "starlight", "ephemera"]) {
        document.documentElement.dataset.uiStyle = style;
        for (const anchor of ["composer", "top_left", "top_center", "top_right", "bottom_left", "bottom_right"]) {
          bar.dataset.anchor = anchor;
          bar.classList.toggle("is-expanded", anchor === "top_center");
          const lineHeight = parseFloat(getComputedStyle(lyrics.querySelector(".ktv-line")).lineHeight);
          if (lyrics.clientHeight < lineHeight || lyrics.scrollHeight <= lyrics.clientHeight ||
              getComputedStyle(lyrics).overflowY !== "auto") {
            errors.push([innerHeight, style, anchor, "lyrics", lyrics.clientHeight, lineHeight]);
          }
          const r = send.getBoundingClientRect();
          const hit = document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2);
          if (send.disabled || r.top < 0 || r.bottom > 360 || !send.contains(hit)) {
            errors.push([innerHeight, style, anchor, "send", r.top, r.bottom]);
          }
        }
      }
      return errors;
    }));
  }
  assert.deepEqual(errors, [], JSON.stringify(errors.slice(0, 4)));
});

test("portrait controls and growing composer leave space for six anchors and a 24px seek target", async t => {
  const page = await openPortrait(t);
  await page.evaluate(() => {
    const bar = document.createElement("section");
    bar.className = "singing-bar";
    bar.dataset.anchor = "composer";
    const layout = document.createElement("div");
    layout.className = "singing-bar-layout";
    layout.textContent = "演唱";
    const actions = document.createElement("div");
    actions.className = "singing-bar-actions";
    const button = document.createElement("button");
    button.className = "singing-bar-btn";
    button.textContent = "暂停";
    actions.append(button);
    layout.append(actions);
    const rail = document.createElement("div");
    rail.className = "singing-bar-rail";
    bar.append(layout, rail);
    document.querySelector(".composer-dock-floating").before(bar);
  });
  for (const [width, height] of [[360, 844], [390, 505], [768, 1024], [844, 390], [1024, 768]]) {
    await page.setViewportSize({width, height});
    const errors = await page.evaluate(async () => {
      await new Promise(requestAnimationFrame);
      const bar = document.querySelector(".singing-bar");
      const rail = bar.querySelector(".singing-bar-rail");
      const errors = [];
      for (const style of ["classic", "porcelain", "starlight", "ephemera"]) {
        document.documentElement.dataset.uiStyle = style;
        for (const anchor of ["composer", "top_center", "top_left", "top_right", "bottom_left", "bottom_right"]) {
          bar.dataset.anchor = anchor;
          bar.classList.toggle("is-compact-island", anchor === "top_center");
          bar.querySelector(".singing-bar-layout").style.minHeight = anchor === "top_center" ? "24px" : "70px";
          const box = bar.getBoundingClientRect();
          const controls = document.querySelector(".portrait-stage-layout-bar").getBoundingClientRect();
          const dock = document.querySelector(".composer-dock-floating").getBoundingClientRect();
          if (box.top < controls.bottom || box.bottom > dock.top + .5 || dock.bottom > innerHeight + .5 ||
              box.left < 0 || box.right > innerWidth) errors.push([style, anchor, "overlap", box.toJSON(), dock.toJSON()]);
          const action = bar.querySelector("button");
          const b = action.getBoundingClientRect();
          if (document.elementFromPoint(b.left + b.width / 2, b.bottom - 2) !== action) errors.push([style, anchor, "button"]);
          const track = rail.getBoundingClientRect();
          if (track.height > 4) errors.push([style, anchor, "track expanded"]);
          for (const offset of [-11, 11]) {
            const hit = document.elementFromPoint(track.left + track.width / 2, track.top + track.height / 2 + offset);
            if (hit !== rail) errors.push([style, anchor, "hit", offset, hit?.className]);
          }
        }
      }
      return errors;
    });
    assert.deepEqual(errors, [], `${width} × ${height} ${JSON.stringify(errors.slice(0, 4))}`);
  }
});
