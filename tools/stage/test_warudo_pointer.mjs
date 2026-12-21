function encodeFixture(canvas) {
  const { width, height } = canvas;
  const bytes = [113, 111, 105, 102, 0, 0, width >> 8, width & 255, 0, 0, height >> 8, height & 255, 4, 0];
  const pixels = canvas.getContext("2d").getImageData(0, 0, width, height).data;
  for (let i = 0; i < pixels.length;) {
    bytes.push(255, ...pixels.subarray(i, i + 4));
    const alpha = pixels[i + 3];
    i += 4;
    while (i < pixels.length && pixels[i + 3] === alpha) {
      let run = 0;
      while (run < 62 && i < pixels.length && pixels[i + 3] === alpha) { run++; i += 4; }
      bytes.push(192 + run - 1);
    }
  }
  return Uint8Array.from([...bytes, 0, 0, 0, 0, 0, 0, 0, 1]).buffer;
}

/** Exercise the shipped pointer handler and typing hook in Chrome without starting Warudo or GPU TTS. */
import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { createRequire } from "node:module";
import { fileURLToPath } from "node:url";
import test from "node:test";

const root = new URL("../../", import.meta.url);
const require = createRequire(import.meta.url);
const frontendRequire = createRequire(new URL("frontend/package.json", root));
const playwright = require.resolve("playwright-core", {
  paths: [fileURLToPath(new URL(".runtime/web-preview-qa/", root)), fileURLToPath(root)],
});
const { chromium } = require(playwright);

