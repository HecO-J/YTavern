import assert from "node:assert/strict";
import test from "node:test";
import { Script } from "node:vm";
import { buildSync } from "esbuild";
import { openApp, selectSettingsTab } from "./support/browser.mjs";
import { decodeSessionEvent, eventErrorContext } from "../src/state/sessionEventDecoder.ts";

const bundle = new Script(buildSync({
  stdin: {resolveDir: import.meta.dirname, contents: `
    export * from "../src/state/appStore";
    export * from "../src/utils/modelSetup";
    export {createSessionActions} from "../src/hooks/useSessionActions";
    export {modelCanSee} from "../src/services/apiVision";
    export {api, enqueueConfigWrite} from "../src/services/api";
  `}, bundle: true, write: false, format: "iife", globalName: "app",
}).outputFiles[0].text);

const provider = {id:"cloud", name:"云端", template:"custom", base_url:"https://example.test/v1",
  protocol:"openai_compat", enabled:true, requires_key:true, models:[{id:"chat", name:"对话", enabled:true}]};
const initial = {providers:[{...provider, has_api_key:false}], providers_revision:"old",
  active_provider_id:"cloud", active_model_id:"chat", theme_settings:{appearance:"dark"}, voice_settings:{}};
const saved = {providers:[{...provider, has_api_key:true}], revision:"new",
  active_provider_id:"cloud", active_model_id:"new-chat", summarizer_provider_id:"other", summarizer_model_id:"summary",
  vision_settings:{vision_provider_id:"cloud", vision_model_id:"eye"}};
const response = (data, status = 200) => ({ok:status === 200, status, json:async () => data});
const tick = () => new Promise(resolve => setImmediate(resolve));

function setup(fetch) {
  const env = {URL, AbortController, DOMException, fetch, setTimeout, clearTimeout};
  bundle.runInNewContext(env);
  const {app} = env;
  app.activeCharacterSignal.value = {id:"sample"};
  app.configSignal.value = structuredClone(initial);
  return app;
}

for (const success of [true, false]) {
  test("config PATCH settles before save and a failed later preview keeps the saved key, success=" + success, async () => {
    const old = Promise.withResolvers(), calls = [];
    const app = setup(async (url, init) => {
      calls.push([init.method, url]);
      if (url === "/api/config") return calls.length === 1 ? old.promise : response({}, 503);
      return response(saved);
    });
    const patch = app.patchVisualConfigOptimistic({theme_settings:{appearance:"light"}});
    const checked = success ? patch : assert.rejects(patch);
    const write = app.api.saveProvider({...provider, api_key:"dummy"}).then(app.commitProviderSnapshot);
    await tick();
    assert.deepEqual(calls, [["PATCH","/api/config"]]);
    old.resolve(success ? response(initial) : response({}, 503));
    await Promise.all([checked, write]);
    assert.deepEqual(calls[1], ["POST","/api/providers"]);
    await assert.rejects(app.patchVisualConfigOptimistic({theme_settings:{appearance:"light"}}));
    assert.equal(app.configSignal.peek().providers[0].has_api_key, true);
    assert.equal(app.configSignal.peek().providers_revision, "new");
  });

  test("a newer snapshot rebases pending previews even if an older PATCH settles late, success=" + success, async () => {
    const old = Promise.withResolvers();
    const app = setup(() => old.promise);
    const patch = app.patchVisualConfigOptimistic({theme_settings:{appearance:"light"}});
    const checked = success ? patch : assert.rejects(patch);
    await tick();
    app.commitProviderSnapshot(saved);
    assert.equal(app.configSignal.peek().theme_settings.appearance, "light");
    assert.equal(app.configSignal.peek().providers[0].has_api_key, true);
    old.resolve(success ? response({...initial, theme_settings:{appearance:"light"}}) : response({}, 503));
    await checked;
    const cfg = app.configSignal.peek();
    assert.equal(cfg.theme_settings.appearance, success ? "light" : "dark");
    assert.equal(cfg.providers[0].has_api_key, true);
    assert.equal(cfg.providers_revision, "new");
    for (const key of ["active_provider_id","active_model_id","summarizer_provider_id","summarizer_model_id","vision_settings"]) {
      assert.equal(cfg[key], saved[key]);
    }
  });
}

