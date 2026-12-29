import assert from "node:assert/strict";
import test from "node:test";
import {build} from "esbuild";
import {openApp} from "./support/browser.mjs";

const turn = {turn_id:12, epoch:4, branch_id:"main", message_id:"reply", swipe_id:"one"};
const phases = {
  waiting_headers:"正在连接模型服务…", waiting_first_token:"已接通，等待模型开始回复…",
  queued:"模型排队处理中，可随时停止…", reasoning:"正在深度思考…",
};
const session = {id:"chat", title:"当前对话", character_id:"sample", active_branch_id:"main", profile_id:""};
const messages = [{id:"reply", seq:1, session_id:session.id, branch_id:"main", role:"assistant", active_swipe_index:0,
  swipes:[{id:"one", swipe_index:0, display_text:"", raw_content:"", segments:[]}]}];

function fakeEvents() {
  window.EventSource = class {
    constructor(url) {
      if (url.startsWith("/api/events/")) window.source = this;
    }
    close() {}
  };
}

async function conversation(t, {layout = "bubble", permission = "local", key = true, init = fakeEvents,
    viewport, desktop, api} = {}) {
  const chat = {...session};
  const config = {
    active_character_id:"sample", theme_settings:{avatar_adapter_id:"portrait_2d", chat_layout_mode:layout},
    voice_settings:{}, active_provider_id:"first", active_model_id:"small",
    providers:[
      {id:"first", name:"一号服务", protocol:"openai_compat", enabled:true, requires_key:true,
        base_url:"https://example.invalid", has_api_key:key, models:[
          {id:"small", enabled:true}, {id:"inactive", enabled:false},
        ]},
      {id:"other", name:"二号服务", enabled:true, models:[
        {id:"team::large", name:"大模型", enabled:true,
          capabilities:{context_window:1048576, vision:"supported", thinking:"optional"}},
        {id:"third", enabled:true},
        ...Array.from({length:12}, (_,i) => ({id:"long-" + "x".repeat(140) + i, enabled:true})),
      ]},
      {id:"off", enabled:false, models:[{id:"should-be-hidden", enabled:true}]},
    ],
  };
  const patches = [], management = [], logs = [], aborts = [];
  const page = await openApp(t, {viewport, desktop, hasTouch:!!viewport, init, api(url, req) {
    const path = url.pathname;
    if (req.method() === "PATCH") patches.push([path,req.postDataJSON()]);
    if (path.startsWith("/api/providers") || path.startsWith("/api/llm/")) management.push(path);
    if (path === "/api/logs/client") logs.push(req.postDataJSON());
    if (path === "/api/chat/abort") aborts.push(req.postDataJSON());
    const response = api?.(path, req);
    if (response) return response;
    if (path === "/api/remote/session") return {json:{remote:permission !== "local", authenticated:true, permission}};
    if (path === "/api/config") {
      if (req.method() === "PATCH") Object.assign(config, req.postDataJSON());
      return {json:config};
    }
    if (path === "/api/providers") return {json:{providers:config.providers}};
    if (path === "/api/sessions") return {json:{sessions:[chat]}};
    if (path === "/api/sessions/chat") {
      if (req.method() === "PATCH") Object.assign(chat, req.postDataJSON());
      return {json:{session:chat, active_branch_id:"main", branches:[], messages}};
    }
  }});
  const emit = (type, data) => page.evaluate(pkt => window.source.onmessage({data:JSON.stringify(pkt)}), {...turn, type, ...data});
  return {page, emit, config, patches, management, logs, aborts, tag:page.locator(".corner-model-tag"),
    menu:page.getByRole("dialog",{name:"对话模型", exact:true})};
}

for (const layout of ["bubble","galgame"]) {
  test(layout + " renders all wait phases in the pending reply and clears on thought or visible text", async t => {
    const {page,emit,logs} = await conversation(t,{layout});
    await page.waitForFunction(() => !!window.source);
    await emit("turn_started");
    const pending = page.locator(".reply-pending");
    for (const [phase, label] of Object.entries(phases)) {
      await emit("turn_status",{phase});
      await pending.getByText(label,{exact:true}).waitFor();
      assert.equal(await pending.count(),1);
      assert.equal(await page.locator(".capsule-stop-btn").isEnabled(),true);
    }
    await emit("content_delta",{delta:" "});
    await pending.getByText(phases.reasoning).waitFor();
    await emit("thought_delta",{delta:"private"});
    await emit("turn_status",{phase:"queued"});
    await pending.getByText("正在输入…").waitFor();
    await emit("content_delta",{delta:"你好"});
    await pending.waitFor({state:"hidden"});
    await page.locator(".bubble-text").getByText("你好",{exact:true}).waitFor();
    assert.equal(await page.locator(".composer-notice").count(),0);
    assert.deepEqual(logs,[]);
  });
}

