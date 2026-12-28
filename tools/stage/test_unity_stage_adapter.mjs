/** End-to-end Chrome verification for UnityStageAdapter, CharacterOutput, and UI adapter wiring. */
import assert from "node:assert/strict";
import { getEventListeners } from "node:events";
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

function buildSolidQoi(width, height, r, g, b, a) {
  const header = [
    0x71, 0x6f, 0x69, 0x66,
    (width >>> 24) & 0xff, (width >>> 16) & 0xff, (width >>> 8) & 0xff, width & 0xff,
    (height >>> 24) & 0xff, (height >>> 16) & 0xff, (height >>> 8) & 0xff, height & 0xff,
    4, 0,
  ];
  const chunks = [0xff, r, g, b, a];
  let rem = width * height - 1;
  while (rem > 0) {
    const run = Math.min(62, rem);
    chunks.push(0xc0 | (run - 1));
    rem -= run;
  }
  const endMarker = [0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x01];
  return new Uint8Array([...header, ...chunks, ...endMarker]);
}

async function buildTestBundle() {
  const { build } = frontendRequire("esbuild");
  const entry = `
    export { h, render } from "preact";
    export { App } from "./src/App.tsx";
    export { TopBar } from "./src/components/TopBar.tsx";
    export { useMobileRemoteMode } from "./src/hooks/useMobileRemoteMode.ts";
    export { UnityStageAdapter, UNITY_STAGE_ADAPTER } from "./src/avatar/UnityStageAdapter.ts";
    export { createAvatarAdapter } from "./src/avatar/AvatarAdapter.ts";
    export { QoiWorkerClient } from "./src/avatar/qoiWorkerClient.ts";
    export { CharacterOutput } from "./src/components/CharacterOutput.tsx";
    export { AvatarStageControls } from "./src/components/AvatarStageControls.tsx";
    export { AvatarGearPopover } from "./src/components/AvatarGearPopover.tsx";
    export { AvatarTab } from "./src/components/settings/AvatarTab.tsx";
    export { useAvatarStage } from "./src/hooks/useAvatarStage.ts";
    export { DEFAULT_AVATAR_TUNING } from "./src/types/avatar.ts";
    export { configSignal, avatarManifestsSignal } from "./src/state/appStore.ts";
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
    globalName: "UnityStageBundle",
    jsx: "automatic",
    jsxImportSource: "preact",
  });
  return bundled.outputFiles[0].text;
}

function installCharacterApiFixture() {
  const fetchStage = window.fetch;
  const pack = {
    id: "ch", display_name: "测试角色", character_nickname: "测试角色", app_title: "舞台测试",
    default_stage_outfit_id: "demo_primary", corner_mascot_enabled: false, quick_replies: [],
  };
  window.fetch = (url, init) => {
    const pathname = new URL(url, location.href).pathname;
    if (pathname === "/api/remote/session") {
      return Promise.resolve(Response.json({remote: false, authenticated: true, permission: "local", device: null}));
    }
    if (pathname === "/api/characters/active") return Promise.resolve(Response.json(pack));
    if (pathname === "/api/characters") return Promise.resolve(Response.json({characters: [{...pack, source: "builtin", is_active: true}]}));
    return fetchStage(url, init);
  };
}

test("UnityStageAdapter streams QOI frames, handles errors/recovery, Sleep Gate hide, and UI adapter wiring", async () => {
  const bundleCode = await buildTestBundle();

  const validQoiBytes = Array.from(buildSolidQoi(16, 16, 255, 170, 0, 204));
  const browser = await chromium.launch({ channel: "chrome", headless: true });
  try {
    const page = await browser.newPage({ viewport: { width: 1280, height: 800 } });
    await page.route("http://127.0.0.1/unity-stage-test*", (route) => route.fulfill({
      status: 200,
      contentType: "text/html",
      body: `<!doctype html><html><body>
        <div class="app-shell">
          <div id="stage-chat"></div>
          <div id="controls-mount"></div>
          <div id="tab-mount"></div>
          <div id="tab-mmd-mount"></div>
          <div id="tab-warudo-mount"></div>
          <div id="tab-disabled-mount"></div>
          <div id="popover-warudo-mount"></div>
          <div id="hook-mount"></div>
        </div>
        <div id="char-out"></div>
      </body></html>`,
    }));

    await page.goto("http://127.0.0.1/unity-stage-test");
    await page.evaluate((qoiArr) => {
      window.validQoiBuffer = new Uint8Array(qoiArr).buffer;
      window.sockets = [];
      window.pauseStream = false;
      window.nextFrameBad = false;
      window.nextFrameErrorJson = "";
      window.stageStatusMock = { available: true };
      window.configMock = { theme_settings: {} };
      window.pendingStatusResolve = null;
      window.patchCalls = [];
      window.overridePatchCalls = [];
      window.overrideDeleteCalls = [];
      window.uploadCalls = [];
      window.outfitDeleteCalls = [];
      window.outfitsMock = [{id: "demo_primary", name: "默认服装", source: "builtin", recommended: true}];

      window.fetch = async (url, init) => {
        const u = String(url);
        const method = String(init?.method || "GET").toUpperCase();
        if (u.includes("/api/stage/status")) {
          if (window.holdStatusFetch) {
            return new Promise((resolve) => {
              window.pendingStatusResolve = () => resolve(new Response(JSON.stringify(window.stageStatusMock), {
                status: 200,
                headers: { "Content-Type": "application/json" },
              }));
            });
          }
          return new Response(JSON.stringify(window.stageStatusMock), {
            status: 200,
            headers: { "Content-Type": "application/json" },
          });
        }
        if (u.includes("/api/stage/outfits/") && u.split("?")[0].endsWith("/overrides") && method === "PATCH") {
          const match = u.match(/\/api\/stage\/outfits\/([^/]+)\/overrides/);
          const outfitId = decodeURIComponent(match?.[1] || "");
          const patch = JSON.parse(String(init?.body || "{}"));
          window.overridePatchCalls.push({ outfitId, patch });
          const base = window.outfitsMock.find((o) => o.id === outfitId) || {
            id: outfitId,
            name: outfitId,
            series: "planetarium",
            format: "yousapack",
            body_type: "standard",
            default_stance: "seated",
            source: "builtin",
            recommended: outfitId === "demo_primary",
            thumb_url: `/api/stage/outfits/${outfitId}/thumb`,
            default_tuning: {
              camera_preset: "stream_bust",
              offset_x_pct: 22,
              offset_y_pct: 0,
              zoom_scale: 1,
              light_intensity: 1,
              physics_mode: "full",
              physics_stiffness: 1,
            },
            tuning: {},
          };
          const next = {
            ...base,
            has_override: true,
            tuning: { ...(base.default_tuning || {}), ...(base.tuning || {}), ...patch },
          };
          window.outfitsMock = window.outfitsMock.map((o) => (o.id === outfitId ? next : o));
          return new Response(JSON.stringify({ outfit: next }), {
            status: 200,
            headers: { "Content-Type": "application/json" },
          });
        }
        if (u.includes("/api/stage/outfits/") && u.split("?")[0].endsWith("/overrides") && method === "DELETE") {
          const match = u.match(/\/api\/stage\/outfits\/([^/]+)\/overrides/);
          const outfitId = decodeURIComponent(match?.[1] || "");
          window.overrideDeleteCalls.push({ outfitId });
          const base = window.outfitsMock.find((o) => o.id === outfitId) || {
            id: outfitId,
            name: outfitId,
            series: "planetarium",
            format: "yousapack",
            body_type: "standard",
            default_stance: "seated",
            source: "builtin",
            recommended: outfitId === "demo_primary",
            thumb_url: `/api/stage/outfits/${outfitId}/thumb`,
            default_tuning: {
              camera_preset: "stream_bust",
              offset_x_pct: 22,
              offset_y_pct: 0,
              zoom_scale: 1,
              light_intensity: 1,
              physics_mode: "full",
              physics_stiffness: 1,
            },
          };
          const next = { ...base, has_override: false, tuning: { ...(base.default_tuning || {}) } };
          window.outfitsMock = window.outfitsMock.map((o) => (o.id === outfitId ? next : o));
          return new Response(JSON.stringify({ outfit: next }), {
            status: 200,
            headers: { "Content-Type": "application/json" },
          });
        }
        if (u.includes("/api/stage/outfits/upload") && method === "POST") {
          window.uploadCalls.push({ url: u });
          const created = {
            id: "user_demo_1234",
            name: "测试自传模型",
            series: "custom",
            format: "vrm",
            body_type: "standard",
            default_stance: "seated",
            source: "user",
            recommended: false,
            thumb_url: "",
            has_override: false,
            default_tuning: {
              camera_preset: "stream_bust",
              offset_x_pct: 22,
              offset_y_pct: 0,
              zoom_scale: 1,
              light_intensity: 1,
              physics_mode: "full",
              physics_stiffness: 1,
            },
            tuning: {
              camera_preset: "stream_bust",
              offset_x_pct: 22,
              offset_y_pct: 0,
              zoom_scale: 1,
              light_intensity: 1,
              physics_mode: "full",
              physics_stiffness: 1,
            },
          };
          window.outfitsMock.push(created);
          return new Response(JSON.stringify({ outfit: created }), {
            status: 200,
            headers: { "Content-Type": "application/json" },
          });
        }
        if (u.includes("/api/stage/outfits/") && method === "DELETE") {
          const match = u.match(/\/api\/stage\/outfits\/([^/?]+)/);
          const outfitId = decodeURIComponent(match?.[1] || "");
          window.outfitDeleteCalls.push({ outfitId });
          window.outfitsMock = window.outfitsMock.filter((o) => o.id !== outfitId);
          return new Response(JSON.stringify({ ok: true, deleted_id: outfitId, active_outfit_id: "demo_primary" }), {
            status: 200,
            headers: { "Content-Type": "application/json" },
          });
        }
        if (u.includes("/api/avatars")) {
          return new Response(JSON.stringify({
            adapters: [{ id: "unity_stage", name: "Unity 6", kind: "unity_stage", enabled: true, ready: true }],
            manifests: window.outfitsMock.map((o) => ({
              ...o,
              adapter_id: "unity_stage",
              version: "1",
              model_url: "",
              builtin: o.source !== "user",
              available: true,
              vram_budget_mb: 550,
            })),
          }), { status: 200, headers: { "Content-Type": "application/json" } });
        }
        if (u.includes("/api/config") && (method === "GET")) {
          return new Response(JSON.stringify(window.configMock), {
            status: 200,
            headers: { "Content-Type": "application/json" },
          });
        }
        if (u.includes("/api/config") && method === "PATCH") {
          const body = JSON.parse(String(init.body || "{}"));
          window.patchCalls.push(body);
          return new Response(JSON.stringify({
            version: 1,
            active_provider_id: "p",
            active_model_id: "m",
            summarizer_provider_id: "p",
            summarizer_model_id: "m",
            active_preset_id: "pre",
            active_character_id: "ch",
            active_theme_id: "th",
            theme_settings: body.theme_settings,
            voice_settings: {},
            memory_settings: {},
            quick_replies: [],
            providers: [],
          }), { status: 200, headers: { "Content-Type": "application/json" } });
        }
        return new Response("{}", { status: 200, headers: { "Content-Type": "application/json" } });
      };

      class MockWebSocket {
        static CONNECTING = 0;
        static OPEN = 1;
        static CLOSING = 2;
        static CLOSED = 3;
        constructor(url) {
          this.url = String(url);
          this.readyState = 1;
          this.binaryType = "blob";
          this.sent = [];
          window.sockets.push(this);
          setTimeout(() => {
            if (this.readyState === 1) this.onopen?.();
          }, 0);
        }
        send(payload) {
          this.sent.push(payload);
          if (this.url.endsWith("/api/stage/stream") && payload === "frame" && !window.pauseStream) {
            setTimeout(() => {
              if (this.readyState !== 1) return;
              if (window.nextFrameErrorJson) {
                const msg = window.nextFrameErrorJson;
                window.nextFrameErrorJson = "";
                this.onmessage?.({ data: JSON.stringify({ error: msg }) });
                return;
              }
              if (window.nextFrameBad) {
                window.nextFrameBad = false;
                const bad = new Uint8Array([0x00, 0x00, 0x00, 0x00, 0, 0, 0, 1, 0, 0, 0, 1, 4, 0, 0, 0, 0, 0, 0, 0, 0, 1]).buffer;
                this.onmessage?.({ data: bad });
                return;
              }
              this.onmessage?.({ data: window.validQoiBuffer });
            }, 16);
          }
        }
        close() {
          if (this.readyState === 3) return;
          this.readyState = 3;
          this.onclose?.();
        }
      }
      window.WebSocket = MockWebSocket;
    }, validQoiBytes);

    await page.evaluate(installCharacterApiFixture);
    await page.addScriptTag({ content: bundleCode });

    const bitmapTransfer = await page.evaluate(async () => {
      const client = new window.UnityStageBundle.QoiWorkerClient();
      const bytes = new Uint8Array(window.validQoiBuffer.slice(0));
      try {
        const frame = await client.decode(bytes, true);
        try {
          return frame instanceof ImageBitmap && frame.width === 16 && bytes.byteLength === 0;
        } finally {
          frame?.close?.();
        }
      } finally {
        client.dispose();
      }
    });
    assert.ok(bitmapTransfer, "Chrome must transfer the QOI buffer and return a native ImageBitmap");

    // Mount the selected outfit and verify its control message, QOI pixels, and independent sockets.
    await page.evaluate(() => {
      const { createAvatarAdapter, UnityStageAdapter, DEFAULT_AVATAR_TUNING } = window.UnityStageBundle;
      if (!(createAvatarAdapter("unity_stage") instanceof UnityStageAdapter)) {
        throw new Error("createAvatarAdapter('unity_stage') must return UnityStageAdapter");
      }
      window.statuses = [];
      window.adapter = new UnityStageAdapter("chat");
      window.adapter.mount(document.getElementById("stage-chat"), {
        portraitUrl: "",
        manifestId: "demo_primary",
        modelName: "首选示例服装",
        avatarSettings: {
          ...DEFAULT_AVATAR_TUNING,
          camera_preset: "full",
          zoom_scale: 1.45,
          light_intensity: 0.75,
          physics_mode: "off",
          offset_x_pct: 12,
          offset_y_pct: -6,
          fps_limit: 60,
          pause_on_hidden: true,
          look_at_cursor: true,
        },
        appearanceMode: "light",
        onStatusChange: (s) => window.statuses.push(s),
      });
    });

    await page.waitForTimeout(90);
    const frameCheck = await page.evaluate(() => {
      const controlSock = window.sockets.find((s) => s.url.endsWith("/api/stage/ws"));
      const streamSock = window.sockets.find((s) => s.url.endsWith("/api/stage/stream"));
      const canvas = document.querySelector("#stage-chat canvas");
      const px = canvas.getContext("2d").getImageData(4, 4, 1, 1).data;
      return {
        hasControl: Boolean(controlSock),
        hasStream: Boolean(streamSock),
        binaryType: streamSock?.binaryType,
        frames: Number(canvas.dataset.frames || 0),
        pixel: Array.from(px),
        controlJson: controlSock.sent.map((s) => JSON.parse(s)),
        streamMsgs: streamSock.sent.slice(0, 3),
      };
    });
    await page.evaluate(() => {
      const { render, h, AvatarStageControls } = window.UnityStageBundle;
      render(h(AvatarStageControls, {
        visible: true, effectiveAdapterId: "unity_stage", has3dModels: true,
        status: { loading: false }, stageManifests: [], motions: [],
        onTriggerAction: name => window.adapter.triggerAction(name),
      }), document.getElementById("controls-mount"));
    });
    const quickControls = page.locator("#controls-mount");
    await quickControls.locator(".avatar-gear-btn").click();
    for (const label of ["打招呼", "开心", "思考", "害羞", "惊讶"]) {
      const button = quickControls.getByRole("button", {name: label, exact: true});
      assert.equal(await button.count(), 1, "Missing stage action: " + label);
      await button.click();
    }
    assert.deepEqual(await page.evaluate(() => window.sockets.find(s => s.url.endsWith("/api/stage/ws"))
      .sent.map(s => JSON.parse(s)).filter(e => e.type === "stage_action")),
      ["greet", "happy", "think", "shy", "surprise"].map(action => ({type: "stage_action", action})));
    await page.evaluate(() => window.UnityStageBundle.render(null, document.getElementById("controls-mount")));
    const FORBIDDEN_OUTFIT_KEYS = [
      "camera_preset", "zoom_scale", "light_intensity",
      "physics_mode", "physics_stiffness", "offset_x_pct", "offset_y_pct",
    ];
    const ALLOWED_TUNING_KEYS = new Set(["type", "fps_limit", "pause_on_hidden", "look_at_cursor", "appearance_mode"]);
    assert.ok(frameCheck.controlJson.some(m => m.type === "load_outfit" && m.outfit_id === "demo_primary"),
              "The selected outfit must reach the player");
    assert.equal(frameCheck.hasControl, true);
    assert.equal(frameCheck.hasStream, true);
    assert.equal(frameCheck.binaryType, "arraybuffer");
    assert.ok(frameCheck.frames >= 1, "Stream must decode and draw QOI frames onto canvas");
    assert.deepEqual(frameCheck.pixel, [255, 170, 0, 204], "Decoded QOI RGBA pixels must preserve alpha");
    assert.ok(frameCheck.controlJson.some((m) => m.type === "presence" && m.surface === "chat" && m.visible === true));
    assert.ok(frameCheck.controlJson.some((m) => m.type === "load_outfit" && m.outfit_id === "demo_primary"));
    const mountTuningMsgs = frameCheck.controlJson.filter((m) => m.type === "set_tuning");
    assert.ok(mountTuningMsgs.length >= 1, "Connect must send global engine set_tuning");
    for (const msg of mountTuningMsgs) {
      for (const k of Object.keys(msg)) {
        assert.equal(ALLOWED_TUNING_KEYS.has(k), true, `set_tuning must NOT include non-engine key: ${k}`);
      }
      for (const fk of FORBIDDEN_OUTFIT_KEYS) {
        assert.equal(fk in msg, false, `set_tuning must never send per-outfit key ${fk}`);
      }
    }
    assert.equal(frameCheck.streamMsgs.at(-1), "frame");
    assert.ok(frameCheck.streamMsgs.some(m => m.includes("activity_state")));

    // 2. Outfit switch + global tuning + setCanvasOffset + pointer_3d + playback + reaction ack + Sleep Gate hide.
    await page.evaluate(() => {
      const { DEFAULT_AVATAR_TUNING } = window.UnityStageBundle;
      window.adapter.updateTuning(
        {
          ...DEFAULT_AVATAR_TUNING,
          camera_preset: "bust",
          zoom_scale: 1.5,
          light_intensity: 0.65,
          physics_mode: "off",
          offset_x_pct: 9,
          offset_y_pct: -4,
          fps_limit: 30,
          pause_on_hidden: false,
          look_at_cursor: false,
        },
        "dark",
        "",
        "备用服装测试",
        "demo_alternate_vrm",
      );
      window.adapter.setCanvasOffset(14, -7);
      window.adapter.setPointer(0.5, -0.25, false);
      window.adapter.onPlaybackClock("/api/audio/test.wav", 0.4, 0.2, { emotion: "happy", duration: 1.5 });
      window.adapter.onPlaybackClock(null, 0, 0);
      const controlSock = window.sockets.find((s) => s.url.endsWith("/api/stage/ws"));
      controlSock.onmessage?.({
        data: JSON.stringify({ type: "reaction", accepted: true, kind: "pet", zone: "head", phase: "tap" }),
      });
    });

    const controlCheck = await page.evaluate(() => {
      const controlSock = window.sockets.find((s) => s.url.endsWith("/api/stage/ws"));
      const canvas = document.querySelector("#stage-chat canvas");
      return {
        sent: controlSock.sent.map((s) => JSON.parse(s)),
        bubbleCount: document.querySelectorAll(".warudo-mood-bubble").length,
        offsetXVar: canvas?.style.getPropertyValue("--unity-offset-x"),
        offsetYVar: canvas?.style.getPropertyValue("--unity-offset-y"),
      };
    });
    assert.ok(controlCheck.sent.some((m) => m.type === "load_outfit" && m.outfit_id === "demo_alternate_vrm"));
    const darkTuning = controlCheck.sent.find((m) => m.type === "set_tuning" && m.appearance_mode === "dark");
    assert.ok(darkTuning, "updateTuning must send global engine keys and appearance_mode");
    assert.equal(darkTuning.fps_limit, 30);
    assert.equal(darkTuning.pause_on_hidden, false);
    assert.equal(darkTuning.look_at_cursor, false);
    for (const msg of controlCheck.sent.filter((m) => m.type === "set_tuning")) {
      for (const k of Object.keys(msg)) {
        assert.equal(ALLOWED_TUNING_KEYS.has(k), true, `updateTuning set_tuning must NOT include ${k}`);
      }
      for (const fk of FORBIDDEN_OUTFIT_KEYS) {
        assert.equal(fk in msg, false, `updateTuning set_tuning must never leak per-outfit key ${fk}`);
      }
    }
    assert.equal(controlCheck.offsetXVar, "14%");
    assert.equal(controlCheck.offsetYVar, "-7%");
    assert.ok(controlCheck.sent.some((m) => m.type === "playback" && m.clip === "/api/audio/test.wav" && m.emotion === "happy"));
    assert.ok(controlCheck.sent.some((m) => m.type === "stop"));
    assert.equal(controlCheck.bubbleCount, 1, "Reaction ack must trigger WarudoTouchFeedback mood bubble");

    await page.evaluate(() => {
      Object.defineProperty(document, "hidden", { configurable: true, value: true });
      document.dispatchEvent(new Event("visibilitychange"));
      const stream = window.sockets.find(s => s.url.endsWith("/api/stage/stream"));
      const control = window.sockets.find(s => s.url.endsWith("/api/stage/ws"));
      if (stream.sent.at(-1) === "hide" || JSON.parse(control.sent.at(-1)).type === "hide") {
        throw new Error("pause_on_hidden=false must keep both channels alive");
      }
      window.adapter.updateTuning({ pause_on_hidden: true, fps_limit: 30 }, "dark");
    });

    // With pause_on_hidden enabled, hide both channels.
    await page.evaluate(() => {
      Object.defineProperty(document, "hidden", { configurable: true, get: () => true });
      document.dispatchEvent(new Event("visibilitychange"));
    });
    const hiddenCheck = await page.evaluate(() => {
      const controlSock = window.sockets.find((s) => s.url.endsWith("/api/stage/ws"));
      const streamSock = window.sockets.find((s) => s.url.endsWith("/api/stage/stream"));
      return {
        lastStreamMsg: streamSock.sent.at(-1),
        lastControlMsg: JSON.parse(controlSock.sent.at(-1)),
      };
    });
    assert.equal(hiddenCheck.lastStreamMsg, "hide");
    assert.deepEqual(hiddenCheck.lastControlMsg, { type: "hide" });

    // Restore visibility, inject malformed QOI frame, verify adapter closes stream & recovers cleanly on reconnect.
    const framesBeforeRecovery = await page.evaluate(() => {
      const frames = Number(document.querySelector("#stage-chat canvas").dataset.frames);
      delete document.hidden;
      window.nextFrameBad = true;
      document.dispatchEvent(new Event("visibilitychange"));
      return frames;
    });
    await page.waitForFunction(prior => {
      const streams = window.sockets.filter(s => s.url.endsWith("/api/stage/stream"));
      return streams.length >= 2 && streams.at(-1).readyState === 1
        && Number(document.querySelector("#stage-chat canvas")?.dataset.frames) > prior;
    }, framesBeforeRecovery, { timeout: 5000 });
    const recoveryCheck = await page.evaluate(() => {
      const streamSockets = window.sockets.filter((s) => s.url.endsWith("/api/stage/stream"));
      const canvas = document.querySelector("#stage-chat canvas");
      const px = canvas.getContext("2d").getImageData(4, 4, 1, 1).data;
      return {
        streamSocketCount: streamSockets.length,
        lastReadyState: streamSockets.at(-1)?.readyState,
        pixel: Array.from(px),
      };
    });
    assert.ok(recoveryCheck.streamSocketCount >= 2, "Bad QOI frame must trigger stream reconnect");
    assert.equal(recoveryCheck.lastReadyState, 1);
    assert.deepEqual(recoveryCheck.pixel, [255, 170, 0, 204], "Reconnected stream must resume valid QOI decoding");

    await page.evaluate(() => window.adapter.dispose());

    // 3. UnityStageAdapter("avatar") must never create .warudo-touch-overlay.
    await page.evaluate(() => {
      const { UnityStageAdapter } = window.UnityStageBundle;
      window.sockets.length = 0;
      window.avatarAdapter = new UnityStageAdapter("avatar");
      window.avatarAdapter.mount(document.getElementById("char-out"), { portraitUrl: "" });
    });
    await page.waitForTimeout(60);
    assert.equal(await page.locator(".warudo-touch-overlay").count(), 0);
    await page.evaluate(() => window.avatarAdapter.dispose());

    // 4. CharacterOutput routing & unmount-before-fetch cleanup.
    await page.evaluate(() => {
      const { h, render, CharacterOutput } = window.UnityStageBundle;
      window.sockets.length = 0;
      window.holdStatusFetch = true;
      render(h(CharacterOutput, {}), document.getElementById("char-out"));
      render(null, document.getElementById("char-out"));
      window.holdStatusFetch = false;
      window.pendingStatusResolve?.();
    });
    await page.waitForTimeout(40);
    assert.equal(await page.evaluate(() => window.sockets.length), 0, "Unmounting before status fetch resolves must mount 0 adapters");

    await page.evaluate(() => {
      const { h, render, CharacterOutput } = window.UnityStageBundle;
      window.sockets.length = 0;
      window.stageStatusMock = { available: true };
      render(h(CharacterOutput, {}), document.getElementById("char-out"));
    });
    await page.waitForTimeout(80);
    const charUnityUrls = await page.evaluate(() => window.sockets.map((s) => s.url));
    assert.ok(charUnityUrls.some((u) => u.endsWith("/api/stage/ws")), "available:true must mount UnityStageAdapter");
    assert.ok(charUnityUrls.some((u) => u.endsWith("/api/stage/stream")));
    assert.equal(charUnityUrls.some((u) => u.endsWith("/api/warudo/stage")), false);

    await page.evaluate(() => {
      const { h, render, CharacterOutput } = window.UnityStageBundle;
      render(null, document.getElementById("char-out"));
      window.sockets.length = 0;
      window.stageStatusMock = { available: false };
      render(h(CharacterOutput, {}), document.getElementById("char-out"));
    });
    await page.waitForTimeout(80);
    const charFallbackUrls = await page.evaluate(() => window.sockets.map((s) => s.url));
    assert.deepEqual(charFallbackUrls, []);

    await page.evaluate(() => {
      const { h, render, CharacterOutput } = window.UnityStageBundle;
      render(null, document.getElementById("char-out"));
      window.sockets.length = 0;
      window.stageStatusMock = { available: true };
      window.configMock = { theme_settings: { avatar_adapter_id: "warudo_spout" } };
      window.history.replaceState(null, "", "/unity-stage-test");
      render(h(CharacterOutput, {}), document.getElementById("char-out"));
    });
    await page.waitForTimeout(80);
    const charConfiguredWarudoUrls = await page.evaluate(() => window.sockets.map((s) => s.url));
    assert.equal(charConfiguredWarudoUrls.some(u => u.endsWith("/api/warudo/stage")), false);
    assert.ok(charConfiguredWarudoUrls.some(u => u.endsWith("/api/stage/ws")));

    await page.evaluate(() => {
      const { h, render, CharacterOutput, DEFAULT_AVATAR_TUNING } = window.UnityStageBundle;
      render(null, document.getElementById("char-out"));
      window.sockets.length = 0;
      window.stageStatusMock = { available: true };
      window.configMock = {
        theme_settings: {
          avatar_adapter_id: "unity_stage",
          avatar_manifest_id: "demo_alternate_vrm",
          avatar_settings: {
            ...DEFAULT_AVATAR_TUNING,
            camera_preset: "full",
            zoom_scale: 1.4,
            light_intensity: 0.7,
            physics_mode: "off",
            physics_stiffness: 1.8,
            offset_x_pct: 10,
            offset_y_pct: -6,
            fps_limit: 30,
            pause_on_hidden: false,
            look_at_cursor: false,
          },
        },
      };
      render(h(CharacterOutput, {}), document.getElementById("char-out"));
    });
    await page.waitForTimeout(80);
    const charConfiguredCheck = await page.evaluate(() => {
      const urls = window.sockets.map((s) => s.url);
      const controlSock = window.sockets.find((s) => s.url.endsWith("/api/stage/ws"));
      const sent = controlSock ? controlSock.sent.map((s) => JSON.parse(s)) : [];
      return { urls, sent };
    });
    assert.ok(charConfiguredCheck.urls.some((u) => u.endsWith("/api/stage/ws")), "/api/config unity_stage with available:true must mount UnityStageAdapter");
    assert.ok(charConfiguredCheck.urls.some((u) => u.endsWith("/api/stage/stream")));
    assert.equal(charConfiguredCheck.urls.some((u) => u.endsWith("/api/warudo/stage")), false);
    assert.ok(charConfiguredCheck.sent.some((m) => m.type === "load_outfit" && m.outfit_id === "demo_alternate_vrm"), "CharacterOutput must forward saved avatar_manifest_id");
    const charEngineTuning = charConfiguredCheck.sent.find((m) => m.type === "set_tuning");
    assert.ok(charEngineTuning, "CharacterOutput must forward global engine settings");
    assert.equal(charEngineTuning.fps_limit, 30);
    assert.equal(charEngineTuning.pause_on_hidden, false);
    assert.equal(charEngineTuning.look_at_cursor, false);
    for (const msg of charConfiguredCheck.sent.filter((m) => m.type === "set_tuning")) {
      for (const fk of FORBIDDEN_OUTFIT_KEYS) {
        assert.equal(fk in msg, false, `CharacterOutput set_tuning must NOT overwrite per-outfit key ${fk}`);
      }
    }

    await page.evaluate(() => {
      const { h, render, CharacterOutput } = window.UnityStageBundle;
      render(null, document.getElementById("char-out"));
      window.sockets.length = 0;
      window.stageStatusMock = { available: true };
      window.history.replaceState(null, "", "/unity-stage-test?adapter=warudo_spout");
      render(h(CharacterOutput, {}), document.getElementById("char-out"));
    });
    await page.waitForTimeout(80);
    const charForcedWarudoUrls = await page.evaluate(() => window.sockets.map((s) => s.url));
    assert.equal(charForcedWarudoUrls.some(u => u.endsWith("/api/warudo/stage")), false);
    assert.ok(charForcedWarudoUrls.some(u => u.endsWith("/api/stage/ws")));
    await page.evaluate(() => {
      const { render } = window.UnityStageBundle;
      render(null, document.getElementById("char-out"));
    });

    // 5. useAvatarStage.switchTo3D() prioritizes demo_primary + AvatarTab (2A/1A) & AvatarGearPopover wardrobe wiring.
    await page.evaluate(async () => {
      const { h, render, AvatarTab, AvatarStageControls, AvatarGearPopover, useAvatarStage, configSignal } = window.UnityStageBundle;
      const defaultTuning = {
        camera_preset: "stream_bust",
        offset_x_pct: 22,
        offset_y_pct: 0,
        zoom_scale: 1.0,
        light_intensity: 1.0,
        physics_mode: "full",
        physics_stiffness: 1.0,
      };
      const manifests = [
        { id: "demo_legacy_spout", adapter_id: "warudo_spout", name: "旧式舞台示例", version: "5", model_url: "", builtin: true, available: true, vram_budget_mb: 0 },
        { id: "demo_legacy_mmd", adapter_id: "mmd_3d", name: "旧式 MMD 示例", version: "1", model_url: "/m.pmx", builtin: true, available: true, vram_budget_mb: 256, motions: [] },
        {
          id: "demo_reference", adapter_id: "unity_stage", is_reference: true, name: "参考示例服装", version: "1", model_url: "",
          builtin: true, source: "builtin", series: "classic", available: true, vram_budget_mb: 550, recommended: false,
          thumb_url: "/api/stage/outfits/demo_reference/thumb", has_override: false, default_tuning: defaultTuning, tuning: defaultTuning,
        },
        {
          id: "demo_primary", adapter_id: "unity_stage", name: "首选示例服装", version: "1", model_url: "",
          builtin: true, source: "builtin", series: "planetarium", available: true, vram_budget_mb: 550, recommended: true,
          thumb_url: "/api/stage/outfits/demo_primary/thumb", has_override: true,
          default_tuning: defaultTuning, tuning: { ...defaultTuning, offset_x_pct: 16, offset_y_pct: -4 },
        },
        {
          id: "demo_daily", adapter_id: "unity_stage", name: "日常示例服装", version: "1", model_url: "",
          builtin: true, source: "builtin", series: "daily", available: true, vram_budget_mb: 550, recommended: false,
          thumb_url: "/api/stage/outfits/demo_daily/thumb", has_override: false, default_tuning: defaultTuning, tuning: defaultTuning,
        },
        {
          id: "demo_punk", adapter_id: "unity_stage", name: "朋克示例服装", version: "1", model_url: "",
          builtin: true, source: "builtin", series: "punk", available: true, vram_budget_mb: 550, recommended: false,
          thumb_url: "/api/stage/outfits/demo_punk/thumb", has_override: false, default_tuning: defaultTuning, tuning: defaultTuning,
        },
        {
          id: "user_old_abcd", adapter_id: "unity_stage", name: "自定义测试装", version: "1", model_url: "",
          builtin: false, source: "user", series: "custom", available: true, vram_budget_mb: 550, recommended: false,
          thumb_url: "", has_override: false, default_tuning: defaultTuning, tuning: defaultTuning,
        },
      ];
      window.outfitsMock = manifests.filter((m) => m.adapter_id === "unity_stage").map((m) => ({ ...m }));
      const baseCfg = {
        version: 1,
        active_provider_id: "p", active_model_id: "m", summarizer_provider_id: "p", summarizer_model_id: "m",
        active_preset_id: "pre", active_character_id: "ch", active_theme_id: "th",
        theme_settings: {
          appearance: "light", accent_color_id: "apple_blue", bg_mode: "studio", bg_image_url: "", bg_fit: "cover",
          bg_opacity: 0.9, bg_blur_px: 0, bg_focal: "50% 45%", chat_max_width_px: 880, bubble_radius_px: 18,
          font_size_px: 15, show_corner_mascot: false, corner_mascot_type: "chibi", corner_mascot_size: 112,
          corner_mascot_side: "right", auto_collapse_thought: true, scrim_opacity: 0.88,
          avatar_adapter_id: "portrait_2d", avatar_manifest_id: "built_in_portrait_2d",
        },
      };
      configSignal.value = baseCfg;
      function HookHarness() {
        const hook = useAvatarStage({
          showCutoutLayer: true,
          avatarAdapterId: configSignal.value.theme_settings.avatar_adapter_id,
          avatarManifestId: configSignal.value.theme_settings.avatar_manifest_id,
          avatarManifests: manifests,
          studioCutoutUrl: "/cutout.png",
          themeSettings: configSignal.value.theme_settings,
          appearanceMode: "light",
        });
        window.stageHook = hook;
        return h("div", { ref: hook.stageContainerRef, class: "studio-cutout-layer" });
      }
      render(h(HookHarness, {}), document.getElementById("hook-mount"));
      await window.stageHook.switchTo3D();

      const noop = () => {};
      const status = { loading: false, loadedName: "首选示例服装", fps: 60, motionName: null, error: "" };
      render(h(AvatarTab, {
        page: "stage",
        config: { ...baseCfg, theme_settings: { ...baseCfg.theme_settings, avatar_adapter_id: "unity_stage", avatar_manifest_id: "demo_primary" } },
        themes: { version: 1, shared: { avatar_url: "", chibi_url: "", cutout_url: "", portrait_default: "" }, packs: [] },
        avatars: [{ id: "unity_stage", name: "Unity 6", kind: "unity_stage", enabled: true, ready: true }],
        avatarManifests: manifests,
        stageStatus: status,
        updateCfg: async () => {},
        flashStatus: noop,
        onThemesUpdated: noop,
        onPlayMotion: noop,
        onStopMotion: noop,
        onResetPose: noop,
        onTriggerCue: noop,
      }), document.getElementById("tab-mount"));

      render(h(AvatarTab, {
        page: "avatar",
        config: { ...baseCfg, theme_settings: { ...baseCfg.theme_settings, avatar_adapter_id: "mmd_3d", avatar_manifest_id: "demo_legacy_mmd" } },
        themes: { version: 1, shared: { avatar_url: "", chibi_url: "", cutout_url: "", portrait_default: "" }, packs: [] },
        avatars: [{ id: "unity_stage", name: "Unity 6", kind: "unity_stage", enabled: true, ready: true }],
        avatarManifests: manifests,
        stageStatus: status,
        updateCfg: async () => {},
        flashStatus: noop,
        onThemesUpdated: noop,
        onPlayMotion: noop,
        onStopMotion: noop,
        onResetPose: noop,
        onTriggerCue: noop,
      }), document.getElementById("tab-mmd-mount"));

      render(h(AvatarTab, {
        page: "stage",
        config: baseCfg,
        themes: { version: 1, shared: { avatar_url: "", chibi_url: "", cutout_url: "", portrait_default: "" }, packs: [] },
        avatars: [{ id: "unity_stage", name: "Unity 6", kind: "unity_stage", enabled: false, ready: false }],
        avatarManifests: manifests.filter((m) => m.adapter_id !== "unity_stage"),
        stageStatus: status,
        updateCfg: async () => {},
        flashStatus: noop,
        onThemesUpdated: noop,
        onPlayMotion: noop,
        onStopMotion: noop,
        onResetPose: noop,
        onTriggerCue: noop,
      }), document.getElementById("tab-disabled-mount"));

      const primaryManifest = manifests.find((m) => m.id === "demo_primary");
      render(h(AvatarStageControls, {
        visible: true,
        effectiveAdapterId: "unity_stage",
        has3dModels: true,
        cameraPreset: "stream_bust",
        selectedManifest: primaryManifest,
        stageManifests: manifests,
        motions: [],
        status,
        themes: null,
        studioCutoutUrl: "",
        onSelectCameraPreset: noop,
        onSwitchModel: noop,
        onPlayMotion: noop,
        onStopMotion: noop,
        onResetPose: noop,
        onTriggerCue: noop,
        onSwitchTo3D: noop,
        onSwitchTo2D: noop,
        onPatchTheme: noop,
        onThemesUpdated: noop,
        onOpenAvatarSettings: noop,
      }), document.getElementById("controls-mount"));

      render(h(AvatarTab, {
        page: "avatar",
        config: { ...baseCfg, theme_settings: { ...baseCfg.theme_settings, avatar_adapter_id: "warudo_spout", avatar_manifest_id: "demo_legacy_spout" } },
        themes: { version: 1, shared: { avatar_url: "", chibi_url: "", cutout_url: "", portrait_default: "" }, packs: [] },
        avatars: [{ id: "unity_stage", name: "Unity 6", kind: "unity_stage", enabled: true, ready: true }],
        avatarManifests: manifests,
        stageStatus: status,
        updateCfg: async () => {},
        flashStatus: noop,
        onThemesUpdated: noop,
        onPlayMotion: noop,
        onStopMotion: noop,
        onResetPose: noop,
        onTriggerCue: noop,
      }), document.getElementById("tab-warudo-mount"));

      render(h(AvatarGearPopover, {
        is3d: true,
        isWarudo: true,
        isUnityStage: false,
        cameraPreset: "stream_bust",
        selectedManifest: manifests[0],
        stageManifests: manifests,
        motions: [],
        status,
        themes: null,
        studioCutoutUrl: "",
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
      }), document.getElementById("popover-warudo-mount"));
    });

    await page.locator("#controls-mount .avatar-gear-btn").click();
    const uiBeforeClicks = await page.evaluate(() => {
      const tab = document.getElementById("tab-mount");
      const mmdTab = document.getElementById("tab-mmd-mount");
      const warudoTab = document.getElementById("tab-warudo-mount");
      const disabledTab = document.getElementById("tab-disabled-mount");
      const unityDisabledBtn = Array.from(disabledTab.querySelectorAll("button")).find((b) =>
        b.textContent.includes("Unity 3D 舞台"),
      );
      const details = tab.querySelector("details");
      const summary = details?.querySelector("summary")?.textContent?.trim();
      const topButtons = [tab, mmdTab].map(panel => panel.querySelector("button[aria-pressed]")?.textContent.trim()).filter(Boolean);
      const portraitSwitchChecked = Boolean(mmdTab.querySelector('.live-switch input[type="checkbox"]')?.checked);
      const tabUnityLinks = Array.from(tab.querySelectorAll("a")).map((a) => ({ text: a.textContent.trim(), href: a.getAttribute("href") }));
      const tabWarudoLinks = Array.from(warudoTab.querySelectorAll("a")).map((a) => ({ text: a.textContent.trim(), href: a.getAttribute("href") }));
      const pop = document.querySelector("#controls-mount .avatar-gear-popover");
      const popLinks = Array.from(pop?.querySelectorAll("a") || []).map((a) => ({ text: a.textContent.trim(), href: a.getAttribute("href") }));
      const popWarudo = document.querySelector("#popover-warudo-mount .avatar-gear-popover");
      const popWarudoLinks = Array.from(popWarudo?.querySelectorAll("a") || []).map((a) => ({ text: a.textContent.trim(), href: a.getAttribute("href") }));
      const hasSfxToggle = Boolean(pop?.querySelector('input[type="checkbox"][aria-label="互动轻音效"]'));
      const popText = pop?.textContent || "";
      const popOutfits = Array.from(pop?.querySelectorAll(".avatar-wardrobe-pop-item") || []).map((el) => ({
        id: el.getAttribute("data-outfit-id"),
        text: el.textContent?.trim() || "",
        active: el.classList.contains("is-active"),
      }));
      const tabText = tab.textContent || "";
      const mmdText = mmdTab.textContent || "";
      return {
        patchCallsCountBefore: window.patchCalls.length,
        patchPicked: window.patchCalls.at(-1)?.theme_settings?.avatar_adapter_id,
        patchManifest: window.patchCalls.at(-1)?.theme_settings?.avatar_manifest_id,
        unityDisabledWhenAbsent: Boolean(unityDisabledBtn?.disabled),
        disabledHintVisible: (disabledTab.textContent || "").includes("请先安装 3D 舞台和服装"),
        hasDetails: Boolean(details),
        detailsOpen: details?.open,
        summary,
        topButtons,
        portraitSwitchChecked,
        tabUnityLinks,
        tabWarudoLinks,
        popLinks,
        popWarudoLinks,
        hasSfxToggle,
        hasCamPreset: popText.includes("镜头"),
        hasMmdGags: popText.includes("表情与动作彩蛋"),
        popHeadText: pop?.querySelector(".avatar-pop-head")?.textContent || "",
        hasPopGrid: Boolean(pop?.querySelector(".avatar-wardrobe-pop-grid")),
        popOutfits,
        hasPopPhysicsQuick: popText.includes("完整") && popText.includes("轻量") && popText.includes("关闭"),
        hasPopManageBtn: popText.includes("管理衣橱"),
        tabText,
        mmdText,
        hasVrmInput: Boolean(tab.querySelector('input[type="file"][accept*=".vrm"]')),
      };
    });
    assert.equal(uiBeforeClicks.patchPicked, "unity_stage", "switchTo3D() must prioritize unity_stage over warudo_spout and mmd_3d");
    assert.equal(uiBeforeClicks.patchManifest, "demo_primary", "switchTo3D() must default to demo_primary");
    assert.equal(uiBeforeClicks.unityDisabledWhenAbsent, true);
    assert.equal(uiBeforeClicks.disabledHintVisible, true);
    assert.equal(uiBeforeClicks.hasDetails, false);
    assert.equal(uiBeforeClicks.portraitSwitchChecked, true);
    assert.ok(uiBeforeClicks.topButtons.includes("正在使用 Unity 3D 舞台"));
    assert.deepEqual(uiBeforeClicks.tabUnityLinks, [{ text: "只看透明角色", href: "?stage=character" }]);
    assert.deepEqual(uiBeforeClicks.tabWarudoLinks, []);
    assert.deepEqual(uiBeforeClicks.popLinks, [{ text: "只看透明角色", href: "?stage=character" }]);
    assert.deepEqual(uiBeforeClicks.popWarudoLinks, []);
    assert.equal(uiBeforeClicks.hasSfxToggle, true);
    assert.equal(uiBeforeClicks.hasCamPreset, true);
    assert.equal(uiBeforeClicks.hasMmdGags, false, "Streamed unity_stage popover must omit MMD-only VMD gags");

    // Assertion 4 checks on AvatarGearPopover in unity_stage mode
    assert.ok(uiBeforeClicks.popHeadText.includes("3D 衣橱"), "Popover header must say 3D 衣橱");
    assert.equal(uiBeforeClicks.hasPopGrid, true, "Popover must render 3-col thumbnail wardrobe grid");
    assert.ok(uiBeforeClicks.popOutfits.length >= 4, "Popover wardrobe grid must list unity outfits");
    assert.equal(uiBeforeClicks.popOutfits.at(-1)?.id, "demo_reference", "demo_reference must appear last");
    assert.ok(uiBeforeClicks.popOutfits.at(-1)?.text.includes("参考服装"), "demo_reference must have 参考服装 tag");
    assert.equal(uiBeforeClicks.popOutfits.find((o) => o.id === "demo_primary")?.active, true);
    assert.equal(uiBeforeClicks.hasPopPhysicsQuick, true, "Popover must show 完整 / 轻量 / 关闭 quick toggles");
    assert.equal(uiBeforeClicks.hasPopManageBtn, true, "Popover must show 管理衣橱 -> button");

    await page.locator("#controls-mount .avatar-gear-popover button", { hasText: "半身" }).click();
    await page.locator("#controls-mount .avatar-gear-popover button", { hasText: "轻量" }).click();
    await page.waitForTimeout(40);
    const popOverrideCheck = await page.evaluate(() => ({
      overridePatches: window.overridePatchCalls,
      configPatchCount: window.patchCalls.length,
    }));
    assert.equal(popOverrideCheck.configPatchCount, uiBeforeClicks.patchCallsCountBefore, "Popover quick toggles must NEVER patch /api/config");
    assert.ok(
      popOverrideCheck.overridePatches.some((c) => c.outfitId === "demo_primary" && c.patch.camera_preset === "bust"),
      "Popover camera toggle must PATCH /api/stage/outfits/{id}/overrides",
    );
    assert.ok(
      popOverrideCheck.overridePatches.some((c) => c.outfitId === "demo_primary" && c.patch.physics_mode === "lite"),
      "Popover physics toggle must PATCH /api/stage/outfits/{id}/overrides",
    );

    // Close popover before interacting with #tab-mount (in unstyled test HTML, closing popover shifts flow below #controls-mount)
    await page.keyboard.press("Escape");
    await page.waitForTimeout(30);

    // Assertion 5 checks on AvatarTab (2A hiding MMD controls in unity_stage, series filter, .vrm upload, reset, MMD preserved)
    for (const mmdLabel of [
      "手臂自然下垂角度", "三渲二描边粗细", "胸腔呼吸幅度", "待机微晃与歪头幅度",
      "自然眨眼频率", "眼动与转头跟随强度", "5元音口型开合增益", "说话重音点头幅度",
      "二创整活表情权重", "三渲二描边", "二创整活表情",
    ]) {
      assert.equal(uiBeforeClicks.tabText.includes(mmdLabel), false, `Unity AvatarTab must hide MMD-only control: ${mmdLabel}`);
    }
    for (const expectedUnityText of [
      "全部", "天文馆", "经典", "日常与朋克", "舞台", "自定义",
      "恢复服装默认", "镜头", "衣摆和头发",
      "左右位置", "上下位置", "镜头远近", "灯光亮度", "摆动硬度",
      "舞台画质", "隐藏时暂停", "看向鼠标",
    ]) {
      assert.ok(uiBeforeClicks.tabText.includes(expectedUnityText), `Unity AvatarTab must show ${expectedUnityText}`);
    }
    assert.equal(uiBeforeClicks.hasVrmInput, true, "Unity AvatarTab must include .vrm file upload input");

    // Verify 日常与朋克 filter matches both daily and punk outfits
    await page.locator("#tab-mount .avatar-series-pills button", { hasText: "日常与朋克" }).click();
    await page.locator("#tab-mount .avatar-series-pills button.is-active", { hasText: "日常与朋克" }).waitFor();
    const filteredCards = await page.evaluate(() =>
      Array.from(document.querySelectorAll("#tab-mount .avatar-wardrobe-card")).map((el) => el.getAttribute("data-outfit-id")),
    );
    assert.deepEqual(filteredCards.sort(), ["demo_daily", "demo_punk"], "日常与朋克 filter must match both daily and punk");
    await page.locator("#tab-mount .avatar-series-pills button", { hasText: "全部" }).click();
    await page.locator("#tab-mount .avatar-series-pills button.is-active", { hasText: "全部" }).waitFor();

    // Verify useAvatarStage synced --unity-offset-x/y onto #hook-mount .unity-stage-canvas before reset, and OutfitThumb monogram fallback
    const preResetVars = await page.evaluate(() => {
      const c = document.querySelector("#hook-mount .unity-stage-canvas");
      const userCardMonogram = document.querySelector('#tab-mount [data-outfit-id="user_old_abcd"] .avatar-outfit-monogram')?.textContent?.trim();
      return {
        x: c?.style.getPropertyValue("--unity-offset-x"),
        y: c?.style.getPropertyValue("--unity-offset-y"),
        userCardMonogram,
      };
    });
    assert.equal(preResetVars.x, "16%");
    assert.equal(preResetVars.y, "-4%");
    assert.equal(preResetVars.userCardMonogram, "自", "Outfit without thumb_url must show monogram fallback");

    // Verify invalid file rejection and valid .vrm upload + 恢复服装默认 button
    await page.evaluate(() => {
      const input = document.querySelector('#tab-mount input[type="file"][accept*=".vrm"]');
      const badDt = new DataTransfer();
      badDt.items.add(new File(["bad"], "bad.pmx", { type: "application/octet-stream" }));
      input.files = badDt.files;
      input.dispatchEvent(new Event("change", { bubbles: true }));
    });
    await page.waitForTimeout(30);
    assert.equal(await page.evaluate(() => window.uploadCalls.length), 0, "Non-.vrm file must be rejected on client before upload");

    await page.evaluate(() => {
      const input = document.querySelector('#tab-mount input[type="file"][accept*=".vrm"]');
      const goodDt = new DataTransfer();
      goodDt.items.add(new File([new Uint8Array([0x67, 0x6c, 0x54, 0x46])], "demo.vrm", { type: "application/octet-stream" }));
      input.files = goodDt.files;
      input.dispatchEvent(new Event("change", { bubbles: true }));
    });
    await page.waitForTimeout(60);
    assert.equal(await page.evaluate(() => window.uploadCalls.length), 1, "Valid .vrm file must POST /api/stage/outfits/upload");

    await page.locator("#tab-mount button", { hasText: "恢复服装默认" }).click();
    await page.waitForTimeout(40);
    const resetCheck = await page.evaluate(() => {
      const c = document.querySelector("#hook-mount .unity-stage-canvas");
      return {
        calls: window.overrideDeleteCalls,
        x: c?.style.getPropertyValue("--unity-offset-x"),
        y: c?.style.getPropertyValue("--unity-offset-y"),
      };
    });
    assert.ok(resetCheck.calls.length >= 1, "恢复服装默认 must call DELETE /api/stage/outfits/{id}/overrides");
    assert.equal(resetCheck.x, "22%", "Reset must immediately sync --unity-offset-x back to 22%");
    assert.equal(resetCheck.y, "0%", "Reset must immediately sync --unity-offset-y back to 0%");

    // Verify 2-step delete button on user-uploaded outfit calls DELETE /api/stage/outfits/{id}
    const userDelBtn = page.locator('#tab-mount [data-outfit-id="user_old_abcd"] button', { hasText: "删除" });
    await userDelBtn.click();
    await page.locator('#tab-mount [data-outfit-id="user_old_abcd"] button', { hasText: "确认删除" }).waitFor();
    assert.equal(await page.evaluate(() => window.outfitDeleteCalls.length), 0, "First click must arm delete without deleting");
    await page.locator('#tab-mount [data-outfit-id="user_old_abcd"] button', { hasText: "确认删除" }).click();
    await page.waitForTimeout(40);
    assert.deepEqual(
      await page.evaluate(() => window.outfitDeleteCalls),
      [{ outfitId: "user_old_abcd" }],
      "Second click must call DELETE /api/stage/outfits/{id}",
    );

    // Verify MMD-only controls are preserved when switching back to mmd_3d mode
    for (const mmdLabel of [
      "手臂自然下垂角度", "三渲二描边粗细", "胸腔呼吸幅度",
      "5元音口型开合增益", "三渲二描边", "二创整活表情", "表情与舞蹈动作彩蛋实测台",
    ]) {
      assert.equal(uiBeforeClicks.mmdText.includes(mmdLabel), false, `Retired adapter must omit MMD control: ${mmdLabel}`);
    }
  } finally {
    await browser.close();
  }
});

test("Final fix regressions: App/AvatarGearPopover rollback, AvatarTab race guards, CharacterOutput non-Unity fallback", async () => {
  const bundleCode = await buildTestBundle();
  const validQoiBytes = Array.from(buildSolidQoi(16, 16, 255, 170, 0, 204));
  const browser = await chromium.launch({ channel: "chrome", headless: true });
  try {
    const page = await browser.newPage({ viewport: { width: 1280, height: 800 } });
    await page.route("http://127.0.0.1/unity-stage-regressions*", (route) => route.fulfill({
      status: 200,
      contentType: "text/html",
      body: `<!doctype html><html><body>
        <div id="app-mount"></div>
        <div id="pop-direct-mount"></div>
        <div class="app-shell">
          <div id="race-hook-mount"></div>
          <div id="race-tab-mount"></div>
        </div>
        <div id="char-out"></div>
      </body></html>`,
    }));

    await page.goto("http://127.0.0.1/unity-stage-regressions");
    await page.evaluate((qoiArr) => {
      window.validQoiBuffer = new Uint8Array(qoiArr).buffer;
      window.sockets = [];
      window.unhandledRejections = [];
      window.addEventListener("unhandledrejection", (ev) => {
        window.unhandledRejections.push(String(ev.reason));
      });

      const defaultTuning = {
        camera_preset: "stream_bust",
        offset_x_pct: 22,
        offset_y_pct: 0,
        zoom_scale: 1,
        light_intensity: 1,
        physics_mode: "full",
        physics_stiffness: 1,
      };
      window.seedManifests = [
        {
          id: "demo_primary", adapter_id: "unity_stage", name: "首选示例服装", version: "1", model_url: "",
          builtin: true, source: "builtin", series: "planetarium", available: true, vram_budget_mb: 550, recommended: true,
          thumb_url: "/api/stage/outfits/demo_primary/thumb", has_override: true,
          default_tuning: { ...defaultTuning }, tuning: { ...defaultTuning, offset_x_pct: 16, offset_y_pct: -4 },
        },
        {
          id: "demo_daily", adapter_id: "unity_stage", name: "日常示例服装", version: "1", model_url: "",
          builtin: true, source: "builtin", series: "daily", available: true, vram_budget_mb: 550, recommended: false,
          thumb_url: "/api/stage/outfits/demo_daily/thumb", has_override: false,
          default_tuning: { ...defaultTuning }, tuning: { ...defaultTuning },
        },
        {
          id: "user_old_abcd", adapter_id: "unity_stage", name: "测试自传A", version: "1", model_url: "",
          builtin: false, source: "user", series: "custom", available: true, vram_budget_mb: 550, recommended: false,
          thumb_url: "", has_override: false,
          default_tuning: { ...defaultTuning, offset_x_pct: 12, offset_y_pct: -2 },
          tuning: { ...defaultTuning, offset_x_pct: 12, offset_y_pct: -2 },
        },
        {
          id: "user_pend_efgh", adapter_id: "unity_stage", name: "测试自传B", version: "1", model_url: "",
          builtin: false, source: "user", series: "custom", available: true, vram_budget_mb: 550, recommended: false,
          thumb_url: "", has_override: false,
          default_tuning: { ...defaultTuning, offset_x_pct: 8, offset_y_pct: 0 },
          tuning: { ...defaultTuning, offset_x_pct: 8, offset_y_pct: 0 },
        },
      ];
      window.outfitsMock = window.seedManifests.map((m) => ({
        ...m,
        default_tuning: { ...m.default_tuning },
        tuning: { ...m.tuning },
      }));
      window.configMock = {
        version: 1,
        active_provider_id: "p",
        active_model_id: "m",
        summarizer_provider_id: "p",
        summarizer_model_id: "m",
        active_preset_id: "pre",
        active_character_id: "ch",
        active_theme_id: "light",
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
          show_studio_cutout: true,
          show_corner_mascot: false,
          corner_mascot_type: "chibi",
          corner_mascot_size: 112,
          corner_mascot_side: "right",
          auto_collapse_thought: true,
          scrim_opacity: 0.88,
          avatar_adapter_id: "unity_stage",
          avatar_manifest_id: "demo_primary",
        },
        voice_settings: {},
        memory_settings: {},
        quick_replies: [],
        providers: [],
      };
      window.stageStatusMock = { available: true };
      window.failNextOverridePatch = false;
      window.holdOverridePatch = false;
      window.heldOverridePatches = [];
      window.overridePatchCalls = [];

      window.fetch = async (url, init) => {
        const u = String(url);
        const method = String(init?.method || "GET").toUpperCase();
        if (u.includes("/api/stage/status")) {
          return new Response(JSON.stringify(window.stageStatusMock), { status: 200, headers: { "Content-Type": "application/json" } });
        }
        if (u.includes("/api/themes")) {
          return new Response(JSON.stringify({ version: 1, shared: { avatar_url: "/a.png", chibi_url: "/c.png", cutout_url: "/cut.png", portrait_default: "/p.png" }, packs: [] }), {
            status: 200, headers: { "Content-Type": "application/json" },
          });
        }
        if (u.includes("/api/health")) {
          return new Response(JSON.stringify({ ok: true, is_ascii_path: true, asr_ready: false }), {
            status: 200, headers: { "Content-Type": "application/json" },
          });
        }
        if (u.includes("/api/sessions")) {
          return new Response(JSON.stringify({ sessions: [] }), { status: 200, headers: { "Content-Type": "application/json" } });
        }
        if (u.includes("/api/attachments/capabilities")) {
          return new Response(JSON.stringify({ max_size_mb: 10, accept: "", extensions: [], parsers: [] }), {
            status: 200, headers: { "Content-Type": "application/json" },
          });
        }
        if (u.includes("/api/avatars")) {
          return new Response(JSON.stringify({
            adapters: [{ id: "unity_stage", name: "Unity 6", kind: "unity_stage", enabled: true, ready: true }],
            manifests: window.outfitsMock,
          }), { status: 200, headers: { "Content-Type": "application/json" } });
        }
        if (u.includes("/api/config") && method === "GET") {
          return new Response(JSON.stringify(window.configMock), { status: 200, headers: { "Content-Type": "application/json" } });
        }
        if (u.includes("/api/config") && method === "PATCH") {
          const body = JSON.parse(String(init?.body || "{}"));
          window.configMock = { ...window.configMock, theme_settings: { ...window.configMock.theme_settings, ...(body.theme_settings || {}) } };
          return new Response(JSON.stringify(window.configMock), { status: 200, headers: { "Content-Type": "application/json" } });
        }
        if (u.includes("/api/stage/outfits/") && u.split("?")[0].endsWith("/overrides") && method === "PATCH") {
          const match = u.match(/\/api\/stage\/outfits\/([^/]+)\/overrides/);
          const outfitId = decodeURIComponent(match?.[1] || "");
          const patch = JSON.parse(String(init?.body || "{}"));
          window.overridePatchCalls.push({ outfitId, patch });
          if (window.failNextOverridePatch) {
            window.failNextOverridePatch = false;
            return new Response(JSON.stringify({ detail: "simulated override failure" }), {
              status: 500, headers: { "Content-Type": "application/json" },
            });
          }
          const makeResp = () => {
            const base = window.outfitsMock.find((o) => o.id === outfitId) || {
              id: outfitId,
              name: outfitId,
              series: "custom",
              format: "vrm",
              body_type: "standard",
              default_stance: "seated",
              source: outfitId.startsWith("user_") ? "user" : "builtin",
              recommended: false,
              thumb_url: "",
              default_tuning: { ...defaultTuning },
              tuning: { ...defaultTuning },
            };
            const next = {
              ...base,
              has_override: true,
              tuning: { ...(base.default_tuning || {}), ...(base.tuning || {}), ...patch },
            };
            if (window.outfitsMock.some((o) => o.id === outfitId)) {
              window.outfitsMock = window.outfitsMock.map((o) => (o.id === outfitId ? next : o));
            }
            return new Response(JSON.stringify({ outfit: next }), { status: 200, headers: { "Content-Type": "application/json" } });
          };
          if (window.holdOverridePatch) {
            return new Promise((resolve) => {
              window.heldOverridePatches.push({ outfitId, resolve: () => resolve(makeResp()) });
            });
          }
          return makeResp();
        }
        if (u.includes("/api/stage/outfits/") && u.split("?")[0].endsWith("/overrides") && method === "DELETE") {
          const match = u.match(/\/api\/stage\/outfits\/([^/]+)\/overrides/);
          const outfitId = decodeURIComponent(match?.[1] || "");
          const base = window.outfitsMock.find((o) => o.id === outfitId);
          const next = { ...base, has_override: false, tuning: { ...(base.default_tuning || {}) } };
          window.outfitsMock = window.outfitsMock.map((o) => (o.id === outfitId ? next : o));
          return new Response(JSON.stringify({ outfit: next }), { status: 200, headers: { "Content-Type": "application/json" } });
        }
        if (u.includes("/api/stage/outfits/") && method === "DELETE") {
          const match = u.match(/\/api\/stage\/outfits\/([^/?]+)/);
          const outfitId = decodeURIComponent(match?.[1] || "");
          window.outfitsMock = window.outfitsMock.filter((o) => o.id !== outfitId);
          return new Response(JSON.stringify({ ok: true, deleted_id: outfitId, active_outfit_id: "demo_primary" }), {
            status: 200, headers: { "Content-Type": "application/json" },
          });
        }
        return new Response("{}", { status: 200, headers: { "Content-Type": "application/json" } });
      };

      class MockWebSocket {
        static CONNECTING = 0;
        static OPEN = 1;
        static CLOSING = 2;
        static CLOSED = 3;
        constructor(url) {
          this.url = String(url);
          this.readyState = 1;
          this.binaryType = "blob";
          this.sent = [];
          window.sockets.push(this);
          setTimeout(() => { if (this.readyState === 1) this.onopen?.(); }, 0);
        }
        send(payload) {
          this.sent.push(payload);
          if (this.url.endsWith("/api/stage/stream") && payload === "frame") {
            setTimeout(() => {
              if (this.readyState === 1) this.onmessage?.({ data: window.validQoiBuffer });
            }, 10);
          }
        }
        close() {
          this.readyState = 3;
          this.onclose?.();
        }
      }
      window.WebSocket = MockWebSocket;
    }, validQoiBytes);

    await page.evaluate(installCharacterApiFixture);
    await page.addScriptTag({ content: bundleCode });

    // Regression (a): App.tsx promise propagation + AvatarGearPopover error rollback on rejected PATCH.
    await page.evaluate(() => {
      const { h, render, App } = window.UnityStageBundle;
      render(h(App, {}), document.getElementById("app-mount"));
    });
    await page.locator("#app-mount .avatar-gear-btn").waitFor();
    await page.locator("#app-mount .avatar-gear-btn").click();
    await page.locator("#app-mount .avatar-gear-popover button", { hasText: "直播近景" }).waitFor();

    await page.evaluate(() => { window.failNextOverridePatch = true; });
    await page.locator("#app-mount .avatar-gear-popover button", { hasText: "半身" }).click();
    await page.waitForTimeout(60);

    const appRollbackCheck = await page.evaluate(() => {
      const pop = document.querySelector("#app-mount .avatar-gear-popover");
      const btnStream = Array.from(pop?.querySelectorAll("button") || []).find((b) => b.textContent?.trim() === "直播近景");
      const btnBust = Array.from(pop?.querySelectorAll("button") || []).find((b) => b.textContent?.trim() === "半身");
      return {
        streamPressed: btnStream?.getAttribute("aria-pressed"),
        bustPressed: btnBust?.getAttribute("aria-pressed"),
        bustActiveClass: btnBust?.classList.contains("is-active"),
        unhandledRejections: window.unhandledRejections,
      };
    });
    assert.equal(appRollbackCheck.unhandledRejections.length, 0, "App.tsx must propagate Promise so AvatarGearPopover catches rejection without unhandledrejection");
    assert.equal(appRollbackCheck.streamPressed, "true", "AvatarGearPopover must roll back active camera toggle to 直播近景");
    assert.equal(appRollbackCheck.bustPressed, "false", "Failed toggle 半身 must roll back aria-pressed to false");
    assert.equal(appRollbackCheck.bustActiveClass, false, "Failed toggle 半身 must not retain is-active");

    // Unmount App cleanly before rendering standalone Popover, AvatarTab & CharacterOutput regression harnesses.
    await page.evaluate(() => {
      const { render } = window.UnityStageBundle;
      render(null, document.getElementById("app-mount"));
    });

    // Also verify direct AvatarGearPopover onPatchOutfitOverrides returning rejected Promise rolls back physics toggle.
    await page.evaluate(async () => {
      const { h, render, AvatarGearPopover } = window.UnityStageBundle;
      const noop = () => {};
      window.directPatchReturn = null;
      render(h(AvatarGearPopover, {
        is3d: true,
        isWarudo: false,
        isUnityStage: true,
        cameraPreset: "stream_bust",
        physicsMode: "full",
        selectedManifest: window.seedManifests[0],
        stageManifests: window.seedManifests,
        motions: [],
        status: { loading: false, loadedName: "首选示例服装", fps: 60, motionName: null, error: "" },
        themes: null,
        studioCutoutUrl: "",
        onSelectCameraPreset: noop,
        onPatchOutfitOverrides: () => {
          const p = Promise.reject(new Error("direct reject"));
          window.directPatchReturn = p;
          return p;
        },
        onSwitchModel: noop,
        onPlayMotion: noop,
        onStopMotion: noop,
        onResetPose: noop,
        onTriggerCue: noop,
        onPatchTheme: noop,
        onThemesUpdated: noop,
        onOpenAvatarSettings: noop,
        onClose: noop,
      }), document.getElementById("pop-direct-mount"));
    });
    await page.locator("#pop-direct-mount button", { hasText: "轻量" }).click();
    await page.waitForTimeout(30);
    const directRollback = await page.evaluate(() => {
      const pop = document.querySelector("#pop-direct-mount");
      const btnFull = Array.from(pop?.querySelectorAll("button") || []).find((b) => b.textContent?.trim() === "完整");
      const btnLite = Array.from(pop?.querySelectorAll("button") || []).find((b) => b.textContent?.trim() === "轻量");
      return {
        returnedPromise: window.directPatchReturn instanceof Promise,
        fullPressed: btnFull?.getAttribute("aria-pressed"),
        litePressed: btnLite?.getAttribute("aria-pressed"),
        unhandledRejections: window.unhandledRejections,
      };
    });
    assert.equal(directRollback.returnedPromise, true);
    assert.equal(directRollback.fullPressed, "true");
    assert.equal(directRollback.litePressed, "false");
    assert.equal(directRollback.unhandledRejections.length, 0);

    // Unmount Popover cleanly before running AvatarTab & CharacterOutput regression harnesses.
    await page.evaluate(() => {
      const { render } = window.UnityStageBundle;
      render(null, document.getElementById("pop-direct-mount"));
    });

    // Regression (b): AvatarTab in-flight PATCH resolving after switch / reset / delete never overwrites CSS offsets or resurrects deleted outfit.
    await page.evaluate(() => {
      const { h, render, AvatarTab, useAvatarStage, configSignal, avatarManifestsSignal } = window.UnityStageBundle;
      avatarManifestsSignal.value = window.seedManifests.map((m) => ({
        ...m,
        default_tuning: { ...m.default_tuning },
        tuning: { ...m.tuning },
      }));
      configSignal.value = {
        ...window.configMock,
        theme_settings: { ...window.configMock.theme_settings, avatar_adapter_id: "unity_stage", avatar_manifest_id: "demo_primary" },
      };
      function RaceHarness() {
        const cfg = configSignal.value;
        const manifests = avatarManifestsSignal.value;
        const hook = useAvatarStage({
          showCutoutLayer: true,
          avatarAdapterId: cfg.theme_settings.avatar_adapter_id,
          avatarManifestId: cfg.theme_settings.avatar_manifest_id,
          avatarManifests: manifests,
          studioCutoutUrl: "/cut.png",
          themeSettings: cfg.theme_settings,
          appearanceMode: "light",
        });
        const updateCfg = async (patch) => {
          const next = { ...configSignal.value, theme_settings: { ...configSignal.value.theme_settings, ...(patch.theme_settings || {}) } };
          configSignal.value = next;
          return next;
        };
        return { hook, cfg, manifests, updateCfg };
      }
      function MountBoth() {
        const { hook, cfg, manifests, updateCfg } = RaceHarness();
        const noop = () => {};
        return h("div", null,
          h("div", { ref: hook.stageContainerRef, class: "studio-cutout-layer" }),
          h(AvatarTab, {
            page: "stage",
            config: cfg,
            themes: { version: 1, shared: { avatar_url: "", chibi_url: "", cutout_url: "", portrait_default: "" }, packs: [] },
            avatars: [{ id: "unity_stage", name: "Unity 6", kind: "unity_stage", enabled: true, ready: true }],
            avatarManifests: manifests,
            stageStatus: hook.stageStatus,
            updateCfg,
            flashStatus: noop,
            onThemesUpdated: noop,
            onPlayMotion: noop,
            onStopMotion: noop,
            onResetPose: noop,
            onTriggerCue: noop,
          }),
        );
      }
      render(h(MountBoth, {}), document.getElementById("race-tab-mount"));
    });
    await page.locator("#race-tab-mount .unity-stage-canvas").waitFor();

    // Helper inside browser to drive the 左右位置 range input
    // Case b1: Switch outfit while debounced PATCH for demo_primary is in flight
    await page.evaluate(() => {
      window.overridePatchCalls.length = 0;
      window.heldOverridePatches.length = 0;
      window.holdOverridePatch = true;
      const label = Array.from(document.querySelectorAll("#race-tab-mount label.field-label")).find((el) =>
        el.textContent?.includes("左右位置"),
      );
      const input = label?.querySelector('input[type="range"]');
      input.value = "-18";
      input.dispatchEvent(new Event("input", { bubbles: true }));
    });
    await page.waitForTimeout(260);
    assert.equal(await page.evaluate(() => window.heldOverridePatches.length), 1, "Debounced PATCH must be in flight");
    await page.locator('#race-tab-mount [data-outfit-id="demo_daily"] .avatar-wardrobe-card-main').click();
    await page.waitForTimeout(30);
    await page.evaluate(() => {
      window.holdOverridePatch = false;
      window.heldOverridePatches.shift()?.resolve();
    });
    await page.waitForTimeout(40);
    const afterSwitchVars = await page.evaluate(() => {
      const c = document.querySelector("#race-tab-mount .unity-stage-canvas");
      return { x: c?.style.getPropertyValue("--unity-offset-x"), y: c?.style.getPropertyValue("--unity-offset-y") };
    });
    assert.equal(afterSwitchVars.x, "22%", "Stale in-flight PATCH after outfit switch must NOT overwrite --unity-offset-x");
    assert.equal(afterSwitchVars.y, "0%", "Stale in-flight PATCH after outfit switch must NOT overwrite --unity-offset-y");

    // Case b2: Reset outfit defaults while debounced PATCH for demo_daily is in flight
    await page.evaluate(() => {
      window.heldOverridePatches.length = 0;
      window.holdOverridePatch = true;
      const label = Array.from(document.querySelectorAll("#race-tab-mount label.field-label")).find((el) =>
        el.textContent?.includes("左右位置"),
      );
      const input = label?.querySelector('input[type="range"]');
      input.value = "-25";
      input.dispatchEvent(new Event("input", { bubbles: true }));
    });
    await page.waitForTimeout(260);
    assert.equal(await page.evaluate(() => window.heldOverridePatches.length), 1, "Debounced PATCH before reset must be in flight");
    await page.evaluate(() => { window.holdOverridePatch = false; });
    await page.locator("#race-tab-mount button", { hasText: "恢复服装默认" }).click();
    await page.waitForTimeout(40);
    await page.evaluate(() => {
      window.heldOverridePatches.shift()?.resolve();
    });
    await page.waitForTimeout(40);
    const afterResetCheck = await page.evaluate(() => {
      const c = document.querySelector("#race-tab-mount .unity-stage-canvas");
      const label = Array.from(document.querySelectorAll("#race-tab-mount label.field-label")).find((el) =>
        el.textContent?.includes("左右位置"),
      );
      return {
        x: c?.style.getPropertyValue("--unity-offset-x"),
        sliderVal: label?.querySelector('input[type="range"]')?.value,
      };
    });
    assert.equal(afterResetCheck.x, "22%", "Stale in-flight PATCH resolving after reset must NOT overwrite --unity-offset-x");
    assert.equal(afterResetCheck.sliderVal, "22", "Stale in-flight PATCH resolving after reset must NOT revert slider value");

    // Case b3: Delete user outfit while debounced PATCH is in flight (must NOT resurrect or touch CSS offsets)
    await page.locator('#race-tab-mount [data-outfit-id="user_old_abcd"] .avatar-wardrobe-card-main').click();
    await page.waitForTimeout(30);
    await page.evaluate(() => {
      window.heldOverridePatches.length = 0;
      window.holdOverridePatch = true;
      const label = Array.from(document.querySelectorAll("#race-tab-mount label.field-label")).find((el) =>
        el.textContent?.includes("左右位置"),
      );
      const input = label?.querySelector('input[type="range"]');
      input.value = "-30";
      input.dispatchEvent(new Event("input", { bubbles: true }));
    });
    await page.waitForTimeout(260);
    assert.equal(await page.evaluate(() => window.heldOverridePatches.length), 1, "Debounced PATCH on user outfit must be in flight");
    await page.evaluate(() => { window.holdOverridePatch = false; });
    await page.locator('#race-tab-mount [data-outfit-id="user_old_abcd"] button', { hasText: "删除" }).click();
    await page.locator('#race-tab-mount [data-outfit-id="user_old_abcd"] button', { hasText: "确认删除" }).click();
    await page.waitForTimeout(40);
    await page.evaluate(() => {
      window.heldOverridePatches.shift()?.resolve();
    });
    await page.waitForTimeout(40);
    const afterDeleteCheck = await page.evaluate(() => {
      const { avatarManifestsSignal } = window.UnityStageBundle;
      const c = document.querySelector("#race-tab-mount .unity-stage-canvas");
      return {
        domCount: document.querySelectorAll('#race-tab-mount [data-outfit-id="user_old_abcd"]').length,
        storeHasDeleted: avatarManifestsSignal.value.some((m) => m.id === "user_old_abcd"),
        x: c?.style.getPropertyValue("--unity-offset-x"),
        y: c?.style.getPropertyValue("--unity-offset-y"),
      };
    });
    assert.equal(afterDeleteCheck.domCount, 0, "Stale PATCH after delete must NOT resurrect deleted outfit in AvatarTab DOM");
    assert.equal(afterDeleteCheck.storeHasDeleted, false, "Stale PATCH after delete must NOT resurrect deleted outfit in store");
    assert.equal(afterDeleteCheck.x, "16%", "Stale PATCH after delete must NOT overwrite fallback --unity-offset-x");
    assert.equal(afterDeleteCheck.y, "-4%", "Stale PATCH after delete must NOT overwrite fallback --unity-offset-y");

    // Case b4: Delete cancels pending (not-yet-fired) debounced PATCH timer so no PATCH fires at all
    await page.locator('#race-tab-mount [data-outfit-id="user_pend_efgh"] .avatar-wardrobe-card-main').click();
    await page.waitForTimeout(30);
    await page.evaluate(() => {
      window.overridePatchCalls.length = 0;
      const label = Array.from(document.querySelectorAll("#race-tab-mount label.field-label")).find((el) =>
        el.textContent?.includes("左右位置"),
      );
      const input = label?.querySelector('input[type="range"]');
      input.value = "-11";
      input.dispatchEvent(new Event("input", { bubbles: true }));
    });
    await page.locator('#race-tab-mount [data-outfit-id="user_pend_efgh"] button', { hasText: "删除" }).click();
    await page.locator('#race-tab-mount [data-outfit-id="user_pend_efgh"] button', { hasText: "确认删除" }).click();
    await page.waitForTimeout(280);
    assert.equal(
      await page.evaluate(() => window.overridePatchCalls.some((c) => c.outfitId === "user_pend_efgh")),
      false,
      "handleDeleteUserOutfit must cancel pending debounced PATCH timer before sending",
    );

    // Regression (c): CharacterOutput with avatar_adapter_id === "mmd_3d" ("demo_legacy_mmd") defaults to "demo_primary".
    await page.evaluate(() => {
      const { h, render, CharacterOutput } = window.UnityStageBundle;
      render(null, document.getElementById("race-tab-mount"));
      window.sockets.length = 0;
      window.stageStatusMock = { available: true };
      window.configMock = {
        theme_settings: {
          avatar_adapter_id: "mmd_3d",
          avatar_manifest_id: "demo_legacy_mmd",
        },
      };
      render(h(CharacterOutput, {}), document.getElementById("char-out"));
    });
    await page.waitForTimeout(80);
    const charMmdFallback = await page.evaluate(() => {
      const controlSock = window.sockets.find((s) => s.url.endsWith("/api/stage/ws"));
      return controlSock ? controlSock.sent.map((s) => JSON.parse(s)) : [];
    });
    assert.ok(
      charMmdFallback.some((m) => m.type === "load_outfit" && m.outfit_id === "demo_primary"),
      "CharacterOutput must default to demo_primary when saved adapter is mmd_3d",
    );
    assert.equal(
      charMmdFallback.some((m) => m.type === "load_outfit" && m.outfit_id === "demo_legacy_mmd"),
      false,
      "CharacterOutput must NOT emit load_outfit with non-Unity manifest demo_legacy_mmd",
    );
  } finally {
    await browser.close();
  }
});

test("stream negotiates push after first draw, debounces physical viewport, and invalidates pending bitmaps", async t => {
  const {runInNewContext} = await import("node:vm");
  const {outputFiles} = await frontendRequire("esbuild").build({
    entryPoints: [fileURLToPath(new URL("frontend/src/avatar/UnityStageAdapter.ts", root))],
    bundle: true, write: false, format: "iife", globalName: "Stage",
  });
  const resolutions = [];
  const win = Object.assign(new EventTarget(), {
    location: new URL("http://localhost/"), devicePixelRatio: 2,
    setTimeout, clearTimeout, setInterval, clearInterval,
    matchMedia(media) {
      const query = Object.assign(new EventTarget(), {media, matches: false});
      if (media.includes("resolution")) resolutions.push(query);
      return query;
    },
  });
  const context = {getImageData: t.mock.fn(), clearRect: t.mock.fn(), drawImage: t.mock.fn()};
  const doc = Object.assign(new EventTarget(), {
    documentElement: Object.assign(new EventTarget(), {dataset: {}}),
    hidden: false, hasFocus: () => true,
    createElement: () => Object.assign(new EventTarget(), {
      setAttribute() {}, remove() {}, dataset: {}, getContext: () => context,
    }),
  });
  let height = 420, resize, worker;
  const container = {
    getBoundingClientRect: () => ({height}),
    replaceChildren(canvas) { canvas.parentElement = this; },
  };
  const sockets = [];
  class Socket {
    static OPEN = 1;
    readyState = 0;
    sent = [];
    constructor(url) { this.url = url.pathname; sockets.push(this); }
    send(data) { this.sent.push(data.startsWith("{") ? JSON.parse(data) : data); }
    close() { this.readyState = 3; }
  }
  const env = {
    window: win, document: doc, URL, Uint8Array, ArrayBuffer, Blob, performance, WebSocket: Socket,
    fetch: async () => Response.json({player_stats: {stream_push: true}}),
    MutationObserver: class { disconnect() {} },
    ResizeObserver: class { constructor(cb) {resize = cb;} observe() {} disconnect() {} },
    Worker: class { constructor() {worker = this;} postMessage() {} terminate() {} },
    createImageBitmap() {},
  };
  runInNewContext(outputFiles[0].text, env);
  const adapter = new env.Stage.UnityStageAdapter("avatar");
  adapter.mount(container, {portraitUrl: ""});
  t.after(() => adapter.dispose());
  const stream = sockets.find(s => s.url === "/api/stage/stream");
  stream.readyState = Socket.OPEN;
  stream.onopen();
  assert.deepEqual(stream.sent, [
    {type: "activity_state", activity: "foreground"},
    {type: "set_viewport", display_height: 840, quality_preset: "hd60"}, "frame",
  ]);
  worker.onmessage({data: {ready: true}});
  await new Promise(resolve => setImmediate(resolve));
  function startDecode() { return stream.onmessage({data: buildSolidQoi(1, 1, 0, 0, 0, 255).buffer}); }
  function finishDecode() {
    const bitmap = {width: 1, height: 1, close: t.mock.fn()};
    worker.onmessage({data: {bitmap}});
    return bitmap;
  }
  let job = startDecode();
  assert.equal(finishDecode().close.mock.callCount(), 0);
  await job;
  assert.equal(stream.sent.at(-1), "stream_push");
  job = startDecode();
  const drawn = finishDecode();
  await job;
  assert.equal(drawn.close.mock.callCount(), 1);
  assert.equal(stream.sent.at(-1), "stream_ack");

  await stream.onmessage({data: JSON.stringify({type: "frame_meta", seq: 71})});
  const tagged = startDecode();
  finishDecode();
  await tagged;
  assert.equal(stream.sent.at(-1), 'stream_ack:{"seq":71}');
  const untagged = startDecode();
  finishDecode();
  await untagged;
  assert.equal(stream.sent.at(-1), "stream_ack", "metadata applies to a single binary frame");

  const viewports = () => stream.sent.filter(m => m.type === "set_viewport").slice(1);
  resize();
  await new Promise(resolve => setTimeout(resolve, 120));
  height = 530;
  resize();
  adapter.setQualityPreset("eco30");
  await new Promise(resolve => setTimeout(resolve, 120));
  assert.equal(viewports().length, 0);
  await new Promise(resolve => setTimeout(resolve, 110));
  assert.deepEqual(viewports(), [{type: "set_viewport", display_height: 1060, quality_preset: "eco30"}]);
  const control = sockets.find(s => s.url === "/api/stage/ws");
  control.readyState = Socket.OPEN;
  adapter.updateTuning({fps_limit: 60}, "dark");
  assert.equal(control.sent.at(-1).fps_limit, 30, "night lighting must preserve the eco frame cap");
  win.dispatchEvent(new Event("blur"));
  win.dispatchEvent(new Event("focus"));
  assert.deepEqual(stream.sent.slice(-2).map(m => m.activity), ["background", "foreground"]);

  job = startDecode();
  await stream.onmessage({data: JSON.stringify({error: "offline"})});
  const sends = stream.sent.length;
  const stale = finishDecode();
  await job;
  assert.equal(context.drawImage.mock.callCount(), 4);
  assert.equal(stale.close.mock.callCount(), 1);
  assert.equal(stream.sent.length, sends);
  height = 560;
  resize();
  doc.hidden = true;
  doc.dispatchEvent(new Event("visibilitychange"));
  await new Promise(resolve => setTimeout(resolve, 230));
  assert.deepEqual(stream.sent.slice(-2), [{type: "activity_state", activity: "hidden"}, "hide"]);
  doc.hidden = false;
  doc.dispatchEvent(new Event("visibilitychange"));
  assert.deepEqual(stream.sent.slice(-3), [
    {type: "activity_state", activity: "foreground"},
    {type: "set_viewport", display_height: 1120, quality_preset: "eco30"}, "frame",
  ]);

  // Moving between displays need not trigger a CSS resize.
  for (const ratio of [1.25, 1.5]) {
    const query = resolutions.at(-1);
    assert.equal(query?.media, `(resolution: ${win.devicePixelRatio}dppx)`);
    win.devicePixelRatio = ratio;
    query.dispatchEvent(new Event("change"));
    assert.equal(getEventListeners(query, "change").length, 0);
    await new Promise(resolve => setTimeout(resolve, 230));
    assert.deepEqual(stream.sent.at(-1), {type:"set_viewport", display_height:560*ratio, quality_preset:"eco30"});
  }
  assert.equal(getEventListeners(resolutions.at(-1), "change").length, 1);
  adapter.dispose();
  assert.equal(getEventListeners(resolutions.at(-1), "change").length, 0);
});

test("decodes RIFF....WEBP frames via createImageBitmap, sends stream_mode and stream_ack, and toggles stream mode", async t => {
  const {runInNewContext} = await import("node:vm");
  const {outputFiles} = await frontendRequire("esbuild").build({
    entryPoints: [fileURLToPath(new URL("frontend/src/avatar/UnityStageAdapter.ts", root))],
    bundle: true, write: false, format: "iife", globalName: "Stage",
  });
  const win = Object.assign(new EventTarget(), {
    location: new URL("http://localhost/"), devicePixelRatio: 1,
    setTimeout, clearTimeout, setInterval, clearInterval, matchMedia: () => ({matches: false}),
  });
  const context = {getImageData: t.mock.fn(), clearRect: t.mock.fn(), drawImage: t.mock.fn(), putImageData: t.mock.fn()};
  const canvasEl = Object.assign(new EventTarget(), {
    style: { setProperty() {} },
    setAttribute() {}, remove() {}, dataset: {}, getContext: () => context,
  });
  const doc = Object.assign(new EventTarget(), {
    documentElement: Object.assign(new EventTarget(), {dataset: {}}),
    hidden: false, hasFocus: () => true,
    createElement: () => canvasEl,
  });
  const container = {
    getBoundingClientRect: () => ({height: 480}),
    replaceChildren(canvas) { canvas.parentElement = this; },
  };
  const sockets = [];
  class Socket {
    static OPEN = 1;
    readyState = 0;
    sent = [];
    constructor(url) { this.url = url.pathname; sockets.push(this); }
    send(data) { this.sent.push(data); }
    close() { this.readyState = 3; }
  }
  const decodedBitmaps = [];
  const bitmapResolvers = [];
  const createdBlobs = [];
  class MockBlob {
    constructor(parts, opts) {
      this.parts = parts;
      this.type = opts?.type || "";
      createdBlobs.push(this);
    }
  }
  const qualityEvents = [];
  const env = {
    window: win, document: doc, URL, Uint8Array, ArrayBuffer, Blob: MockBlob, performance, WebSocket: Socket,
    fetch: async () => Response.json({player_stats: {stream_push: true}}),
    MutationObserver: class { disconnect() {} },
    ResizeObserver: class { observe() {} disconnect() {} },
    Worker: undefined,
    createImageBitmap(blob) {
      assert.equal(blob.type, "image/webp");
      return new Promise((resolve) => {
        const bm = {width: 540, height: 304, close: t.mock.fn()};
        decodedBitmaps.push(bm);
        bitmapResolvers.push(() => resolve(bm));
      });
    },
  };
  runInNewContext(outputFiles[0].text, env);
  const adapter = new env.Stage.UnityStageAdapter("avatar");
  adapter.mount(container, {
    portraitUrl: "",
    remoteCompressedStream: true,
    onStreamQualityChange: (mode) => qualityEvents.push(mode),
  });
  t.after(() => adapter.dispose());

  const stream = sockets.find(s => s.url === "/api/stage/stream");
  assert.ok(stream);
  stream.readyState = Socket.OPEN;
  stream.onopen();
  assert.equal(stream.sent[0], 'stream_mode:{"format":"webp"}');
  assert.equal(stream.sent.at(-1), "frame");

  // Wait for /api/stage/status capability fetch
  await new Promise(resolve => setImmediate(resolve));

  const webpFrame = new Uint8Array([
    0x52, 0x49, 0x46, 0x46, 0x1a, 0x00, 0x00, 0x00,
    0x57, 0x45, 0x42, 0x50, 0x56, 0x50, 0x38, 0x4c,
  ]).buffer;

  // Frame 1 -> draws via copy + drawImage, closes bitmap, sends stream_push
  const job1 = stream.onmessage({data: webpFrame});
  assert.equal(bitmapResolvers.length, 1);
  bitmapResolvers.shift()();
  await job1;
  assert.equal(createdBlobs.at(-1).type, "image/webp");
  assert.equal(context.globalCompositeOperation, "copy", "copy replaces transparent pixels without a separate clear");
  assert.equal(context.drawImage.mock.callCount(), 1);
  assert.equal(context.putImageData.mock.callCount(), 0);
  assert.equal(decodedBitmaps[0].close.mock.callCount(), 1);
  assert.equal(canvasEl.dataset.frames, "1");
  assert.equal(stream.sent.at(-1), "stream_push");

  // Frame 2 -> sends stream_ack
  const job2 = stream.onmessage({data: webpFrame});
  bitmapResolvers.shift()();
  await job2;
  assert.equal(context.drawImage.mock.callCount(), 2);
  assert.equal(decodedBitmaps[1].close.mock.callCount(), 1);
  assert.equal(canvasEl.dataset.frames, "2");
  assert.equal(stream.sent.at(-1), "stream_ack");

  // Stale WebP bitmap invalidated by stream error JSON must close without drawing
  const job3 = stream.onmessage({data: webpFrame, frame_seq: 83});
  assert.equal(stream.sent.at(-1), 'stream_ack:{"seq":83}', "early WebP ACK echoes the frame sequence");
  await stream.onmessage({data: JSON.stringify({error: "busy"})});
  const sendsBeforeStale = stream.sent.length;
  bitmapResolvers.shift()();
  await job3;
  assert.equal(context.drawImage.mock.callCount(), 2);
  assert.equal(decodedBitmaps[2].close.mock.callCount(), 1);
  assert.equal(stream.sent.length, sendsBeforeStale);

  // Toggling between WebP and HD QOI emits stream_mode and notifies listener
  adapter.setStreamMode("qoi");
  assert.equal(stream.sent.at(-1), 'stream_mode:{"format":"qoi"}');
  adapter.setStreamMode("webp");
  assert.equal(stream.sent.at(-1), 'stream_mode:{"format":"webp"}');
  assert.deepEqual(qualityEvents, ["qoi", "webp"]);

  const before = stream.sent.length;
  const slow = stream.onmessage({data: webpFrame, seq: 100});
  for (let seq = 101; seq < 124; seq++) {
    const data = webpFrame.slice(0);
    new Uint8Array(data)[15] = seq;
    stream.onmessage({data, seq});
  }
  assert.equal(bitmapResolvers.length, 1, "only one decode in flight");
  bitmapResolvers.shift()();
  await slow;
  assert.equal(canvasEl.dataset.frames, "3", "completed slow frame must still be drawn");
  assert.equal(bitmapResolvers.length, 1, "only the newest pending frame survives");
  assert.equal(new Uint8Array(createdBlobs.at(-1).parts[0])[15], 123);
  bitmapResolvers.shift()();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(canvasEl.dataset.frames, "4");
  assert.ok(decodedBitmaps.every(b => b.close.mock.callCount() === 1));
  assert.deepEqual(stream.sent.slice(before), Array.from({length: 24}, (_, i) =>
    'stream_ack:' + JSON.stringify({seq: 100 + i})), "return each credit once, in arrival order");
});

test("real Chrome Playwright decodes RIFF....WEBP frames in UnityStageAdapter", async () => {
  const bundleCode = await buildTestBundle();
  const browser = await chromium.launch({ channel: "chrome", headless: true });
  try {
    const page = await browser.newPage({ viewport: { width: 800, height: 600 } });
    await page.route("http://127.0.0.1/unity-webp-test*", (route) => route.fulfill({
      status: 200,
      contentType: "text/html",
      body: '<!doctype html><html><body><div class="app-shell"><div id="stage"></div></div></body></html>',
    }));
    await page.goto("http://127.0.0.1/unity-webp-test");
    await page.addScriptTag({ content: bundleCode });
    const result = await page.evaluate(async () => {
      // Generate a real lossless/lossy RIFF....WEBP frame via browser canvas
      const src = document.createElement("canvas");
      src.width = 16;
      src.height = 16;
      const sctx = src.getContext("2d");
      sctx.fillStyle = "rgba(30, 144, 255, 1)";
      sctx.fillRect(0, 0, 16, 16);
      const webpBlob = await new Promise((resolve) => src.toBlob(resolve, "image/webp", 0.95));
      const webpBuf = await webpBlob.arrayBuffer();
      const head = new Uint8Array(webpBuf, 0, 12);
      const magic = String.fromCharCode(...head.slice(0, 4)) + String.fromCharCode(...head.slice(8, 12));

      window.fetch = async () => Response.json({ player_stats: { stream_push: true } });
      const sockets = [];
      window.WebSocket = class {
        static OPEN = 1;
        readyState = 0;
        sent = [];
        constructor(url) {
          this.url = String(url);
          sockets.push(this);
          setTimeout(() => {
            if (this.readyState === 0) {
              this.readyState = 1;
              this.onopen?.();
            }
          }, 0);
        }
        send(payload) {
          this.sent.push(payload);
          if (this.url.endsWith("/api/stage/stream") && payload === "frame") {
            setTimeout(() => {
              if (this.readyState === 1) this.onmessage?.({ data: webpBuf });
            }, 10);
          }
        }
        close() { this.readyState = 3; }
      };

      const { UnityStageAdapter } = window.UnityStageBundle;
      const adapter = new UnityStageAdapter("avatar");
      adapter.mount(document.getElementById("stage"), {
        portraitUrl: "",
        remoteCompressedStream: true,
      });
      await new Promise((resolve) => setTimeout(resolve, 120));
      const streamSock = sockets.find((s) => s.url.endsWith("/api/stage/stream"));
      const canvas = document.querySelector("#stage canvas");
      const px = Array.from(canvas.getContext("2d").getImageData(8, 8, 1, 1).data);
      const sentBeforeToggle = [...streamSock.sent];
      adapter.setStreamMode("qoi");
      const sentAfterToggle = [...streamSock.sent];
      adapter.dispose();
      return {
        magic,
        width: canvas.width,
        height: canvas.height,
        frames: Number(canvas.dataset.frames || 0),
        px,
        sentBeforeToggle,
        sentAfterToggle,
      };
    });
    assert.equal(result.magic, "RIFFWEBP");
    assert.equal(result.width, 16);
    assert.equal(result.height, 16);
    assert.ok(result.frames >= 1);
    assert.ok(result.px[2] > 200 && result.px[3] > 240, `Expected blue opaque pixel, got ${JSON.stringify(result.px)}`);
    assert.equal(result.sentBeforeToggle[0], 'stream_mode:{"format":"webp"}');
    assert.equal(result.sentAfterToggle.at(-1), 'stream_mode:{"format":"qoi"}');
  } finally {
    await browser.close();
  }
});

test("remote view follows the drawn stage, forwards live listening, and releases pointer and typing", async () => {
  const browser = await chromium.launch({channel:"chrome", headless:true});
  try {
    const page = await browser.newPage();
    await page.route("http://127.0.0.1/stage-view", route => route.fulfill({
      contentType:"text/html", body:'<div class="app-shell"></div><textarea id="chat-composer-input"></textarea>',
    }));
    await page.goto("http://127.0.0.1/stage-view");
    await page.addScriptTag({content: await buildTestBundle()});
    await page.evaluate(bytes => {
      const {h, render, useAvatarStage, useMobileRemoteMode, TopBar} = window.UnityStageBundle;
      window.fetch = async () => Response.json({});
      window.WebSocket = class {
        static OPEN = 1;
        readyState = 0;
        sent = [];
        constructor(url) {
          if (url.pathname === "/api/stage/ws") window.control = this;
          else window.stream = this;
          queueMicrotask(() => { this.readyState = 1; this.onopen(); });
        }
        send(payload) { this.sent.push(payload.startsWith("{") ? JSON.parse(payload) : payload); }
        close() { this.readyState = 3; this.onclose?.(); }
      };
      const manifests = [{id:"test", adapter_id:"unity_stage", available:true, source:"builtin"}];
      function Harness({available}) {
        const remote = useMobileRemoteMode({remote:true});
        window.hook = useAvatarStage({
          showCutoutLayer:true, avatarAdapterId:remote.resolveAvatarAdapterId("unity_stage"),
          avatarManifests:available ? manifests : [], studioCutoutUrl:"/portrait.png",
          appearanceMode:"light", remoteStreamMode:remote.remoteStreamMode,
        });
        return h("div", {}, h(TopBar, {
          sessions:[], isRemoteOrMobile:true, has3dModels:hook.has3dModels,
          mobileStageEnabled:remote.mobileStageEnabled, onToggleMobileStage:remote.toggleMobileStage,
          onToggleRemoteStageHd:remote.toggleRemoteStageHd,
          liveCompanion:{voice:{listeningStage:"listening"}, hideVision:true},
        }), h("div", {ref:hook.stageContainerRef}));
      }
      window.draw = () => stream.onmessage({data:new Uint8Array(bytes).buffer});
      window.mount = available => render(h(Harness, {available}), document.querySelector(".app-shell"));
      mount(true);
    }, Array.from(buildSolidQoi(2, 2, 1, 2, 3, 255)));
    const toggle = page.locator(".top-stage-saver-toggle");
    const hd = page.locator(".top-stage-hd-pill");
    assert.equal(await toggle.textContent(), "省流立绘");
    assert.equal(await page.evaluate(() => !!window.stream), false);
    await toggle.click();
    await page.waitForFunction(() => window.control?.sent.some(m => m.listening_state === "listening"));
    assert.equal(await toggle.getAttribute("aria-pressed"), "false");
    assert.equal(await hd.count(), 0);
    assert.match(await page.evaluate(() => stream.sent[0]), /"format":"webp"/);
    await page.evaluate(() => draw());
    await page.waitForFunction(() => hook.stageStatus.actualAdapterId === "unity_stage");
    assert.equal(await toggle.textContent(), "3D 舞台");
    assert.equal(await hd.count(), 1);

    const ends = await page.evaluate(() => {
      const adapter = hook.avatarAdapterRef.current;
      control.sent.length = 0;
      for (const event of ["pointerleave","blur","visibilitychange"]) {
        adapter.setPointer(.5, .2, false);
        if (event === "visibilitychange") {
          Object.defineProperty(document, "hidden", {value:true, configurable:true});
          document.dispatchEvent(new Event(event));
          delete document.hidden;
          document.dispatchEvent(new Event(event));
        } else if (event === "pointerleave") document.querySelector("canvas").dispatchEvent(new Event(event));
        else window.dispatchEvent(new Event(event));
      }
      return control.sent.filter(m => m.type === "pointer_3d" && m.phase === "end" && !m.active);
    });
    assert.equal(ends.length, 3);
    const gaze = await page.evaluate(async () => {
      const input = document.querySelector("textarea");
      const calls = [];
      const adapter = hook.avatarAdapterRef.current;
      const pointer = adapter.setPointer.bind(adapter);
      adapter.setPointer = (...args) => { calls.push(args[2]); pointer(...args); };
      const timeout = window.setTimeout;
      let expire;
      window.setTimeout = (fn, ms, ...args) => {
        if (ms === 4000) { expire = fn; return 123456; }
        return timeout(fn, ms, ...args);
      };
      input.focus();
      const move = () => window.dispatchEvent(new PointerEvent("pointermove", {clientX:200,clientY:300}));
      for (let i = 0; i < 500; i++) move();
      await new Promise(requestAnimationFrame);
      input.value = "draft";
      input.dispatchEvent(new InputEvent("input", {bubbles:true}));
      move();
      await new Promise(requestAnimationFrame);
      expire();
      move();
      await new Promise(requestAnimationFrame);
      window.setTimeout = timeout;
      return [calls, document.activeElement === input];
    });
    assert.deepEqual(gaze, [[false,true,true,false,false], true]);

    await page.evaluate(() => stream.onmessage({data:JSON.stringify({error:"offline"})}));
    await page.waitForFunction(() => hook.stageStatus.fallbackReason === "offline");
    assert.equal(await toggle.textContent(), "2D 立绘");
    assert.equal(await hd.count(), 0);
    await page.evaluate(() => hook.stageStatus.retryLoad());
    await page.evaluate(() => draw());
    await page.waitForFunction(() => hook.stageStatus.actualAdapterId === "unity_stage");
    assert.equal(await toggle.getAttribute("aria-pressed"), "true");
    assert.equal(await page.evaluate(() => hook.stageStatus.fallbackReason), undefined);
    await page.evaluate(() => mount(false));
    await page.waitForFunction(() => hook.stageStatus.actualAdapterId === "portrait_2d");
    assert.equal(await page.evaluate(() => hook.stageStatus.desiredAdapterId), "unity_stage");
    assert.equal(await toggle.getAttribute("aria-pressed"), "false");
    assert.equal(await hd.count(), 0);
  } finally {
    await browser.close();
  }
});
