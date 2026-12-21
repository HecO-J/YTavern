import assert from "node:assert/strict";
import { after, test } from "node:test";
import { fileURLToPath } from "node:url";
import { createServer } from "vite";

const vite = await createServer({
  root: fileURLToPath(new URL("..", import.meta.url)),
  configFile: false,
  server: { middlewareMode: true, hmr: false, ws: false },
  optimizeDeps: { noDiscovery: true },
  appType: "custom",
  logLevel: "error",
});
after(() => vite.close());
const { api } = await vite.ssrLoadModule("/src/services/api.ts");
const controls = await vite.ssrLoadModule("/src/services/bgmControls.ts");
const store = await vite.ssrLoadModule("/src/state/appStore.ts");

// The desktop shell keeps the window in the tray so these tests can observe
// a request to play without opening an audio device.
globalThis.window = new EventTarget();
globalThis.document = { documentElement: { hasAttribute: name => name === "data-desktop-hidden" } };
after(() => { delete globalThis.window; delete globalThis.document; });
const first = { id: "first", title: "午后", mood_tag: "" };
const second = { id: "second", title: "晚风", mood_tag: "" };

test("reconnecting restores a usable player and clears the previous playback request", async t => {
  t.mock.method(api, "listBgm", async () => [first, second]);
  const disconnect = controls.connectBgmPlayer();
  try {
    await t.waitFor(() => assert.equal(store.bgmTracksSignal.value.length, 2));
    await controls.bgmPlayer.play(first.id);
    assert.equal(store.bgmRequestedSignal.value, true);
    assert.equal(store.bgmPlayingSignal.value, false);
  } finally {
    disconnect();
  }
  assert.equal(store.bgmRequestedSignal.value, false);
  assert.equal(store.bgmCurrentTrackIdSignal.value, "");

  t.after(controls.connectBgmPlayer());
  await t.waitFor(() => assert.equal(store.bgmTracksSignal.value.length, 2));
  assert.equal(store.bgmRequestedSignal.value, false);
  await controls.bgmPlayer.play(second.id);
  assert.equal(store.bgmRequestedSignal.value, true);
  assert.equal(store.bgmCurrentTrackIdSignal.value, second.id);
  assert.equal(store.bgmPlayingSignal.value, false);
});

test("a slower earlier refresh cannot restore a removed track", async t => {
  const list = t.mock.method(api, "listBgm", async () => [first]);
  t.after(controls.connectBgmPlayer());
  await t.waitFor(() => assert.equal(store.bgmCurrentTrackIdSignal.value, first.id));
  const delayed = Promise.withResolvers();
  list.mock.mockImplementationOnce(() => delayed.promise);
  const earlier = controls.refreshBgmTracks();
  list.mock.mockImplementation(async () => [second]);
  await controls.refreshBgmTracks();
  await controls.bgmPlayer.play(second.id);
  delayed.resolve([first]);
  await earlier;
  assert.deepEqual(store.bgmTracksSignal.value, [second]);
  assert.equal(store.bgmCurrentTrackIdSignal.value, second.id);
  assert.equal(store.bgmRequestedSignal.value, true);
});

test("switching characters stops previous BGM and reloads the new character playlist", async t => {
  const seenChars = [];
  const lists = { charA: [first], charB: [second] };
  t.mock.method(api, "listBgm", async cid => {
    seenChars.push(cid);
    return lists[cid] || [];
  });
  store.activeCharacterSignal.value = { id: "charA", name: "A" };
  store.switchingCharacterSignal.value = false;
  t.after(() => { store.activeCharacterSignal.value = null; });
  t.after(controls.connectBgmPlayer());

  await t.waitFor(() => assert.deepEqual(store.bgmTracksSignal.value, [first]));
  await controls.bgmPlayer.play(first.id);
  assert.equal(store.bgmRequestedSignal.value, true);

  store.activeCharacterSignal.value = { id: "charB", name: "B" };
  await t.waitFor(() => assert.deepEqual(store.bgmTracksSignal.value, [second]));
  assert.equal(store.bgmRequestedSignal.value, false);
  assert.equal(store.bgmCurrentTrackIdSignal.value, second.id);
  assert.ok(seenChars.includes("charA") && seenChars.includes("charB"));
});

test("a pending playlist deletion and volume save cannot change a different character's music", async t => {
  const original = store.configSignal.peek();
  const a = {id: "A", name: "A"}, b = {id: "B", name: "B"};
  const sameId = {...first, title: "另一首"};
  const deferred = Promise.withResolvers();
  const preferences = {volume: .67, loop_mode: "list", duck_ratio: .23};
  t.mock.method(api, "listBgm", async cid => cid === a.id ? [first] : [sameId]);
  t.mock.method(api, "deleteBgm", () => deferred.promise);
  const patch = t.mock.method(api, "patchConfig", async () => {
    await deferred.promise;
    return {bgm_settings:{...preferences, volume: .1}};
  });
  store.activeCharacterSignal.value = a;
  store.configSignal.value = {bgm_settings: preferences};
  const dispose = controls.connectBgmPlayer();
  t.after(() => {
    dispose();
    store.activeCharacterSignal.value = null;
    store.configSignal.value = original;
  });
  await t.waitFor(() => assert.deepEqual(store.bgmTracksSignal.value, [first]));
  const pending = [controls.deleteBgmTrack(first.id), controls.updateBgmSettings({volume:.1})];
  store.activeCharacterSignal.value = b;
  await t.waitFor(() => assert.deepEqual(store.bgmTracksSignal.value, [sameId]));
  deferred.resolve();
  await Promise.all(pending);
  assert.deepEqual(store.bgmTracksSignal.value, [sameId]);
  assert.deepEqual(store.configSignal.value.bgm_settings, preferences);
  assert.equal(patch.mock.calls[0].arguments[1], a.id);
});