test("only the active stream can change waiting state, including reconnect, new session and terminal races", async t => {
  const result = await build({stdin:{resolveDir:import.meta.dirname, contents:`
    export * as store from "../src/state/appStore";
    export {subscribeSessionEvents} from "../src/state/sseClient";
  `}, bundle:true, write:false, platform:"browser", format:"esm", jsx:"automatic", jsxImportSource:"preact"});
  const before = {window:globalThis.window, EventSource:globalThis.EventSource, fetch:globalThis.fetch};
  t.after(() => Object.assign(globalThis,before));
  const calls = [], reports = [];
  globalThis.window = {setTimeout,clearTimeout};
  globalThis.fetch = async (_, init) => reports.push(JSON.parse(init.body));
  let source;
  globalThis.EventSource = class { constructor() { source = this; } close() {} };
  const {store,subscribeSessionEvents} = await import("data:text/javascript;base64,"+
    Buffer.from(result.outputFiles[0].contents).toString("base64"));
  store.activeCharacterSignal.value = {id:"sample"};
  store.applySessionDetailToStore({session, messages, branches:[]});
  const audioPlayer = {abortTurn(){}, abortAll(){}, finishInterruptedStream(){}, getPlaybackCutState(){},
    enqueue(){calls.push("enqueue");},beginLivePlayback(){calls.push("play");}};
  t.after(subscribeSessionEvents("chat",{audioPlayer,onRefreshSession(){},onSyncSessions(){}}));
  const emit = pkt => source.onmessage({data:JSON.stringify(pkt)});
  const wait = () => store.turnWaitingSignal.peek();
  const queued = {...turn,type:"turn_status",phase:"queued",elapsed_ms:5300};
  emit({...turn,type:"turn_started"});
  store.statusNoticeSignal.value = "保留已有提示";
  emit(queued);
  assert.deepEqual(wait(),{turnId:12,phase:"queued",elapsedMs:5300});
  for (const invalid of [{session_id:"sample-other"},{epoch:3},{epoch:5},{epoch:undefined},{turn_id:11},{turn_id:13},
    {branch_id:"other"},{branch_id:undefined},
    {message_id:"old"},{swipe_id:"old"},{elapsed_ms:400}]) {
    emit({...queued,phase:"reasoning",...invalid});
    assert.equal(wait().phase,"queued");
  }
  emit({...turn,type:"content_delta",epoch:3,delta:"stale"});
  assert.equal(wait().phase,"queued");
  assert.equal(store.statusNoticeSignal.peek(),"保留已有提示");
  assert.deepEqual(calls,[]);
  source.onerror();
  assert.equal(wait(),null);
  emit({type:"connected",session_id:session.id,reply:{...turn,waiting_phase:"reasoning",waiting_elapsed_ms:6000}});
  assert.deepEqual(wait(),{turnId:12,phase:"reasoning",elapsedMs:6000});
  emit({...turn,type:"content_delta",delta:"首字"});
  emit(queued);
  emit({type:"stream_resync",reply:{...turn,waiting_phase:"queued"}});
  assert.equal(store.streamingContentSignal.peek(),"首字");
  assert.equal(wait(),null);
  for (const [i,type] of ["turn_completed","turn_stopped","turn_aborted","turn_error"].entries()) {
    const packet = {...turn,turn_id:13+i};
    emit({type:"stream_resync",reply:{...packet,waiting_phase:"waiting_headers"}});
    assert.equal(wait().phase,"waiting_headers");
    emit({...packet,type,notice:"private notice",code:"timeout",phase:"waiting_first_token",raw_content:"private body"});
    emit({...queued,...packet});
    assert.equal(wait(),null);
    assert.equal(store.isBusySignal.peek(),false);
  }
  assert.equal(reports.length,1);
  assert.deepEqual(JSON.parse(reports[0].detail),
    {type:"turn_error",code:"timeout",phase:"waiting_first_token",error:"Error",turn_id:16});
  assert.doesNotMatch(JSON.stringify(reports),/private|notice|body/);
  emit({...turn,turn_id:17,type:"turn_started"});
  emit({...queued,turn_id:17});
  assert.equal(wait().phase,"queued");
  store.applySessionDetailToStore({session:{...session,id:"other"},messages:[],branches:[]});
  emit({...queued,turn_id:17});
  assert.equal(wait(),null);
});

