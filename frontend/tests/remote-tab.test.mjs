import assert from "node:assert/strict";
import { createRequire } from "node:module";
import { fileURLToPath } from "node:url";
import test from "node:test";
import { openApp, selectSettingsTab } from "./support/browser.mjs";

const root = new URL("../../", import.meta.url);
const frontendRequire = createRequire(new URL("frontend/package.json", root));

const ALIGNMENT = [
  [], [], [6, 18], [6, 22], [6, 26], [6, 30], [6, 34],
  [6, 22, 38], [6, 24, 42], [6, 26, 46], [6, 28, 50], [6, 30, 54], [6, 32, 58], [6, 34, 62],
  [6, 26, 46, 66], [6, 26, 48, 70], [6, 26, 50, 74], [6, 30, 54, 78], [6, 30, 56, 82], [6, 30, 58, 86], [6, 34, 62, 90],
];
const SPEC_M = [
  [0,0,0,0,0],[10,1,16,0,0],[16,1,28,0,0],[26,1,44,0,0],[18,2,32,0,0],[24,2,43,0,0],[16,4,27,0,0],[18,4,31,0,0],
  [22,2,38,2,39],[22,3,36,2,37],[26,4,43,1,44],[30,1,50,4,51],[22,6,36,2,37],[22,8,37,1,38],[24,4,40,5,41],
  [24,5,41,5,42],[28,7,45,3,46],[28,10,46,1,47],[26,9,43,4,44],[26,3,44,11,45],[26,3,41,13,42],
];
const SPEC_L = [
  [0,0,0,0,0],[7,1,19,0,0],[10,1,34,0,0],[15,1,55,0,0],[20,1,80,0,0],[26,1,108,0,0],[18,2,68,0,0],[20,2,78,0,0],
  [24,2,97,0,0],[30,2,116,0,0],[18,2,68,2,69],[20,4,81,0,0],[24,2,92,2,93],[26,4,107,0,0],[30,3,115,1,116],
  [22,5,87,1,88],[24,5,98,1,99],[28,1,107,5,108],[30,5,120,1,121],[28,3,113,4,114],[28,3,107,5,108],
];