test("a PATCH dispatched after the save can explicitly revoke the newly confirmed credential", async () => {
  const save = Promise.withResolvers(), patch = Promise.withResolvers();
  const app = setup(url => url === "/api/config" ? patch.promise : save.promise);
  const saving = app.api.saveProvider(provider).then(app.commitProviderSnapshot);
  const updating = app.patchCurrentConfig({active_model_id:"chat"});
  save.resolve(response(saved));
  await saving;
  assert.equal(app.configSignal.peek().providers[0].has_api_key, true);
  patch.resolve(response({...initial, providers_revision:"revoked"}));
  await updating;
  assert.equal(app.configSignal.peek().providers[0].has_api_key, false);
  assert.equal(app.configSignal.peek().providers_revision, "revoked");
});

test("save, delete and config serialize while model fetches and abortable tests stay independent", async () => {
  const requests = [], gate = Promise.withResolvers(), remove = Promise.withResolvers();
  const app = setup(async (url, init) => {
    requests.push({url, ...init});
    if (url === "/api/providers") return gate.promise;
    if (init.method === "DELETE") return remove.promise;
    if (url.endsWith("/test")) return response({ok:true, mode:"configured"});
    if (url.endsWith("/fetch_models")) return response({...saved, models:[], fetched_count:2});
    return response(initial);
  });
  const {models, ...fields} = provider;
  const save = app.api.upsertProvider({...fields, expected_revision:"old", model_changes:[{id:"chat",enabled:false}],
    remove_model_ids:["old-id"], vendor_dialect:"custom", has_api_key:true, key_hint:"private", revision:"old"});
  const deletion = app.api.deleteProvider("a/b","new");
  const patch = app.api.patchConfig({});
  await tick();
  const signal = new AbortController().signal;
  const payload = {model_id:"chat", mode:"configured"};
  assert.equal((await app.api.testProvider("cloud", payload, signal)).ok, true);
  assert.equal((await app.api.fetchProviderModels("cloud", signal)).revision, "new");
  assert.deepEqual(requests.map(r => r.url), ["/api/providers","/api/providers/cloud/test","/api/providers/cloud/fetch_models"]);
  assert.equal(requests[1].signal, signal);
  assert.deepEqual(JSON.parse(requests[1].body), payload);
  assert.deepEqual(JSON.parse(requests[0].body), {...fields, expected_revision:"old",
    model_changes:[{id:"chat",enabled:false}], remove_model_ids:["old-id"], vendor_dialect:"custom"});
  gate.resolve(response(saved));
  await save;
  await tick();
  assert.equal(requests.length, 4);
  assert.equal(requests[3].url, "/api/providers/a%2Fb?expected_revision=new");
  remove.resolve(response({providers:[]}));
  await Promise.all([deletion, patch]);
  assert.equal(requests[4].method, "PATCH");
});

test("credential inheritance requires omission, the same ID, valid origin and uninterrupted access", async () => {
  const app = setup(() => response({...initial, providers:[provider]}));
  const key = () => app.configSignal.peek().providers[0]?.has_api_key;
  app.commitProviderSnapshot(saved);
  await app.patchCurrentConfig({active_model_id:"chat"});
  assert.equal(key(), true);
  app.commitProviderSnapshot({providers:[{...provider, base_url:"https://EXAMPLE.test:443/v2"}]});
  assert.equal(key(), true);
  app.commitProviderSnapshot({providers:initial.providers});
  assert.equal(key(), false);
  app.commitProviderSnapshot({providers:[provider]});
  assert.equal(key(), false);
  for (const change of [{id:"other"}, {base_url:"http://example.test/v1"}, {base_url:"https://example.test:8443"},
    {base_url:"https://other.test"}, {base_url:""}, {base_url:"https://name@example.test"}]) {
    app.commitProviderSnapshot(saved);
    app.commitProviderSnapshot({providers:[{...provider, ...change}]});
    assert.equal(key(), undefined);
  }
  app.commitProviderSnapshot(saved);
  app.commitProviderSnapshot({providers:[]});
  app.commitProviderSnapshot({providers:[provider]});
  assert.equal(key(), undefined);
  app.commitProviderSnapshot(saved);
  app.refreshConfigAccess(false, false);
  app.commitProviderSnapshot({providers:[provider]});
  assert.equal(key(), undefined);
});