test("quick selection writes only the requested scope and can restore following the global model", async t => {
  const {page,tag,menu,patches,management} = await conversation(t);
  await tag.click();
  const row = menu.getByRole("menuitemradio",{name:/大模型/});
  await row.click();
  assert.match(await row.innerText(),/1M\s*识图\s*思考/);
  assert.doesNotMatch(await menu.innerText(),/inactive|should-be-hidden/);
  assert.deepEqual(patches,[]);
  await menu.getByText("仅本会话切换").click();
  await tag.getByText("team::large").waitFor();
  assert.deepEqual(patches,[["/api/sessions/chat",{profile_id:"other::team::large"}]]);
  await tag.click();
  await menu.getByRole("menuitemradio",{name:/third/}).click();
  await menu.getByText("设为全局默认").click();
  await menu.waitFor({state:"hidden"});
  assert.equal(await tag.locator("span").innerText(),"team::large");
  assert.deepEqual(patches[1],["/api/config",{active_provider_id:"other",active_model_id:"third",expected_character_id:"sample"}]);
  await tag.click();
  await menu.getByText("恢复跟随全局默认").click();
  await tag.getByText("third").waitFor();
  assert.deepEqual(patches.slice(2),[["/api/sessions/chat",{profile_id:""}]]);
  assert.deepEqual(management,[]);
  await tag.click();
  await menu.getByText("管理全部模型与密钥 →").click();
  await page.locator("#settings-cat-model[aria-selected=true]").waitFor();
  assert.equal(await menu.count(),0);
});

test("a dispatched global switch still applies when another session opens before the reply",async t=>{
  const save=Promise.withResolvers(), next={...session,id:"next",title:"另一段对话"};
  t.after(()=>save.resolve());
  const {page,tag,menu,config,patches}=await conversation(t,{permission:"full_control",api(path,req) {
    if (path==="/api/sessions") return {json:{sessions:[session,next]}};
    if (path==="/api/sessions/next") return {json:{session:next,messages:[],branches:[]}};
    if (path==="/api/config" && req.method()==="PATCH") {
      return save.promise.then(()=>({json:{...config,...req.postDataJSON()}}));
    }
  }});
  await tag.click();
  await menu.getByRole("menuitemradio",{name:/third/}).click();
  await menu.getByText("设为全局默认").click();
  await t.waitFor(()=>assert.equal(patches.length,1));
  await page.evaluate(()=>window.__TAVERN_OPEN_SESSION__("next"));
  await page.getByRole("button",{name:"切换对话"}).getByText(next.title).waitFor({timeout:2500});
  save.resolve();
  await tag.getByText("third").waitFor({timeout:2500});
});

test("a missing key goes directly to model setup", async t => {
  const {page,tag,menu,patches} = await conversation(t,{key:false});
  await tag.getByText("未连接").click();
  await page.locator("#settings-cat-model[aria-selected=true]").waitFor();
  assert.equal(await menu.count(),0);
  assert.deepEqual(patches,[]);
});

test("legacy config without a provider list keeps its model name and opens setup", async t => {
  const {page,tag,menu} = await conversation(t,{api(path) {
    if (path === "/api/config") return {json:{active_model_id:"legacy", theme_settings:{}, voice_settings:{}}};
  }});
  await tag.getByText("legacy").click();
  await page.locator("#settings-cat-model[aria-selected=true]").waitFor();
  assert.equal(await menu.count(),0);
});

test("a late history response updates the text without undoing a newer session model", async t => {
  const history = Promise.withResolvers();
  t.after(() => history.resolve({json:{}}));
  let delay = false, reading = false;
  const {page,tag,menu,emit} = await conversation(t,{api(path,req) {
    if (delay && path === "/api/sessions/chat" && req.method() === "GET") {
      reading = true;
      return history.promise;
    }
  }});
  await page.waitForFunction(() => !!window.source);
  delay = true;
  await emit("turn_started");
  await emit("turn_completed",{display_text:"已完成"});
  await t.waitFor(() => assert.ok(reading));
  await tag.click();
  await menu.getByRole("menuitemradio",{name:/大模型/}).click();
  await menu.getByText("仅本会话切换").click();
  await tag.getByText("team::large").waitFor();
  assert.equal(await page.locator(".bubble-text").innerText(),"已完成");
  const updated = structuredClone(messages);
  updated[0].swipes[0].display_text = "已同步";
  history.resolve({json:{session, active_branch_id:"main", branches:[], messages:updated}});
  await page.locator(".bubble-text").getByText("已同步").waitFor();
  assert.equal(await tag.locator("span").innerText(),"team::large");
});

for (const access of ["chat_only","unverified"]) {
  test(access + " cannot request management data or write from the model menu", async t => {
    let failed = false;
    const {page,tag,menu,management,patches} = await conversation(t,{
      permission:access === "chat_only" ? access : "full_control", key:access !== "chat_only",
      api(path) { if (failed && path === "/api/remote/session") return {status:503,json:{}}; },
    });
    await tag.click();
    if (access === "unverified") {
      await menu.getByText("设为全局默认").waitFor();
      failed = true;
      await page.evaluate(() => window.dispatchEvent(new Event("focus")));
    }
    await menu.getByText(/只能查看模型/).waitFor();
    assert.match(await menu.innerText(),/small/);
    assert.doesNotMatch(await menu.innerText(),/仅本会话|设为全局|管理全部|大模型/);
    assert.equal(await menu.locator("button").count(),1);
    await menu.getByText("关闭").click();
    assert.deepEqual([management,patches],[[],[]]);
  });
}

