import assert from "node:assert/strict";
import test from "node:test";
import { openApp } from "./support/browser.mjs";

test("desktop close can cancel, keep capture, stop pending devices or quit", async t => {
  const page = await openApp(t, {desktop: true, init: () => {
    window.steps = [];
    window.pywebview = {api: {
      get_window_state: async () => ({mode: "main", always_on_top: false}),
      report_companion_status: async (mic, vision) => { window.sensors = {mic, vision}; },
      confirm_hide_to_tray: async () => { window.steps.push("hide"); return {ok: true}; },
      quit_app: async () => { window.steps.push("quit"); return {ok: true}; },
    }};
    window.addEventListener("tavern:companion-stop", () => window.steps.push("stop"));
    navigator.mediaDevices.getUserMedia = () => new Promise(resolve => {
      window.grant = () => resolve({getTracks: () => [{stop() { window.steps.push("release"); }}]});
    });
  }});
  await page.getByRole("button", {name: "视觉", exact:true}).click();
  await page.getByLabel("看屏幕", {exact:true}).check();
  await page.getByLabel("看摄像头", {exact:true}).check();
  await page.keyboard.press("Escape");
  await page.waitForFunction(() => window.sensors?.vision);
  const dialog = page.getByRole("dialog", {name:"收起酒馆"});
  const ask = async () => {
    await page.evaluate(() => window.dispatchEvent(new Event("tavern:companion-close")));
    await dialog.waitFor();
  };
  await ask();
  assert.match(await dialog.innerText(), /屏幕.*摄像头/);
  await page.keyboard.press("Escape");
  await dialog.waitFor({state:"hidden"});
  assert.deepEqual(await page.evaluate(() => window.steps), []);
  await ask();
  await dialog.getByRole("button", {name:"保持采集并收起"}).click();
  await dialog.waitFor({state:"hidden"});
  assert.equal(await page.evaluate(() => window.sensors.vision), true);
  await page.setViewportSize({width:380, height:540});
  await ask();
  await dialog.getByRole("button", {name:"停止采集并收起"}).click();
  await page.waitForFunction(() => !window.sensors.vision);
  await page.evaluate(() => window.grant());
  assert.deepEqual(await page.evaluate(() => window.steps), ["hide","stop","hide","release"]);
  await page.getByRole("button", {name:"视觉", exact:true}).click();
  await page.getByLabel("看屏幕", {exact:true}).check();
  await ask();
  await dialog.getByRole("button", {name:"彻底退出"}).click();
  assert.deepEqual(await page.evaluate(() => window.steps.slice(-2)), ["stop","quit"]);
});

async function openSyntheticCall(t, api) {
  const session = {id: "call", character_id: "sample", active_branch_id: "main"};
  const page = await openApp(t, {
    init: () => {
      window.EventSource = class {
        constructor() {
          window.emitCallEvent = packet => this.onmessage?.({data: JSON.stringify(packet)});
          window.disconnectCallEvents = () => this.onerror?.();
        }
        close() {}
      };
      window.micStops = 0;
      const track = {stop() { window.micStops++; }};
      navigator.mediaDevices.getUserMedia = async () => ({getTracks: () => [track], getAudioTracks: () => [track]});
      window.AudioWorkletNode = class {
        constructor() { window.micPort = this.port = {close() {}}; }
        connect() { return this; }
        disconnect() {}
      };
      window.AudioContext = class {
        sampleRate = 16000;
        state = "running";
        audioWorklet = {addModule: async () => {}};
        async resume() {} async close() {}
        createMediaStreamSource() { return {connect: target => target}; }
      };
    },
    api(url, req) {
      const override = api(url, req);
      if (override !== undefined) return override;
      if (url.pathname === "/api/sessions") return {json: {sessions: [session]}};
      if (url.pathname === "/api/sessions/call") return {json: {session, active_branch_id: "main", messages: [], branches: []}};
    },
  });
  await page.getByRole("button", {name:"通话", exact:true}).click();
  await page.getByLabel("自由语音通话", {exact:true}).check();
  await page.waitForFunction(() => window.micPort?.onmessage);
  await page.keyboard.press("Escape");
  async function speak(blocks = 3) {
    await page.evaluate(async count => {
      const data = Float32Array.from({length: 1600}, (_, i) =>
        .15 * Math.sin(i * 2 * Math.PI * 200 / 16000) + .03 * Math.sin(i * 2 * Math.PI * 400 / 16000));
      for (let i = 0; i < count; ++i) await window.micPort.onmessage?.({data});
      for (let i = 0; i < 12; ++i) await window.micPort.onmessage?.({data: new Float32Array(1600)});
    }, blocks);
    await page.locator("#chat-composer-input:enabled").waitFor();
  }
  return {page, speak};
}