test("downgrade invalidates both pending PATCH and provider callbacks across reauthorization", async () => {
  const old = Promise.withResolvers();
  const app = setup(() => old.promise);
  const accessRevision = app.configAccessRevision;
  app.commitProviderSnapshot(saved);
  app.statusNoticeSignal.value = "保留现有提示";
  app.pendingSpeechSignal.value = true;
  app.turnWaitingSignal.value = {turnId:7, phase:"reasoning", elapsedMs:123};
  const patch = app.patchCurrentConfig({active_model_id:"chat"});
  await tick();
  app.refreshConfigAccess(true, false);
  assert.equal(app.turnWaitingSignal.peek(), null);
  assert.equal(app.statusNoticeSignal.peek(), "保留现有提示");
  assert.equal(app.pendingSpeechSignal.peek(), true);
  assert.equal(app.configSignal.peek().providers.length, 0);
  assert.equal(app.configSignal.peek().providers_revision, undefined);
  assert.equal(app.configSignal.peek().vision_settings, undefined);
  app.commitProviderSnapshot(saved);
  old.resolve(response(initial));
  await patch;
  assert.equal(app.configSignal.peek().providers.length, 0);
  app.refreshConfigAccess(false, false);
  app.commitProviderSnapshot(saved, {accessRevision});
  assert.equal(app.configSignal.peek().providers.length, 0);
  app.commitProviderSnapshot({providers:[provider]});
  assert.equal(app.configSignal.peek().providers[0].has_api_key, undefined);
});

test("a provider write queued under a previous permission is never sent after reauthorization", async () => {
  const gate = Promise.withResolvers(), calls = [];
  const app = setup(async url => { calls.push(url); return response(saved); });
  const busy = app.enqueueConfigWrite(() => gate.promise);
  await tick();
  const stale = assert.rejects(app.api.saveProvider({...provider, api_key:"dummy"}), {name:"AbortError"});
  app.refreshConfigAccess(true, false);
  app.refreshConfigAccess(false, false);
  gate.resolve();
  await Promise.all([busy, stale]);
  assert.deepEqual(calls, []);
  await app.api.saveProvider(provider);
  assert.deepEqual(calls, ["/api/providers"]);
});

test("a delayed provider list requested outside settings cannot replay a deleted provider", async () => {
  const get = Promise.withResolvers();
  const app = setup((url, init) => init.method === "DELETE" ? response({providers:[]}) : get.promise);
  const stale = assert.rejects(app.api.listProviders().then(app.commitProviderSnapshot), {name:"AbortError"});
  app.commitProviderSnapshot(await app.api.deleteProvider(provider.id,"old"));
  get.resolve(response(saved));
  await stale;
  assert.equal(app.configSignal.peek().providers.length, 0);
});

test("a stale model fetch cannot restore a provider or start a legacy follow-up GET after downgrade", async () => {
  const fetch = Promise.withResolvers(), requests = [];
  const app = setup(url => { requests.push(url); return fetch.promise; });
  const stale = assert.rejects(app.api.fetchProviderModels("cloud").then(app.commitProviderSnapshot), {name:"AbortError"});
  app.refreshConfigAccess(true, false);
  fetch.resolve(response({models:[], fetched_count:0}));
  await stale;
  assert.deepEqual(requests, ["/api/providers/cloud/fetch_models"]);
  assert.equal(app.configSignal.peek().providers.length, 0);
});