function verifyAndDecodeQrMatrix(matrix) {
  const n = matrix.length;
  const version = (n - 17) / 4;
  assert.equal(n, 17 + 4 * version);

  let fmt1 = 0;
  for (let i = 0; i <= 5; i++) fmt1 |= (matrix[i][8] ? 1 : 0) << i;
  fmt1 |= (matrix[7][8] ? 1 : 0) << 6;
  fmt1 |= (matrix[8][8] ? 1 : 0) << 7;
  fmt1 |= (matrix[8][7] ? 1 : 0) << 8;
  for (let i = 9; i < 15; i++) fmt1 |= (matrix[8][14 - i] ? 1 : 0) << i;

  let fmt2 = 0;
  for (let i = 0; i < 8; i++) fmt2 |= (matrix[8][n - 1 - i] ? 1 : 0) << i;
  for (let i = 8; i < 15; i++) fmt2 |= (matrix[n - 15 + i][8] ? 1 : 0) << i;

  assert.equal(fmt1, fmt2, "Both QR format copies must match");
  const unmaskedFmt = fmt1 ^ 0x5412;
  let bchRem = unmaskedFmt;
  for (let shift = 14; shift >= 10; shift--) {
    if ((bchRem >>> shift) & 1) bchRem ^= 0x537 << (shift - 10);
  }
  assert.equal(bchRem, 0, "Format info BCH(15,5) syndrome must be 0");

  const ecBits = (unmaskedFmt >>> 13) & 3;
  const mask = (unmaskedFmt >>> 10) & 7;
  assert.ok(ecBits === 0 || ecBits === 1);
  const specRow = (ecBits === 0 ? SPEC_M : SPEC_L)[version];
  const [ecPerBlock, g1Blocks, g1Data, g2Blocks, g2Data] = specRow;

  if (version >= 7) {
    let v1 = 0;
    let v2 = 0;
    for (let i = 0; i < 18; i++) {
      const a = n - 11 + (i % 3);
      const b = Math.floor(i / 3);
      if (matrix[b][a]) v1 |= 1 << i;
      if (matrix[a][b]) v2 |= 1 << i;
    }
    assert.equal(v1, v2, "Version info copies must match");
    assert.equal(v1 >>> 12, version);
  }

  const isFunc = Array.from({ length: n }, () => Array(n).fill(false));
  const markRect = (r0, c0, h, w) => {
    for (let r = Math.max(0, r0); r < Math.min(n, r0 + h); r++) {
      for (let c = Math.max(0, c0); c < Math.min(n, c0 + w); c++) isFunc[r][c] = true;
    }
  };
  markRect(0, 0, 9, 9);
  markRect(0, n - 8, 9, 8);
  markRect(n - 8, 0, 8, 9);
  for (let i = 8; i < n - 8; i++) { isFunc[6][i] = true; isFunc[i][6] = true; }
  const align = ALIGNMENT[version];
  for (let i = 0; i < align.length; i++) {
    for (let j = 0; j < align.length; j++) {
      if ((i === 0 && j === 0) || (i === 0 && j === align.length - 1) || (i === align.length - 1 && j === 0)) continue;
      markRect(align[i] - 2, align[j] - 2, 5, 5);
    }
  }
  if (version >= 7) { markRect(0, n - 11, 6, 3); markRect(n - 11, 0, 3, 6); }

  const maskHit = (r, c) => {
    switch (mask) {
      case 0: return (r + c) % 2 === 0;
      case 1: return r % 2 === 0;
      case 2: return c % 3 === 0;
      case 3: return (r + c) % 3 === 0;
      case 4: return (Math.floor(r / 2) + Math.floor(c / 3)) % 2 === 0;
      case 5: return ((r * c) % 2) + ((r * c) % 3) === 0;
      case 6: return (((r * c) % 2) + ((r * c) % 3)) % 2 === 0;
      default: return (((r + c) % 2) + ((r * c) % 3)) % 2 === 0;
    }
  };

  const totalCodewords = g1Blocks * (g1Data + ecPerBlock) + g2Blocks * (g2Data + ecPerBlock);
  const bits = [];
  for (let right = n - 1; right >= 1; right -= 2) {
    if (right === 6) right = 5;
    const upward = ((right + 1) & 2) === 0;
    for (let vert = 0; vert < n; vert++) {
      const r = upward ? n - 1 - vert : vert;
      for (let j = 0; j < 2; j++) {
        const c = right - j;
        if (!isFunc[r][c] && bits.length < totalCodewords * 8) {
          bits.push(matrix[r][c] !== maskHit(r, c) ? 1 : 0);
        }
      }
    }
  }
  const codewords = new Uint8Array(totalCodewords);
  for (let i = 0; i < totalCodewords; i++) {
    let v = 0;
    for (let b = 0; b < 8; b++) v = (v << 1) | bits[i * 8 + b];
    codewords[i] = v;
  }

  // GF(256) syndrome check + de-interleaving
  const exp = new Uint8Array(512);
  const log = new Uint8Array(256);
  for (let x = 1, i = 0; i < 255; i++) {
    exp[i] = exp[i + 255] = x;
    log[x] = i;
    x <<= 1;
    if (x & 0x100) x ^= 0x11d;
  }
  const mul = (a, b) => (a === 0 || b === 0 ? 0 : exp[log[a] + log[b]]);

  const blocks = [];
  for (let i = 0; i < g1Blocks; i++) blocks.push({ data: new Uint8Array(g1Data), ec: new Uint8Array(ecPerBlock) });
  for (let i = 0; i < g2Blocks; i++) blocks.push({ data: new Uint8Array(g2Data), ec: new Uint8Array(ecPerBlock) });
  let pos = 0;
  for (let col = 0; col < Math.max(g1Data, g2Data); col++) {
    for (const blk of blocks) if (col < blk.data.length) blk.data[col] = codewords[pos++];
  }
  for (let col = 0; col < ecPerBlock; col++) {
    for (const blk of blocks) blk.ec[col] = codewords[pos++];
  }

  for (const blk of blocks) {
    const full = new Uint8Array([...blk.data, ...blk.ec]);
    for (let root = 0; root < ecPerBlock; root++) {
      let acc = 0;
      const alpha = exp[root];
      for (const byteVal of full) acc = mul(acc, alpha) ^ byteVal;
      assert.equal(acc, 0, `RS syndrome must be 0 at root ${root}`);
    }
  }

  const dataStream = [];
  for (const blk of blocks) for (const b of blk.data) for (let k = 7; k >= 0; k--) dataStream.push((b >>> k) & 1);
  const take = (cnt) => {
    let val = 0;
    for (let i = 0; i < cnt; i++) val = (val << 1) | dataStream.shift();
    return val;
  };
  assert.equal(take(4), 0b0100, "Must encode Byte mode");
  const len = take(version <= 9 ? 8 : 16);
  const outBytes = new Uint8Array(len);
  for (let i = 0; i < len; i++) outBytes[i] = take(8);
  return new TextDecoder().decode(outBytes);
}