for (const change of ["asr_state", "connected", "rejected", "rapid", "reconnect"]) test("disabling recognition stops capture and drops queued audio on " + change, async t => {
  const first = Promise.withResolvers();
  t.after(() => first.resolve({json:{text:""}}));
  let uploads = 0, sent = 0;
  const {page,speak} = await openSyntheticCall(t, url => {
    if (url.pathname === "/api/voice/asr") return ++uploads === 1 ? first.promise : {json:{text:"第二句"}};
    if (url.pathname === "/api/chat/send") { sent++; return {json:{skipped:true}}; }
  });
  await page.evaluate(() => {
    const hello = {type:"connected", server_id:"app", asr_enabled:true, asr_epoch:3};
    window.emitCallEvent(hello);
    window.disconnectCallEvents();
    window.emitCallEvent(hello);
  });
  assert.equal(await page.evaluate(() => window.micStops),0);
  const recording = speak();
  await t.waitFor(() => assert.equal(uploads,1));
  await speak();
  if (change === "rejected") {
    first.resolve({status:409, json:{detail:"语音识别已关闭"}});
  } else if (change === "rapid") {
    await page.evaluate(() => {
      window.emitCallEvent({type:"asr_state",asr_enabled:false,asr_epoch:4});
      window.emitCallEvent({type:"asr_state",asr_enabled:true,asr_epoch:4});
    });
  } else if (change === "reconnect") {
    await page.evaluate(() => {
      window.disconnectCallEvents();
      window.emitCallEvent({type:"connected",server_id:"app",asr_enabled:true,asr_epoch:4});
    });
  } else {
    await page.evaluate(type => window.emitCallEvent({type, asr_enabled:false}), change);
  }
  await page.waitForFunction(() => window.micStops === 1, null, {timeout:2000});
  first.resolve({json:{text:"旧录音"}});
  await recording;
  assert.equal(uploads,1);
  assert.equal(sent,0);
  assert.equal(await page.getByRole("button",{name:"关闭自由通话"}).count(),0);
  if (change !== "rejected") {
    await page.getByRole("button",{name:"通话",exact:true}).click();
    const toggle = page.getByLabel("自由语音通话",{exact:true});
    assert.equal(await toggle.isEnabled(),change === "rapid" || change === "reconnect");
    await page.evaluate(() => window.emitCallEvent({type:"asr_state",asr_enabled:true}));
    await t.waitFor(async () => assert.equal(await toggle.isEnabled(),true));
    assert.equal(await toggle.isChecked(),false);
  }
});

test("free calls send concise answers but ignore isolated fillers and punctuation", async t => {
  const recognized = ["好。", "啊", "不", "！", "行！", "哦", "对", "是", "别", "好的"];
  const sent = [];
  let index = 0;
  const {speak} = await openSyntheticCall(t, (url,req) => {
    if (url.pathname === "/api/voice/asr") return {json: {text: recognized[index++]}};
    if (url.pathname === "/api/chat/send") { sent.push(req.postDataJSON().text); return {json: {skipped: true}}; }
  });
  for (const _ of recognized) await speak();
  await t.waitFor(() => assert.equal(sent.at(-1), "好的"));
  assert.equal(index, recognized.length);
  assert.deepEqual(sent, ["好。", "不", "行！", "对", "是", "别", "好的"]);
});

