import assert from "node:assert/strict";
import test from "node:test";
import { openApp } from "./support/browser.mjs";

const session = {id:"room", title:"湖边的书", active_branch_id:"main", character_id:"sample"};
const state = (authenticated) => ({
  remote:true, authenticated, permission:"chat_only", device:authenticated ? {id:"mobile", name:"手机"} : null,
});

function initStreams() {
  window.connections = [];
  window.EventSource = class {
    static CLOSED = 2;
    constructor(url) {
      this.url = url;
      if (url.includes("/api/events/")) window.connections.push(this);
    }
    close() { this.closed = true; }
    receive(packet) { this.onmessage?.({data: JSON.stringify(packet)}); }
    error(status) { this.readyState = status; this.onerror?.(new Event("error")); }
  };
}

async function mount(t, onSession) {
  const page = await openApp(t, {init:initStreams, viewport:{width:390,height:844}, api(url) {
    if (url.pathname === "/api/remote/session") return onSession();
    if (url.pathname === "/api/sessions") return {json:{sessions:[session]}};
    if (url.pathname === "/api/sessions/room") return {json:{session, messages:[], branches:[], active_branch_id:"main"}};
  }});
  await page.waitForFunction(()=>window.connections.length === 1);
  await page.evaluate(()=>window.connections[0].receive({type:"connected",generating:false}));
  return page;
}

test("the pairing page sends no private reads and accepts a spaced code pasted from a phone", async t => {
  const premature = [];
  let check;
  const page = await openApp(t, {init:initStreams, ready:false, api(url, req) {
    if (url.pathname === "/api/remote/session") {
      check = req.headers()["x-tavern-check-pairing"];
      return {json:state(false)};
    }
    if (url.pathname.startsWith("/api/")) premature.push(url.pathname);
  }});
  const input = page.getByLabel("6 位配对码");
  await input.waitFor();
  await input.evaluate(el=>{
    const clipboardData = new DataTransfer();
    clipboardData.setData("text/plain","１２３ ４５６");
    el.dispatchEvent(new ClipboardEvent("paste",{clipboardData,cancelable:true,bubbles:true}));
  });
  assert.equal(await input.inputValue(),"123456");
  assert.equal(check,"1");
  assert.deepEqual(premature,[]);
});

test("a revoked device releases the stream and removes the old conversation even with settings open", async t => {
  const page = await mount(t, ()=>({json:state(true)}));
  await page.locator("#chat-composer-input").fill("聊天草稿");
  await page.getByRole("button",{name:"设置",exact:true}).click();
  await page.getByRole("dialog",{name:"设置"}).waitFor();
  await page.evaluate(()=>window.connections[0].receive({type:"access_revoked"}));
  const lock = page.getByRole("dialog",{name:/连接本机酒馆/});
  await lock.waitFor({timeout:2500});
  assert.equal(await page.evaluate(()=>window.connections[0].closed),true);
  assert.equal(await page.locator("#chat-composer-input,.chat-scroll,.top-actions,.settings-content-pane").count(),0);
  assert.doesNotMatch(await page.content(),/湖边的书|聊天草稿/);
  await page.keyboard.press("Escape");
  assert.ok(await lock.isVisible());
});

test("a rejected stream checks the saved remote session and never retries when access has expired",async t=>{
  let valid = true;
  const page = await mount(t, ()=>valid ? {json:state(true)} : {status:401,json:{}});
  valid = false;
  await page.evaluate(()=>window.connections[0].error(2));
  await page.getByRole("dialog",{name:/连接本机酒馆/}).waitFor({timeout:3500});
  assert.equal(await page.evaluate(()=>window.connections.length),1);
});

test("only a permanently closed stream is replaced, and delayed packets from it are ignored",async t=>{
  const page = await mount(t, ()=>({json:{remote:false,authenticated:true,permission:"local"}}));
  const packet = {type:"turn_started", turn_id:7, message_id:"msg", swipe_id:"reply", branch_id:"main"};
  await page.evaluate(p=>{
    window.connections[0].receive(p);
    window.connections[0].error(0);
    window.connections[0].receive({type:"connected",generating:true,reply:p});
  },packet);
  assert.equal(await page.evaluate(()=>window.connections.length),1);
  await page.evaluate(()=>{ window.connections[0].error(2); window.connections[0].error(2); });
  await page.waitForFunction(()=>window.connections.length === 2, null, {timeout:4000});
  await page.evaluate(p=>{
    window.connections[1].receive({type:"connected", generating:false});
    window.connections[0].receive({...p,turn_id:77});
  },packet);
  assert.equal(await page.getByRole("button",{name:"停止",exact:true}).count(),0);
  await page.locator("#chat-composer-input").fill("现在可以发送");
  assert.ok(await page.getByRole("button",{name:"发送消息"}).isEnabled());
  assert.equal(await page.evaluate(()=>window.connections.filter(c=>!c.closed).length),1);
});

test("a delayed first handshake reconciles a send that has already finished without a live start packet",async t=>{
  const page = await openApp(t,{init:initStreams, api(url){
    if (url.pathname === "/api/sessions") return {json:{sessions:[session]}};
    if (url.pathname === "/api/sessions/room") return {json:{session,messages:[],branches:[],active_branch_id:"main"}};
    if (url.pathname === "/api/chat/send") return {json:{turn_id:8}};
  }});
  const post = page.waitForResponse(resp=>resp.url().endsWith("/api/chat/send"));
  const field = page.locator("#chat-composer-input");
  await field.fill("你好");
  await page.getByRole("button",{name:"发送消息"}).click();
  await post;
  await t.waitFor(async()=>assert.equal(await field.inputValue(),""));
  await page.evaluate(()=>window.connections[0].receive({type:"connected",generating:false}));
  await field.fill("再聊一会儿");
  await t.waitFor(async()=>assert.ok(await page.getByRole("button",{name:"发送消息"}).isEnabled()));
});