test("Warudo 3-zone pointer state machine handles tap, head strokes, calm holds, interruptions, and ignores empty/drag/overlay", async () => {
  const { transform } = frontendRequire("esbuild");
  const source = await readFile(new URL("frontend/src/avatar/warudoPointer.ts", root), "utf8");
  const script = await transform(source, { loader: "ts", format: "iife", globalName: "StagePointer" });
  const browser = await chromium.launch({ channel: "chrome", headless: true });
  try {
    const page = await browser.newPage({ viewport: { width: 1280, height: 800 }, hasTouch: true });
    await page.setContent(`<style>
        *{margin:0}
        canvas{width:1280px;height:720px;object-fit:contain;display:block}
        .message-floor{position:fixed;left:840px;top:580px;width:80px;height:40px;z-index:2}
        .bubble{width:100%;height:100%;background:rgba(255,255,255,0.5)}
        .bubble-text{width:100%;height:100%}
        .controls{position:fixed;left:20px;top:20px;z-index:2}
      </style>
      <main class="chat-stage-full">
        <div class="chat-scroll">
          <div class="chat-track">
            <canvas width="1280" height="720" tabindex="0"></canvas>
          </div>
        </div>
        <article class="message-floor role-assistant">
          <div class="bubble">
            <div class="bubble-text"><span>Bubble text</span></div>
          </div>
        </article>
      </main>
      <div class="controls">
        <button type="button">Settings</button>
        <dialog>Dialog<input id="dlg-input" /></dialog>
      </div>`);
    await page.addScriptTag({ content: script.code });
    await page.evaluate(() => {
      const canvas = document.querySelector("canvas");
      const ctx = canvas.getContext("2d");
      // Head, hat, bangs, side hair & cheeks region (with a transparent hair gap).
      ctx.fillStyle = "#000000";
      ctx.fillRect(465, 150, 330, 330);
      ctx.clearRect(670, 240, 36, 44);
      // Torso, collar, and shoulders (including overlap beneath .message-bubble at 840,580).
      ctx.fillRect(410, 490, 520, 230);
      // Below alpha threshold (< 16) vs above alpha threshold (>= 16).
      ctx.fillStyle = "rgba(0,0,0,0.04)";
      ctx.fillRect(800, 290, 24, 24);
      ctx.fillStyle = "rgba(0,0,0,0.08)";
      ctx.fillRect(800, 320, 24, 24);

      window.reactions = [];
      window.lastPointerId = 1;
      document.addEventListener("pointerdown", (e) => { window.lastPointerId = e.pointerId; }, { capture: true });
      window.unbind = StagePointer.bindWarudoPointer(canvas, (input) => window.reactions.push(input));
    });

    const count = () => page.evaluate(() => window.reactions.length);
    const sliceFrom = (idx) => page.evaluate((i) => window.reactions.slice(i), idx);
    async function tap(x, y) {
      const before = await count();
      await page.mouse.click(x, y);
      const added = await sliceFrom(before);
      return added.length ? added.at(-1) : null;
    }

    // 1. Direct classifyTouchZone calibration checks.
    const zones = await page.evaluate(() => ({
      hat: StagePointer.classifyTouchZone(631, 180, 1280, 720),
      bangs: StagePointer.classifyTouchZone(631, 300, 1280, 720),
      leftSideHair: StagePointer.classifyTouchZone(485, 385, 1280, 720),
      rightSideHair: StagePointer.classifyTouchZone(775, 385, 1280, 720),
      leftCheek: StagePointer.classifyTouchZone(565, 385, 1280, 720),
      rightCheek: StagePointer.classifyTouchZone(695, 385, 1280, 720),
      upperCollar: StagePointer.classifyTouchZone(631, 465, 1280, 720),
      sailorBow: StagePointer.classifyTouchZone(631, 540, 1280, 720),
      leftShoulder: StagePointer.classifyTouchZone(445, 560, 1280, 720),
      rightShoulder: StagePointer.classifyTouchZone(815, 560, 1280, 720),
    }));
    assert.deepEqual(zones, {
      hat: "head",
      bangs: "head",
      leftSideHair: "head",
      rightSideHair: "head",
      leftCheek: "cheek",
      rightCheek: "cheek",
      upperCollar: "collar",
      sailorBow: "collar",
      leftShoulder: "shoulder",
      rightShoulder: "shoulder",
    });

    // 2. Hovering without pressing, clicking transparent background, hair-gap, or alpha < 16 emits ZERO events.
    await page.mouse.move(631, 180);
    await page.mouse.move(565, 385);
    await page.mouse.move(445, 560);
    await page.mouse.move(631, 540);
    assert.equal(await count(), 0, "Hovering without pressing must emit zero events");

    assert.equal(await tap(150, 300), null, "Transparent left background must emit zero events");
    assert.equal(await tap(1050, 300), null, "Transparent right background must emit zero events");
    assert.equal(await tap(685, 259), null, "Transparent hair-gap cutout must emit zero events");
    assert.equal(await tap(812, 302), null, "Sub-threshold alpha < 16 must emit zero events");

    const edgeHit = await tap(812, 332);
    assert.ok(edgeHit && edgeHit.kind === "pet" && edgeHit.zone === "head" && edgeHit.phase === "tap");

    // 3. Pointer taps across all 4 zones at native 1280x720.
    const hatTap = await tap(631, 180);
    const leftCheekTap = await tap(565, 385);
    const rightCheekTap = await tap(695, 385);
    const leftShoulderTap = await tap(445, 560);
    const rightShoulderTap = await tap(815, 560);
    const collarTap = await tap(631, 540);

    for (const [label, evt, expectedZone] of [
      ["hat", hatTap, "head"],
      ["leftCheek", leftCheekTap, "cheek"],
      ["rightCheek", rightCheekTap, "cheek"],
      ["leftShoulder", leftShoulderTap, "shoulder"],
      ["rightShoulder", rightShoulderTap, "shoulder"],
      ["collar", collarTap, "collar"],
    ]) {
      assert.ok(evt, `${label} tap must emit an interaction`);
      assert.equal(evt.kind, "pet");
      assert.equal(evt.zone, expectedZone);
      assert.equal(evt.phase, "tap");
      assert.equal(evt.distance, 0);
      assert.ok(evt.x >= -1 && evt.x <= 1 && evt.y >= -1 && evt.y <= 1);
    }
    assert.ok(leftCheekTap.x < -0.1 && rightCheekTap.x > 0.1, "Cheek x must carry left/right sign");
    assert.ok(leftShoulderTap.x < -0.5 && rightShoulderTap.x > 0.5, "Shoulder x must carry left/right sign");
    assert.ok(Math.abs(collarTap.x) < 0.02, "Center collar tap x should stay near 0");

    // 4. Scaled 640x640 letterboxed canvas (140 CSS px blank top & bottom).
    await page.locator("canvas").evaluate((c) => { c.style.width = "640px"; c.style.height = "640px"; });
    assert.equal(await tap(310, 35), null, "Top letterbox padding must emit zero events");
    assert.equal(await tap(310, 600), null, "Bottom letterbox padding must emit zero events");

    for (const [u, v, fullEvt] of [
      [631, 180, hatTap],
      [565, 385, leftCheekTap],
      [695, 385, rightCheekTap],
      [445, 560, leftShoulderTap],
      [631, 540, collarTap],
    ]) {
      const scaled = await tap(u / 2, 140 + v / 2);
      assert.ok(scaled);
      assert.equal(scaled.zone, fullEvt.zone);
      assert.equal(scaled.phase, "tap");
      assert.ok(Math.abs(scaled.x - fullEvt.x) < 0.02);
      assert.ok(Math.abs(scaled.y - fullEvt.y) < 0.02);
    }

    const beforeTouch = await count();
    await page.touchscreen.tap(565 / 2, 140 + 385 / 2);
    const touchAdded = await sliceFrom(beforeTouch);
    assert.equal(touchAdded.length, 1);
    assert.equal(touchAdded[0].kind, "pet");
    assert.equal(touchAdded[0].zone, "cheek");
    assert.equal(touchAdded[0].phase, "tap");

    // Restore 1280x720 for hold/stroke precision.
    await page.locator("canvas").evaluate((c) => { c.style.width = "1280px"; c.style.height = "720px"; });

    // 5. Short tap (< 240ms, move <= 8px) emits single phase: "tap".
    const beforeShort = await count();
    await page.mouse.move(631, 180);
    await page.mouse.down();
    await page.waitForTimeout(70);
    await page.mouse.move(635, 183); // 5px <= 8px
    await page.mouse.up();
    const shortEvts = await sliceFrom(beforeShort);
    assert.equal(shortEvts.length, 1);
    assert.equal(shortEvts[0].phase, "tap");
    assert.equal(shortEvts[0].zone, "head");

    // 6. Drag > 8px before 240ms cancels cleanly with zero events (even if dragged back).
    const beforeDrag = await count();
    await page.mouse.move(565, 385); // cheek
    await page.mouse.down();
    await page.mouse.move(580, 385); // 15px > 8px
    await page.waitForTimeout(260);
    await page.mouse.up();
    await page.mouse.move(445, 560); // shoulder
    await page.mouse.down();
    await page.mouse.move(460, 560);
    await page.mouse.move(445, 560);
    await page.mouse.up();
    assert.equal(await count(), beforeDrag, "Dragging > 8px must emit zero events");

    // 7. Head hold + stroke (>= 240ms) emits start -> throttled hold (10-15 Hz) -> end.
    const beforeHeadHold = await count();
    await page.mouse.move(540, 210);
    await page.mouse.down();
    await page.waitForTimeout(270);
    const startOnly = await sliceFrom(beforeHeadHold);
    assert.equal(startOnly.length, 1, "Holding >= 240ms must emit phase: start");
    assert.equal(startOnly[0].zone, "head");
    assert.equal(startOnly[0].phase, "start");

    const strokeStartMs = Date.now();
    for (let i = 1; i <= 20; i++) {
      await page.mouse.move(540 + i * 9, 210);
      await page.waitForTimeout(22);
    }
    const strokeElapsedSec = (Date.now() - strokeStartMs) / 1000;
    await page.mouse.up();
    const headHoldEvts = await sliceFrom(beforeHeadHold);
    assert.equal(headHoldEvts[0].phase, "start");
    assert.equal(headHoldEvts.at(-1).phase, "end");
    const headMidHolds = headHoldEvts.slice(1, -1);
    assert.ok(headMidHolds.length >= 3, `Expected >= 3 throttled hold updates, got ${headMidHolds.length}`);
    for (const h of headMidHolds) {
      assert.equal(h.zone, "head");
      assert.equal(h.phase, "hold");
    }
    const holdRateHz = headMidHolds.length / strokeElapsedSec;
    assert.ok(holdRateHz >= 7.5 && holdRateHz <= 16.5, `Expected ~10-15 Hz hold rate, got ${holdRateHz.toFixed(1)} Hz`);
    assert.ok(headMidHolds.at(-1).x > headMidHolds[0].x, "Head stroke must follow horizontal stroke coordinates");

    // 8. Non-head zone (cheek) hold stays calm without stroke-following x/y drift while keeping alive (> 220ms).
    const beforeCheekHold = await count();
    await page.mouse.move(565, 385);
    await page.mouse.down();
    await page.waitForTimeout(270);
    await page.mouse.move(568, 388);
    await page.waitForTimeout(140);
    await page.mouse.move(563, 384);
    await page.waitForTimeout(150);
    await page.mouse.up();
    const cheekEvts = await sliceFrom(beforeCheekHold);
    assert.equal(cheekEvts[0].phase, "start");
    assert.equal(cheekEvts[0].zone, "cheek");
    assert.equal(cheekEvts.at(-1).phase, "end");
    const cheekMidHolds = cheekEvts.slice(1, -1);
    assert.ok(cheekMidHolds.length >= 1, "Non-head hold > 220ms must exercise keepalive phase: hold");
    assert.ok(cheekMidHolds.every((e) => e.phase === "hold"));
    for (const ev of cheekEvts) {
      assert.equal(ev.zone, "cheek");
      assert.equal(ev.x, cheekEvts[0].x, "Non-head hold must stay anchored without stroke following");
      assert.equal(ev.y, cheekEvts[0].y, "Non-head hold must stay anchored without stroke following");
    }

    // 9. Leaving opaque silhouette during hold emits end immediately.
    const beforeExit = await count();
    await page.mouse.move(550, 210);
    await page.mouse.down();
    await page.waitForTimeout(270);
    await page.mouse.move(100, 100); // transparent pixel
    const exitEvts = await sliceFrom(beforeExit);
    assert.equal(exitEvts.length, 2, "Leaving silhouette during hold must immediately emit end");
    assert.deepEqual(exitEvts.map((e) => e.phase), ["start", "end"]);
    await page.mouse.up();
    assert.equal(await count(), beforeExit + 2, "Subsequent pointerup after exit-end must not emit extra events");

    // 10. Opening <dialog open> during hold emits end cleanly.
    const beforeDlgHold = await count();
    await page.mouse.move(550, 210);
    await page.mouse.down();
    await page.waitForTimeout(270);
    await page.evaluate(() => document.querySelector("dialog").showModal());
    await page.waitForTimeout(20);
    const dlgHoldEvts = await sliceFrom(beforeDlgHold);
    assert.deepEqual(dlgHoldEvts.map((e) => e.phase), ["start", "end"]);
    await page.mouse.up();
    assert.equal(await count(), beforeDlgHold + 2);
    await page.evaluate(() => document.querySelector("dialog").close());

    // 11. Window blur during hold emits end cleanly.
    const beforeBlurHold = await count();
    await page.mouse.move(550, 210);
    await page.mouse.down();
    await page.waitForTimeout(270);
    await page.evaluate(() => window.dispatchEvent(new Event("blur")));
    const blurHoldEvts = await sliceFrom(beforeBlurHold);
    assert.deepEqual(blurHoldEvts.map((e) => e.phase), ["start", "end"]);
    await page.mouse.up();
    assert.equal(await count(), beforeBlurHold + 2);

    // 12. pointercancel during hold emits end cleanly.
    const beforeCancelHold = await count();
    await page.mouse.move(550, 210);
    await page.mouse.down();
    await page.waitForTimeout(270);
    await page.evaluate(() => {
      document.dispatchEvent(new PointerEvent("pointercancel", {
        bubbles: true,
        isPrimary: true,
        pointerId: window.lastPointerId,
      }));
    });
    const cancelHoldEvts = await sliceFrom(beforeCancelHold);
    assert.deepEqual(cancelHoldEvts.map((e) => e.phase), ["start", "end"]);
    await page.mouse.up();
    assert.equal(await count(), beforeCancelHold + 2);

    // 12b. Mouse release outside window without blur (pointermove with buttons: 0) ends hold & stops keepalives.
    const beforeExtRelease = await count();
    await page.mouse.move(550, 210);
    await page.mouse.down();
    await page.waitForTimeout(270);
    await page.evaluate(() => {
      document.dispatchEvent(new PointerEvent("pointermove", {
        bubbles: true,
        isPrimary: true,
        pointerId: window.lastPointerId,
        pointerType: "mouse",
        buttons: 0,
        clientX: 590,
        clientY: 210,
      }));
    });
    await page.waitForTimeout(260);
    const extReleaseEvts = await sliceFrom(beforeExtRelease);
    assert.deepEqual(
      extReleaseEvts.map((e) => e.phase),
      ["start", "end"],
      "Mouse pointermove with buttons: 0 during hold must emit end and stop keepalives",
    );
    await page.mouse.up();
    assert.equal(await count(), beforeExtRelease + 2, "Subsequent pointerup after buttons: 0 end must not emit extra events");

    const beforeEarlyExtRelease = await count();
    await page.mouse.move(550, 210);
    await page.mouse.down();
    await page.waitForTimeout(60);
    await page.evaluate(() => {
      document.dispatchEvent(new PointerEvent("pointermove", {
        bubbles: true,
        isPrimary: true,
        pointerId: window.lastPointerId,
        pointerType: "mouse",
        buttons: 0,
        clientX: 552,
        clientY: 210,
      }));
    });
    await page.waitForTimeout(240);
    await page.mouse.up();
    assert.equal(await count(), beforeEarlyExtRelease, "Pre-hold mouse pointermove with buttons: 0 must cancel without tap or start");

    // 13. Non-surface DOM elements (.bubble > .bubble-text, <button>, <dialog open>) emit zero events.
    const beforeIgnored = await count();
    await page.mouse.click(860, 595); // .bubble > .bubble-text span over opaque torso pixels
    await page.mouse.move(860, 595);
    await page.mouse.down();
    await page.mouse.move(890, 595);
    await page.mouse.up();
    await page.locator("button").click();
    await page.keyboard.press("Enter"); // button focused, not canvas
    await page.evaluate(() => document.querySelector("dialog").showModal());
    await page.mouse.click(631, 180);
    await page.evaluate(() => document.querySelector("dialog").close());
    assert.equal(await count(), beforeIgnored, "Ignored elements & open dialogs must emit zero events");

    // 14. Keyboard Enter/Space on focused canvas emits zone: "head", phase: "tap".
    await page.locator("canvas").focus();
    await page.keyboard.press("Shift+Enter");
    assert.equal(await count(), beforeIgnored);
    await page.keyboard.press("Space");
    await page.keyboard.press("Enter");
    const keyEvts = await sliceFrom(beforeIgnored);
    assert.equal(keyEvts.length, 2);
    for (const k of keyEvts) {
      assert.deepEqual(k, { kind: "pet", zone: "head", phase: "tap", x: 0, y: 1, distance: 0 });
    }

    // 14b. Hover cursor state (data-warudo-cursor="hover") on opaque pixels over BACKGROUND, cleared on non-opaque/UI/interrupts with 0 events.
    const waitFrames = () => page.evaluate(() => new Promise((resolve) => requestAnimationFrame(() => requestAnimationFrame(resolve))));
    const getDatasets = () => page.evaluate(() => ({
      cursor: document.documentElement.dataset.warudoCursor,
      pressing: document.documentElement.dataset.warudoPressing,
    }));
    const beforeHover = await count();

    for (const [hx, hy, label] of [
      [631, 180, "head"],
      [565, 385, "cheek"],
      [445, 560, "shoulder"],
    ]) {
      await page.mouse.move(hx, hy);
      await waitFrames();
      assert.equal((await getDatasets()).cursor, "hover", `Hovering opaque ${label} pixels must set data-warudo-cursor="hover"`);
    }

    await page.mouse.move(150, 300); // transparent blank background
    await waitFrames();
    assert.equal((await getDatasets()).cursor, undefined, "Hovering blank background must clear data-warudo-cursor");

    await page.mouse.move(631, 180);
    await waitFrames();
    assert.equal((await getDatasets()).cursor, "hover");
    await page.mouse.move(685, 259); // hair-gap
    await waitFrames();
    assert.equal((await getDatasets()).cursor, undefined, "Hovering transparent hair-gap must clear data-warudo-cursor");

    await page.mouse.move(631, 180);
    await waitFrames();
    assert.equal((await getDatasets()).cursor, "hover");
    await page.mouse.move(812, 302); // alpha < 16
    await waitFrames();
    assert.equal((await getDatasets()).cursor, undefined, "Hovering alpha < 16 must clear data-warudo-cursor");

    await page.mouse.move(631, 180);
    await waitFrames();
    assert.equal((await getDatasets()).cursor, "hover");
    await page.mouse.move(860, 595); // .bubble-text over opaque torso
    await waitFrames();
    assert.equal((await getDatasets()).cursor, undefined, "Hovering .bubble-text must clear data-warudo-cursor");

    await page.mouse.move(631, 180);
    await waitFrames();
    assert.equal((await getDatasets()).cursor, "hover");
    const btnBox = await page.locator("button").boundingBox();
    await page.mouse.move(btnBox.x + btnBox.width / 2, btnBox.y + btnBox.height / 2);
    await waitFrames();
    assert.equal((await getDatasets()).cursor, undefined, "Hovering <button> must clear data-warudo-cursor");

    await page.mouse.move(631, 180);
    await waitFrames();
    assert.equal((await getDatasets()).cursor, "hover");
    await page.evaluate(() => document.querySelector("dialog").showModal());
    await page.waitForTimeout(20);
    assert.equal((await getDatasets()).cursor, undefined, "Opening <dialog> while hovering must clear data-warudo-cursor");
    await page.evaluate(() => document.querySelector("dialog").close());

    await page.mouse.move(631, 180);
    await waitFrames();
    assert.equal((await getDatasets()).cursor, "hover");
    await page.evaluate(() => window.dispatchEvent(new Event("blur")));
    assert.equal((await getDatasets()).cursor, undefined, "Window blur while hovering must clear data-warudo-cursor");

    await page.mouse.move(631, 180);
    await waitFrames();
    assert.equal((await getDatasets()).cursor, "hover");
    await page.evaluate(() => {
      Object.defineProperty(document, "hidden", { configurable: true, get: () => true });
      document.dispatchEvent(new Event("visibilitychange"));
    });
    assert.equal((await getDatasets()).cursor, undefined, "visibilitychange(hidden) while hovering must clear data-warudo-cursor");
    await page.evaluate(() => { delete document.hidden; });

    await page.mouse.move(631, 180);
    await waitFrames();
    assert.equal((await getDatasets()).cursor, "hover");
    await page.evaluate(() => document.documentElement.dispatchEvent(new MouseEvent("mouseleave")));
    assert.equal((await getDatasets()).cursor, undefined, "mouseleave while hovering must clear data-warudo-cursor");

    assert.equal(await count(), beforeHover, "Hovering and hover clears must emit zero events");

    // 14c. Anti-selection guard: pressing on opaque character pixels over chat blocks selection & cleans pressing/cursor; .bubble-text drag sweep selects text cleanly.
    await page.evaluate(() => window.getSelection()?.removeAllRanges());
    const bubbleBox = await page.locator(".bubble-text").boundingBox();
    await page.mouse.move(780, bubbleBox.y + 10); // opaque shoulder/torso next to .bubble-text
    await page.mouse.down();
    assert.equal((await getDatasets()).pressing, "1", "Opaque mouse press must set data-warudo-pressing='1'");
    await page.mouse.move(bubbleBox.x + 4, bubbleBox.y + 10, { steps: 3 });
    await page.mouse.move(bubbleBox.x + bubbleBox.width - 4, bubbleBox.y + bubbleBox.height - 4, { steps: 6 });
    await page.mouse.up();
    assert.equal(
      await page.evaluate(() => window.getSelection()?.toString() ?? ""),
      "",
      "Dragging from opaque character pixels across .bubble-text must yield zero text selection",
    );
    assert.deepEqual(await getDatasets(), { cursor: undefined, pressing: undefined }, "Releasing over .bubble-text must clear pressing and cursor");

    // Cleanup of pressing & cursor on blur / contextmenu / visibilitychange / external buttons: 0.
    for (const [label, trigger] of [
      ["blur", () => window.dispatchEvent(new Event("blur"))],
      ["contextmenu", () => document.dispatchEvent(new MouseEvent("contextmenu", { bubbles: true }))],
      ["visibilitychange", () => {
        Object.defineProperty(document, "hidden", { configurable: true, get: () => true });
        document.dispatchEvent(new Event("visibilitychange"));
      }],
    ]) {
      await page.mouse.move(540, 210);
      await waitFrames();
      await page.mouse.down();
      assert.equal((await getDatasets()).pressing, "1", `pressing must be set before ${label}`);
      await page.evaluate(trigger);
      assert.deepEqual(await getDatasets(), { cursor: undefined, pressing: undefined }, `${label} must clear both warudoCursor and warudoPressing`);
      await page.evaluate(() => { delete document.hidden; });
      await page.mouse.up();
    }

    // Drag-selecting text starting inside .bubble-text and sweeping across opaque character pixels must select "Bubble text" cleanly with 0 events.
    const beforeBubbleSelect = await count();
    const spanBox = await page.locator(".bubble-text span").boundingBox();
    await page.mouse.move(spanBox.x + spanBox.width - 1, spanBox.y + spanBox.height / 2);
    await page.mouse.down();
    assert.deepEqual(await getDatasets(), { cursor: undefined, pressing: undefined }, "Pressing inside .bubble-text must not set pressing or cursor");
    await page.mouse.move(spanBox.x + 1, spanBox.y + spanBox.height / 2, { steps: 6 });
    await page.mouse.move(560, 550, { steps: 6 }); // sweep across opaque torso pixels
    assert.deepEqual(await getDatasets(), { cursor: undefined, pressing: undefined }, "Sweeping selection over opaque pixels must keep pressing/cursor unset");
    await page.mouse.up();
    const selectedText = await page.evaluate(() => (window.getSelection()?.toString() ?? "").replace(/\s+/g, " ").trim());
    assert.equal(selectedText, "Bubble text", "Drag-selecting starting inside .bubble-text must select 'Bubble text'");
    assert.equal(await count(), beforeBubbleSelect, "Selecting bubble text across character must emit zero pet events");
    await page.evaluate(() => window.getSelection()?.removeAllRanges());

    // 14d. Immediate mouse head drag > 8px without 240ms wait starts hold -> hold -> end + "holding" cursor (touch head drag still cancels).
    const beforeImmHead = await count();
    await page.mouse.move(540, 210);
    await waitFrames();
    assert.equal((await getDatasets()).cursor, "hover");
    await page.mouse.down();
    await page.mouse.move(556, 210); // 16px > 8px immediately (< 40ms)
    const immStartEvts = await sliceFrom(beforeImmHead);
    assert.equal(immStartEvts.length, 1, "Immediate mouse head drag > 8px must start hold without 240ms wait");
    assert.equal(immStartEvts[0].phase, "start");
    assert.equal(immStartEvts[0].zone, "head");
    assert.deepEqual(await getDatasets(), { cursor: "holding", pressing: "1" }, "Immediate head drag hold must set cursor='holding' and pressing='1'");
    await page.waitForTimeout(95);
    await page.mouse.move(590, 210);
    const immHoldEvts = await sliceFrom(beforeImmHead);
    assert.ok(immHoldEvts.length >= 2 && immHoldEvts[1].phase === "hold", "Continued head drag must emit phase: hold");
    assert.ok(immHoldEvts[1].x > immStartEvts[0].x);
    await page.mouse.up();
    const immEndEvts = await sliceFrom(beforeImmHead);
    assert.equal(immEndEvts.at(-1).phase, "end");
    assert.equal((await getDatasets()).pressing, undefined, "Release must clear data-warudo-pressing");
    assert.notEqual((await getDatasets()).cursor, "holding", "Release must clear data-warudo-cursor='holding'");
    assert.equal((await getDatasets()).cursor, "hover", "Releasing mouse still over opaque head pixels restores 'hover'");

    // External release (buttons: 0) during immediate head hold clears both cursor and pressing.
    await page.mouse.move(540, 210);
    await page.mouse.down();
    await page.mouse.move(556, 210);
    assert.deepEqual(await getDatasets(), { cursor: "holding", pressing: "1" });
    await page.evaluate(() => {
      document.dispatchEvent(new PointerEvent("pointermove", {
        bubbles: true,
        isPrimary: true,
        pointerId: window.lastPointerId,
        pointerType: "mouse",
        buttons: 0,
        clientX: 570,
        clientY: 210,
      }));
    });
    assert.deepEqual(await getDatasets(), { cursor: undefined, pressing: undefined }, "buttons: 0 external release must clear both cursor and pressing");
    await page.mouse.up();

    // Touch head drag > 8px before 240ms must still cancel cleanly with zero events.
    const beforeTouchDrag = await count();
    await page.evaluate(() => {
      document.dispatchEvent(new PointerEvent("pointerdown", {
        bubbles: true,
        isPrimary: true,
        pointerId: 77,
        pointerType: "touch",
        button: 0,
        buttons: 1,
        clientX: 540,
        clientY: 210,
      }));
      document.dispatchEvent(new PointerEvent("pointermove", {
        bubbles: true,
        isPrimary: true,
        pointerId: 77,
        pointerType: "touch",
        buttons: 1,
        clientX: 560,
        clientY: 210,
      }));
      document.dispatchEvent(new PointerEvent("pointerup", {
        bubbles: true,
        isPrimary: true,
        pointerId: 77,
        pointerType: "touch",
        button: 0,
        buttons: 0,
        clientX: 560,
        clientY: 210,
      }));
    });
    assert.equal(await count(), beforeTouchDrag, "Touch drag > 8px on head must cancel cleanly with zero events");

    // 15. Transparent frame and unbind cleanly stop all events and clear hover cursor.
    await page.mouse.move(631, 180);
    await waitFrames();
    assert.equal((await getDatasets()).cursor, "hover");
    const beforeClear = await count();
    await page.locator("canvas").evaluate((c) => c.getContext("2d").clearRect(0, 0, c.width, c.height));
    assert.equal(await tap(565, 385), null, "A transparent frame must emit zero events");
    await page.evaluate(() => window.unbind());
    assert.deepEqual(await getDatasets(), { cursor: undefined, pressing: undefined }, "unbind() must clear warudoCursor and warudoPressing");
    await page.keyboard.press("Enter");
    assert.equal(await count(), beforeClear);

    const allEvts = await sliceFrom(0);
    assert.ok(allEvts.every((e) => e.kind === "pet" && e.kind !== "look"), "Legacy 'look' must never be emitted");
  } finally {
    await browser.close();
  }
});