for (const fallback of [false,true]) {
  test((fallback ? "WebView" : "native") + " menu fits phones, closes by touch or Esc and leaves Stop available", async t => {
    const stopping = Promise.withResolvers();
    t.after(() => stopping.resolve({json:{ok:true}}));
    const {page,emit,tag,menu,aborts} = await conversation(t,{
      viewport:{width:390,height:844},
      init:fallback ? () => {
        Object.defineProperty(HTMLElement.prototype,"showPopover",{value:undefined,configurable:true});
        window.EventSource = class {
          constructor(url) { if (url.startsWith("/api/events/")) window.source = this; }
          close() {}
        };
      } : fakeEvents,
      api(path) { if (path === "/api/chat/abort") return stopping.promise; },
    });
    const fn = page.locator("#composer-fn-trigger");
    const openFromFunctions = async () => {
      await fn.tap();
      await page.locator("#composer-fn-menu").getByText("切换对话模型",{exact:true}).tap();
      await menu.waitFor();
    };
    const fits = () => menu.evaluate(el => {
      const r = el.getBoundingClientRect(), list = el.querySelector(".model-quick-list");
      return r.top >= 11 && r.left >= 10 && r.right <= innerWidth - 9 && r.bottom <= innerHeight - 11 &&
        el.scrollWidth <= el.clientWidth && list.scrollWidth <= list.clientWidth && list.scrollHeight > list.clientHeight;
    });
    await tag.tap();
    await menu.waitFor();
    assert.equal(await fits(),true);
    await page.keyboard.press("Escape");
    await menu.waitFor({state:"hidden"});
    assert.ok(await tag.evaluate(el => el === document.activeElement));
    for (const [width,height] of [[360,844],[844,390]]) {
      await page.setViewportSize({width,height});
      await tag.waitFor({state:"hidden"});
      await openFromFunctions();
      assert.ok(await fits(),String(width));
      await menu.getByText("关闭",{exact:true}).tap();
      await menu.waitFor({state:"hidden"});
      assert.ok(await fn.evaluate(el => el === document.activeElement));
    }
    await page.setViewportSize({width:390,height:844});
    await emit("turn_started");
    await emit("turn_status",{phase:"queued"});
    await tag.waitFor({state:"hidden"});
    await openFromFunctions();
    await page.keyboard.press("Escape");
    await menu.waitFor({state:"hidden"});
    assert.ok(await fn.evaluate(el => el === document.activeElement));
    assert.deepEqual(aborts,[]);
    await page.locator(".capsule-stop-btn").tap();
    await t.waitFor(() => assert.equal(aborts.length,1));
    await emit("turn_status",{phase:"queued"});
    await page.locator(".reply-pending").getByText("正在输入…").waitFor();
    stopping.resolve({json:{ok:true}});
    await page.locator(".capsule-stop-btn").waitFor({state:"hidden"});
  });
}

test("mini keeps the model tag and function controls hidden", async t => {
  const {page,tag} = await conversation(t,{desktop:true,viewport:{width:380,height:540},init:() => {
    window.pywebview = {api:{get_window_state:async () => ({mode:"mini",always_on_top:false})}};
  }});
  await page.locator('html[data-desktop-mode="mini"]').waitFor();
  assert.equal(await tag.isVisible(),false);
  assert.equal(await page.locator("#composer-fn-trigger").isVisible(),false);
  assert.equal(await page.locator(".model-quick-menu").count(),0);
});

const waitingFrame = "正在等待 Unity 舞台输出新画面。";
async function stage(t) {
  const reports = [];
  const page = await openApp(t,{init:() => {
    window.WebSocket = class {
      static OPEN = 1;
      readyState = 1;
      constructor(url) {
        if (new URL(url).pathname === "/api/stage/stream") window.stream = this;
        queueMicrotask(() => this.onopen?.());
      }
      send(data) { if (data === "frame") this.requested = true; }
      close() { this.readyState = 3; this.onclose?.(); }
    };
  }, api({pathname}, req) {
    if (pathname === "/api/logs/client") reports.push(req.postDataJSON());
    if (pathname === "/api/config") return {json:{theme_settings:{bg_mode:"studio",show_studio_cutout:true,
      avatar_adapter_id:"unity_stage",avatar_manifest_id:"coat"},voice_settings:{}}};
    if (pathname === "/api/avatars") return {json:{adapters:[{id:"unity_stage",ready:true}],
      manifests:[{id:"coat",name:"测试衣装",adapter_id:"unity_stage",available:true}]}};
  }});
  await page.clock.install();
  await page.reload();
  await page.waitForFunction(() => window.stream?.requested);
  const diagnostic = (error = waitingFrame) => page.evaluate(error =>
    window.stream.onmessage({data:JSON.stringify({error})}), error);
  await diagnostic();
  await page.clock.fastForward(2800);
  await diagnostic();
  await page.clock.runFor(120);
  assert.deepEqual(reports,[]);
  assert.match(await page.locator(".avatar-stage-status-chip").innerText(),/正在加载/);
  return {page,reports,diagnostic};
}

