import assert from "node:assert/strict";
import test from "node:test";
import {openApp} from "./support/browser.mjs";

// Record a local oscillator, never a real microphone. Chrome delivers the
// final chunk and stop event asynchronously after releasing pointer capture.
async function talk(t, receive) {
  const session = {id:"talk", active_branch_id:"main", character_id:"sample", title:"录音测试"};
  const uploads = [];
  const page = await openApp(t, {
    viewport:{width:390,height:844},
    init: () => {
      window.captures = [];
      const BrowserRecorder = MediaRecorder;
      window.MediaRecorder = class extends BrowserRecorder {
        constructor(...args) {
          super(...args);
          window.lastRecorder = this;
          this.addEventListener("stop", () => { window.stopped = true; });
        }
      };
      navigator.mediaDevices.getUserMedia = async () => {
        const context = new AudioContext({sinkId:{type:"none"}});
        const dest = context.createMediaStreamDestination();
        const tone = context.createOscillator();
        tone.connect(dest);
        tone.start();
        await context.resume();
        window.captures.push({context, track:dest.stream.getTracks()[0]});
        if (window.delayPermission) await new Promise(resolve => { window.allow = resolve; });
        return dest.stream;
      };
    },
    api(url, request) {
      if (url.pathname === "/api/config") return {json:{
        theme_settings:{avatar_adapter_id:"portrait_2d",bg_mode:"plain"}, voice_settings:{asr_enabled:true},
      }};
      if (url.pathname === "/api/health") return {json:{asr_ready:true, tts_ready:false, is_ascii_path:true}};
      if (url.pathname === "/api/sessions") return {json:{sessions:[session]}};
      if (url.pathname === "/api/sessions/talk") return {json:{session, branches:[], messages:[],active_branch_id:"main"}};
      if (url.pathname === "/api/voice/asr") {
        uploads.push(request.postDataBuffer());
        return receive?.(uploads.length) ?? {json:{text:"雨停了"}};
      }
    },
  });
  const mic = page.getByRole("button", {name:"按住说话（松手转写）"});
  const input = page.locator(".composer-textarea");
  await mic.waitFor();
  async function press() {
    await mic.hover();
    await page.mouse.down();
    await page.locator(".mic-hold-btn.is-recording").waitFor();
    await page.waitForTimeout(380);
  }
  return {page, input, mic, uploads, press};
}

test("one real MediaRecorder release posts one WebM and appends the result after the existing draft", async t => {
  const {page,input,uploads,press} = await talk(t);
  await input.fill("看窗外");
  await press();
  await page.mouse.move(16,12);
  await page.mouse.up();
  await page.waitForFunction(() => window.stopped);
  await t.waitFor(() => assert.equal(uploads.length,1), {timeout:2000});
  assert.ok(uploads[0].length > 200);
  assert.equal(uploads[0].subarray(0,4).toString("hex"), "1a45dfa3");
  await t.waitFor(async () => assert.equal(await input.inputValue(),"看窗外 雨停了"));
  assert.deepEqual(await page.evaluate(() => window.captures.map(c => c.track.readyState)), ["ended"]);
});

test("a failed recorder's final data and stop events never transcribe partial audio", async t => {
  const {page,input,uploads,press} = await talk(t);
  await press();
  await page.evaluate(() => {
    window.lastRecorder.dispatchEvent(new Event("error"));
    if (window.lastRecorder.state !== "inactive") window.lastRecorder.stop();
  });
  await page.waitForFunction(() => window.stopped);
  await page.waitForTimeout(120);
  assert.equal(uploads.length,0);
  assert.equal(await input.inputValue(),"");
  assert.match(await page.locator(".composer-notice").innerText(), /录音中断/);
  assert.equal(await page.evaluate(() => window.captures[0].track.readyState), "ended");
});

test("releasing during the microphone prompt cannot start a late recording", async t => {
  const {page,mic,uploads} = await talk(t);
  await page.evaluate(() => { window.delayPermission = true; });
  await mic.hover();
  await page.mouse.down();
  await page.waitForFunction(() => !!window.allow);
  await page.mouse.up();
  await page.evaluate(() => window.allow());
  await page.waitForFunction(() => window.captures[0].track.readyState === "ended");
  assert.equal(await page.locator(".is-recording").count(),0);
  assert.equal(uploads.length,0);
});

test("keyboard hold, Escape and re-recording keep only the latest transcription", async t => {
  let release;
  const waiting = new Promise(done => { release = done; });
  const {page,mic,input,press,uploads} = await talk(t, n => n === 1 ? waiting : {json:{text:"第二次"}});
  try {
    await mic.focus();
    await page.keyboard.down("Space");
    await page.locator(".mic-hold-btn.is-recording").waitFor({timeout:2200});
    await page.waitForTimeout(350);
    await page.keyboard.up("Space");
    await page.getByText("转写中…").waitFor();
    await t.waitFor(() => assert.equal(uploads.length,1));
    await press();
    await page.keyboard.press("Escape");
    await page.mouse.up();
    await press();
    await page.mouse.up();
    await t.waitFor(async () => assert.equal(await input.inputValue(),"第二次"));
  } finally {
    release({json:{text:"第一段已经过期"}});
  }
  await page.waitForTimeout(120);
  assert.equal(await input.inputValue(),"第二次");
  assert.equal(uploads.length,2);
  assert.ok(await page.evaluate(() => window.captures.every(c => c.track.readyState === "ended")));
});