test("UnityStageAdapter WebSocket contract and ComposerBar #chat-composer-input typing hook isolation", async () => {
  const { build } = frontendRequire("esbuild");
  const entry = `
    export { h, render } from "preact";
    export { useState } from "preact/hooks";
    export { UnityStageAdapter } from "./src/avatar/UnityStageAdapter.ts";
    export * as ComposerMod from "./src/components/ComposerBar.tsx";
  `;
  const bundled = await build({
    stdin: {
      contents: entry,
      resolveDir: fileURLToPath(new URL("frontend/", root)),
      loader: "tsx",
    },
    bundle: true,
    write: false,
    format: "iife",
    globalName: "StageBundle",
    jsx: "automatic",
    jsxImportSource: "preact",
  });

  const browser = await chromium.launch({ channel: "chrome", headless: true });
  try {
    const page = await browser.newPage({ viewport: { width: 1280, height: 800 } });
    await page.route("http://127.0.0.1/stage-test", (route) => route.fulfill({
      status: 200,
      contentType: "text/html",
      body: `<!doctype html><html><body>
        <div id="stage-chat"></div>
        <div id="stage-avatar"></div>
        <div id="composer-mount"></div>
        <div class="settings-drawer"><input id="settings-input" type="text" /></div>
        <dialog open><input id="modal-input" type="text" /></dialog>
      </body></html>`,
    }));
    await page.goto("http://127.0.0.1/stage-test");
    await page.addScriptTag({ content: `window.encodeFixture = ${encodeFixture.toString()}` });
    await page.evaluate(async () => {
      // Create a valid 1280x720 QOI frame with an opaque head block for UnityStageAdapter frame reception.
      const c = document.createElement("canvas");
      c.width = 1280;
      c.height = 720;
      const ctx = c.getContext("2d");
      ctx.fillStyle = "#000000";
      ctx.fillRect(500, 150, 260, 260);
      window.frameBytes = window.encodeFixture(c);

      window.fetch = async () => new Response(JSON.stringify({
        max_size_mb: 10,
        accept: ".txt",
        extensions: [".txt"],
        parsers: [],
      }), { status: 200, headers: { "Content-Type": "application/json" } });

      window.sockets = [];
      class MockWebSocket {
        static CONNECTING = 0;
        static OPEN = 1;
        static CLOSING = 2;
        static CLOSED = 3;
        constructor(url) {
          this.url = String(url);
          this.readyState = 1;
          this.sent = [];
          this.pauseFrames = false;
          window.sockets.push(this);
          queueMicrotask(() => this.onopen?.());
        }
        send(payload) {
          this.sent.push(payload);
          if (this.url.endsWith("/stream") && payload === "frame" && !this.pauseFrames) {
            setTimeout(() => {
              if (!this.pauseFrames && this.readyState === 1) this.onmessage?.({ data: window.frameBytes });
            }, 16);
          }
        }
        close() {
          this.readyState = 3;
        }
      }
      window.WebSocket = MockWebSocket;
    });

    await page.addScriptTag({ content: bundled.outputFiles[0].text });

    await page.evaluate(() => {
      const { h, render, useState, UnityStageAdapter, ComposerMod } = window.StageBundle;
      const assert = (cond, msg) => { if (!cond) throw new Error(msg); };
      assert(typeof UnityStageAdapter.prototype.setTyping === "function", "UnityStageAdapter.setTyping must exist");
      assert(typeof ComposerMod.bindComposerTyping === "function", "bindComposerTyping must be exported");

      const chatStage = new UnityStageAdapter("chat");
      chatStage.mount(document.getElementById("stage-chat"), { portraitUrl: "" });
      const avatarStage = new UnityStageAdapter("avatar");
      avatarStage.mount(document.getElementById("stage-avatar"), { portraitUrl: "" });

      window.chatStage = chatStage;
      window.avatarStage = avatarStage;
      window.sentDrafts = [];
      window.typingCalls = [];

      function Harness() {
        const [draft, setDraft] = useState("");
        const [note, setNote] = useState("");
        return h(ComposerMod.ComposerBar, {
          draftText: draft,
          attachments: [],
          quickReplies: [],
          activeModelId: "deepseek-flash",
          authorNoteOpen: true,
          authorNoteDraft: note,
          hasAuthorNote: false,
          autoPlayTts: true,
          isBusy: false,
          isSpeaking: false,
          hasActiveSession: true,
          statusNotice: "",
          onDraftChange: setDraft,
          onAttachmentsChange: () => {},
          onSend: () => {
            window.sentDrafts.push(draft);
            setDraft("");
          },
          onAbort: () => {},
          onAuthorNoteDraftChange: setNote,
          onSaveAuthorNote: () => {},
          onToggleAuthorNote: () => {},
          onOpenInspector: () => {},
          onToggleAutoPlayTts: () => {},
          onQuickCreateBranch: () => {},
          onOpenSettingsTab: () => {},
          onUploadError: () => {},
          onTypingActivity: (typing) => {
            window.typingCalls.push(typing);
            chatStage.setTyping(typing);
          },
        });
      }
      render(h(Harness, {}), document.getElementById("composer-mount"));

      // Attempt to bind non-composer input directly; must remain isolated.
      ComposerMod.bindComposerTyping(document.getElementById("settings-input"), () => {
        window.typingCalls.push("UNEXPECTED_SETTINGS");
      });
    });

    await page.waitForTimeout(50);

    const getChatEvents = (typeFilter) => page.evaluate((t) => {
      const sock = window.sockets[0];
      return sock.sent
        .filter((s) => typeof s === "string" && s.startsWith("{"))
        .map((s) => JSON.parse(s))
        .filter((e) => !t || e.type === t);
    }, typeFilter);

    const getAvatarPresence = () => page.evaluate(() => {
      const sock = window.sockets.filter(s => s.url.endsWith("/ws"))[1];
      return sock.sent
        .filter((s) => typeof s === "string" && s.startsWith("{"))
        .map((s) => JSON.parse(s))
        .filter((e) => e.type === "presence");
    });

    // 1. Strict boolean typing on initial presence; avatar surface ignores setTyping(true).
    const initialPresence = await getChatEvents("presence");
    assert.ok(initialPresence.length >= 1);
    assert.strictEqual(initialPresence.at(-1).typing, false);

    await page.evaluate(() => window.avatarStage.setTyping(true));
    const avPresence = await getAvatarPresence();
    assert.ok(avPresence.every((p) => p.surface === "avatar" && p.typing === false));

    // 2. Typing in settings input, .author-note-bar input, or <dialog open> input must NOT trigger typing: true.
    await page.locator("#settings-input").click();
    await page.locator("#settings-input").fill("settings text");
    await page.locator(".author-note-bar input").click();
    await page.locator(".author-note-bar input").fill("author note");
    await page.locator("#modal-input").click();
    await page.locator("#modal-input").fill("modal query");
    await page.evaluate(() => document.querySelector("dialog").close());
    const nonComposerPresence = await getChatEvents("presence");
    assert.ok(nonComposerPresence.every((p) => p.typing === false), "Non-composer inputs must never emit typing: true");
    assert.deepEqual(await page.evaluate(() => window.typingCalls), []);

    // 3. Focusing empty #chat-composer-input keeps typing: false.
    const composer = page.locator("#chat-composer-input");
    await composer.click();
    assert.strictEqual((await getChatEvents("presence")).at(-1).typing, false);

    // 4. Typing into #chat-composer-input emits typing: true; clearing emits typing: false.
    await composer.type("hello");
    assert.strictEqual((await getChatEvents("presence")).at(-1).typing, true);

    await composer.fill("");
    assert.strictEqual((await getChatEvents("presence")).at(-1).typing, false);

    // 5. Typing then blurring emits typing: false; refocusing non-empty emits typing: true.
    await composer.type("draft");
    assert.strictEqual((await getChatEvents("presence")).at(-1).typing, true);
    await page.locator("#settings-input").focus();
    assert.strictEqual((await getChatEvents("presence")).at(-1).typing, false);

    await composer.focus();
    assert.strictEqual((await getChatEvents("presence")).at(-1).typing, true);

    // 6. Submitting via Enter clears typing immediately.
    await composer.press("Enter");
    assert.deepEqual(await page.evaluate(() => window.sentDrafts), ["draft"]);
    assert.strictEqual((await getChatEvents("presence")).at(-1).typing, false);

    // 7. 2500ms inactivity timeout refreshes on input and auto-clears after 2500ms idle.
    await composer.type("pause");
    assert.strictEqual((await getChatEvents("presence")).at(-1).typing, true);
    await page.waitForTimeout(1400);
    await composer.type("!");
    await page.waitForTimeout(1400); // 2800ms since first char, only 1400ms since "!"
    assert.strictEqual((await getChatEvents("presence")).at(-1).typing, true, "Timer must refresh on continued typing");
    await page.waitForTimeout(1300); // > 2500ms since "!"
    assert.strictEqual((await getChatEvents("presence")).at(-1).typing, false);

    // 8. onAwaitingReply(true) clears typing and blocks setTyping(true) while thinking.
    await composer.type("about to send");
    assert.strictEqual((await getChatEvents("presence")).at(-1).typing, true);
    await page.evaluate(() => {
      window.chatStage.onAwaitingReply(true);
      window.chatStage.setTyping(true);
    });
    const afterThinking = (await getChatEvents("presence")).at(-1);
    assert.equal(afterThinking.state, "thinking");
    assert.strictEqual(afterThinking.typing, false);
    await page.evaluate(() => window.chatStage.onAwaitingReply(false));

    // 9. UnityStageAdapter pointer forwarding emits { type: "interaction", kind: "pet", zone, phase, x, y, distance: 0 }.
    await page.evaluate(() => {
      const canvas = document.querySelector("#stage-chat canvas");
      canvas.focus();
      canvas.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", bubbles: true }));
    });
    const interactions = await getChatEvents("interaction");
    assert.equal(interactions.length, 1);
    assert.deepEqual(interactions[0], {
      type: "interaction",
      kind: "pet",
      zone: "head",
      phase: "tap",
      x: 0,
      y: 1,
      distance: 0,
    });

    await page.evaluate(() => {
      window.chatStage.dispose();
      window.avatarStage.dispose();
    });
  } finally {
    await browser.close();
  }
});