for (const downgrade of [false, true]) {
  test("late provider GET cannot undo a save or permission change, downgrade=" + downgrade, async t => {
    let permission = "full_control";
    const page = await openApp(t, {api(url, req) {
      if (url.pathname === "/api/remote/session") return {json:{remote:true, authenticated:true, permission}};
      if (url.pathname === "/api/config") return {json:permission === "chat_only"
        ? {...initial, providers:[], providers_revision:undefined} : initial};
      if (url.pathname === "/api/providers") return {json:req.method() === "POST" ? saved : initial};
    }});
    // Delay delivery after the HTTP response, so aborting the request alone cannot mask the race.
    const content = buildSync({stdin:{resolveDir:import.meta.dirname, contents:`
      import {h, render} from "preact";
      import {App} from "../src/App";
      import {api} from "../src/services/api";
      import * as store from "../src/state/appStore";
      window.store = store;
      const read = api.listProviders, save = api.upsertProvider;
      const delay = async (response, name) => {
        const snapshot = await response;
        const gate = Promise.withResolvers();
        window[name] = gate.resolve;
        await gate.promise;
        return snapshot;
      };
      api.listProviders = (...args) => delay(read(...args), "releaseGet");
      api.saveProvider = api.upsertProvider = (...args) => delay(save(...args), "releaseSave");
      render(h(App), document.getElementById("app"));
    `}, bundle:true, format:"iife", write:false, jsx:"automatic", jsxImportSource:"preact"}).outputFiles[0].text;
    await page.route("**/main.js", route => route.fulfill({contentType:"text/javascript", body:content}));
    await page.reload();
    await page.waitForFunction(() => window.store?.configSignal.peek()?.providers?.length);
    await page.getByRole("button",{name:"设置",exact:true}).click();
    await selectSettingsTab(page, "model");
    await page.waitForFunction(() => !!window.releaseGet);
    await page.locator('.provider-fields input[type="password"]').fill("dummy");
    await page.getByRole("button",{name:"保存设置",exact:true}).click();
    await page.waitForFunction(() => !!window.releaseSave);
    if (downgrade) {
      permission = "chat_only";
      await page.evaluate(() => {
        window.store.turnWaitingSignal.value = {turnId:1,phase:"queued",elapsedMs:0};
        window.dispatchEvent(new Event("focus"));
      });
      await page.getByText(/模型服务商列表、接口地址与 API 密钥配置已锁定/).waitFor();
    }
    await page.evaluate(async () => {
      window.releaseSave();
      await new Promise(requestAnimationFrame);
      window.releaseGet();
      await new Promise(requestAnimationFrame);
    });
    const state = await page.evaluate(() => {
      const cfg = window.store.configSignal.peek();
      return {count:cfg.providers.length, key:cfg.providers[0]?.has_api_key,
        revision:cfg.providers_revision, waiting:window.store.turnWaitingSignal.peek()};
    });
    assert.deepEqual(state, downgrade
      ? {count:0, key:undefined, revision:undefined, waiting:null}
      : {count:1, key:true, revision:"new", waiting:null});
  });
}

test("turn status and recovery validate phase, IDs, duration, failure metadata and usage", () => {
  const packet = {type:"turn_status", turn_id:7, phase:"queued", elapsed_ms:0};
  const reply = {turn_id:7, message_id:"m", waiting_phase:"reasoning", waiting_elapsed_ms:321};
  for (const phase of ["waiting_headers","waiting_first_token","queued","reasoning"]) {
    assert.ok(decodeSessionEvent({type:"turn_status", turn_id:7, phase}));
  }
  assert.ok(decodeSessionEvent(packet));
  assert.ok(decodeSessionEvent({type:"connected", reply}));
  const failure = {type:"turn_error", turn_id:7, retryable:false, phase:"reasoning", finish_reason:"length",
    usage:{reasoning_tokens:3, cache_write_tokens:1}};
  assert.ok(decodeSessionEvent(failure));
  for (const invalid of [{turn_id:0},{turn_id:"7"},{phase:undefined},{phase:"other"},{phase:[]},
    {elapsed_ms:"2"},{elapsed_ms:0.1},{elapsed_ms:-1},{elapsed_ms:Infinity}]) {
    assert.equal(decodeSessionEvent({...packet, ...invalid}), null);
  }
  for (const invalid of [{waiting_phase:"unknown"},{waiting_elapsed_ms:-1}]) {
    assert.equal(decodeSessionEvent({type:"stream_resync", reply:{...reply, ...invalid}}), null);
  }
  for (const invalid of [{retryable:1},{phase:{}},{finish_reason:false},{usage:{reasoning_tokens:-1}},{usage:{cache_write_tokens:"1"}}]) {
    assert.equal(decodeSessionEvent({...failure, ...invalid}), null);
  }
});