test("a slow ASR request keeps the next two utterances in order with a bounded backlog", async t => {
  const first = Promise.withResolvers();
  t.after(() => first.resolve({json:{text:""}}));
  const sent = [];
  let uploads = 0;
  const {page, speak} = await openSyntheticCall(t, (url,req) => {
    if (url.pathname === "/api/voice/asr") {
      uploads++;
      return uploads === 1 ? first.promise : {json:{text:"第" + uploads + "句"}};
    }
    if (url.pathname === "/api/chat/send") {
      sent.push(req.postDataJSON().text);
      return {json:{skipped:true}};
    }
  });
  const recording = speak();
  await t.waitFor(() => assert.equal(uploads,1));
  await speak();
  await speak();
  await speak();
  assert.equal(uploads,1);
  assert.deepEqual(sent,[]);
  assert.match(await page.locator("body").innerText(), /语音积压/);
  first.resolve({json:{text:"第1句"}});
  await recording;
  await t.waitFor(() => assert.deepEqual(sent,["第1句","第2句","第3句"]));
  assert.equal(uploads,3);
});

for (const enabled of [true, false]) test("queued speech respects barge-in set to " + enabled + " if the first reply starts while waiting", async t => {
  const first = Promise.withResolvers();
  t.after(() => first.resolve({json:{text:""}}));
  const actions = [];
  let uploads = 0;
  const {page,speak} = await openSyntheticCall(t, (url,req) => {
    if (url.pathname === "/api/config") return {json:{theme_settings:{},voice_settings:{},live_voice_settings:{barge_in_enabled:enabled}}};
    if (url.pathname === "/api/voice/asr") return ++uploads === 1 ? first.promise : {json:{text:"我还没说完"}};
    if (url.pathname === "/api/chat/abort") {
      actions.push("打断" + req.postDataJSON().turn_id);
      return {json:{ok:true}};
    }
    if (url.pathname === "/api/chat/send") {
      actions.push(req.postDataJSON().text);
      return {json:actions.length === 1 ? {turn_id:21} : {skipped:true}};
    }
  });
  const recording = speak();
  await t.waitFor(() => assert.equal(uploads,1));
  await speak();
  first.resolve({json:{text:"我想说"}});
  await recording;
  if (!enabled) await page.getByText(/打断已关闭/).first().waitFor();
  assert.equal(uploads,2);
  assert.deepEqual(actions, enabled ? ["我想说","打断21","我还没说完"] : ["我想说"]);
});

for (const slowHistory of [false, true]) test("a third utterance cuts only the current reply and sends in order, slow history=" + slowHistory, async t => {
  const first = Promise.withResolvers(), second = Promise.withResolvers(), history = Promise.withResolvers();
  t.after(() => {
    first.resolve({json:{text:""}});
    second.resolve({json:{text:""}});
    history.resolve({status:503,json:{}});
  });
  const actions = [];
  let uploads = 0, turns = 0;
  const {speak} = await openSyntheticCall(t, (url,req) => {
    if (url.pathname === "/api/sessions/call" && slowHistory && turns === 1) return history.promise;
    if (url.pathname === "/api/voice/asr") return [first.promise,second.promise,{json:{text:"第三句"}}][uploads++];
    if (url.pathname === "/api/chat/abort") {
      actions.push("打断" + req.postDataJSON().turn_id);
      return {json:{ok:true}};
    }
    if (url.pathname === "/api/chat/send") {
      actions.push(req.postDataJSON().text);
      return {json:++turns < 3 ? {turn_id:turns} : {skipped:true}};
    }
  });
  const recording = speak();
  await t.waitFor(() => assert.equal(uploads,1));
  await speak();
  first.resolve({json:{text:"第一句"}});
  await t.waitFor(() => assert.equal(uploads,2));
  await speak(7);
  await t.waitFor(() => assert.deepEqual(actions,["第一句","打断1"]));
  second.resolve({json:{text:"第二句"}});
  await recording;
  assert.equal(uploads,3);
  assert.deepEqual(actions,["第一句","打断1","第二句","打断2","第三句"]);
});