test("Warudo pointer options (enableCursor: false, onVisual), keyboard head coords, and chat.css cursor/selection scoping", async () => {
  const { transform } = frontendRequire("esbuild");
  const [source, baseCss, chatCss] = await Promise.all([
    readFile(new URL("frontend/src/avatar/warudoPointer.ts", root), "utf8"),
    readFile(new URL("frontend/src/styles/base.css", root), "utf8"),
    readFile(new URL("frontend/src/styles/chat.css", root), "utf8"),
  ]);
  const script = await transform(source, { loader: "ts", format: "iife", globalName: "StagePointer" });
  const browser = await chromium.launch({ channel: "chrome", headless: true });
  try {
    const page = await browser.newPage({ viewport: { width: 1280, height: 800 } });
    await page.setContent(`<!doctype html><html><head><style>
        ${baseCss}
        ${chatCss}
        .studio-cutout-layer .warudo-stage-canvas {
          left: 0; top: 0; bottom: auto; transform: none;
          width: 1280px; height: 720px; object-fit: contain; display: block;
        }
        .message-floor { position: fixed; left: 840px; top: 580px; width: 120px; height: 48px; z-index: 2; }
        .controls { position: fixed; left: 20px; top: 70px; z-index: 5; }
      </style></head><body>
      <div class="app-shell" data-stage-mode="3d">
        <div class="studio-cutout-layer">
          <canvas class="warudo-stage-canvas" width="1280" height="720" tabindex="0"></canvas>
        </div>
        <header class="top-bar">Top</header>
        <main class="chat-stage-full">
          <div class="chat-scroll">
            <div class="chat-track">
              <article class="message-floor role-assistant">
                <div class="bubble">
                  <div class="bubble-text"><span>Bubble text</span></div>
                </div>
              </article>
            </div>
          </div>
        </main>
        <div class="controls">
          <button type="button">Settings</button>
          <input id="probe-input" type="text" value="abc" />
        </div>
      </div></body></html>`);
    await page.addScriptTag({ content: script.code });

    const waitFrames = () => page.evaluate(() => new Promise((resolve) => requestAnimationFrame(() => requestAnimationFrame(resolve))));

    await page.evaluate(() => {
      const canvas = document.querySelector("canvas");
      const ctx = canvas.getContext("2d");
      ctx.fillStyle = "#000000";
      ctx.fillRect(465, 150, 330, 330);
      ctx.fillRect(410, 490, 520, 230);
      window.reactions = [];
      window.visuals = [];
      window.unbind = StagePointer.bindWarudoPointer(
        canvas,
        (input) => window.reactions.push(input),
        {
          enableCursor: true,
          onVisual: (evt) => window.visuals.push(evt),
        },
      );
    });

    // 1. chat.css hover cursor scoping over layered .studio-cutout-layer + .chat-scroll.
    const preHoverBubbleCursor = await page.evaluate(
      () => getComputedStyle(document.querySelector(".bubble-text")).cursor,
    );
    assert.equal(preHoverBubbleCursor, "text");

    await page.mouse.move(631, 180);
    await waitFrames();
    const hoverStyles = await page.evaluate(() => ({
      attr: document.documentElement.dataset.warudoCursor,
      scroll: getComputedStyle(document.querySelector(".chat-scroll")).cursor,
      stage: getComputedStyle(document.querySelector(".chat-stage-full")).cursor,
      bubbleText: getComputedStyle(document.querySelector(".bubble-text")).cursor,
      button: getComputedStyle(document.querySelector(".controls button")).cursor,
      input: getComputedStyle(document.querySelector("#probe-input")).cursor,
    }));
    assert.equal(hoverStyles.attr, "hover");
    assert.equal(hoverStyles.scroll, "grab");
    assert.equal(hoverStyles.stage, "grab");
    assert.equal(hoverStyles.bubbleText, "text");
    assert.equal(hoverStyles.button, "pointer");
    assert.equal(hoverStyles.input, "text");

    const bubbleBox = await page.locator(".bubble-text").boundingBox();
    assert.ok(bubbleBox && bubbleBox.width > 10 && bubbleBox.height > 10);
    await page.mouse.move(bubbleBox.x + 12, bubbleBox.y + 8);
    await waitFrames();
    const bubbleHoverStyles = await page.evaluate(() => ({
      attr: document.documentElement.dataset.warudoCursor,
      bubbleText: getComputedStyle(document.querySelector(".bubble-text")).cursor,
    }));
    assert.equal(bubbleHoverStyles.attr, undefined);
    assert.equal(bubbleHoverStyles.bubbleText, "text");

    // 2. chat.css user-select: none while data-warudo-pressing="1", and grabbing cursor during hold.
    await page.mouse.move(540, 210);
    await page.mouse.down();
    const pressingLock = await page.evaluate(() => ({
      pressing: document.documentElement.dataset.warudoPressing,
      scrollSelect: getComputedStyle(document.querySelector(".chat-scroll")).userSelect,
    }));
    assert.equal(pressingLock.pressing, "1");
    assert.equal(pressingLock.scrollSelect, "none");
    await page.mouse.move(556, 210); // immediate head hold
    const holdStyles = await page.evaluate(() => ({
      attr: document.documentElement.dataset.warudoCursor,
      stage: getComputedStyle(document.querySelector(".chat-stage-full")).cursor,
      shell: getComputedStyle(document.querySelector(".app-shell")).cursor,
      bubbleText: getComputedStyle(document.querySelector(".bubble-text")).cursor,
    }));
    assert.equal(holdStyles.attr, "holding");
    assert.equal(holdStyles.stage, "grabbing");
    assert.equal(holdStyles.shell, "grabbing");
    assert.equal(holdStyles.bubbleText, "grabbing");
    await page.waitForTimeout(30);
    await page.mouse.move(588, 210);
    await page.waitForTimeout(30);
    await page.mouse.up();
    const holdVisuals = await page.evaluate(() => window.visuals.splice(0));
    assert.equal(holdVisuals[0].phase, "start");
    assert.equal(holdVisuals[0].zone, "head");
    assert.ok(holdVisuals.some((v) => v.phase === "move" && v.zone === "head" && v.clientX === 588 && v.clientY === 210),
      `Expected onVisual('move') at (588, 210), got ${JSON.stringify(holdVisuals)}`);
    assert.deepEqual(holdVisuals.at(-1), { phase: "end", zone: "head", clientX: 588, clientY: 210 });

    // 3. Tap visual coords & calibrated keyboard Enter/Space head-center coords (native + letterboxed).
    await page.mouse.click(565, 385);
    const tapVisuals = await page.evaluate(() => window.visuals.splice(0));
    assert.deepEqual(tapVisuals, [{ phase: "tap", zone: "cheek", clientX: 565, clientY: 385 }]);

    await page.locator("canvas").focus();
    await page.keyboard.press("Enter");
    await page.keyboard.press("Space");
    const keyVisuals = await page.evaluate(() => window.visuals.splice(0));
    assert.equal(keyVisuals.length, 2);
    for (const kv of keyVisuals) {
      assert.equal(kv.phase, "tap");
      assert.equal(kv.zone, "head");
      assert.ok(Math.abs(kv.clientX - 1280 * 0.493) < 0.5, `Expected head center x ~631.04, got ${kv.clientX}`);
      assert.ok(Math.abs(kv.clientY - 720 * 0.28) < 0.5, `Expected head center y ~201.6, got ${kv.clientY}`);
    }

    await page.locator("canvas").evaluate((c) => {
      c.style.width = "640px";
      c.style.height = "640px";
    });
    await page.keyboard.press("Enter");
    const scaledKeyVisual = await page.evaluate(() => window.visuals.splice(0));
    assert.equal(scaledKeyVisual.length, 1);
    assert.ok(Math.abs(scaledKeyVisual[0].clientX - 640 * 0.493) < 0.5, `Expected scaled head center x ~315.52, got ${scaledKeyVisual[0].clientX}`);
    assert.ok(Math.abs(scaledKeyVisual[0].clientY - (140 + 360 * 0.28)) < 0.5, `Expected scaled head center y ~240.8, got ${scaledKeyVisual[0].clientY}`);

    // Restore canvas size and re-bind with enableCursor: false (?stage=character mode).
    await page.locator("canvas").evaluate((c) => {
      c.style.width = "1280px";
      c.style.height = "720px";
      window.unbind();
      window.visuals = [];
      window.reactions = [];
      window.unbind = StagePointer.bindWarudoPointer(
        c,
        (input) => window.reactions.push(input),
        {
          enableCursor: false,
          onVisual: (evt) => window.visuals.push(evt),
        },
      );
    });

    await page.mouse.move(631, 180);
    await waitFrames();
    assert.equal(await page.evaluate(() => document.documentElement.dataset.warudoCursor), undefined,
      "enableCursor: false must never set data-warudo-cursor on hover");

    await page.mouse.click(565, 385);
    assert.equal(await page.evaluate(() => document.documentElement.dataset.warudoCursor), undefined);
    assert.deepEqual(await page.evaluate(() => window.visuals.splice(0)), [
      { phase: "tap", zone: "cheek", clientX: 565, clientY: 385 },
    ]);

    await page.mouse.move(540, 210);
    await page.mouse.down();
    assert.equal(await page.evaluate(() => document.documentElement.dataset.warudoPressing), "1",
      "enableCursor: false must still guard against text selection via data-warudo-pressing");
    await page.mouse.move(556, 210);
    assert.equal(await page.evaluate(() => document.documentElement.dataset.warudoCursor), undefined,
      "enableCursor: false must never set data-warudo-cursor='holding'");
    await page.waitForTimeout(30);
    await page.mouse.move(580, 210);
    await page.waitForTimeout(30);
    await page.mouse.up();
    assert.equal(await page.evaluate(() => document.documentElement.dataset.warudoPressing), undefined);
    const charHoldVisuals = await page.evaluate(() => window.visuals.splice(0));
    assert.equal(charHoldVisuals[0].phase, "start");
    assert.ok(charHoldVisuals.some((v) => v.phase === "move" && v.clientX === 580 && v.clientY === 210));
    assert.deepEqual(charHoldVisuals.at(-1), { phase: "end", zone: "head", clientX: 580, clientY: 210 });

    await page.evaluate(() => window.unbind());
  } finally {
    await browser.close();
  }
});