test("event logs retain only controlled codes, phases and identifiers", () => {
  const packet = {type:"turn_error", turn_id:9, error:"private", notice:"private", display_text:"private",
    raw_content:"private", response:{body:"private"}, finish_reason:"private"};
  for (const code of ["timeout","reasoning_timeout","reasoning_limit","credential","billing","model","limit","blocked",
    "empty","interrupted","protocol","vision","context_budget","network","unknown","connection","context","format",
    "storage_busy","preset_rule","world_rule","selection","key_missing","catalog_size","unsupported_tool","storage",
    "memory_updated","request"]) {
    const log = eventErrorContext({...packet, code, phase:"waiting_headers"}, new TypeError("private"));
    assert.deepEqual(JSON.parse(JSON.stringify(log)), {type:"turn_error", turn_id:9, error:"TypeError", code, phase:"waiting_headers"});
    assert.equal(eventErrorContext({...packet, phase:code}, null).phase, undefined);
  }
  for (const phase of ["connect","headers","first_token","stream","tail","waiting_first_token","reasoning","queued"]) {
    assert.deepEqual(JSON.parse(JSON.stringify(eventErrorContext({...packet,code:phase,phase}, null))),
      {type:"turn_error",turn_id:9,error:"Error",phase});
  }
  for (const unsafe of ["constructor", "timeout private", "private", ["credential"], {message:"private"}]) {
    assert.deepEqual(JSON.parse(JSON.stringify(eventErrorContext({...packet, code:unsafe, phase:unsafe}, null))),
      {type:"turn_error", turn_id:9, error:"Error"});
  }
});

test("vision, capacity and selection use the resolved model before legacy flags or guesses", () => {
  const app = setup();
  for (const [fields, expected] of [
    [{capabilities:{vision:"unsupported"}, vision_override:true, supports_vision:true}, "unsupported"],
    [{capabilities:{vision:"supported"}, vision_override:false}, "supported"],
    [{capabilities:{vision:"unknown"}, supports_vision:true}, "unknown"],
    [{vision_override:false, supports_vision:true}, "unsupported"],
    [{vision_override:true, supports_vision:false}, "supported"],
    [{vision_override:null, supports_vision:true}, "supported"],
    [{supports_vision:false}, "unsupported"], [{vision_override:null}, "unknown"], [{capabilities:{}}, "unknown"],
  ]) {
    const model = {id:"vision", enabled:true, ...fields};
    const service = {...provider, protocol:"gemini", models:[model]};
    assert.equal(app.resolveModelVisionSupport(service, model), expected);
    assert.equal(app.modelCanSee(service, model.id), expected === "supported");
  }
  assert.equal(app.resolveModelVisionSupport(provider, provider.models[0]), "unknown");
  assert.equal(app.modelCanSee(undefined, "vision"), true);
  const model = {...provider.models[0], context_window_override:100, capabilities:{
    context_window:200, input_token_limit:180, output_token_limit:20, sources:{context_window:"catalog"}}};
  assert.deepEqual({...app.resolveModelContextWindow(provider, model)}, {window:200,inputLimit:180,outputLimit:20,source:"catalog"});
  assert.equal(app.resolveModelContextWindow(provider, {...model, capabilities:undefined}).source, "user");
  assert.deepEqual({...app.resolveModelContextWindow({...provider, protocol:"gemini"}, {...model, capabilities:undefined})},
    {window:null,inputLimit:100,outputLimit:null,source:"user"});
  assert.deepEqual({...app.resolveModelContextWindow(provider, undefined)}, {window:null,inputLimit:null,outputLimit:null,source:"fallback"});
  assert.equal(app.isModelSelectable(provider, model), true);
  assert.equal(app.isModelSelectable({...provider, enabled:false}, model), false);
  assert.equal(app.isModelSelectable(provider, {...model, enabled:false}), false);
  const deepseek = {...provider, id:"deepseek", models:[{id:"team::small"}]};
  const target = app.conversationTarget({providers:[deepseek]}, {profile_id:"deepseek-official::team::small"});
  assert.equal(target.provider, deepseek);
  assert.equal(target.modelId, "team::small");
  assert.equal(target.unavailable, false);
});