test("offline QR encoder produces valid square matrices and quiet-zone SVG without network calls", async () => {
  const { build } = frontendRequire("esbuild");
  const { runInNewContext } = await import("node:vm");
  const out = await build({
    absWorkingDir: fileURLToPath(new URL("frontend/", root)),
    entryPoints: ["src/utils/qrSvg.ts"],
    bundle: true,
    write: false,
    format: "iife",
    globalName: "QrMod",
  });
  const ctx = { TextEncoder };
  runInNewContext(out.outputFiles[0].text, ctx);
  const { encodeQrMatrix, renderQrSvg } = ctx.QrMod;

  const shortMatrix = encodeQrMatrix("123456");
  assert.equal(shortMatrix.length, 21);
  assert.ok(shortMatrix.every((row) => row.length === 21));
  assert.equal(verifyAndDecodeQrMatrix(shortMatrix), "123456");

  // Verify 7x7 finder patterns in top-left, top-right, bottom-left corners
  for (const [r0, c0] of [[0, 0], [0, 14], [14, 0]]) {
    for (let dr = 0; dr < 7; dr++) {
      for (let dc = 0; dc < 7; dc++) {
        const expected = dr === 0 || dr === 6 || dc === 0 || dc === 6 || (dr >= 2 && dr <= 4 && dc >= 2 && dc <= 4);
        assert.equal(shortMatrix[r0 + dr][c0 + dc], expected, `Finder mismatch at (${r0 + dr},${c0 + dc})`);
      }
    }
  }
  assert.equal(shortMatrix[4 * 1 + 9][8], true, "QR dark module must be set");

  const payload = JSON.stringify({
    v: 1,
    instance_id: "inst_demo_01",
    host_name: "DESKTOP-TEST",
    lan_ips: ["192.168.1.24", "10.0.0.5"],
    remote_port: 18791,
    pair_code: "482910",
    pair_secret: "demo-secret-placeholder-12345",
    easytier: {
      enabled: true,
      network_name: "tavern-0123456789abcdef",
      network_secret: "demo-network-secret-placeholder",
      virtual_ip: "10.144.144.1",
      peers: ["tcp://public.easytier.top:11010"],
    },
  });
  const payloadMatrix = encodeQrMatrix(payload);
  const size = payloadMatrix.length;
  assert.ok(size >= 45 && size <= 97, `Expected QR version <= 20 matrix size, got ${size}`);
  assert.equal((size - 17) % 4, 0);
  const version = (size - 17) / 4;
  assert.equal(payloadMatrix[4 * version + 9][8], true, "Dark module must be set for larger QR");
  assert.equal(verifyAndDecodeQrMatrix(payloadMatrix), payload, "QR payload must decode bit-for-bit");

  const svg = renderQrSvg(payload, 240);
  assert.match(svg, new RegExp(`viewBox="0 0 ${size + 8} ${size + 8}"`), "SVG must include 4-module quiet zone");
  assert.ok(!/href=|xlink:href=|src=|url\(|https?:\/\/(?!www\.w3\.org\/2000\/svg)/i.test(svg), "QR SVG must never reference external URLs");

  // Support up to ~800 UTF-8 bytes (45 * 18 = 810 UTF-8 bytes)
  const bigUtf8 = "测试中文载荷".repeat(45);
  const bigMatrix = encodeQrMatrix(bigUtf8);
  assert.ok(bigMatrix.length <= 97);
  assert.equal(verifyAndDecodeQrMatrix(bigMatrix), bigUtf8, "810-byte UTF-8 QR must decode bit-for-bit");
});

test("PC local RemoteTab manages remote access, quiet hours, offline QR pairing, and device permissions", async (t) => {
  const remoteSettings = {
    enabled: false,
    port: 18791,
    prevent_sleep: true,
    easytier_enabled: true,
    easytier_peers: ["tcp://public.easytier.top:11010"],
    easytier_virtual_ip: "10.144.144.1/24",
    stage_remote_fps: 18,
    stage_remote_max_width: 540,
    stage_remote_quality: 72,
  };
  let devices = [
    {
      id: "dev_alpha",
      name: "Android 测试机",
      platform: "android",
      permission: "chat_only",
      created_at: 1700000000,
      last_seen_at: 1700000500,
    },
  ];
  let config = {
    active_provider_id: "demo",
    active_model_id: "demo-chat",
    theme_settings: { avatar_adapter_id: "portrait_2d", bg_mode: "clean", appearance: "light" },
    voice_settings: {},
    live_voice_settings: {
      vad_silence_ms: 900,
      barge_in_enabled: true,
      barge_in_mode: "speaker_safe",
      barge_in_min_ms: 350,
      proactive_enabled: true,
      proactive_interval_min: 5,
      proactive_max_unanswered: 2,
      proactive_quiet_enabled: true,
      proactive_quiet_start: "23:00",
      proactive_quiet_end: "08:00",
    },
    remote_settings: { ...remoteSettings },
  };
  const calls = [];
  const externalUrls = [];

  const page = await openApp(t, {
    api(url, req) {
      calls.push([req.method(), url.pathname]);
      if (url.pathname === "/api/remote/session") {
        return { json: { remote: false, authenticated: true, permission: "local", device: null } };
      }
      if (url.pathname === "/api/health") {
        return {
          json: {
            status: "ok",
            tts_ready: false,
            is_ascii_path: true,
            remote_enabled: true,
            remote_listener_running: true,
            remote_port: remoteSettings.port,
            remote_device_count: devices.length,
            proactive_backend_managed: true,
          },
        };
      }
      if (url.pathname === "/api/remote/local_presence" && req.method() === "POST") {
        return { json: { ok: true } };
      }
      if (url.pathname === "/api/config") {
        if (req.method() === "PATCH") {
          const patch = req.postDataJSON();
          if (patch.live_voice_settings) {
            config = { ...config, live_voice_settings: { ...config.live_voice_settings, ...patch.live_voice_settings } };
          }
          if (patch.theme_settings) {
            config = { ...config, theme_settings: { ...config.theme_settings, ...patch.theme_settings } };
          }
        }
        return { json: config };
      }
      if (url.pathname === "/api/remote/status") {
        return {
          json: {
            enabled: remoteSettings.enabled,
            listener_running: remoteSettings.enabled,
            listener_port: remoteSettings.enabled ? remoteSettings.port : null,
            listener_error: "",
            easytier: {
              state: remoteSettings.enabled && remoteSettings.easytier_enabled ? "running" : "stopped",
              running: remoteSettings.enabled && remoteSettings.easytier_enabled,
              binary_available: true,
              virtual_ip: "10.144.144.1/24",
              peers: remoteSettings.easytier_peers,
              error: "",
            },
            power_keep_awake: remoteSettings.enabled && remoteSettings.prevent_sleep,
            lan_ips: ["192.168.1.88"],
            device_count: devices.length,
            proactive_backend_managed: remoteSettings.enabled,
            remote_settings: { ...remoteSettings },
          },
        };
      }
      if (url.pathname === "/api/remote/settings" && req.method() === "PATCH") {
        Object.assign(remoteSettings, req.postDataJSON());
        config.remote_settings = { ...remoteSettings };
        return {
          json: {
            remote_settings: { ...remoteSettings },
            status: {
              enabled: remoteSettings.enabled,
              listener_running: remoteSettings.enabled,
              listener_port: remoteSettings.enabled ? remoteSettings.port : null,
              listener_error: "",
              easytier: {
                state: remoteSettings.enabled && remoteSettings.easytier_enabled ? "running" : "stopped",
                running: remoteSettings.enabled && remoteSettings.easytier_enabled,
                binary_available: true,
                virtual_ip: "10.144.144.1/24",
                peers: remoteSettings.easytier_peers,
                error: "",
              },
              power_keep_awake: remoteSettings.enabled && remoteSettings.prevent_sleep,
              lan_ips: ["192.168.1.88"],
              device_count: devices.length,
            },
          },
        };
      }
      if (url.pathname === "/api/remote/pair" && req.method() === "POST") {
        return {
          json: {
            ticket: { pair_code: "619204", expires_at: Math.floor(Date.now() / 1000) + 300, ttl_seconds: 300 },
            qr_payload: {
              v: 1,
              instance_id: "inst_pc",
              host_name: "WORKSTATION",
              lan_ips: ["192.168.1.88"],
              remote_port: remoteSettings.port,
              pair_code: "619204",
              pair_secret: "sec-demo-pair",
              easytier: {
                enabled: remoteSettings.easytier_enabled,
                network_name: "tavern-demo",
                network_secret: "net-sec-demo",
                virtual_ip: "10.144.144.1",
                peers: remoteSettings.easytier_peers,
              },
            },
          },
        };
      }
      if (url.pathname === "/api/remote/devices" && req.method() === "GET") {
        return { json: { devices } };
      }
      if (url.pathname === "/api/remote/devices/dev_alpha" && req.method() === "PATCH") {
        const body = req.postDataJSON();
        devices = devices.map((d) => (d.id === "dev_alpha" ? { ...d, permission: body.permission } : d));
        return { json: { device: devices[0] } };
      }
      if (url.pathname === "/api/remote/devices/dev_alpha" && req.method() === "DELETE") {
        devices = [];
        return { json: { ok: true } };
      }
    },
  });

  page.on("request", (req) => {
    const u = req.url();
    if (!u.startsWith("http://127.0.0.1:18888/")) externalUrls.push(u);
  });

  await page.getByText("远程待命中", { exact: true }).waitFor();
  await page.getByRole("button", { name: "视觉", exact: true }).waitFor();
  await page.getByRole("button", { name: "通话", exact: true }).waitFor();
  await t.waitFor(() => assert.ok(calls.some(([m, p]) => m === "POST" && p === "/api/remote/local_presence")));

  await page.getByRole("button", { name: "设置", exact: true }).click();
  await page.getByRole("tab", { name: "远程访问", exact: true }).click();
  const panel = page.getByRole("tabpanel", { name: "远程访问" });

  await panel.getByRole("checkbox", { name: /开启远程访问/ }).check();
  await t.waitFor(() => assert.equal(remoteSettings.enabled, true));
  await panel.getByText(/运行中/).waitFor();

  const quietStart = panel.getByLabel("静默开始时间");
  await quietStart.fill("22:30");
  await t.waitFor(() => assert.equal(config.live_voice_settings.proactive_quiet_start, "22:30"));

  await panel.getByRole("button", { name: "添加手机", exact: true }).click();
  await panel.getByText("619204").waitFor();
  const qrSvg = panel.locator('svg[aria-label*="二维码"]');
  await qrSvg.waitFor();
  const qrBox = await qrSvg.boundingBox();
  assert.ok(qrBox && qrBox.width >= 120 && qrBox.height >= 120, "Offline QR SVG must render cleanly");
  assert.deepEqual(externalUrls, [], "QR code generation must not hit any third-party external URL");

  const deviceCard = panel.locator('[data-device-id="dev_alpha"]');
  await deviceCard.getByRole("button", { name: "允许完整管理", exact: true }).click();
  await t.waitFor(() => assert.equal(devices[0]?.permission, "full_control"));

  await deviceCard.getByRole("button", { name: "踢下线", exact: true }).click();
  await t.waitFor(() => assert.equal(devices.length, 0));
  await panel.getByText(/暂无已配对设备/).waitFor();

  for (const [width, height] of [[1440, 900], [1024, 768], [768, 1024], [390, 844]]) {
    await page.setViewportSize({ width, height });
    assert.ok(await page.getByRole("tabpanel").evaluate((el) => el.scrollWidth <= el.clientWidth + 1));
    assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
  }
});

test("remote mobile session enforces lock overlay, local-only 2D saver toggle, chat_only guards, and session jump", async (t) => {
  let unlocked = false;
  const configPatches = [];
  const forbiddenApiHits = [];
  const proactiveChatSends = [];
  const sockets = [];
  const sessA = { id: "sess_a", title: "日常聊天", character_id: "sample", active_branch_id: "main", last_interaction_at: "2020-01-01T00:00:00Z" };
  const sessB = { id: "sess_b", title: "推送目标会话", character_id: "sample", active_branch_id: "main" };

  const page = await openApp(t, {
    viewport: { width: 390, height: 844 },
    ready: false,
    init: () => {
      window.__TAVERN_MOBILE_BRIDGE__ = {
        getConnectionInfo: () => JSON.stringify({ mode: "wifi", label: "Wi-Fi 直连", lanDirect: true }),
      };
      window.WebSocket = class {
        static OPEN = 1;
        readyState = 1;
        sent = [];
        constructor(url) {
          this.url = String(url);
          if (url.pathname === "/api/stage/stream") window.stageStream = this;
          setTimeout(() => this.onopen?.(), 0);
        }
        send(d) { this.sent.push(d); }
        close() { this.readyState = 3; }
      };
    },
    api(url, req) {
      if (url.pathname === "/api/remote/pair/claim" && req.method() === "POST") {
        const body = req.postDataJSON();
        if (body.pair_code !== "246810") {
          return { status: 400, json: { detail: "配对码或配对密钥不正确" } };
        }
        unlocked = true;
        return {
          json: {
            device: { id: "dev_m1", name: body.device_name, platform: "android", permission: "chat_only", created_at: 1, last_seen_at: 1 },
            token: "tok_demo_1",
          },
        };
      }
      if (!unlocked) {
        return { status: 401, json: { detail: "请先扫码或输入配对码连接本机酒馆" } };
      }
      if (url.pathname === "/api/remote/session") {
        return {
          json: {
            remote: true,
            authenticated: true,
            permission: "chat_only",
            device: { id: "dev_m1", name: "手机", platform: "android", permission: "chat_only", created_at: 1, last_seen_at: 1 },
          },
        };
      }
      if (url.pathname === "/api/health") {
        return {
          json: {
            status: "ok",
            tts_ready: false,
            stage_player_ready: true,
            is_ascii_path: true,
            remote_enabled: true,
            remote_listener_running: true,
            proactive_backend_managed: true,
          },
        };
      }
      if (url.pathname === "/api/config") {
        if (req.method() === "PATCH") {
          configPatches.push(req.postDataJSON());
        }
        return {
          json: {
            active_provider_id: "demo",
            active_model_id: "demo-chat",
            theme_settings: {
              appearance: "light",
              bg_mode: "studio",
              show_studio_cutout: true,
              avatar_adapter_id: "unity_stage",
              avatar_manifest_id: "demo_primary",
            },
            voice_settings: {},
            live_voice_settings: {
              proactive_enabled: true,
              proactive_interval_min: 1,
              proactive_max_unanswered: 2,
              proactive_quiet_enabled: false,
            },
          },
        };
      }
      if (url.pathname === "/api/avatars") {
        return {
          json: {
            adapters: [{ id: "unity_stage", name: "Unity 6", kind: "unity_stage", enabled: true, ready: true }],
            manifests: [{ id: "demo_primary", adapter_id: "unity_stage", name: "默认服装", available: true, recommended: true }],
          },
        };
      }
      if (url.pathname === "/api/sessions") {
        return { json: { sessions: [sessA, sessB] } };
      }
      if (url.pathname === "/api/sessions/sess_a") {
        return { json: { session: sessA, branches: [], messages: [] } };
      }
      if (url.pathname === "/api/sessions/sess_b") {
        return { json: { session: sessB, branches: [], messages: [] } };
      }
      if (url.pathname === "/api/chat/send") {
        proactiveChatSends.push(req.postDataJSON());
        return { json: {} };
      }
      if (
        url.pathname.startsWith("/api/providers") ||
        url.pathname.startsWith("/api/logs") ||
        url.pathname.startsWith("/api/vision") ||
        url.pathname === "/api/remote/status"
      ) {
        forbiddenApiHits.push(url.pathname);
        return { status: 403, json: { detail: "locked" } };
      }
    },
  });

  // 1. Unauthenticated remote renders RemoteLockOverlay
  const lockDialog = page.getByRole("dialog", { name: /连接本机酒馆/ });
  await lockDialog.waitFor();
  await lockDialog.getByLabel("6 位配对码").fill("999999");
  await lockDialog.getByRole("button", { name: "连接并解锁" }).click();
  await lockDialog.getByText(/配对码或配对密钥不正确/).waitFor();

  // 2. Valid 6-digit code unlocks chat
  await lockDialog.getByLabel("6 位配对码").fill("246810");
  await lockDialog.getByRole("button", { name: "连接并解锁" }).click();
  await lockDialog.waitFor({ state: "hidden" });
  await page.waitForFunction(() => document.title === "测试酒馆");

  // 3. Default local 2D saver mode despite PC having unity_stage, ZERO PATCH /api/config
  assert.equal(await page.locator(".app-shell").getAttribute("data-stage-mode"), "2d");
  await page.getByText("Wi-Fi 直连", { exact: true }).waitFor();

  // Remote session hides PC 视觉 controls while keeping 通话 / proactive controls working
  assert.equal(await page.getByRole("button", { name: "视觉", exact: true }).count(), 0, "Remote TopBar must hide PC 视觉 button");
  const callBtn = page.getByRole("button", { name: "通话", exact: true });
  await callBtn.waitFor();
  await callBtn.click();
  const callCard = page.locator("#device-panel-call");
  await callCard.getByText("自由语音通话").waitFor();
  assert.equal(await page.getByText("看屏幕").count(), 0);
  assert.equal(await page.getByText("看摄像头").count(), 0);
  assert.equal(await page.getByRole("button", { name: "视觉设置" }).count(), 0);
  await callCard.getByRole("button", { name: "通话设置" }).click();
  const callSettingsDialog = page.getByRole("dialog", { name: "设置" });
  await callSettingsDialog.getByRole("tabpanel", { name: "通话" }).waitFor();
  await callSettingsDialog.getByRole("button", { name: "完成", exact: true }).click();
  await callSettingsDialog.waitFor({ state: "hidden" });

  const stageToggle = page.getByRole("button", { name: "省流立绘", exact: true });
  await stageToggle.waitFor();
  await stageToggle.click();
  await page.waitForFunction(() => document.querySelector(".app-shell")?.getAttribute("data-stage-mode") === "3d");
  // The preference alone cannot confirm a picture. Deliver a real WebP frame.
  await page.waitForFunction(() => window.stageStream?.sent.includes("frame"));
  assert.equal(await page.locator(".top-stage-saver-toggle").getAttribute("aria-pressed"), "false");
  await page.evaluate(async () => {
    const canvas = document.createElement("canvas");
    const blob = await new Promise(resolve => canvas.toBlob(resolve, "image/webp"));
    window.stageStream.onmessage({data:await blob.arrayBuffer()});
  });
  await page.getByRole("button", { name: "3D 舞台", exact: true }).click();
  await page.waitForFunction(() => document.querySelector(".app-shell")?.getAttribute("data-stage-mode") === "2d");
  assert.deepEqual(configPatches, [], "Mobile 2D/3D toggle must NEVER PATCH /api/config");

  // 4. Backend-managed proactive skips duplicate frontend proactive turn
  await page.waitForTimeout(1200);
  assert.deepEqual(proactiveChatSends, [], "Remote client must not fire duplicate frontend proactive turns");

  // 5. chat_only hides vision & locks admin tabs without calling 403 endpoints
  await page.getByRole("button", { name: "设置", exact: true }).click();
  const settingsDialog = page.getByRole("dialog", { name: "设置" });
  const chooser = settingsDialog.getByRole("combobox", { name: "设置分区" });
  const optionValues = await chooser.locator("option").evaluateAll((els) => els.map((e) => e.value));
  assert.equal(optionValues.includes("vision"), false, "chat_only must hide vision tab");
  const callOptionText = await chooser.locator('option[value="advanced_interaction"]').textContent();
  assert.equal(callOptionText, "语音通话", "remote mode must omit vision and label advanced_interaction as 语音通话");

  for (const [tabId, expectedText] of [
    ["plugins", /畅聊安全/],
    ["model", /畅聊安全/],
    ["diagnostics", /畅聊安全/],
    ["preset", /仅可查看/],
    ["world_info", /仅可查看/],
    ["persona", /仅可查看/],
    ["card", /可切换角色/],
    ["remote", /电脑本机/],
  ]) {
    await selectSettingsTab(page, tabId);
    const panel = settingsDialog.getByRole("tabpanel");
    await panel.locator(".remote-locked-notice").getByText(expectedText).waitFor({timeout: 5000});
    if (tabId === "card") {
      assert.equal(await panel.locator("#active-character-pack").isEnabled(), true);
      assert.equal(await panel.getByRole("button", {name: /导入|导出|保存角色/}).count(), 0);
    }
  }
  assert.deepEqual(forbiddenApiHits, [], "Locked chat_only tabs must not call blocked admin endpoints");
  await settingsDialog.getByRole("button", { name: "完成", exact: true }).click();

  // 6. Native notification jump window.__TAVERN_OPEN_SESSION__ & hash deep link & remote logout
  await page.evaluate(() => window.__TAVERN_OPEN_SESSION__("sess_b"));
  await t.waitFor(async () => {
    const selected = await page.getByRole("button", { name: "切换对话" }).innerText();
    assert.match(selected, /推送目标会话/);
  });
  await page.evaluate(() => { window.location.hash = "#session=sess_a"; });
  await t.waitFor(async () => {
    const selected = await page.getByRole("button", { name: "切换对话" }).innerText();
    assert.match(selected, /日常聊天/);
  });
  assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
});

test("cold-start window.__TAVERN_OPEN_SESSION__ queues during bootstrap and mid-getSession without being overwritten", async (t) => {
  const sessA = { id: "sess_a", title: "默认会话", character_id: "sample", active_branch_id: "main" };
  const sessB = { id: "sess_b", title: "推送目标会话", character_id: "sample", active_branch_id: "main" };

  // Part A: deep link called while /api/config + /api/sessions are still in flight (!configSignal.peek())
  let releaseBootstrap;
  const bootstrapGate = new Promise((resolve) => { releaseBootstrap = resolve; });
  let bootstrapRequested = false;

  const pageA = await openApp(t, {
    ready: false,
    async api(url) {
      if (url.pathname === "/api/remote/session") {
        return {
          json: {
            remote: true,
            authenticated: true,
            permission: "chat_only",
            device: { id: "dev_m1", name: "手机", platform: "android", permission: "chat_only", created_at: 1, last_seen_at: 1 },
          },
        };
      }
      if (url.pathname === "/api/config" || url.pathname === "/api/sessions") {
        bootstrapRequested = true;
        await bootstrapGate;
        if (url.pathname === "/api/sessions") return { json: { sessions: [sessA, sessB] } };
      }
      if (url.pathname === "/api/sessions/sess_a") return { json: { session: sessA, branches: [], messages: [] } };
      if (url.pathname === "/api/sessions/sess_b") return { json: { session: sessB, branches: [], messages: [] } };
    },
  });

  await t.waitFor(() => assert.equal(bootstrapRequested, true));
  await pageA.waitForFunction(() => typeof window.__TAVERN_OPEN_SESSION__ === "function");
  await pageA.evaluate(() => window.__TAVERN_OPEN_SESSION__("sess_b"));
  releaseBootstrap();
  await pageA.waitForFunction(() => document.title === "测试酒馆");
  const selectedA = await pageA.getByRole("button", { name: "切换对话" }).innerText();
  assert.match(selectedA, /推送目标会话/, "Queued deep link during bootstrap must not be overwritten by sess_a");

  // Part B: deep link called while initial /api/sessions/sess_a is already in flight (configSignal still null)
  let releaseSessA;
  const sessAGate = new Promise((resolve) => { releaseSessA = resolve; });
  let sessARequested = false;

  const pageB = await openApp(t, {
    ready: false,
    async api(url) {
      if (url.pathname === "/api/remote/session") {
        return {
          json: {
            remote: true,
            authenticated: true,
            permission: "chat_only",
            device: { id: "dev_m1", name: "手机", platform: "android", permission: "chat_only", created_at: 1, last_seen_at: 1 },
          },
        };
      }
      if (url.pathname === "/api/sessions") return { json: { sessions: [sessA, sessB] } };
      if (url.pathname === "/api/sessions/sess_a") {
        sessARequested = true;
        await sessAGate;
        return { json: { session: sessA, branches: [], messages: [] } };
      }
      if (url.pathname === "/api/sessions/sess_b") return { json: { session: sessB, branches: [], messages: [] } };
    },
  });

  await t.waitFor(() => assert.equal(sessARequested, true));
  await pageB.waitForFunction(() => typeof window.__TAVERN_OPEN_SESSION__ === "function");
  await pageB.evaluate(() => window.__TAVERN_OPEN_SESSION__("sess_b"));
  releaseSessA();
  await pageB.waitForFunction(() => document.title === "测试酒馆");
  const selectedB = await pageB.getByRole("button", { name: "切换对话" }).innerText();
  assert.match(selectedB, /推送目标会话/, "Deep link fired while initial getSession was in flight must win over sess_a");
});