test("Warudo touch SFX Web Audio synthesis, locked localStorage fallback, and synchronized dual toggles", async () => {
  const { build } = frontendRequire("esbuild");
  const entry = `
    export { h, render } from "preact";
    export * as TouchSfx from "./src/avatar/warudoTouchSfx.ts";
    export { AvatarGearPopover } from "./src/components/AvatarGearPopover.tsx";
    export { AvatarTab } from "./src/components/settings/AvatarTab.tsx";
  `;
  const bundled = await build({
    stdin: {
      contents: entry,
      resolveDir: fileURLToPath(new URL("frontend/", root)),
      loader: "tsx",
    },
    bundle: true,
    write: false,
    format: "iife",
    globalName: "TouchSfxBundle",
    jsx: "automatic",
    jsxImportSource: "preact",
  });

  const browser = await chromium.launch({ channel: "chrome", headless: true });
  try {
    const page = await browser.newPage({ viewport: { width: 1280, height: 800 } });
    await page.route("http://127.0.0.1/sfx-test", (route) => route.fulfill({
      status: 200,
      contentType: "text/html",
      body: `<!doctype html><html><body>
        <div id="popover-mount"></div>
        <div id="tab-mount"></div>
        <div id="mmd-popover-mount"></div>
        <div id="popover-2d-mount"></div>
        <div id="mmd-tab-mount"></div>
      </body></html>`,
    }));

    // 1. Locked-down localStorage (getItem and setItem throw) + missing AudioContext: defaults to true, toggles in memory, never throws.
    await page.goto("http://127.0.0.1/sfx-test");
    await page.evaluate(() => {
      Object.defineProperty(window, "localStorage", {
        configurable: true,
        value: {
          getItem() { throw new DOMException("blocked", "SecurityError"); },
          setItem() { throw new DOMException("blocked", "SecurityError"); },
        },
      });
      Object.defineProperty(window, "AudioContext", { configurable: true, writable: true, value: undefined });
      Object.defineProperty(window, "webkitAudioContext", { configurable: true, writable: true, value: undefined });
    });
    await page.addScriptTag({ content: bundled.outputFiles[0].text });
    const lockedResult = await page.evaluate(() => {
      const { TouchSfx } = window.TouchSfxBundle;
      const initial = TouchSfx.warudoTouchSfxEnabled.value;
      const noAudioOk = TouchSfx.playWarudoTouchSfx("head", "pet");
      TouchSfx.setWarudoTouchSfxEnabled(false);
      const afterOff = TouchSfx.warudoTouchSfxEnabled.value;
      TouchSfx.setWarudoTouchSfxEnabled(true);
      const afterOn = TouchSfx.warudoTouchSfxEnabled.value;
      return {
        key: TouchSfx.WARUDO_TOUCH_SFX_KEY,
        initial,
        noAudioOk,
        afterOff,
        afterOn,
      };
    });
    assert.equal(lockedResult.key, "yousatavern.warudo_touch_sfx");
    assert.equal(lockedResult.initial, true, "Throwing localStorage.getItem must default warudoTouchSfxEnabled to true");
    assert.equal(lockedResult.noAudioOk, false, "Missing AudioContext must safely return false without throwing");
    assert.equal(lockedResult.afterOff, false, "setWarudoTouchSfxEnabled(false) must still toggle signal in memory");
    assert.equal(lockedResult.afterOn, true, "setWarudoTouchSfxEnabled(true) must still toggle signal in memory");

    // 2. Real localStorage + synchronized AvatarGearPopover / AvatarTab dual toggles + MockAudioContext checks.
    await page.goto("http://127.0.0.1/sfx-test");
    await page.evaluate(() => {
      window.localStorage.clear();
      window.audioContexts = [];
      class MockAudioParam {
        constructor(initial = 0) {
          this.value = initial;
          this.events = [];
        }
        setValueAtTime(value, time) {
          this.value = value;
          this.events.push({ op: "set", value, time });
        }
        linearRampToValueAtTime(value, time) {
          this.value = value;
          this.events.push({ op: "linear", value, time });
        }
        exponentialRampToValueAtTime(value, time) {
          this.value = value;
          this.events.push({ op: "exp", value, time });
        }
      }
      class MockAudioContext {
        constructor() {
          this.state = "suspended";
          this.currentTime = 1.0;
          this.destination = { kind: "destination" };
          this.oscillators = [];
          this.gains = [];
          this.resumeCalls = 0;
          window.audioContexts.push(this);
        }
        resume() {
          this.resumeCalls++;
          this.state = "running";
          return Promise.resolve();
        }
        createOscillator() {
          const osc = {
            type: "sine",
            frequency: new MockAudioParam(440),
            startedAt: null,
            stoppedAt: null,
            connections: [],
            connect(node) { this.connections.push(node); return node; },
            disconnect() {},
            start(t = 0) { this.startedAt = t; },
            stop(t = 0) { this.stoppedAt = t; },
          };
          this.oscillators.push(osc);
          return osc;
        }
        createGain() {
          const g = {
            gain: new MockAudioParam(1),
            connections: [],
            connect(node) { this.connections.push(node); return node; },
            disconnect() {},
          };
          this.gains.push(g);
          return g;
        }
      }
      window.AudioContext = MockAudioContext;
      delete window.webkitAudioContext;
    });
    await page.addScriptTag({ content: bundled.outputFiles[0].text });

    await page.evaluate(() => {
      const { h, render, AvatarGearPopover, AvatarTab } = window.TouchSfxBundle;
      window.popoverCloseCount = 0;
      const baseManifests = [
        { id: "demo_unity_avatar", adapter_id: "unity_stage", name: "样例舞台服", version: "1", model_url: "", builtin: true, available: true, vram_budget_mb: 0 },
        { id: "demo_live_avatar", adapter_id: "live2d_web", name: "样例立绘", version: "1", model_url: "", builtin: true, available: true, vram_budget_mb: 256, motions: [] },
      ];
      const baseThemes = {
        version: 1,
        shared: { avatar_url: "", chibi_url: "/chibi.png", cutout_url: "/cutout.png", portrait_default: "" },
        packs: [],
      };
      const baseConfig = {
        version: 1,
        active_provider_id: "p",
        active_model_id: "m",
        summarizer_provider_id: "p",
        summarizer_model_id: "m",
        active_preset_id: "pre",
        active_character_id: "ch",
        active_theme_id: "th",
        theme_settings: {
          appearance: "light",
          accent_color_id: "apple_blue",
          bg_mode: "studio",
          bg_image_url: "",
          bg_fit: "cover",
          bg_opacity: 0.9,
          bg_blur_px: 0,
          bg_focal: "50% 45%",
          chat_max_width_px: 880,
          bubble_radius_px: 18,
          font_size_px: 15,
          show_corner_mascot: true,
          corner_mascot_type: "chibi",
          corner_mascot_size: 112,
          corner_mascot_side: "right",
          auto_collapse_thought: true,
          scrim_opacity: 0.88,
          avatar_adapter_id: "unity_stage",
          avatar_manifest_id: "demo_unity_avatar",
        },
      };
      const noop = () => {};
      const status = { loading: false, loadedName: "样例舞台服", fps: 60, motionName: null, error: "" };

      render(h(AvatarGearPopover, {
        is3d: true,
        isUnityStage: true,
        cameraPreset: "stream_bust",
        selectedManifest: baseManifests[0],
        stageManifests: [baseManifests[0]],
        motions: [],
        status,
        themes: baseThemes,
        studioCutoutUrl: "/cutout.png",
        onSelectCameraPreset: noop,
        onSwitchModel: noop,
        onPlayMotion: noop,
        onStopMotion: noop,
        onResetPose: noop,
        onTriggerCue: noop,
        onPatchTheme: noop,
        onThemesUpdated: noop,
        onOpenAvatarSettings: noop,
        onClose: () => { window.popoverCloseCount++; },
      }), document.getElementById("popover-mount"));

      render(h(AvatarTab, {
        config: baseConfig,
        themes: baseThemes,
        avatars: [],
        avatarManifests: baseManifests,
        stageStatus: status,
        updateCfg: async () => {},
        flashStatus: noop,
        onThemesUpdated: noop,
        onPlayMotion: noop,
        onStopMotion: noop,
        onResetPose: noop,
        onTriggerCue: noop,
      }), document.getElementById("tab-mount"));

      // Reserved adapter and portrait-only controls must NOT render the toggle.
      render(h(AvatarGearPopover, {
        is3d: true,
        isUnityStage: false,
        cameraPreset: "stream_bust",
        selectedManifest: baseManifests[1],
        stageManifests: [baseManifests[1]],
        motions: [],
        status,
        themes: baseThemes,
        studioCutoutUrl: "/cutout.png",
        onSelectCameraPreset: noop,
        onSwitchModel: noop,
        onPlayMotion: noop,
        onStopMotion: noop,
        onResetPose: noop,
        onTriggerCue: noop,
        onPatchTheme: noop,
        onThemesUpdated: noop,
        onOpenAvatarSettings: noop,
        onClose: noop,
      }), document.getElementById("mmd-popover-mount"));

      render(h(AvatarGearPopover, {
        is3d: false,
        isUnityStage: false,
        cameraPreset: "stream_bust",
        selectedManifest: null,
        stageManifests: [],
        motions: [],
        status,
        themes: baseThemes,
        studioCutoutUrl: "/cutout.png",
        onSelectCameraPreset: noop,
        onSwitchModel: noop,
        onPlayMotion: noop,
        onStopMotion: noop,
        onResetPose: noop,
        onTriggerCue: noop,
        onPatchTheme: noop,
        onThemesUpdated: noop,
        onOpenAvatarSettings: noop,
        onClose: noop,
      }), document.getElementById("popover-2d-mount"));

      render(h(AvatarTab, {
        config: { ...baseConfig, theme_settings: { ...baseConfig.theme_settings, avatar_adapter_id: "live2d_web", avatar_manifest_id: "demo_live_avatar" } },
        themes: baseThemes,
        avatars: [],
        avatarManifests: baseManifests,
        stageStatus: status,
        updateCfg: async () => {},
        flashStatus: noop,
        onThemesUpdated: noop,
        onPlayMotion: noop,
        onStopMotion: noop,
        onResetPose: noop,
        onTriggerCue: noop,
      }), document.getElementById("mmd-tab-mount"));
    });

    const popToggle = page.locator("#popover-mount").getByRole("checkbox", { name: "互动轻音效" });
    const tabToggle = page.locator("#tab-mount").getByRole("checkbox", { name: "互动轻音效" });

    assert.equal(await popToggle.isChecked(), true, "Popover SFX toggle must default to checked");
    assert.equal(await tabToggle.isChecked(), true, "AvatarTab SFX toggle must default to checked");
    assert.equal(await page.locator("#mmd-popover-mount").getByRole("checkbox", { name: "互动轻音效" }).count(), 0);
    assert.equal(await page.locator("#popover-2d-mount").getByRole("checkbox", { name: "互动轻音效" }).count(), 0);
    assert.equal(await page.locator("#mmd-tab-mount").getByRole("checkbox", { name: "互动轻音效" }).count(), 0);

    // Keep AvatarTab Warudo copy intact and keep AvatarTab free of text inputs.
    const tabCheck = await page.evaluate(() => {
      const tab = document.getElementById("tab-mount");
      const text = tab.textContent || "";
      const links = Array.from(tab.querySelectorAll("a")).map((a) => ({
        text: a.textContent?.trim(),
        href: a.getAttribute("href"),
      }));
      const nonCheckboxInputs = tab.querySelectorAll('input:not([type="checkbox"])').length;
      return { text, links, nonCheckboxInputs };
    });
    assert.ok(tabCheck.text.includes("Unity"));
    assert.deepEqual(tabCheck.links, [{ text: "只看透明角色", href: "?stage=character" }]);

    // Toggle OFF inside AvatarGearPopover -> localStorage="false", AvatarTab updates synchronously, popover stays open.
    await popToggle.click();
    assert.equal(await popToggle.isChecked(), false);
    assert.equal(await tabToggle.isChecked(), false, "Toggling popover must immediately uncheck AvatarTab toggle");
    assert.equal(await page.evaluate(() => window.popoverCloseCount), 0, "Toggling popover SFX must NOT close popover");
    assert.equal(await page.evaluate(() => window.localStorage.getItem("yousatavern.warudo_touch_sfx")), "false");

    // Disabled SFX must return false and create zero oscillators.
    const disabledAudio = await page.evaluate(() => {
      const { TouchSfx } = window.TouchSfxBundle;
      const beforeCtx = window.audioContexts.length;
      const beforeOsc = window.audioContexts.reduce((acc, c) => acc + c.oscillators.length, 0);
      const r1 = TouchSfx.playWarudoTouchSfx("head", "pet");
      const r2 = TouchSfx.playWarudoTouchSfx("head", "miffed");
      const afterOsc = window.audioContexts.reduce((acc, c) => acc + c.oscillators.length, 0);
      return { r1, r2, beforeCtx, afterCtx: window.audioContexts.length, deltaOsc: afterOsc - beforeOsc };
    });
    assert.equal(disabledAudio.r1, false);
    assert.equal(disabledAudio.r2, false);
    assert.equal(disabledAudio.deltaOsc, 0, "Disabled SFX must create zero oscillators");

    // Toggle ON inside AvatarTab -> localStorage="true", AvatarGearPopover updates synchronously.
    await tabToggle.click();
    assert.equal(await tabToggle.isChecked(), true);
    assert.equal(await popToggle.isChecked(), true, "Toggling AvatarTab must immediately check AvatarGearPopover toggle");
    assert.equal(await page.evaluate(() => window.localStorage.getItem("yousatavern.warudo_touch_sfx")), "true");

    // Enabled SFX synthesis across head, cheek, shoulder, collar, and double nudge miffed.
    const audioChecks = await page.evaluate(() => {
      const { TouchSfx } = window.TouchSfxBundle;
      const zones = ["head", "cheek", "shoulder", "collar"];
      const perZone = {};
      for (const z of zones) {
        const prevOsc = window.audioContexts[0]?.oscillators.length ?? 0;
        const prevGain = window.audioContexts[0]?.gains.length ?? 0;
        const ok = TouchSfx.playWarudoTouchSfx(z, "pet");
        const ctx = window.audioContexts[0];
        const oscs = ctx.oscillators.slice(prevOsc);
        const gains = ctx.gains.slice(prevGain);
        const peakGain = Math.max(...gains.flatMap((g) => g.gain.events.map((e) => e.value)));
        const baseFreq = oscs[0]?.frequency.events.find((e) => e.op === "set")?.value ?? null;
        const freqValues = oscs[0]?.frequency.events.map((e) => e.value) ?? [];
        perZone[z] = {
          ok,
          oscCount: oscs.length,
          peakGain,
          baseFreq,
          freqValues,
          startedAt: oscs[0]?.startedAt,
          stoppedAt: oscs[0]?.stoppedAt,
        };
      }
      const prevOscMiff = window.audioContexts[0].oscillators.length;
      const prevGainMiff = window.audioContexts[0].gains.length;
      const miffOk = TouchSfx.playWarudoTouchSfx("head", "miffed");
      const miffOscs = window.audioContexts[0].oscillators.slice(prevOscMiff);
      const miffGains = window.audioContexts[0].gains.slice(prevGainMiff);
      const miffPeakGain = Math.max(...miffGains.flatMap((g) => g.gain.events.map((e) => e.value)));
      return {
        ctxCount: window.audioContexts.length,
        resumeCalls: window.audioContexts[0].resumeCalls,
        perZone,
        miffed: {
          ok: miffOk,
          oscCount: miffOscs.length,
          peakGain: miffPeakGain,
          starts: miffOscs.map((o) => o.startedAt),
          stops: miffOscs.map((o) => o.stoppedAt),
          baseFreqs: miffOscs.map((o) => o.frequency.events.find((e) => e.op === "set")?.value ?? null),
        },
      };
    });

    assert.equal(audioChecks.ctxCount, 1, "Must lazily create a single AudioContext");
    assert.ok(audioChecks.resumeCalls >= 1, "Must call resume() when suspended");
    const expectedRanges = {
      head: [340 * 0.94, 340 * 1.06],
      cheek: [420 * 0.94, 420 * 1.06],
      shoulder: [640 * 0.94, 640 * 1.06],
      collar: [480 * 0.94, 480 * 1.06],
    };
    const seenFreqs = new Set();
    for (const [z, [lo, hi]] of Object.entries(expectedRanges)) {
      const info = audioChecks.perZone[z];
      assert.equal(info.ok, true, `${z} playWarudoTouchSfx must return true`);
      assert.ok(info.oscCount >= 1, `${z} must schedule oscillator`);
      assert.ok(info.peakGain > 0.02 && info.peakGain <= 0.085, `${z} peakGain ${info.peakGain} must stay <= 0.085`);
      assert.ok(info.baseFreq >= lo && info.baseFreq <= hi, `${z} baseFreq ${info.baseFreq} must be within ±5% range [${lo}, ${hi}]`);
      assert.ok(info.stoppedAt > info.startedAt, `${z} oscillator stop must be after start`);
      seenFreqs.add(Math.round(info.baseFreq));
    }
    assert.equal(seenFreqs.size, 4, "Each touch zone must have a distinct base frequency");
    assert.ok(
      audioChecks.perZone.cheek.freqValues.length >= 3 && audioChecks.perZone.cheek.freqValues[1] > audioChecks.perZone.cheek.freqValues[0],
      "Cheek cue must bounce upward before easing",
    );

    assert.equal(audioChecks.miffed.ok, true);
    assert.equal(audioChecks.miffed.oscCount, 2, "Miffed cue must schedule a double nudge (2 oscillators)");
    assert.ok(audioChecks.miffed.peakGain > 0.02 && audioChecks.miffed.peakGain <= 0.085);
    assert.ok(audioChecks.miffed.baseFreqs[0] >= 290 * 0.94 && audioChecks.miffed.baseFreqs[0] <= 290 * 1.06);
    const nudgeGap = audioChecks.miffed.starts[1] - audioChecks.miffed.starts[0];
    assert.ok(nudgeGap >= 0.055 && nudgeGap <= 0.095, `Miffed double nudge gap ${nudgeGap}s must be ~70ms`);

    // 3. Persisted "false" / "0" in localStorage initializes warudoTouchSfxEnabled to false on load.
    for (const storedVal of ["false", "0"]) {
      await page.goto("http://127.0.0.1/sfx-test");
      await page.evaluate((v) => window.localStorage.setItem("yousatavern.warudo_touch_sfx", v), storedVal);
      await page.addScriptTag({ content: bundled.outputFiles[0].text });
      assert.equal(
        await page.evaluate(() => window.TouchSfxBundle.TouchSfx.warudoTouchSfxEnabled.value),
        false,
        `Persisted localStorage '${storedVal}' must initialize warudoTouchSfxEnabled to false`,
      );
    }
  } finally {
    await browser.close();
  }
});