test("DELETE rejects absent and blank revisions before sending any request", async () => {
  const calls = [];
  const app = setup(url => { calls.push(url); return response({providers:[]}); });
  for (const revision of [undefined,null,"","  "]) {
    await assert.rejects(app.api.deleteProvider("cloud",revision),/刷新.*重新确认/);
  }
  assert.deepEqual(calls,[]);
});

test("DELETE encodes both the provider path component and its exact revision", async () => {
  const calls = [];
  const app = setup((url, init) => { calls.push([url,init.method]); return response({providers:[]}); });
  await app.api.deleteProvider("a/b","v 1&?/#");
  assert.deepEqual(calls,[["/api/providers/a%2Fb?expected_revision=v%201%26%3F%2F%23","DELETE"]]);
});

for (const source of ["catalogue","legacy catalogue","provider list"]) {
  test("a late "+source+" refreshes providers without undoing saved model assignments", async () => {
    const late = Promise.withResolvers();
    const config = structuredClone(initial);
    const app = setup((url, init) => {
      if (url === "/api/config") {
        Object.assign(config,JSON.parse(init.body));
        return response(structuredClone(config));
      }
      if (source === "legacy catalogue" && url.endsWith("/fetch_models")) return response({models:[],fetched_count:1});
      return late.promise;
    });
    const read = source === "provider list" ? app.api.listProviders() : app.api.fetchProviderModels("cloud");
    await tick();
    const choices = {
      active_provider_id:"p1", active_model_id:"new-default",
      summarizer_provider_id:"p2", summarizer_model_id:"new-summary",
      vision_settings:{vision_provider_id:"p3",vision_model_id:"new-vision"},
    };
    for (const [key,value] of Object.entries(choices)) await app.patchCurrentConfig({[key]:value});
    late.resolve(response({...saved, fetched_count:1}));
    app.commitProviderSnapshot(await read);
    const result = app.configSignal.peek();
    assert.equal(result.providers_revision,"new");
    assert.equal(result.providers[0].has_api_key,true);
    for (const [key,value] of Object.entries(choices)) assert.deepEqual(result[key], value);
  });
}

test("a temporary access failure keeps only chat routing data and never refreshes privileged config", async () => {
  const app = setup(() => assert.fail("No config writes or management reads while unverified"));
  app.configSignal.value = {...initial,providers:[{
    ...provider, has_api_key:true, key_hint:"sensitive", private_field:"sensitive",
    models:[{...provider.models[0],capabilities:{private_field:"sensitive"}},{id:"disabled",enabled:false}],
  }],memory_settings:{summarizer_prompt:"sensitive"},voice_settings:{tts_engine:"gsv",gsv_root:"sensitive"},
    remote_settings:{},vision_settings:{},update_settings:{}};
  app.refreshConfigAccess(true,"unverified");
  const safe = app.configSignal.peek();
  assert.doesNotMatch(JSON.stringify(safe),/sensitive|key_hint|has_api_key|example\.test|云端|对话|capabilities|tts_engine/);
  assert.equal(safe.providers.length,1);
  assert.equal(app.needsConversationSetup(safe,null),false);
  assert.equal(app.needsConversationSetup(safe,{profile_id:"cloud::disabled"}),true);
  assert.equal(app.needsConversationSetup(safe,{profile_id:"cloud::absent"}),true);
  await assert.rejects(app.patchCurrentConfig({active_model_id:"new"}),{name:"AbortError"});
  app.commitProviderSnapshot(saved);
  assert.equal(app.configSignal.peek(),safe);
});