test("Unity startup wait expires even if the peer stops responding", async t => {
  const {page,reports} = await stage(t);
  await page.clock.fastForward(7300);
  await t.waitFor(() => assert.equal(reports.length,1));
  assert.deepEqual(reports[0],{level:"ERROR",module:"stage",message:"舞台连接出错",detail:waitingFrame});
});

test("Unity never suppresses a connection failure during the first-frame grace period", async t => {
  const {page,reports} = await stage(t);
  await page.evaluate(() => window.stream.close());
  await t.waitFor(() => assert.ok(reports.some(r => r.level === "ERROR" && /断开/.test(r.detail))));
});

test("Unity reports outfit failures during startup without logging the load diagnostic", async t => {
  const {page,reports} = await stage(t);
  await page.evaluate(() => window.stream.onmessage({data:JSON.stringify({
    type:"outfit_error",outfit_id:"coat",error:"private path",
  })}));
  await t.waitFor(() => assert.ok(reports.some(r => r.level === "ERROR" && /服装加载失败/.test(r.detail))));
  assert.doesNotMatch(JSON.stringify(reports),/private path/);
});

test("Unity reports decoder errors even before the first picture", async t => {
  const {page,reports} = await stage(t);
  await page.evaluate(() => window.stream.onmessage({data:Uint8Array.of(0,1,2,3)}));
  await t.waitFor(() => assert.ok(reports.some(r => r.module === "stage" && r.level === "ERROR")));
});

test("Unity stops treating the same diagnostic as startup after one decoded picture", async t => {
  const {page,reports,diagnostic} = await stage(t);
  await page.evaluate(() => window.stream.onmessage({data:
    Uint8Array.of(113,111,105,102, 0,0,0,1, 0,0,0,1, 4,0, 255,12,34,56,78, 0,0,0,0,0,0,0,1)}));
  await page.locator('.unity-stage-canvas[data-frames="1"]').waitFor();
  await diagnostic();
  await t.waitFor(() => assert.ok(reports.some(r => r.level === "ERROR" && r.detail === waitingFrame)));
});

for (const scope of ["设为全局默认","仅本会话切换"]) {
  test("foreground permission is checked before "+scope+" without a focus event", async t => {
    let permission = "full_control", probes = 0;
    const {page,tag,menu,patches} = await conversation(t,{api(path) {
      if (path === "/api/remote/session") {
        probes++;
        return {json:{remote:true,authenticated:true,permission}};
      }
    }});
    await tag.click();
    await menu.getByRole("menuitemradio",{name:/third/}).click();
    const before = probes;
    permission = "chat_only";
    await menu.getByText(scope).click();
    await menu.waitFor({state:"detached"});
    await page.getByText(/当前设备仅可聊天，无法更改模型/).first().waitFor();
    assert.ok(probes>before);
    assert.deepEqual(patches,[]);
    await tag.click();
    await menu.getByText(/只能查看模型/).waitFor();
  });
}

test("a failed foreground probe keeps normal chat working with all model and prompt controls locked", async t => {
  let failed = false;
  const sends = [];
  const {page,tag,menu,patches,management} = await conversation(t,{permission:"full_control",api(path,req) {
    if (path === "/api/remote/session" && failed) return {status:503,json:{}};
    if (path === "/api/chat/send") {
      sends.push(req.postDataJSON());
      return {json:{turn_id:1}};
    }
  }});
  await tag.click();
  await menu.getByRole("menuitemradio",{name:/third/}).click();
  failed = true;
  await menu.getByText("设为全局默认").click();
  await menu.waitFor({state:"detached"});
  await page.getByText(/暂时无法核实权限/).first().waitFor();
  await page.locator("#composer-fn-trigger").click();
  assert.equal(await page.getByText("预览发送内容").count(),0);
  await page.keyboard.press("Escape");
  await tag.click();
  await menu.getByText(/只能查看模型/).waitFor();
  await menu.getByText("关闭").click();
  await page.locator("#chat-composer-input").fill("权限探测失败仍可聊天");
  await page.getByRole("button",{name:"发送消息"}).click();
  await t.waitFor(()=>assert.deepEqual(sends.map(s=>s.text),["权限探测失败仍可聊天"]));
  assert.deepEqual([management,patches],[[],[]]);
});