test("Warudo touch feedback overlay, reaction acks, speaking suppression, narrow clamping, reduced-motion, and avatar purity", async () => {
  const { build } = frontendRequire("esbuild");
  const [tokensCss, baseCss, chatCss, composerCss, widgetsCss] = await Promise.all([
    readFile(new URL("frontend/src/styles/tokens.css", root), "utf8"),
    readFile(new URL("frontend/src/styles/base.css", root), "utf8"),
    readFile(new URL("frontend/src/styles/chat.css", root), "utf8"),
    readFile(new URL("frontend/src/styles/composer.css", root), "utf8"),
    readFile(new URL("frontend/src/styles/widgets.css", root), "utf8"),
  ]);
  const entry = `
    export { UnityStageAdapter } from "./src/avatar/UnityStageAdapter.ts";
    export * as TouchSfx from "./src/avatar/warudoTouchSfx.ts";
  `;
  const bundled = await build({
    stdin: {
      contents: entry,
      resolveDir: fileURLToPath(new URL("frontend/", root)),
      loader: "tsx",
    },
    bundle: true,
    write: false,
    format: "iife",
    globalName: "StageFeedbackBundle",
  });

  const browser = await chromium.launch({ channel: "chrome", headless: true });
  try {
    const page = await browser.newPage({ viewport: { width: 1280, height: 800 } });
    await page.route("http://127.0.0.1/feedback-test", (route) => route.fulfill({
      status: 200,
      contentType: "text/html",
      body: `<!doctype html><html><head><style>
        ${tokensCss}
        ${baseCss}
        ${chatCss}
        ${composerCss}
        ${widgetsCss}
        .top-bar { position: fixed; top: 0; left: 0; right: 0; height: 54px; }
        .studio-cutout-layer .warudo-stage-canvas {
          left: 50%; bottom: auto; top: 0; transform: translateX(-50%);
          width: 1280px; height: 720px; object-fit: contain; display: block;
        }
        .character-output .warudo-stage-canvas {
          width: 1280px; height: 720px; object-fit: contain; display: block;
        }
      </style></head><body>
        <div class="app-shell" data-stage-mode="3d">
          <div class="studio-cutout-layer" id="stage-chat"></div>
          <header class="top-bar">Top</header>
          <main class="chat-stage-full">
            <div class="chat-scroll"><div class="chat-track"></div></div>
            <div class="composer-dock-floating"></div>
          </main>
          <div class="avatar-quick-dock"></div>
        </div>
        <div class="character-output" id="stage-avatar" style="display:none"></div>
        <div id="stage-chat-fallback" style="display:none"></div>
      </body></html>`,
    }));

    await page.goto("http://127.0.0.1/feedback-test");
    await page.addScriptTag({ content: `window.encodeFixture = ${encodeFixture.toString()}` });
    await page.evaluate(async () => {
      const c = document.createElement("canvas");
      c.width = 1280;
      c.height = 720;
      const ctx = c.getContext("2d");
      ctx.fillStyle = "#000000";
      ctx.fillRect(465, 150, 330, 330);
      ctx.fillRect(410, 490, 520, 230);
      window.frameBytes = window.encodeFixture(c);

      window.sockets = [];
      class MockWebSocket {
        static CONNECTING = 0;
        static OPEN = 1;
        static CLOSING = 2;
        static CLOSED = 3;
        constructor(url) {
          this.url = String(url);
          this.readyState = 1;
          this.sent = [];
          this.pauseFrames = false;
          window.sockets.push(this);
          queueMicrotask(() => this.onopen?.());
        }
        send(payload) {
          this.sent.push(payload);
          if (this.url.endsWith("/stream") && payload === "frame" && !this.pauseFrames) {
            setTimeout(() => {
              if (!this.pauseFrames && this.readyState === 1) this.onmessage?.({ data: window.frameBytes });
            }, 16);
          }
        }
        close() {
          this.readyState = 3;
        }
      }
      window.WebSocket = MockWebSocket;

      window.audioContexts = [];
      class MockAudioParam {
        constructor(initial = 0) { this.value = initial; this.events = []; }
        setValueAtTime(value, time) { this.value = value; this.events.push({ op: "set", value, time }); }
        linearRampToValueAtTime(value, time) { this.value = value; this.events.push({ op: "linear", value, time }); }
        exponentialRampToValueAtTime(value, time) { this.value = value; this.events.push({ op: "exp", value, time }); }
      }
      class MockAudioContext {
        constructor() {
          this.state = "running";
          this.currentTime = 1.0;
          this.destination = {};
          this.oscillators = [];
          window.audioContexts.push(this);
        }
        resume() { return Promise.resolve(); }
        createOscillator() {
          const osc = {
            type: "sine",
            frequency: new MockAudioParam(440),
            connect(n) { return n; },
            disconnect() {},
            start() {},
            stop() {},
          };
          this.oscillators.push(osc);
          return osc;
        }
        createGain() {
          return { gain: new MockAudioParam(1), connect(n) { return n; }, disconnect() {} };
        }
      }
      window.AudioContext = MockAudioContext;
      delete window.webkitAudioContext;
      window.localStorage.setItem("yousatavern.warudo_touch_sfx", "true");
    });

    await page.addScriptTag({ content: bundled.outputFiles[0].text });

    // 1. Mount avatarStage FIRST in isolation: must create ZERO .warudo-touch-overlay.
    await page.evaluate(() => {
      const { UnityStageAdapter } = window.StageFeedbackBundle;
      document.getElementById("stage-avatar").style.display = "block";
      document.querySelector(".app-shell").style.display = "none";
      window.avatarStatuses = [];
      window.avatarStage = new UnityStageAdapter("avatar");
      window.avatarStage.mount(document.getElementById("stage-avatar"), {
        portraitUrl: "",
        onStatusChange: (s) => window.avatarStatuses.push(s),
      });
    });
    await page.waitForTimeout(60);
    assert.equal(await page.locator(".warudo-touch-overlay").count(), 0, "avatarStage must NEVER create .warudo-touch-overlay");

    // Hover & click & reaction ack on avatarStage: zero cursor attr, zero overlay/ripple/bubble/SFX, canvas stays intact.
    await page.mouse.move(631, 180);
    await page.waitForTimeout(40);
    assert.equal(await page.evaluate(() => document.documentElement.dataset.warudoCursor), undefined);
    await page.mouse.click(631, 180);
    await page.evaluate(() => {
      const sock = window.sockets[0];
      sock.onmessage?.({
        data: JSON.stringify({ type: "reaction", accepted: true, kind: "pet", zone: "head", phase: "tap" }),
      });
    });
    const avatarCheck = await page.evaluate(() => {
      const canvas = document.querySelector("#stage-avatar canvas");
      const alpha = canvas.getContext("2d").getImageData(631, 180, 1, 1).data[3];
      const oscCount = window.audioContexts.reduce((n, c) => n + c.oscillators.length, 0);
      const lastStatus = window.avatarStatuses.at(-1);
      return {
        alpha,
        oscCount,
        lastError: lastStatus?.error ?? "",
        overlays: document.querySelectorAll(".warudo-touch-overlay").length,
        ripples: document.querySelectorAll(".warudo-touch-ripple").length,
        bubbles: document.querySelectorAll(".warudo-mood-bubble").length,
      };
    });
    assert.equal(avatarCheck.alpha, 255, "avatarStage reaction ack must NOT clear canvas");
    assert.equal(avatarCheck.lastError, "", "avatarStage reaction ack must NOT trigger error status");
    assert.equal(avatarCheck.overlays, 0);
    assert.equal(avatarCheck.ripples, 0);
    assert.equal(avatarCheck.bubbles, 0);
    assert.equal(avatarCheck.oscCount, 0, "avatarStage must emit zero SFX");

    await page.evaluate(() => {
      window.avatarStage.dispose();
      document.getElementById("stage-avatar").style.display = "none";
      document.querySelector(".app-shell").style.display = "";
    });

    // 2. Mount chatStage: mounts single .warudo-touch-overlay directly inside .app-shell (NOT body >) so z-index: 4 stays within .app-shell stacking context.
    await page.evaluate(() => {
      const { UnityStageAdapter } = window.StageFeedbackBundle;
      window.chatStatuses = [];
      window.chatStage = new UnityStageAdapter("chat");
      window.chatStage.mount(document.getElementById("stage-chat"), {
        portraitUrl: "",
        onStatusChange: (s) => window.chatStatuses.push(s),
      });
    });
    await page.waitForTimeout(60);

    const overlayStyle = await page.evaluate(() => {
      const el = document.querySelector(".app-shell > .warudo-touch-overlay");
      const bodyDirect = document.querySelector("body > .warudo-touch-overlay");
      if (!el) return { missingInAppShell: true, bodyDirectPresent: Boolean(bodyDirect) };
      const cs = getComputedStyle(el);
      return {
        missingInAppShell: false,
        bodyDirectPresent: Boolean(bodyDirect),
        ariaHidden: el.getAttribute("aria-hidden"),
        position: cs.position,
        pointerEvents: cs.pointerEvents,
        zIndex: cs.zIndex,
        overflow: cs.overflow,
      };
    });
    assert.deepEqual(overlayStyle, {
      missingInAppShell: false,
      bodyDirectPresent: false,
      ariaHidden: "true",
      position: "fixed",
      pointerEvents: "none",
      zIndex: "4",
      overflow: "hidden",
    });

    const stacking = await page.evaluate(() => {
      const appShell = document.querySelector(".app-shell");
      const cutout = document.querySelector(".studio-cutout-layer");
      const overlay = document.querySelector(".app-shell > .warudo-touch-overlay");
      const composer = document.querySelector(".composer-dock-floating");
      const quickDock = document.querySelector(".avatar-quick-dock");
      const topBar = document.querySelector(".top-bar");
      const z = (el) => (el ? Number(getComputedStyle(el).zIndex) : NaN);
      return {
        isolation: appShell ? getComputedStyle(appShell).isolation : "",
        sameShell: Boolean(
          appShell &&
          cutout?.closest(".app-shell") === appShell &&
          overlay?.parentElement === appShell &&
          composer?.closest(".app-shell") === appShell &&
          quickDock?.closest(".app-shell") === appShell &&
          topBar?.closest(".app-shell") === appShell,
        ),
        cutoutZ: z(cutout),
        overlayZ: z(overlay),
        composerZ: z(composer),
        quickDockZ: z(quickDock),
        topBarZ: z(topBar),
      };
    });
    assert.equal(stacking.isolation, "isolate", ".app-shell must isolate its stacking context");
    assert.equal(stacking.sameShell, true, ".warudo-touch-overlay and floating chrome must share the .app-shell stacking context");
    assert.deepEqual(
      {
        cutoutZ: stacking.cutoutZ,
        overlayZ: stacking.overlayZ,
        composerZ: stacking.composerZ,
        quickDockZ: stacking.quickDockZ,
        topBarZ: stacking.topBarZ,
      },
      { cutoutZ: -1, overlayZ: 4, composerZ: 12, quickDockZ: 18, topBarZ: 20 },
    );
    assert.ok(
      stacking.cutoutZ < stacking.overlayZ &&
      stacking.overlayZ < stacking.composerZ &&
      stacking.composerZ < stacking.quickDockZ &&
      stacking.quickDockZ < stacking.topBarZ,
      `Expected -1 < 4 < 12 < 18 < 20 inside .app-shell, got ${JSON.stringify(stacking)}`,
    );

    const getOscCount = () => page.evaluate(() => window.audioContexts.reduce((n, c) => n + c.oscillators.length, 0));
    const emitReaction = (ack) => page.evaluate((payload) => {
      const sock = window.sockets.filter(s => s.url.endsWith("/ws")).at(-1);
      sock.onmessage?.({ data: JSON.stringify(payload) });
    }, ack);

    // 3. Cooldown rejection (accepted: false) produces zero bubble and zero SFX.
    const oscBeforeRejected = await getOscCount();
    await emitReaction({ type: "reaction", accepted: false, kind: "", zone: "head", phase: "tap" });
    assert.equal(await page.locator(".warudo-mood-bubble").count(), 0);
    assert.equal(await getOscCount(), oscBeforeRejected);

    // 4. Tap head + accepted reaction ack: spawns non-subdued ripple, shows 1 clamped mood bubble, plays 1 SFX, preserves canvas.
    const oscBeforeTap = await getOscCount();
    await page.mouse.click(631, 180);
    assert.equal(await page.locator(".warudo-touch-ripple:not(.is-subdued)").count(), 1, "Click must immediately spawn non-subdued ripple");
    await emitReaction({ type: "reaction", accepted: true, kind: "pet", zone: "head", phase: "tap" });
    assert.equal(await getOscCount(), oscBeforeTap + 1, "Accepted head tap must play SFX once");

    const tapBubble = await page.evaluate(() => {
      const nodes = document.querySelectorAll(".warudo-mood-bubble");
      const b = nodes[0];
      const box = b?.getBoundingClientRect();
      const canvas = document.querySelector("#stage-chat canvas");
      const alpha = canvas.getContext("2d").getImageData(631, 180, 1, 1).data[3];
      return {
        count: nodes.length,
        text: b?.textContent ?? "",
        opacity: b ? Number(getComputedStyle(b).opacity) : 0,
        box: box ? { left: box.left, top: box.top, right: box.right, bottom: box.bottom } : null,
        alpha,
        lastError: window.chatStatuses.at(-1)?.error ?? "",
      };
    });
    assert.equal(tapBubble.alpha, 255, "Reaction WS frame must NOT clear canvas");
    assert.equal(tapBubble.lastError, "");
    assert.equal(tapBubble.count, 1);
    assert.ok(["♪", "嗯~", "嘿嘿"].includes(tapBubble.text), `Unexpected head cue: ${tapBubble.text}`);
    assert.ok(tapBubble.opacity > 0.5);
    assert.ok(tapBubble.box && tapBubble.box.top >= 64 && tapBubble.box.left >= 12);

    // Rapid clicks across zones refresh single bubble in-place (max 1 node) and never repeat same cue consecutively.
    const zonePools = {
      head: ["♪", "嗯~", "嘿嘿"],
      cheek: ["唔…", "诶？", "呀"],
      shoulder: ["嗯？", "咦？", "唔？"],
      collar: ["唔", "嗯…"],
    };
    let prevText = tapBubble.text;
    for (let i = 0; i < 6; i++) {
      await emitReaction({ type: "reaction", accepted: true, kind: "pet", zone: "head", phase: "tap" });
      const info = await page.evaluate(() => ({
        count: document.querySelectorAll(".warudo-mood-bubble").length,
        text: document.querySelector(".warudo-mood-bubble")?.textContent ?? "",
      }));
      assert.equal(info.count, 1, "Rapid clicks must never stack > 1 mood bubble");
      assert.ok(zonePools.head.includes(info.text));
      assert.notEqual(info.text, prevText, "Consecutive head cues must not repeat identically");
      prevText = info.text;
    }
    for (const [z, pool] of Object.entries(zonePools)) {
      await emitReaction({ type: "reaction", accepted: true, kind: "pet", zone: z, phase: "tap" });
      const txt = await page.locator(".warudo-mood-bubble").textContent();
      assert.ok(pool.includes(txt), `Zone ${z} cue '${txt}' must belong to pool`);
    }

    // Wait for tap TTL (1350ms + fade) -> bubble clears cleanly.
    await page.waitForTimeout(1700);
    assert.equal(await page.locator(".warudo-mood-bubble").count(), 0, "Tap bubble must auto-hide after ~1.35s");

    // 5. Hold head >= 1050ms upgrades bubble without duplicate SFX, then mid-hold miffed switches text & plays miffed SFX once, then end TTL (850ms).
    const oscBeforeHold = await getOscCount();
    await page.mouse.move(540, 210);
    await page.mouse.down();
    await page.mouse.move(556, 210); // immediate head hold
    assert.equal(await page.locator(".warudo-hold-halo.is-active").count(), 1, "Head hold must activate .warudo-hold-halo");
    await emitReaction({ type: "reaction", accepted: true, kind: "pet", zone: "head", phase: "start" });
    assert.equal(await getOscCount(), oscBeforeHold + 1, "Hold start must play 1 SFX");
    const startCue = await page.locator(".warudo-mood-bubble").textContent();
    assert.ok(zonePools.head.includes(startCue));

    await page.mouse.move(590, 210);
    await page.waitForTimeout(1120);
    assert.equal(await getOscCount(), oscBeforeHold + 1, "Sustained >= 1s hold upgrade must NOT replay SFX");
    const sustainedCue = await page.locator(".warudo-mood-bubble").textContent();
    assert.equal(await page.locator(".warudo-mood-bubble").count(), 1);
    assert.ok(["嗯~", "♪~", "呼…"].includes(sustainedCue), `Expected sustained head cue, got '${sustainedCue}'`);
    assert.notEqual(sustainedCue, startCue, "Sustained cue must visibly upgrade without repeating start cue");

    // Mid-hold miffed ack immediately switches bubble to miffed cue and plays double-nudge miffed SFX once.
    await emitReaction({ type: "reaction", accepted: true, kind: "miffed", zone: "head", phase: "hold" });
    const miffedCue = await page.locator(".warudo-mood-bubble").textContent();
    assert.ok(["停~", "唔!", "好啦~"].includes(miffedCue), `Expected miffed cue, got '${miffedCue}'`);
    assert.equal(await getOscCount(), oscBeforeHold + 3, "Miffed transition must schedule 2-oscillator double nudge once");

    await page.mouse.up();
    await emitReaction({ type: "reaction", accepted: true, kind: "miffed", zone: "head", phase: "end" });
    assert.equal(await getOscCount(), oscBeforeHold + 3, "Hold end must NOT emit SFX");
    assert.equal(await page.locator(".warudo-hold-halo.is-active").count(), 0, "Hold end must deactivate halo");
    await page.waitForTimeout(350);
    assert.equal(await page.locator(".warudo-mood-bubble").count(), 1, "Hold-end bubble stays briefly before 850ms TTL");
    await page.waitForTimeout(850);
    assert.equal(await page.locator(".warudo-mood-bubble").count(), 0, "Hold-end bubble must hide after 850ms TTL");

    // 6. Speaking suppression & race protection (Review Focus #3).
    // First test speaking starting mid-hold immediately hides active halo and bubble.
    await page.mouse.move(540, 210);
    await page.mouse.down();
    await page.mouse.move(556, 210);
    await emitReaction({ type: "reaction", accepted: true, kind: "pet", zone: "head", phase: "start" });
    assert.equal(await page.locator(".warudo-hold-halo.is-active").count(), 1);
    assert.equal(await page.locator(".warudo-mood-bubble").count(), 1);

    await page.evaluate(() => window.chatStage.onPlaybackClock("/api/audio/a.wav", 0.2, 0.3));
    assert.equal(await page.locator(".warudo-hold-halo.is-active").count(), 0, "Speaking start must immediately hide hold halo");
    assert.equal(await page.locator(".warudo-mood-bubble").count(), 0, "Speaking start must immediately hide mood bubble");
    await page.mouse.up();

    // Clicking while speaking spawns .warudo-touch-ripple.is-subdued, keeps bubble at 0, emits 0 SFX, never clears canvas.
    const oscDuringSpeech = await getOscCount();
    const ripplesBeforeSpeechClick = await page.locator(".warudo-touch-ripple.is-subdued").count();
    await page.mouse.click(631, 180);
    assert.equal(
      await page.locator(".warudo-touch-ripple.is-subdued").count(),
      ripplesBeforeSpeechClick + 1,
      "Click during speaking must spawn .warudo-touch-ripple.is-subdued",
    );
    await emitReaction({ type: "reaction", accepted: true, kind: "pet", zone: "head", phase: "tap" });
    assert.equal(await page.locator(".warudo-mood-bubble").count(), 0, "Reaction ack during speaking must open 0 bubbles");
    assert.equal(await getOscCount(), oscDuringSpeech, "Reaction ack during speaking must emit 0 SFX");
    const canvasAlphaDuringSpeech = await page.evaluate(() =>
      document.querySelector("#stage-chat canvas").getContext("2d").getImageData(631, 180, 1, 1).data[3],
    );
    assert.equal(canvasAlphaDuringSpeech, 255, "Reaction ack during speaking must NOT clear canvas");
    await page.evaluate(() => window.chatStage.onPlaybackClock(null, 0, 0));

    // Race protection: tap sent before speech, onPlaybackClock starts BEFORE WS reaction ack arrives -> still 0 bubble & 0 SFX.
    const oscBeforeRace = await getOscCount();
    await page.mouse.click(631, 180);
    await page.evaluate(() => window.chatStage.onPlaybackClock("/api/audio/b.wav", 0.05, 0.25));
    await emitReaction({ type: "reaction", accepted: true, kind: "pet", zone: "head", phase: "tap" });
    assert.equal(await page.locator(".warudo-mood-bubble").count(), 0, "Delayed reaction ack after speech started must open 0 bubbles");
    assert.equal(await getOscCount(), oscBeforeRace, "Delayed reaction ack after speech started must emit 0 SFX");
    await page.evaluate(() => window.chatStage.onPlaybackClock(null, 0, 0));

    // 7. Narrow viewport (900x700) clamping (Review Focus #5): test both default and pushed-to-edge canvas.
    await page.setViewportSize({ width: 900, height: 700 });
    await page.evaluate(() => {
      const c = document.querySelector("#stage-chat canvas");
      c.style.left = "88%";
      c.style.top = "-40px";
      c.style.width = "1280px";
      c.style.height = "720px";
    });
    await emitReaction({ type: "reaction", accepted: true, kind: "pet", zone: "head", phase: "tap" });
    const narrowTopEdge = await page.evaluate(() => {
      const b = document.querySelector(".warudo-mood-bubble")?.getBoundingClientRect();
      return b ? { left: b.left, top: b.top, right: b.right, bottom: b.bottom } : null;
    });
    assert.ok(narrowTopEdge, "Bubble must exist at 900x700");
    assert.ok(narrowTopEdge.top >= 64 && narrowTopEdge.top <= 620, `Top ${narrowTopEdge.top} must clamp within [64..620]`);
    assert.ok(narrowTopEdge.left >= 12 && narrowTopEdge.left <= 824, `Left ${narrowTopEdge.left} must clamp within [12..824]`);
    assert.ok(narrowTopEdge.right <= 900 - 12 && narrowTopEdge.bottom <= 700 - 40);

    await page.evaluate(() => {
      const c = document.querySelector("#stage-chat canvas");
      c.style.left = "10%";
      c.style.top = "580px";
    });
    await emitReaction({ type: "reaction", accepted: true, kind: "pet", zone: "head", phase: "tap" });
    const narrowBottomEdge = await page.evaluate(() => {
      const b = document.querySelector(".warudo-mood-bubble")?.getBoundingClientRect();
      return b ? { left: b.left, top: b.top, right: b.right, bottom: b.bottom } : null;
    });
    assert.ok(narrowBottomEdge.top >= 64 && narrowBottomEdge.top <= 620, `Bottom-clamped top ${narrowBottomEdge.top} must stay in [64..620]`);
    assert.ok(narrowBottomEdge.left >= 12 && narrowBottomEdge.left <= 824);

    // 8. prefers-reduced-motion: reduce disables scale bounce transitions (opacity-only).
    await page.emulateMedia({ reducedMotion: "reduce" });
    await page.setViewportSize({ width: 1280, height: 800 });
    await page.evaluate(() => {
      const c = document.querySelector("#stage-chat canvas");
      c.style.left = "";
      c.style.top = "";
    });
    await page.mouse.click(631, 180);
    await emitReaction({ type: "reaction", accepted: true, kind: "pet", zone: "head", phase: "tap" });
    const reducedStyles = await page.evaluate(() => {
      const bubble = document.querySelector(".warudo-mood-bubble");
      const ripple = Array.from(document.querySelectorAll(".warudo-touch-ripple")).at(-1);
      return {
        bubbleTransitionProp: bubble ? getComputedStyle(bubble).transitionProperty : "",
        bubbleTransform: bubble ? getComputedStyle(bubble).transform : "",
        rippleAnim: ripple ? getComputedStyle(ripple).animationName : "",
      };
    });
    assert.equal(reducedStyles.bubbleTransitionProp, "opacity", "Reduced-motion bubble must transition opacity only");
    assert.equal(reducedStyles.bubbleTransform, "none", "Reduced-motion bubble must disable scale transform");
    assert.ok(reducedStyles.rippleAnim.includes("Fade"), `Reduced-motion ripple must use opacity-only fade animation, got '${reducedStyles.rippleAnim}'`);
    await page.emulateMedia({ reducedMotion: "no-preference" });

    // 9. Existing { error: ... } string WS handling stays intact even when a binary QOI Blob read is mid-flight.
    const errCheck = await page.evaluate(async () => {
      const sock = window.sockets.at(-1);
      let releaseDecode;
      let hooked = false;
      const blob = new Blob([window.frameBytes]);
      blob.arrayBuffer = () => {
        hooked = true;
        return new Promise(resolve => { releaseDecode = () => resolve(window.frameBytes); });
      };
      sock.pauseFrames = true;
      try {
        const pendingHandler = sock.onmessage?.({ data: blob });
        sock.onmessage?.({ data: JSON.stringify({ error: "Unity 舞台未开启" }) });
        const sentCountAtError = sock.sent.length;
        releaseDecode();
        await pendingHandler;
        await new Promise((r) => setTimeout(r, 20));
        const canvas = document.querySelector("#stage-chat canvas");
        return {
          hooked,
          alpha: canvas.getContext("2d").getImageData(631, 180, 1, 1).data[3],
          lastError: window.chatStatuses.at(-1)?.error ?? "",
          framesSentAfterError: sock.sent.slice(sentCountAtError).filter((m) => m === "frame").length,
        };
      } finally {
        sock.pauseFrames = false;
      }
    });
    assert.equal(errCheck.hooked, true, "Test must have intercepted an in-flight QOI Blob read");
    assert.equal(errCheck.alpha, 0, "Error WS frame must still clear canvas despite in-flight decode");
    assert.equal(errCheck.lastError, "Unity 舞台未开启");
    assert.equal(errCheck.framesSentAfterError, 0, "Stale in-flight decode must NOT send a premature frame request during error backoff");

    // 10. chatStage.dispose() cleanly removes .warudo-touch-overlay, data-warudo-cursor, and data-warudo-pressing even with closed socket.
    await page.evaluate(() => window.sockets.at(-1).send("frame"));
    await page.waitForTimeout(40);
    await page.mouse.move(540, 210);
    await page.mouse.down();
    await page.mouse.move(556, 210);
    await page.evaluate(() => {
      window.sockets.at(-1).readyState = 3; // CLOSED
      window.chatStage.dispose();
    });
    assert.equal(await page.locator(".warudo-touch-overlay").count(), 0, "dispose() must remove .warudo-touch-overlay");
    assert.deepEqual(
      await page.evaluate(() => ({
        cursor: document.documentElement.dataset.warudoCursor,
        pressing: document.documentElement.dataset.warudoPressing,
      })),
      { cursor: undefined, pressing: undefined },
      "dispose() must clear data-warudo-cursor and data-warudo-pressing",
    );

    // 11. Fallback: mounting chatStage outside .app-shell falls back to document.body and disposes cleanly.
    const fallbackResult = await page.evaluate(() => {
      const { UnityStageAdapter } = window.StageFeedbackBundle;
      const host = document.getElementById("stage-chat-fallback");
      host.style.display = "block";
      const fallbackStage = new UnityStageAdapter("chat");
      fallbackStage.mount(host, { portraitUrl: "", onStatusChange: () => {} });
      const bodyOverlay = document.querySelector("body > .warudo-touch-overlay");
      const shellOverlay = document.querySelector(".app-shell > .warudo-touch-overlay");
      const cs = bodyOverlay ? getComputedStyle(bodyOverlay) : null;
      const beforeDispose = {
        bodyDirectPresent: Boolean(bodyOverlay),
        appShellDirectPresent: Boolean(shellOverlay),
        zIndex: cs?.zIndex ?? null,
        position: cs?.position ?? null,
        pointerEvents: cs?.pointerEvents ?? null,
      };
      fallbackStage.dispose();
      const remainingAfterDispose = document.querySelectorAll(".warudo-touch-overlay").length;
      return { beforeDispose, remainingAfterDispose };
    });
    assert.deepEqual(fallbackResult, {
      beforeDispose: {
        bodyDirectPresent: true,
        appShellDirectPresent: false,
        zIndex: "4",
        position: "fixed",
        pointerEvents: "none",
      },
      remainingAfterDispose: 0,
    });
  } finally {
    await browser.close();
  }
});