test("chat-only recovery retains safe routing and merges the fresh catalogue across ASR changes", async () => {
  const read=Promise.withResolvers();
  const app=setup(()=>read.promise);
  app.refreshConfigAccess(true,"unverified");
  app.refreshConfigAccess(true);
  const pending=app.configSignal.peek();
  assert.equal(pending.providers.length,1);
  assert.doesNotMatch(JSON.stringify(pending),/example\.test|has_api_key|key_hint|云端|对话/);
  assert.equal(app.needsConversationSetup(pending,null),false);
  app.configSignal.value={...pending,voice_settings:{...pending.voice_settings,asr_enabled:false}};
  read.resolve(response({active_provider_id:"next",active_model_id:"new-chat",voice_settings:{asr_enabled:true,auto_play:true},
    providers:[{id:"next",models:[{id:"new-chat",enabled:true}]}]}));
  await tick();
  const refreshed=app.configSignal.peek();
  assert.equal(refreshed.providers[0].id,"next");
  assert.equal(refreshed.active_model_id,"new-chat");
  assert.equal(refreshed.voice_settings.asr_enabled,false);
  assert.equal(refreshed.voice_settings.auto_play,true);
  assert.equal(app.needsConversationSetup(refreshed,null),false);
});

test("a restricted catalogue revision is discarded while full access reloads",async()=>{
  const read=Promise.withResolvers();
  const app=setup(()=>read.promise);
  app.configSignal.value={...initial,providers:[{id:"cloud",models:[]}],providers_revision:"restricted"};
  app.refreshConfigAccess(false);
  assert.equal(app.configSignal.peek().providers_revision,undefined);
  read.resolve(response(initial));
  await tick();
  assert.equal(app.configSignal.peek().providers_revision,"old");
});

test("a late full-control refresh cannot restore sensitive settings after another downgrade", async () => {
  const read=Promise.withResolvers();
  const app=setup(()=>read.promise);
  app.refreshConfigAccess(false);
  app.refreshConfigAccess(true,"unverified");
  read.resolve(response(initial));
  await tick();
  assert.doesNotMatch(JSON.stringify(app.configSignal.peek()),/example\.test|has_api_key|key_hint/);
});

test("an unpublished catalogue accepts an explicit model unless access or credentials rule it out", () => {
  const app = setup();
  const check = changed => app.needsConversationSetup({...initial,providers:[{...provider,...changed}]}, null);
  assert.ok(check({models:[],catalog_emptied:true,requires_key:false,template:""}));
  assert.ok(check({models:[],catalog_emptied:true,has_api_key:true}));
  assert.ok(check({models:[],has_api_key:false}));
  assert.ok(check({models:[],enabled:false}));
  assert.equal(check({models:[]}),false);
  assert.equal(check({models:[],catalog_emptied:false,has_api_key:true}),false);
  assert.ok(check({enabled:false}));
  assert.ok(check({models:[{id:"chat",enabled:false}]}));
  assert.equal(check({models:[],template:"",requires_key:false}),false);
  assert.equal(check({models:[],catalog_emptied:false,requires_key:false}),false);
});

test("legacy refreshes preserve a confirmed deletion until the catalogue is restored or reset", async () => {
  const empty = {...provider, models:[], has_api_key:true};
  const app = setup(() => response({...initial, providers:[empty]}));
  const select = item => app.commitProviderSnapshot({providers:[item]});
  const unavailable = () => app.conversationTarget(app.configSignal.peek(),null).unavailable;
  select({...empty,catalog_emptied:true});
  select(empty);
  assert.equal(unavailable(),true);
  await app.patchCurrentConfig({theme_settings:{appearance:"light"}});
  assert.equal(unavailable(),true);
  select(provider);
  assert.equal(unavailable(),false);
  select({...empty,catalog_emptied:true});
  select({...empty,catalog_emptied:false});
  assert.equal(unavailable(),false);
  select({...empty,catalog_emptied:true});
  select({...empty,base_url:"https://new.example.test"});
  assert.equal(unavailable(),false);
});

