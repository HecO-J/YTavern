import assert from "node:assert/strict";
import {createHash} from "node:crypto";
import {readFile} from "node:fs/promises";
import test from "node:test";
import {openLocalTool} from "./support/browser.mjs";

function wave() {
  const rate = 24000;
  const data = Buffer.alloc(44 + 2 * rate * 4);
  data.write("RIFF", 0);
  data.writeUInt32LE(data.length - 8, 4);
  data.write("WAVEfmt ", 8);
  data.writeUInt32LE(16, 16);
  data.writeUInt16LE(1, 20);
  data.writeUInt16LE(1, 22);
  data.writeUInt32LE(rate, 24);
  data.writeUInt32LE(2 * rate, 28);
  data.writeUInt16LE(2, 32);
  data.writeUInt16LE(16, 34);
  data.write("data", 36);
  data.writeUInt32LE(data.length - 44, 40);
  for (let i = 0; i < 4 * rate; i++)
    data.writeInt16LE(Math.round(8000 * Math.sin(i * .11) * Math.sin(i * .00053)), 44 + i * 2);
  return data;
}

test("offline clip review binds the source, invalidates edits and resumes from a private JSONL", async t => {
  const page = await openLocalTool(t, new URL("../../tools/character_lab/review.html", import.meta.url));
  const errors = [];
  page.on("pageerror", error => errors.push(error.message));
  page.on("request", request => {if (/^https?:/.test(request.url())) errors.push(request.url())});
  const original = wave();
  const first = {id:"c_abc_01", source:"session", file:"录音.wav", split:"reference", review:"pending",
    audio_kind:"raw_dry", text:"她说 <img onerror=alert()>", start:.25, end:1.6, at:"00:00:00,250 --> 00:00:01,600",
    input_sha256:createHash("sha256").update(original).digest("hex")};
  const second = {...first, id:"c_abc_02", start:1.4, end:2.7, text:"还有一个。"};
  const third = {...first, id:"c_abc_03", start:2.8, end:3.9, text:"第二天。"};
  const list = JSON.stringify(first)+"\n"+JSON.stringify(second)+"\n"+JSON.stringify(third);
  const open = async (sheet, audio) => {
    await page.setInputFiles("#sheet", {name:"待审.jsonl", mimeType:"text/plain", buffer:Buffer.from(sheet)});
    await page.setInputFiles("#wav", {name:"录音.wav", mimeType:"audio/wav", buffer:audio});
    await page.click("#open");
  };
  const play = async () => {
    await page.click("#play");
    await page.waitForFunction(() => !document.querySelector("#accept").disabled);
  };
  await open(list, original.subarray(1));
  await page.getByText(/录音校验值不匹配/).waitFor();
  assert.equal(await page.isVisible("#main"), false);
  await open(list, original);
  await page.waitForSelector("#position");
  assert.equal(await page.locator("img").count(), 0);
  assert.equal(await page.isDisabled("#accept"), true);
  await page.click("#around");
  await page.keyboard.press("Escape");
  assert.equal(await page.isDisabled("#accept"), true);
  await page.fill("#text","听到海浪了。");
  await page.selectOption("#kind","separated");
  await page.getByRole("button", {name:"起点提前 0.05 秒"}).click();
  await play();
  await page.click("#accept");
  assert.match(await page.textContent("#tip"),/第 1 条重叠/);
  assert.equal(await page.isDisabled("#accept"), true);
  await page.click("#reject");
  await page.click("#prev");
  await page.click("#prev");
  await page.fill("#end","1.10");
  assert.match(await page.textContent("#tip"),/1–30/);
  assert.equal(await page.isDisabled("#accept"), true);
  await page.fill("#end","1.35");
  await play();
  await page.click("#accept");
  assert.equal(await page.inputValue("#text"),third.text);
  for(const width of [1120, 390, 320]) {
    await page.setViewportSize({width, height:844});
    assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth <= innerWidth), true);
  }
  const [download] = await Promise.all([page.waitForEvent("download"), page.click("#save")]);
  const exported = await readFile(await download.path(), "utf8");
  const reviewed = exported.trim().split("\n").map(line=>JSON.parse(line));
  assert.deepEqual(reviewed[0],{...first, text:"听到海浪了。", review:"accept", audio_kind:"separated", start:.2, end:1.35});
  assert.deepEqual(reviewed.slice(1), [{...second, review:"reject"},third]);
  await page.reload();
  await open(exported, original);
  await page.waitForSelector("#position");
  assert.equal(await page.inputValue("#text"),third.text);
  assert.match(await page.textContent("#stat"),/待核听 1.*已采用 1.*已弃用 1/);
  assert.deepEqual(errors, []);
});