test("chat-stage-full with .top-banner-warn keeps banner compact and never blocks Warudo head hover/tap across desktop and half-screen viewports", async () => {
  const { transform } = frontendRequire("esbuild");
  const [source, tokensCss, baseCss, chatCss, composerCss, widgetsCss] = await Promise.all([
    readFile(new URL("frontend/src/avatar/warudoPointer.ts", root), "utf8"),
    readFile(new URL("frontend/src/styles/tokens.css", root), "utf8"),
    readFile(new URL("frontend/src/styles/base.css", root), "utf8"),
    readFile(new URL("frontend/src/styles/chat.css", root), "utf8"),
    readFile(new URL("frontend/src/styles/composer.css", root), "utf8"),
    readFile(new URL("frontend/src/styles/widgets.css", root), "utf8"),
  ]);
  const script = await transform(source, { loader: "ts", format: "iife", globalName: "StagePointer" });
  const browser = await chromium.launch({ channel: "chrome", headless: true });
  try {
    const page = await browser.newPage({ viewport: { width: 1440, height: 900 } });
    await page.setContent(`<!doctype html><html><head><style>
        ${tokensCss}
        ${baseCss}
        ${chatCss}
        ${composerCss}
        ${widgetsCss}
      </style></head><body>
      <div class="app-shell" data-stage-mode="3d" style="--cutout-scale: 70vh;">
        <div class="studio-cutout-layer">
          <canvas class="warudo-stage-canvas" width="1280" height="720" tabindex="0"></canvas>
        </div>
        <header class="top-bar">Top</header>
        <main class="chat-stage-full">
          <div class="top-banner-warn" role="status">
            提示：当前程序路径包含中文或非 ASCII 字符，如遇极个别旧扩展兼容问题，建议移至纯英文目录（例如英文路径下的 YousaTavern 文件夹）。
          </div>
          <div class="chat-scroll scroller">
            <div class="chat-track">
              <article class="message-floor role-assistant">
                <div class="bubble">
                  <div class="bubble-text"><span>晚上好呀，今天微风刚刚好。</span></div>
                </div>
              </article>
            </div>
          </div>
          <div class="composer-dock-floating">
            <div class="composer-inner">
              <div class="composer-capsule">
                <textarea class="composer-textarea" rows="1"></textarea>
              </div>
            </div>
          </div>
        </main>
      </div></body></html>`);
    await page.addScriptTag({ content: script.code });

    await page.evaluate(() => {
      const canvas = document.querySelector("canvas.warudo-stage-canvas");
      const ctx = canvas.getContext("2d");
      ctx.fillStyle = "#e8a8d8";
      ctx.fillRect(460, 60, 340, 320); // head / pink hat + hair
      ctx.fillRect(410, 390, 440, 330); // shoulders / torso
      window.reactions = [];
      window.visuals = [];
      window.unbind = StagePointer.bindWarudoPointer(
        canvas,
        (input) => window.reactions.push(input),
        {
          enableCursor: true,
          onVisual: (evt) => window.visuals.push(evt),
        },
      );
    });

    const waitFrames = () => page.evaluate(() => new Promise((r) => requestAnimationFrame(() => requestAnimationFrame(r))));

    for (const vp of [
      { width: 1440, height: 900 },
      { width: 960, height: 900 },
      { width: 860, height: 900 },
    ]) {
      await page.setViewportSize(vp);
      await waitFrames();

      const layout = await page.evaluate(() => {
        const banner = document.querySelector(".top-banner-warn");
        const canvas = document.querySelector("canvas.warudo-stage-canvas");
        const bannerRect = banner.getBoundingClientRect();
        const rect = canvas.getBoundingClientRect();
        const scale = Math.min(rect.width / canvas.width, rect.height / canvas.height);
        const hx = rect.left + canvas.width * 0.493 * scale;
        const hy = rect.top + canvas.height * 0.28 * scale;
        const hitStack = document.elementsFromPoint(hx, hy).map((el) => `${el.tagName}.${String(el.className).trim()}`);
        const topEl = document.elementFromPoint(hx, hy);
        return {
          bannerHeight: bannerRect.height,
          bannerBottom: bannerRect.bottom,
          hx,
          hy,
          topElClass: topEl ? `${topEl.tagName}.${String(topEl.className).trim()}` : "",
          hitHasBanner: document.elementsFromPoint(hx, hy).some((el) => el.classList.contains("top-banner-warn")),
          hitStack,
        };
      });

      assert.ok(
        layout.bannerHeight < 90,
        `[${vp.width}x${vp.height}] Expected compact .top-banner-warn (<90px), got ${layout.bannerHeight}px`,
      );
      assert.equal(
        layout.hitHasBanner,
        false,
        `[${vp.width}x${vp.height}] .top-banner-warn must not cover character head at (${layout.hx.toFixed(1)}, ${layout.hy.toFixed(1)}): ${JSON.stringify(layout.hitStack)}`,
      );

      await page.evaluate(() => {
        window.reactions.length = 0;
        window.visuals.length = 0;
      });
      await page.mouse.move(layout.hx, layout.hy);
      await waitFrames();
      const hoverState = await page.evaluate(({ x, y }) => {
        const el = document.elementFromPoint(x, y);
        return {
          cursorAttr: document.documentElement.dataset.warudoCursor,
          computedCursor: el ? getComputedStyle(el).cursor : "",
        };
      }, { x: layout.hx, y: layout.hy });
      assert.equal(hoverState.cursorAttr, "hover", `[${vp.width}x${vp.height}] Expected hover cursor attr on character head`);
      assert.equal(hoverState.computedCursor, "grab", `[${vp.width}x${vp.height}] Expected grab cursor on stage surface over head`);

      await page.mouse.click(layout.hx, layout.hy);
      const clickOutcome = await page.evaluate(() => ({
        reactions: window.reactions.slice(),
        visuals: window.visuals.slice(),
      }));
      assert.equal(clickOutcome.reactions.length, 1, `[${vp.width}x${vp.height}] Click on head must emit 1 tap reaction`);
      assert.equal(clickOutcome.reactions[0].phase, "tap");
      assert.equal(clickOutcome.reactions[0].zone, "head");
      assert.equal(clickOutcome.visuals.length, 1, `[${vp.width}x${vp.height}] Click on head must emit 1 tap visual event`);
      assert.equal(clickOutcome.visuals[0].phase, "tap");
      assert.equal(clickOutcome.visuals[0].zone, "head");
    }

    await page.evaluate(() => window.unbind());
  } finally {
    await browser.close();
  }
});