for (const stopAll of [false,true]) test("stop during on-demand capture drops the unsent voice turn, stop all=" + stopAll, async t => {
  const frame = Promise.withResolvers();
  t.after(() => frame.resolve({json:{}}));
  let captures = 0;
  const sent = [];
  const {page,speak} = await openSyntheticCall(t, (url,req) => {
    if (url.pathname === "/api/config") return {json:{theme_settings:{},voice_settings:{},active_model_id:"vision",vision_settings:{on_demand_capture:true}}};
    if (url.pathname === "/api/voice/asr") return {json:{text:"不再发送"}};
    if (url.pathname === "/api/vision/targets") return {json:{targets:[{id:"primary",title:"主屏幕"}]}};
    if (url.pathname === "/api/vision/frame") return ++captures === 1 ? frame.promise : {json:{source:"screen",b64_jpeg:"AA=="}};
    if (url.pathname === "/api/chat/send") {
      sent.push(req.postDataJSON().text);
      return {json:{skipped:true}};
    }
  });
  await page.getByRole("button",{name:"视觉",exact:true}).click();
  await page.getByLabel("看屏幕",{exact:true}).check();
  await page.keyboard.press("Escape");
  const recording = speak();
  await t.waitFor(() => assert.equal(captures,1));
  if (stopAll) await page.evaluate(() => window.dispatchEvent(new Event("tavern:companion-stop")));
  else await page.getByRole("button",{name:"关闭自由通话"}).click();
  const input = page.locator("#chat-composer-input");
  await input.fill("下一条手动输入");
  await input.press("Enter");
  frame.resolve({json:{source:"screen",b64_jpeg:"AA=="}});
  await recording;
  await t.waitFor(() => assert.deepEqual(sent,["下一条手动输入"]));
});

test("ending the call after dispatch does not cancel the current chat POST", async t => {
  const result = Promise.withResolvers();
  t.after(() => result.resolve({json:{skipped:true}}));
  let sent = false, aborted = false;
  const {page,speak} = await openSyntheticCall(t, url => {
    if (url.pathname === "/api/voice/asr") return {json:{text:"请继续回答"}};
    if (url.pathname === "/api/chat/send") { sent = true; return result.promise; }
    if (url.pathname === "/api/chat/abort") aborted = true;
  });
  await page.evaluate(() => {
    const native = window.fetch.bind(window);
    window.fetch = (url, init) => {
      if (String(url).includes("/api/chat/send")) window.chatSignal = init.signal;
      return native(url,init);
    };
  });
  const recording = speak();
  await t.waitFor(() => assert.ok(sent));
  await page.getByRole("button",{name:"关闭自由通话"}).click();
  result.resolve({json:{skipped:true}});
  await recording;
  assert.equal(await page.evaluate(() => !!window.chatSignal?.aborted),false);
  assert.equal(aborted,false);
});

test("ending a call discards queued speech and a late ASR result, even across restart", async t => {
  const first = Promise.withResolvers();
  t.after(() => first.resolve({json:{text:""}}));
  const sent = [];
  let uploads = 0;
  const {page,speak} = await openSyntheticCall(t, (url,req) => {
    if (url.pathname === "/api/voice/asr") return ++uploads === 1 ? first.promise : {json:{text:"新的通话"}};
    if (url.pathname === "/api/chat/send") {
      sent.push(req.postDataJSON().text);
      return {json:{skipped:true}};
    }
  });
  await page.evaluate(() => {
    const native = window.fetch.bind(window);
    window.fetch = (url, init) => String(url).includes("/api/voice/asr")
      ? native(url,{...init,signal:undefined}) : native(url,init);
  });
  const recording = speak();
  await t.waitFor(() => assert.equal(uploads,1));
  await speak();
  await page.getByRole("button",{name:"关闭自由通话"}).click();
  await page.getByRole("button",{name:"通话",exact:true}).click();
  await page.getByLabel("自由语音通话",{exact:true}).check();
  await page.waitForFunction(() => window.micPort?.onmessage);
  first.resolve({json:{text:"旧通话"}});
  await recording;
  await speak();
  await t.waitFor(() => assert.deepEqual(sent,["新的通话"]));
  assert.equal(uploads,2);
});

