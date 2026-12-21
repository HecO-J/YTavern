import assert from "node:assert/strict";
import test from "node:test";
import { openApp, selectSettingsTab } from "./support/browser.mjs";

const files = { wav_url: "/api/exports/夜晚_123.wav", srt_url: "/api/exports/夜晚_123.srt",
  segment_count: 14, duration_ms: 18900, missing_segments: 2 };

async function fixture(t, render) {
  const session = {id:"chat", title:"夜晚", active_branch_id:"main", character_id:"sample"};
  const branches = [{id:"main",name:"初春"}];
  const messages = [{id:"m1",seq:1,role:"assistant",session_id:session.id,branch_id:session.active_branch_id,active_swipe_index:0,
    swipes:[{id:"s1",swipe_index:0,display_text:"我读给你听。",segments:[
      {seg_idx:0,emotion_id:"soft",duration_ms:2800,synthesis_ms:1550,audio_url:"/api/audio/test.wav"},
      {seg_idx:1,emotion_id:"long",duration_ms:0,audio_url:"/api/audio/another.wav"},
    ]}]}];
  return openApp(t, {viewport:{width:390,height:844},init:()=>{
    window.downloads=[];
    const click = HTMLAnchorElement.prototype.click;
    HTMLAnchorElement.prototype.click=function(){
      if (this.hasAttribute("download")) window.downloads.push(this.getAttribute("href"));
      else click.call(this);
    };
  },api(url) {
    if (url.pathname==="/api/emotions") return {json:{presets:[
      {id:"soft",label:"轻声闲聊"},{id:"long",label:"温柔讲述".repeat(18)},
    ]}};
    if (url.pathname==="/api/sessions") return {json:{sessions:[session]}};
    if (url.pathname==="/api/sessions/chat") return {json:{session,active_branch_id:"main",branches,messages}};
    if (url.pathname==="/api/sessions/chat/export") return render(url);
  }});
}

test("replay uses a pure voice capsule without emotion labels or technical tooltips and supports per-sentence replay", async t=>{
  const page=await fixture(t,()=>({json:files}));
  const mainPill=page.locator(".voice-capsule-main");
  await mainPill.waitFor();
  const mainText=await mainPill.innerText();
  assert.doesNotMatch(mainText,/轻声闲聊|温柔讲述|NaN|0\.0/);
  assert.match(mainText,/2\.8"/);
  assert.doesNotMatch(await mainPill.getAttribute("title")||"",/soft|合成/);
  assert.doesNotMatch(await mainPill.getAttribute("aria-label")||"",/轻声闲聊|soft/);
  const toggle=page.locator(".voice-capsule-toggle");
  await toggle.click();
  const items=page.locator(".voice-seg-item");
  await items.last().waitFor();
  assert.equal(await items.count(),2);
  assert.match(await items.first().innerText(),/第 1 句/);
  assert.doesNotMatch(await items.first().innerText(),/轻声闲聊|温柔讲述/);
  assert.doesNotMatch(await items.first().getAttribute("title")||"",/soft|合成/);
  assert.match(await items.last().getAttribute("aria-label")||"",/第 2 句/);
  assert.doesNotMatch(await items.last().innerText(),/NaN|0\.0|温柔讲述/);
  assert.ok(await items.last().evaluate(btn=>btn.getBoundingClientRect().right<=innerWidth &&
    btn.scrollWidth<=btn.clientWidth+1 && btn.getBoundingClientRect().height>=32));
});

test("a slow export starts once and leaves separate links when automatic downloads are blocked", async t=>{
  const pending=Promise.withResolvers();
  let calls=0;
  const page=await fixture(t,()=>{ calls++;return pending.promise; });
  await page.getByRole("button",{name:"设置",exact:true}).click();
  await selectSettingsTab(page,"sessions");
  const area=page.locator(".session-timeline");
  await area.getByRole("button",{name:"导出语音字幕"}).click();
  await area.locator('button[aria-busy="true"]:disabled').waitFor({timeout:2500});
  assert.equal(calls,1);
  pending.resolve({json:files});
  await area.getByText(/缺少 2 段/).waitFor();
  assert.equal(await area.getByRole("link",{name:"下载音频"}).getAttribute("href"),files.wav_url);
  assert.equal(await area.getByRole("link",{name:"下载字幕"}).getAttribute("href"),files.srt_url);
  assert.deepEqual(await page.evaluate(()=>window.downloads),[files.wav_url,files.srt_url]);
  assert.equal(await area.evaluate(el=>el.scrollWidth<=el.clientWidth+1),true);
});

test("a browser that refuses the automatic click still offers both files for manual download", async t=>{
  const page=await fixture(t,()=>({json:files}));
  await page.evaluate(()=>{
    HTMLAnchorElement.prototype.click=()=>{ throw new DOMException("blocked","NotAllowedError"); };
  });
  await page.locator(".message-more").click();
  await page.getByRole("button",{name:"导出音频与字幕"}).click();
  const notice=page.locator(".composer-notice");
  await notice.getByText(/手动下载|麦克风/).first().waitFor({timeout:3000});
  assert.doesNotMatch(await notice.innerText(),/麦克风/);
  assert.match(await notice.innerText(),/缺少 2 段/);
  assert.equal(await notice.getByRole("link",{name:"下载音频"}).getAttribute("href"),files.wav_url);
  assert.equal(await notice.getByRole("link",{name:"下载字幕"}).getAttribute("href"),files.srt_url);
  assert.equal(await notice.evaluate(el=>el.scrollWidth<=el.clientWidth+1),true);
});

test("a single reply exposes the same downloads and dismissal clears them",async t=>{
  let asked;
  const page=await fixture(t,url=>{ asked=url.searchParams.get("message_id");return {json:files}; });
  await page.locator(".message-more").click();
  await page.getByRole("button",{name:"导出音频与字幕"}).click();
  const notice=page.locator(".composer-notice");
  await notice.getByRole("link",{name:"下载字幕"}).waitFor({timeout:2500});
  assert.equal(asked,"m1");
  assert.deepEqual(await page.evaluate(()=>window.downloads),[files.wav_url,files.srt_url]);
  await notice.getByRole("button",{name:"关闭提示"}).click();
  await notice.waitFor({state:"hidden"});
});

test("invalid download URLs and missing recordings give an inline recovery instead of opening a page",async t=>{
  let attempt=0;
  const page=await fixture(t,()=>++attempt===1?{json:{...files,srt_url:"https://example.invalid/away.srt"}}:
      {status:400,json:{detail:"private server diagnostic"}});
  await page.getByRole("button",{name:"设置",exact:true}).click();
  await selectSettingsTab(page,"sessions");
  const area=page.locator(".session-timeline");
  const run=area.getByRole("button",{name:"导出语音字幕"});
  await run.click();
  await area.getByText(/导出失败/).waitFor({timeout:2500});
  await run.click();
  await area.getByText(/合成/).waitFor();
  assert.deepEqual(await page.evaluate(()=>window.downloads),[]);
  assert.doesNotMatch(await area.innerText(),/private server diagnostic/);
});