test("chat survives ASR state events during the chat_only reload following a 503",async t=>{
  const reload=Promise.withResolvers(), sends=[];
  t.after(()=>reload.resolve());
  let failed=false, recovering=false, reading=false;
  const {page,tag,emit,config,management}=await conversation(t,{permission:"full_control",api(path,req) {
    if (path==="/api/remote/session" && failed) return {status:503,json:{}};
    if (path==="/api/remote/session" && recovering) return {json:{remote:true,authenticated:true,permission:"chat_only"}};
    if (path==="/api/config" && recovering) {
      reading=true;
      return reload.promise.then(()=>({json:{...config,active_provider_id:"other",active_model_id:"third",
        providers:[{id:"other",enabled:true,models:[{id:"third",enabled:true}]}]}}));
    }
    if (path==="/api/chat/send") {
      sends.push(req.postDataJSON().text);
      return {json:{turn_id:9}};
    }
  }});
  const focus=()=>page.evaluate(()=>window.dispatchEvent(new Event("focus")));
  await page.waitForFunction(()=>!!window.source);
  failed=true;
  await focus();
  await page.getByText(/暂时无法核实权限/).first().waitFor();
  failed=false;
  recovering=true;
  await focus();
  await t.waitFor(()=>assert.ok(reading));
  await emit("asr_state",{asr_enabled:false,asr_epoch:2});
  assert.equal(await tag.locator("span").innerText(),"small");
  reload.resolve();
  await tag.getByText("third").waitFor();
  await page.locator("#chat-composer-input").fill("刷新后正常聊天");
  await page.getByRole("button",{name:"发送消息"}).click();
  await t.waitFor(()=>assert.deepEqual(sends,["刷新后正常聊天"]));
  assert.deepEqual(management,[]);
});

test("latest quick selection waits for the previous write even across closing and reopening", async t => {
  const gates = [Promise.withResolvers(),Promise.withResolvers()];
  t.after(()=>gates.forEach(g=>g.resolve()));
  const requests = [];
  const {page,tag,menu,patches} = await conversation(t,{api(path,req) {
    if (path === "/api/sessions/chat" && req.method() === "PATCH") {
      const profile_id = req.postDataJSON().profile_id;
      const wait = gates[requests.length];
      requests.push(profile_id);
      return wait.promise.then(()=>({json:{session:{...session,profile_id},messages,branches:[]}}));
    }
  }});
  async function select(model) {
    await tag.click();
    await menu.getByRole("menuitemradio",{name:model}).click();
    await menu.getByText("仅本会话切换").click();
  }
  await select(/大模型/);
  await t.waitFor(()=>assert.equal(requests.length,1));
  await page.keyboard.press("Escape");
  await menu.waitFor({state:"detached"});
  await select(/third/);
  assert.equal(patches.length,1);
  gates[0].resolve();
  await t.waitFor(()=>assert.deepEqual(requests,["other::team::large","other::third"]));
  assert.equal(await tag.locator("span").innerText(),"small");
  gates[1].resolve();
  await tag.getByText("third").waitFor();
  await menu.waitFor({state:"detached"});
});

test("quick menu selected and hovered provider names meet WCAG across all 40 theme variants", async t => {
  const {page,tag,menu} = await conversation(t);
  await page.addStyleTag({content:"* { transition:none!important; animation:none!important; }"});
  await tag.click();
  await menu.getByRole("menuitemradio",{name:/大模型/}).hover();
  const result = await menu.evaluate(menu => {
    const ctx = document.createElement("canvas").getContext("2d",{willReadFrequently:true});
    function luminance(...colors) {
      for (const color of colors) { ctx.fillStyle=color; ctx.fillRect(0,0,1,1); }
      const [r,g,b] = [...ctx.getImageData(0,0,1,1).data].map(byte => {
        const v=byte/255;
        return v<=0.04045?v/12.92:((v+0.055)/1.055)**2.4;
      });
      return 0.2126*r+0.7152*g+0.0722*b;
    }
    const selected = menu.querySelector('button[aria-checked="true"] small');
    const hovered = menu.querySelector('button:hover[aria-checked="false"] small');
    const minimum = {selected:Infinity,hovered:Infinity};
    let count = 0;
    for (const uiStyle of ["classic","porcelain","starlight","ephemera"])
      for (const theme of ["light","dark"])
        for (const accent of ["apple_blue","crimson","yousa_gold","sage","indigo"]) {
          Object.assign(document.documentElement.dataset,{uiStyle,theme,accent});
          for (const [state,node] of Object.entries({selected,hovered})) {
            const layers = [];
            for (let el=node; el; el=el.parentElement) {
              layers.unshift(getComputedStyle(el).backgroundColor);
              if (el === menu) break;
            }
            for (const wall of ["#fff","#000"]) {
              const bg=luminance(wall,...layers);
              const fg=luminance(wall,...layers,getComputedStyle(node).color);
              const ratio=(Math.max(bg,fg)+0.05)/(Math.min(bg,fg)+0.05);
              minimum[state]=Math.min(minimum[state],ratio);
            }
          }
          count++;
        }
    return {count,minimum};
  });
  assert.equal(result.count,40);
  for (const [state,ratio] of Object.entries(result.minimum)) {
    t.diagnostic(state+" minimum contrast "+ratio.toFixed(2)+":1");
    assert.ok(ratio>=4.5,state+" "+ratio);
  }
});