test("a late voice transcript cannot replace newer lyrics typed during relay", async t => {
  const transcript = Promise.withResolvers();
  const lines = [];
  let listening = false;
  const {page, speak} = await openSyntheticCall(t, (url,req) => {
    if (url.pathname === "/api/config") return {json:{theme_settings:{},voice_settings:{},singing_settings:{relay_enabled:true}}};
    if (url.pathname === "/api/songs") return {json:{songs:[{id:"wind",title:"清风",kind:"song",aliases:[],lrc_file:"lyrics.lrc",character_id:"sample"}]}};
    if (url.pathname === "/api/voice/asr") { listening = true; return transcript.promise; }
    if (url.pathname.endsWith("/relay")) {
      lines.push(req.postDataJSON().line);
      return {status:422, json:{}};
    }
  });
  t.after(() => transcript.resolve({json:{text:""}}));
  const input = page.locator("#chat-composer-input");
  await input.fill("接唱《清风》");
  await input.press("Enter");
  await page.getByText(/你先唱或输入/).waitFor();
  const reading = speak();
  await t.waitFor(() => assert.ok(listening));
  await input.fill("改成这一句");
  await input.press("Enter");
  await page.getByText(/没对上下一句/).waitFor();
  transcript.resolve({json:{text:"先录的那一句"}});
  await reading;
  await page.getByRole("button",{name:"退出",exact:true}).click();
  assert.deepEqual(lines,["改成这一句"]);
});

test("microphone barge-in sends the heard prefix after generation has finished", async t => {
  const session = {id: "call", character_id: "sample", active_branch_id: "main"};
  const page = await openApp(t, {
    init: () => {
      window.EventSource = class {
        constructor() { window.emit = packet => this.onmessage?.({data: JSON.stringify(packet)}); }
        close() {}
      };
      navigator.mediaDevices.getUserMedia = async () => ({getTracks: () => [], getAudioTracks: () => []});
      window.AudioWorkletNode = class {
        constructor() { window.micPort = this.port = {close() {}}; }
        connect() { return this; }
        disconnect() {}
      };
      window.AudioContext = class {
        sampleRate = 16000;
        state = "running";
        get currentTime() { return window.audioTime || 0; }
        audioWorklet = {addModule: async () => {}};
        async resume() {} close() { return Promise.resolve(); }
        createMediaStreamSource() { return {connect: target => target}; }
        createAnalyser() { return {frequencyBinCount: 128, connect() {}, getFloatTimeDomainData() {}, getByteFrequencyData() {}}; }
        createGain() { return {gain: {value: 1}, connect() {}}; }
        decodeAudioData() { return {duration: 1, sampleRate: 16000, getChannelData: () => new Float32Array(16000)}; }
        createBufferSource() {
          const source = { connect() {}, disconnect() {}, stop() {}, start() { (window.sources ||= []).push(source); } };
          return source;
        }
      };
    },
    api(url) {
      if (url.pathname === "/api/sessions") return {json: {sessions: [session]}};
      if (url.pathname === "/api/sessions/call") return {json: {session, active_branch_id: "main", messages: [], branches: []}};
      if (url.pathname === "/api/chat/abort") return {json: {ok: true, epoch: 2}};
    },
  });
  await page.getByRole("button", {name:"通话", exact:true}).click();
  await page.getByLabel("自由语音通话", {exact:true}).check();
  await page.waitForFunction(() => window.micPort?.onmessage && window.emit);
  await page.evaluate(() => {
    const target = {turn_id: 41, message_id: "m", swipe_id: "w"};
    window.emit({...target, type: "turn_started", tts_expected: true});
    for (const idx of [1, 2]) window.emit({...target, type: "segment_ready", seg_idx: idx, pause_after_ms: 0, audio_url: "/api/audio/" + idx});
    window.emit({...target, type: "turn_completed", last_voice_seg_idx: 2});
  });
  await page.waitForFunction(() => window.sources?.length === 1);
  await page.evaluate(() => { window.audioTime = 1; window.sources[0].onended(); });
  await page.waitForFunction(() => window.sources?.length === 2);
  const request = page.waitForRequest(req => req.url().endsWith("/api/chat/abort"));
  await page.evaluate(() => {
    window.audioTime = 1.1;
    const data = Float32Array.from({length: 1600}, (_, i) =>
      .15 * Math.sin(i * 2 * Math.PI * 200 / 16000) + .03 * Math.sin(i * 2 * Math.PI * 400 / 16000));
    for (let i = 0; i < 8; ++i) window.micPort.onmessage({data});
  });
  const body = (await request).postDataJSON();
  assert.equal(body.truncated_message_id, "m");
  assert.equal(body.truncated_swipe_id, "w");
  assert.equal(body.last_completed_seg_idx, 1);
  assert.equal(body.active_seg_idx, 2);
  assert.ok(Math.abs(body.played_ratio - .1) < .001);
  assert.equal(body.turn_id, 41);
  assert.ok(body.playback_client);
});