for (const source of ["checkpoint","reopen","switch back"]) {
  test("a late "+source+" snapshot updates history but preserves the last model of its own session", async () => {
    const app=setup();
    const chat={id:"chat",active_branch_id:"main",character_id:"sample",profile_id:"p::old"};
    const other={...chat,id:"other",profile_id:"o::other"};
    const detail=session=>({session:{...session},active_branch_id:"main",messages:[],branches:[]});
    app.activeSessionSignal.value=chat;
    app.sessionsSignal.value=[chat,other];
    const actions=app.createSessionActions({audioPlayer:{abortAll(){}},onAuthorNoteLoaded(){}});
    const late=Promise.withResolvers(), patch=Promise.withResolvers();
    app.api.getSession=id=>id===other.id ? detail(other) : late.promise;
    app.api.createBranch=()=>late.promise;
    app.api.listSessions=async()=>({sessions:[{...chat,profile_id:"p::last"},other]});
    app.api.patchSession=()=>patch.promise;
    const switching=actions.setSessionModel(chat.id,"p::last");
    await tick();
    if (source==="switch back") {
      assert.ok(await actions.selectSession(other.id));
      assert.equal(app.activeSessionSignal.peek().profile_id,"o::other");
    }
    const reading=source==="checkpoint" ? actions.handleBranchFrom(undefined,true) : actions.selectSession(chat.id);
    patch.resolve(detail({...chat,profile_id:"p::last"}));
    await switching;
    if (source==="switch back") assert.equal(app.activeSessionSignal.peek().profile_id,"o::other");
    late.resolve(detail({...chat,author_note:"新备注"}));
    await reading;
    assert.equal(app.activeSessionSignal.peek().author_note,"新备注");
    assert.equal(app.activeSessionSignal.peek().profile_id,"p::last");
    assert.equal(app.sessionsSignal.peek().find(s=>s.id===chat.id).profile_id,"p::last");
    assert.equal(app.sessionsSignal.peek().find(s=>s.id===other.id).profile_id,"o::other");
  });
}

for (const failLast of [false,true]) {
  test("session writes serialize, old responses stay hidden and the final choice matches storage, failLast="+failLast, async () => {
    const app = setup();
    const session = {id:"chat",active_branch_id:"branch",character_id:"sample",profile_id:"old"};
    app.activeSessionSignal.value = session;
    app.sessionsSignal.value = [session];
    const actions = app.createSessionActions({audioPlayer:{},onAuthorNoteLoaded(){}});
    const gates = [Promise.withResolvers(),Promise.withResolvers()];
    const writes = [];
    let stored = "old";
    app.api.patchSession = async (id,patch) => {
      assert.equal(id,session.id);
      const gate = gates[writes.length];
      writes.push(patch.profile_id);
      await gate.promise;
      stored = patch.profile_id;
      return {session:{...session,profile_id:stored}};
    };
    const first = actions.setSessionModel(session.id,"p::first");
    await tick();
    const second = actions.setSessionModel(session.id,"p::next");
    await tick();
    assert.deepEqual(writes,["p::first"]);
    gates[0].resolve();
    await first;
    await tick();
    assert.deepEqual(writes,["p::first","p::next"]);
    assert.equal(app.activeSessionSignal.peek().profile_id,"old");
    assert.equal(app.sessionsSignal.peek()[0].profile_id,"old");
    if (failLast) {
      gates[1].reject(new Error("unavailable"));
      await assert.rejects(second);
    } else {
      gates[1].resolve();
      await second;
    }
    assert.equal(stored,failLast ? "p::first" : "p::next");
    assert.equal(app.activeSessionSignal.peek().profile_id,stored);
    assert.equal(app.sessionsSignal.peek()[0].profile_id,stored);
  });
}