const inspection = {total_estimated_tokens:300, static_prefix_tokens:100, token_breakdown:{history:30}, usage:{prompt_tokens:50},
  cache_lint_warnings:[],activated_world_info:[],activated_capsules:[],messages:[{role:"user",content:"测试原文"}]};
async function inspect(page) {
  await page.locator("#composer-fn-trigger").click();
  await page.getByRole("button",{name:"预览发送内容"}).click();
  const dialog = page.getByRole("dialog",{name:"待发送的内容"});
  await dialog.waitFor();
  return dialog;
}

test("chat_only requests offline counts and never exposes prompt diagnostics on failure",async t=>{
  const requests=[];
  const {page}=await conversation(t,{permission:"chat_only",api(path,req) {
    if (path!=="/api/chat/inspect") return;
    requests.push(req.postDataJSON());
    return {status:422,json:{detail:{passed:false,issues:[{code:"dynamic_macro",block:"main",message:"私有提示内容"}]}}};
  }});
  await page.locator("#chat-composer-input").fill("待发送草稿");
  const dialog=await inspect(page);
  await dialog.getByText(/试算失败/).waitFor();
  assert.doesNotMatch(await dialog.textContent(),/私有提示内容|查看日志/);
  assert.deepEqual(requests,[{session_id:session.id,draft_text:"待发送草稿",attachments:[],context_draft:{},include_messages:false}]);
});

test("a continuously visible remote inspector polls until closed and drops plaintext on downgrade",async t=>{
  let permission="full_control", probes=0;
  const requests=[];
  const {page}=await conversation(t,{api(path,req) {
    if (path==="/api/remote/session") {
      probes++;
      return {json:{remote:true,authenticated:true,permission}};
    }
    if (path==="/api/chat/inspect") {
      requests.push(req.postDataJSON());
      if (permission==="full_control") return {json:inspection};
      return {json:{workbench:{redacted:true},total_estimated_tokens:240,static_prefix_tokens:50,
        token_breakdown:{history:190},context_budget:{estimated_input:260,input_limit:1000}}};
    }
  }});
  await page.clock.install();
  const first=await inspect(page);
  await first.getByText("测试原文",{exact:true}).waitFor();
  await first.getByText("关闭",{exact:true}).click();
  await first.waitFor({state:"detached"});
  const closed=probes;
  await page.clock.fastForward(6500);
  assert.equal(probes,closed);
  const dialog=await inspect(page);
  await dialog.getByText("测试原文",{exact:true}).waitFor();
  const before=probes;
  permission="chat_only";
  await page.clock.fastForward(3100);
  await dialog.waitFor({state:"detached",timeout:2000});
  assert.equal(await page.getByText("测试原文").count(),0);
  await page.clock.fastForward(6500);
  assert.equal(probes,before+1);
  assert.equal(requests.length,2);
  const summary=await inspect(page);
  await summary.getByText(/260 \/ 1000/).waitFor();
  assert.match(await summary.innerText(),/仅显示试算统计.*240 token.*50 token/s);
  assert.equal(await summary.locator(".inspector-msgs").count(),0);
  assert.equal(requests.length,3);
  assert.equal(requests.at(-1).include_messages,false);
  assert.deepEqual(requests.at(-1).context_draft,{});
});

for (const pending of [false,true]) {
  test("revoking access discards prompt text and aborts buffered responses, pending="+pending,async t => {
    let permission = "full_control";
    const {page} = await conversation(t,{api(path) {
      if (path === "/api/remote/session") return {json:{remote:true,authenticated:true,permission}};
    }});
    await page.evaluate(({pending,inspection}) => {
      const fetch = window.fetch;
      window.fetch = (url,init) => {
        if (url !== "/api/chat/inspect") return fetch(url,init);
        if (JSON.parse(init.body).include_messages === false) {
          return Promise.resolve(Response.json({...inspection,cache_lint_warnings:["私有警告"],
            activated_world_info:["私有设定"],model_id:"私有型号",total_estimated_tokens:123}));
        }
        window.previewSignal = init.signal;
        return new Promise(resolve=>{
          window.releasePreview=()=>resolve(Response.json(inspection));
          if (!pending) window.releasePreview();
        });
      };
    },{pending,inspection});
    const dialog = await inspect(page);
    await page.waitForFunction(()=>!!window.previewSignal);
    if (!pending) await dialog.getByText("测试原文",{exact:true}).waitFor();
    permission="chat_only";
    await page.evaluate(()=>window.dispatchEvent(new Event("focus")));
    await dialog.waitFor({state:"detached"});
    assert.ok(await page.evaluate(()=>window.previewSignal.aborted));
    assert.equal(await page.getByText("测试原文").count(),0);
    const summary=await inspect(page);
    await summary.getByText(/123 token/).waitFor();
    await page.evaluate(async()=>{ window.releasePreview(); await new Promise(requestAnimationFrame); });
    assert.doesNotMatch(await summary.textContent(),/测试原文|私有|发送给模型的消息/);
    assert.ok(await page.evaluate(()=>window.previewSignal.aborted));
    permission="full_control";
    await page.evaluate(()=>window.dispatchEvent(new Event("focus")));
    await page.getByText("场景导演便签").waitFor({state:"attached"});
    assert.equal(await dialog.count(),0);
    assert.equal(await page.getByText("测试原文").count(),0);
  });
}