test("voice and vision have named keyboard entries at all main and mini sizes", async t => {
  const session = {id: "one", title: "有名字的对话", character_id: "sample", active_branch_id: "main"};
  const page = await openApp(t, {desktop: true, init: () => {
    window.testMode = "main";
    window.pywebview = {api: {get_window_state: async () => ({mode: window.testMode, always_on_top: false})}};
    navigator.mediaDevices.getUserMedia = () => new Promise(() => {});
  }, api(url) {
    if (url.pathname === "/api/sessions") return {json: {sessions: [session]}};
    if (url.pathname === "/api/sessions/one") return {json: {session, active_branch_id: "main", messages: [], branches: []}};
    if (url.pathname === "/api/vision/targets") return {json:{targets:[{id:"primary",title:"主屏幕"}]}};
  }});
  await page.getByRole("button", {name: "迷你窗", exact:true}).waitFor();
  await page.getByRole("button", {name:"视觉",exact:true}).click();
  await page.getByLabel("看屏幕",{exact:true}).check();
  await page.getByLabel("看摄像头",{exact:true}).check();
  await page.keyboard.press("Escape");
  await page.getByRole("button",{name:"通话",exact:true}).click();
  await page.getByLabel("自由语音通话",{exact:true}).check();
  await page.keyboard.press("Escape");
  for (const [width,height,mode] of [[1440,900,"main"],[1080,760,"main"],[1024,768,"main"],[840,700,"main"],
    [768,1024,"main"],[390,844,"main"],[380,540,"mini"],[320,480,"mini"]]) {
    await page.setViewportSize({width,height});
    await page.evaluate(mode => { window.testMode = mode; window.dispatchEvent(new Event("desktopstatechange")); }, mode);
    await page.waitForFunction(mode => document.documentElement.dataset.desktopMode === mode, mode);
    for (const label of ["通话","视觉"]) {
      const trigger = page.getByRole("button", {name:label, exact:true});
      assert.ok(await trigger.locator("span").isVisible(), width + " " + label);
      assert.ok(await trigger.locator("svg").isVisible());
      assert.ok(await trigger.evaluate(el => {
        const r = el.getBoundingClientRect();
        return r.left >= 0 && r.right <= innerWidth && el.contains(document.elementFromPoint(r.x+r.width/2,r.y+r.height/2));
      }), width + " " + label);
      await trigger.focus();
      await page.keyboard.press("Enter");
      const panel = page.getByRole("dialog", {name:label, exact:true});
      const rect = await panel.boundingBox();
      assert.ok(rect && rect.x >= 0 && rect.x + rect.width <= width && rect.y + rect.height <= height,
        JSON.stringify({width,height,label,rect}));
      await page.keyboard.press("Escape");
      assert.equal(await trigger.evaluate(el => el === document.activeElement), true);
    }
    assert.ok(await page.locator(".top-bar").evaluate(el => el.scrollWidth <= innerWidth), width);
    for (const name of ["停止看屏幕","关闭摄像头","关闭自由通话"]) {
      assert.ok(await page.getByRole("button",{name,exact:true}).evaluate(el => {
        const r = el.getBoundingClientRect();
        return el.contains(document.elementFromPoint(r.x+r.width/2,r.y+r.height/2));
      }),width + " " + name);
    }
  }
  for (const name of ["停止看屏幕","关闭摄像头","关闭自由通话"])
    await page.getByRole("button",{name,exact:true}).click();
  assert.equal(await page.locator(".live-sensors").count(),0);
});

