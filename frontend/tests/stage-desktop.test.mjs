import assert from "node:assert/strict";
import { test } from "node:test";
import { runInNewContext } from "node:vm";
import { QoiWorkerClient } from "../src/avatar/qoiWorkerClient.ts";
import * as bridge from "../src/utils/desktopBridge.ts";

const qoi = Uint8Array.of(113,111,105,102, 0,0,0,1, 0,0,0,1, 4,0, 255,12,34,56,78, 0,0,0,0,0,0,0,1);

test("worker startup failure and missing bitmap support both decode synchronously", async t => {
  t.mock.method(URL, "revokeObjectURL");
  const initial = globalThis.Worker;
  const bitmap = globalThis.createImageBitmap;
  try {
    globalThis.Worker = class { constructor() { throw new Error("worker blocked"); } };
    for (const capability of [() => {}, undefined]) {
      globalThis.createImageBitmap = capability;
      const client = new QoiWorkerClient();
      assert.deepEqual([...(await client.decode(qoi)).rgba], [12,34,56,78]);
      await assert.rejects(client.decode(new Uint8Array()));
      client.dispose();
      assert.equal(await client.decode(qoi), null);
    }
    assert.equal(URL.revokeObjectURL.mock.callCount(), 1);
  } finally {
    globalThis.Worker = initial;
    globalThis.createImageBitmap = bitmap;
  }
});

test("inline worker transfers decoded pixels, bounds the queue and releases discarded bitmaps", async t => {
  let worker, source;
  t.mock.method(URL, "createObjectURL", blob => { source = blob.text(); return "blob:test"; });
  t.mock.method(URL, "revokeObjectURL", () => {});
  const initial = globalThis.Worker;
  const bitmap = globalThis.createImageBitmap;
  globalThis.createImageBitmap = async image => ({image, close: t.mock.fn()});
  globalThis.Worker = class {
    constructor() { worker = this; }
    terminate = t.mock.fn();
    postMessage = t.mock.fn();
  };
  try {
    const client = new QoiWorkerClient();
    const workerSelf = {postMessage: t.mock.fn()};
    runInNewContext(await source, {
      self: workerSelf, Uint8Array, createImageBitmap,
      ImageData: class { constructor(data) { this.data = data; } },
    });
    worker.onmessage({data: workerSelf.postMessage.mock.calls[0].arguments[0]});
    const a = client.decode(qoi, true);
    const b = client.decode(qoi);
    const c = client.decode(qoi);
    assert.equal(await b, null);
    assert.equal(worker.postMessage.mock.callCount(), 1);
    assert.deepEqual(worker.postMessage.mock.calls[0].arguments[1], [qoi.buffer]);
    await workerSelf.onmessage({data: qoi});
    const [reply, transfers] = workerSelf.postMessage.mock.calls[1].arguments;
    assert.equal(transfers[0], reply.bitmap);
    assert.deepEqual([...reply.bitmap.image.data], [12,34,56,78]);
    worker.onmessage({data: reply});
    assert.equal(await a, null);
    assert.equal(reply.bitmap.close.mock.callCount(), 1);
    assert.equal(worker.postMessage.mock.callCount(), 2);
    await workerSelf.onmessage({data: qoi});
    const latest = workerSelf.postMessage.mock.calls[2].arguments[0];
    worker.onmessage({data: latest});
    assert.equal(await c, latest.bitmap);
    latest.bitmap.close();
    const interrupted = client.decode(qoi);
    client.dispose();
    assert.equal(await interrupted, null);
    const late = {close: t.mock.fn()};
    worker.onmessage({data: {bitmap: late}});
    assert.equal(late.close.mock.callCount(), 1);
    assert.equal(worker.terminate.mock.callCount(), 1);
    assert.equal(URL.revokeObjectURL.mock.callCount(), 1);
  } finally {
    globalThis.Worker = initial;
    globalThis.createImageBitmap = bitmap;
  }
});

test("desktop bridge follows pywebview readiness, tray callbacks and browser defaults", async t => {
  const win = new EventTarget();
  let onMode;
  t.after(() => {
    delete globalThis.window;
    delete globalThis.document;
    delete globalThis.MutationObserver;
  });
  globalThis.window = win;
  globalThis.document = {documentElement: {}};
  globalThis.MutationObserver = class {
    constructor(cb) { onMode = cb; }
    observe() {} disconnect() {}
  };
  win.location = {search: ""};
  assert.equal(bridge.isDesktopApp(), false);
  for (const method of [bridge.minimizeToTray, bridge.quitApp, bridge.openLogsDir, bridge.restartStage])
    assert.deepEqual(await method(), {ok: false});
  assert.equal((await bridge.toggleMiniMode()).mode, "main");
  win.location.search = "?desktop=1";
  assert.equal(bridge.isDesktopApp(), true);
  const states = [];
  const stop = bridge.subscribeDesktopState(s => states.push(s));
  let state = {mode: "mini", always_on_top: true};
  const ok = t.mock.fn(async () => ({ok: true}));
  win.pywebview = {api: {
    get_window_state: async () => state,
    toggle_mini_mode: async () => state = {mode: "main", always_on_top: false},
    set_always_on_top: async enabled => state = {...state, always_on_top: enabled},
    minimize_to_tray: ok, quit_app: ok, open_logs_dir: ok, restart_stage: ok,
  }};
  win.location.search = "";
  assert.equal(bridge.isDesktopApp(), true);
  const tick = () => new Promise(resolve => setImmediate(resolve));
  win.dispatchEvent(new Event("pywebviewready"));
  await tick();
  assert.deepEqual(states.at(-1), state);
  await bridge.toggleMiniMode();
  await bridge.setAlwaysOnTop(true);
  await tick();
  assert.deepEqual(states.at(-1), {mode: "main", always_on_top: true});
  state = {mode: "mini", always_on_top: true};
  await onMode();
  assert.deepEqual(states.at(-1), state);
  stop();
  const count = states.length;
  win.dispatchEvent(new Event("pywebviewready"));
  await tick();
  assert.equal(states.length, count);
  for (const method of [bridge.minimizeToTray, bridge.quitApp, bridge.openLogsDir, bridge.restartStage])
    assert.deepEqual(await method(), {ok: true});
  assert.equal(ok.mock.callCount(), 4);
});