test("inspector shows real per-swipe SSE counters after history refresh and omits them after a cold reload",async t=>{
  let reads=0;
  const {page,emit}=await conversation(t,{api(path,req) {
    if (path === "/api/chat/inspect") return {json:inspection};
    if (path === "/api/sessions/chat" && req.method()==="GET") reads++;
  }});
  await page.waitForFunction(()=>!!window.source);
  const before=reads;
  await emit("turn_started");
  await emit("usage",{usage:{cache_write_tokens:334}});
  await emit("turn_completed",{display_text:"已完成",usage:{reasoning_tokens:171}});
  await t.waitFor(()=>assert.ok(reads>before));
  const dialog=await inspect(page);
  await dialog.getByText("测试原文",{exact:true}).waitFor();
  assert.match(await dialog.innerText(),/上轮回复回执.*缓存写入 334 token.*推理 171 token/);
  await page.reload();
  await page.waitForFunction(()=>!!window.source);
  const reloaded=await inspect(page);
  await reloaded.getByText("测试原文",{exact:true}).waitFor();
  assert.doesNotMatch(await reloaded.innerText(),/回执.*缓存写入|推理 0 token/);
});

for (const [scope,path] of [["设为全局默认","/api/config"],["仅本会话切换","/api/sessions/chat"]]) {
  test("a config save cannot slip between the permission check and "+scope, async t => {
    const probe=Promise.withResolvers();
    t.after(()=>probe.resolve());
    let hold=false, checking=false;
    const {page,tag,menu,patches}=await conversation(t,{permission:"full_control",api(url) {
      if (url==="/api/health") return {json:{tts_ready:true,is_ascii_path:true}};
      if (hold && url==="/api/remote/session") {
        checking=true;
        return probe.promise.then(()=>({json:{remote:true,authenticated:true,permission:"full_control"}}));
      }
    }});
    await tag.click();
    await menu.getByRole("menuitemradio",{name:/third/}).click();
    hold=true;
    await menu.getByText(scope).click();
    await t.waitFor(()=>assert.ok(checking));
    // Simulate an unrelated save without dismissing the pending menu.
    await page.getByText("回复自动朗读语音",{exact:true}).dispatchEvent("click");
    probe.resolve();
    await t.waitFor(()=>assert.equal(patches.length,2));
    assert.equal(patches[0][0],path);
    assert.equal(patches[0][1].active_model_id ?? patches[0][1].profile_id,
      path==="/api/config" ? "third" : "other::third");
    assert.ok(patches[1][1].voice_settings);
  });
}

test("the global permission probe waits for older config writes before authorizing a queued change", async t => {
  const save=Promise.withResolvers();
  t.after(()=>save.resolve());
  let permission="full_control", probes=0;
  const {page,tag,menu,config,patches}=await conversation(t,{api(path,req) {
    if (path==="/api/health") return {json:{tts_ready:true,is_ascii_path:true}};
    if (path==="/api/remote/session") {
      probes++;
      return {json:{remote:true,authenticated:true,permission}};
    }
    if (path==="/api/config" && req.method()==="PATCH" && req.postDataJSON().voice_settings) {
      return save.promise.then(()=>({json:config}));
    }
  }});
  await page.locator("#composer-fn-trigger").click();
  await page.getByText("回复自动朗读语音",{exact:true}).click();
  await t.waitFor(()=>assert.equal(patches.length,1));
  await tag.click();
  await menu.getByRole("menuitemradio",{name:/third/}).click();
  const before=probes;
  await menu.getByText("设为全局默认").click();
  await menu.locator('[aria-busy="true"]').waitFor();
  assert.equal(probes,before);
  permission="chat_only";
  save.resolve();
  await menu.waitFor({state:"detached"});
  assert.ok(probes>before);
  assert.equal(patches.length,1);
  assert.ok(patches[0][1].voice_settings);
});