test("vision settings choose an enabled auxiliary model without activating devices", async t => {
  let config = {active_provider_id: "local", active_model_id:"chat",
    providers:[{id:"local",name:"本地服务",protocol:"openai_compat",enabled:true,models:[
      {id:"chat",name:"对话",supports_vision:false,enabled:true},
      {id:"image",name:"读图模型",supports_vision:true,enabled:true},
      {id:"disabled",name:"已关闭模型",supports_vision:true,enabled:false},
    ]}], vision_settings:{}, voice_settings:{}, theme_settings:{}};
  let targets = 0;
  const page = await openApp(t,{api(url,req) {
    if (url.pathname === "/api/config") {
      if (req.method() === "PATCH") config = {...config,vision_settings:{...config.vision_settings,...req.postDataJSON().vision_settings}};
      return {json: config};
    }
    if (url.pathname === "/api/vision/targets") { targets++; return {json:{targets:[]}}; }
    if (url.pathname === "/api/providers") return {json:{providers:config.providers}};
  }});
  await page.getByRole("button",{name:"视觉",exact:true}).click();
  await page.getByRole("button",{name:"视觉设置"}).click();
  const panel = page.getByRole("tabpanel",{name:"视觉",exact:true});
  const eye = panel.getByRole("combobox",{name:"视觉辅助模型",exact:true});
  await eye.waitFor();
  await t.waitFor(async () => assert.equal(await eye.locator("option").count(),2));
  await eye.selectOption({label:"读图模型"});
  await t.waitFor(() => assert.equal(config.vision_settings.vision_model_id,"image"));
  assert.equal(config.vision_settings.vision_provider_id,"local");
  assert.equal(await panel.getByLabel("看摄像头",{exact:true}).isChecked(),false);
  assert.equal(targets,0);
  await panel.getByRole("button",{name:"管理模型服务"}).click();
  await page.getByRole("tabpanel",{name:/模型/}).waitFor();
});

test("screen sharing requires opt-in, exposes a stop button and stays in bounds in a mini window", async t => {
  let targetsRead = 0;
  const page = await openApp(t, {
    desktop: true, viewport: {width: 380, height: 540},
    init: () => { window.pywebview = {api: {get_window_state: async () => ({mode: "mini", always_on_top: false})}}; },
    api(url) {
      if (url.pathname === "/api/vision/targets") {
        targetsRead++;
        return {json: {targets: [{id: "primary", title: "主屏幕"}]}};
      }
    },
  });
  const trigger = page.getByRole("button", {name: "视觉", exact: true});
  const call = page.getByRole("button", {name: "通话", exact: true});
  await call.click();
  assert.equal(await page.getByRole("dialog", {name: "通话", exact: true}).getByLabel("自由语音通话").isChecked(), false);
  assert.equal(await page.getByLabel("看摄像头", {exact:true}).count(), 0);
  await trigger.click();
  const card = page.getByRole("dialog", {name: "视觉", exact: true});
  assert.equal(await card.getByLabel("看屏幕", {exact: true}).isChecked(), false);
  assert.equal(await card.getByLabel("看摄像头", {exact: true}).isChecked(), false);
  assert.equal(await card.getByLabel("自由语音通话", {exact: true}).count(), 0);
  assert.equal(targetsRead, 0);
  await card.getByLabel("看屏幕", {exact: true}).click();
  await card.getByLabel("屏幕或窗口").waitFor();
  await t.waitFor(() => assert.ok(targetsRead >= 1));
  const rect = await card.boundingBox();
  assert.ok(rect.x >= 0 && rect.x + rect.width <= 380 && rect.y + rect.height <= 540);
  await page.keyboard.press("Escape");
  assert.equal(await trigger.evaluate(el => el === document.activeElement), true);
  const stop = page.getByRole("button", {name: "停止看屏幕"});
  await stop.click();
  assert.equal(await stop.count(), 0);
});

test("a missing recognizer explains why live voice is unavailable before opening the microphone", async t => {
  const session = {id: "one", title: "测试", character_id: "sample", active_branch_id: "main"};
  const page = await openApp(t, {api(url) {
    if (url.pathname === "/api/health") return {json: {asr_ready: false, is_ascii_path: true}};
    if (url.pathname === "/api/sessions") return {json: {sessions: [session]}};
    if (url.pathname === "/api/sessions/one") return {json: {session, active_branch_id: "main", messages: [], branches: []}};
  }});
  await page.getByRole("button", {name: "通话", exact:true}).click();
  const panel = page.getByRole("dialog", {name: "通话", exact:true});
  assert.equal(await panel.getByLabel("自由语音通话").isDisabled(), true);
  assert.match(await panel.innerText(), /本地语音识别组件/);
  await panel.getByRole("button", {name: "通话设置"}).click();
  await page.getByRole("tabpanel", {name: "通话", exact:true}).getByLabel("启用语音识别").waitFor();
});

for (const lateResponse of [true, false]) test(lateResponse
  ? "the real audio worklet transcribes a synthetic utterance, and stopping discards pending speech"
  : "closing a call aborts its in-flight transcription request and the next call works", async t => {
  const session = {id: "one", title: "测试", character_id: "sample", active_branch_id: "main"};
  const transcription = Promise.withResolvers();
  t.after(() => { transcription.resolve({json: {text: ""}}); });
  let wav, utterances = 0;
  const sent = [];
  const page = await openApp(t, {
    init: () => {
      // Process real Web Audio blocks against Chrome's silent sink on hosts without a speaker.
      const BrowserAudioContext = window.AudioContext;
      window.AudioContext = class extends BrowserAudioContext {
        constructor(options) { super({...options, sinkId: {type: "none"}}); }
      };
      navigator.mediaDevices.getUserMedia = async () => {
        const context = new AudioContext();
        await context.resume();
        const oscillator = context.createOscillator();
        const volume = context.createGain();
        volume.gain.value = 0;
        const output = context.createMediaStreamDestination();
        oscillator.connect(volume).connect(output);
        oscillator.start();
        window.syntheticMic = {volume, context, stream: output.stream};
        return output.stream;
      };
    },
    api(url, req) {
      if (url.pathname === "/api/sessions") return {json: {sessions: [session]}};
      if (url.pathname === "/api/sessions/one") return {json: {session, active_branch_id: "main", messages: [], branches: []}};
      if (url.pathname === "/api/voice/asr") {
        wav = req.postDataBuffer();
        return ++utterances === 1 ? transcription.promise : {json: {text: "这一次请发送"}};
      }
      if (url.pathname === "/api/chat/send") { sent.push(req.postDataJSON()); return {json: {}}; }
    },
  });
  const stop = page.getByRole("button", {name: "关闭自由通话"});
  if (lateResponse) {
    // Exercise a reply already on its way even if the transport cannot honor
    // cancellation. The second case below uses unmodified native fetch.
    await page.evaluate(() => {
      const native = window.fetch;
      window.fetch = (url, init) => {
        if (!String(url).includes("/api/voice/asr") || window.firstUpload) return native(url, init);
        window.firstUpload = init.signal;
        return native(url, {...init, signal:undefined});
      };
    });
  }
  async function speak() {
    await page.getByRole("button", {name: "通话", exact:true}).click();
    await page.getByLabel("自由语音通话", {exact: true}).click();
    await stop.filter({hasText: "通话中"}).waitFor({timeout: 10000});
    await page.evaluate(() => { window.syntheticMic.volume.gain.value = .2; });
    await stop.filter({hasText: "收音中"}).waitFor({timeout: 10000});
    await page.evaluate(() => { window.syntheticMic.volume.gain.value = 0; });
  }
  await speak();
  await t.waitFor(() => assert.ok(wav), {timeout: 10000});
  assert.equal(wav.subarray(0, 4).toString(), "RIFF");
  const aborted = !lateResponse && page.waitForEvent("requestfailed", {
    predicate: r => r.url().includes("/api/voice/asr") && r.failure().errorText.includes("ABORTED"),
  });
  await page.keyboard.press("Escape");
  await stop.click();
  assert.equal(await page.evaluate(() => window.syntheticMic.stream.getTracks()[0].readyState), "ended");
  const response = lateResponse && page.waitForResponse(r => r.url().includes("/api/voice/asr"));
  if (lateResponse) assert.equal(await page.evaluate(() => window.firstUpload.aborted), true);
  else await aborted;
  transcription.resolve({json: {text: "这段转写已经过期"}});
  await response;
  await page.evaluate(() => window.syntheticMic.context.close());
  assert.deepEqual(sent, []);
  await speak();
  await t.waitFor(() => assert.equal(sent[0]?.text, "这一次请发送"), {timeout: 10000});
  await page.keyboard.press("Escape");
  await stop.click();
  await page.evaluate(() => window.syntheticMic.context.close());
});
