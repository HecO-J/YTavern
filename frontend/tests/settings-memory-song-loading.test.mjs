import assert from "node:assert/strict";
import test from "node:test";
import {openApp, selectSettingsTab} from "./support/browser.mjs";

test("shared memories keep a draft through a failed read and retry on the same page", async t => {
  let reads = 0;
  const first = Promise.withResolvers();
  const retry = Promise.withResolvers();
  const page = await openApp(t,{api(url) {
    if (url.pathname === "/api/config") return {json:{theme_settings:{},voice_settings:{},
      memory_settings:{engine_version:"legacy",min_keep_turns:2,max_keep_turns:8}}};
    if (url.pathname === "/api/global_impressions") return ++reads === 1 ? first.promise : retry.promise;
  }});
  await page.getByRole("button",{name:"设置",exact:true}).click();
  await selectSettingsTab(page, "memory");
  const memory = page.getByRole("tabpanel");
  await memory.getByText("正在读取共享记忆…").waitFor();
  assert.equal(await memory.getByText("还没有共享记忆").count(),0);
  const draft = memory.getByPlaceholder("写下要在其他对话里记住的事");
  await draft.fill("未提交的记忆");
  first.resolve({status:503,json:{detail:"稍后重试"}});
  await memory.getByRole("button",{name:"重新读取共享记忆"}).click();
  await memory.getByText("正在读取共享记忆…").waitFor();
  retry.resolve({json:{impressions:[{id:"one",summary_text:"已保存的共享记忆",keywords_json:"[]"}]}});
  await memory.getByText("已保存的共享记忆").waitFor();
  assert.equal(await memory.getByRole("alert").count(),0);
  assert.equal(await draft.inputValue(),"未提交的记忆");
});

test("song progress resumes after a polling error without sending another extraction or losing edits", async t => {
  let reads = 0, extractions = 0;
  const first = Promise.withResolvers();
  const retry = Promise.withResolvers();
  const ready = {runtime_installed:true,runtime_device:"cpu",active_song_id:"",queue:[],progress:0,error:""};
  const song = {id:"one",character_id:"sample",title:"原曲",aliases:[],kind:"song",duration_s:20,
    highlight_start_s:0,highlight_end_s:20,vocal_audio:"",full_audio:"full.wav"};
  const page = await openApp(t,{api(url) {
    if (url.pathname === "/api/songs") return {json:{songs:[song]}};
    if (url.pathname === "/api/songs/one/separate_vocals") { extractions++; return {json:{}}; }
    if (url.pathname === "/api/songs/separation_status") {
      reads++;
      if (reads === 1) return first.promise;
      if (reads === 2) return {status:503,json:{detail:"暂时无法读取"}};
      return retry.promise;
    }
  }});
  await page.getByRole("button",{name:"设置",exact:true}).click();
  await selectSettingsTab(page, "songs");
  const book = page.getByRole("region",{name:"演唱曲库"});
  await book.getByText("正在读取音频处理组件状态…").waitFor();
  await book.getByRole("button",{name:/展开 原曲/}).click();
  await book.getByText("曲目信息与高级操作").click();
  const title = book.getByLabel("曲名",{exact:true});
  await title.fill("尚未保存的歌名");
  first.resolve({json:{...ready,active_song_id:"one",progress:41}});
  await book.getByRole("progressbar").waitFor();
  await book.getByRole("button",{name:"重新读取提取状态"}).click();
  await book.getByText("正在读取音频处理组件状态…").waitFor();
  song.highlight_start_s = 3;
  retry.resolve({json:ready});
  await book.getByText(/人声分离已就绪/).waitFor();
  await t.waitFor(async () => assert.equal(await book.getByLabel("清唱起点（秒）").inputValue(),"3"), {timeout:4500});
  assert.equal(await book.getByRole("progressbar").count(),0);
  assert.equal(await title.inputValue(),"尚未保存的歌名");
  assert.equal(extractions,0);
});

test("leaving a settings section cancels its pending read and stale failures stay off the next page", async t => {
  const delayed = Promise.withResolvers();
  const page = await openApp(t,{init:() => {
    const fetch = window.fetch.bind(window);
    window.cancelledReads = [];
    window.fetch = (input, options) => {
      const path = new URL(input,location.href).pathname;
      options?.signal?.addEventListener("abort", () => { window.cancelledReads.push(path); }, {once:true});
      return fetch(input,options);
    };
  },api(url) {
    if (url.pathname === "/api/config") return {json:{theme_settings:{},voice_settings:{},memory_settings:{engine_version:"legacy"}}};
    if (["/api/global_impressions","/api/songs/separation_status"].includes(url.pathname)) return delayed.promise;
  }});
  await page.getByRole("button",{name:"设置",exact:true}).click();
  await selectSettingsTab(page, "memory");
  await page.getByText("正在读取共享记忆…").waitFor();
  await selectSettingsTab(page, "songs");
  await page.getByText("正在读取音频处理组件状态…").waitFor();
  await selectSettingsTab(page, "interface");
  await t.waitFor(async () => assert.deepEqual(await page.evaluate(() => window.cancelledReads),
    ["/api/global_impressions","/api/songs/separation_status"]));
  delayed.resolve({status:503,json:{detail:"先前请求失败"}});
  assert.equal(await page.getByRole("tabpanel").getByRole("alert").count(),0);
});

test("settings drawer tabs show slow-read hints, retry inline on error, and cancel reads when switching", async t => {
  let wiReads = 0;
  const wiFirst = Promise.withResolvers();
  const wiRetry = Promise.withResolvers();
  const modelDelayed = Promise.withResolvers();
  const page = await openApp(t, {
    init: () => {
      const origFetch = window.fetch.bind(window);
      window.cancelledTabReads = [];
      window.fetch = (input, options) => {
        const path = new URL(input, location.href).pathname;
        options?.signal?.addEventListener("abort", () => { window.cancelledTabReads.push(path); }, {once: true});
        return origFetch(input, options);
      };
    },
    api(url) {
      if (url.pathname === "/api/world_info") return ++wiReads === 1 ? wiFirst.promise : wiRetry.promise;
      if (url.pathname === "/api/providers") return modelDelayed.promise;
    },
  });
  await page.getByRole("button", {name: "设置", exact: true}).click();
  await selectSettingsTab(page, "world_info");
  const panel = page.getByRole("tabpanel");
  await panel.getByText("正在读取世界设定…").waitFor();
  wiFirst.resolve({status: 503, json: {detail: "暂时不可用"}});
  await panel.getByRole("button", {name: "重新读取世界设定"}).click();
  await panel.getByText("正在读取世界设定…").waitFor();
  wiRetry.resolve({json: {name: "测试世界设定", version: 1, entries: []}});
  await panel.getByRole("button", {name: "保存世界设定"}).waitFor();
  assert.equal(await panel.getByRole("alert").count(), 0);

  await selectSettingsTab(page, "model");
  await panel.getByText("正在读取模型服务…").waitFor();
  await selectSettingsTab(page, "interface");
  await t.waitFor(async () => assert.ok(await page.evaluate(() => window.cancelledTabReads.includes("/api/providers"))));
  modelDelayed.resolve({status: 503, json: {detail: "迟到错误"}});
  assert.equal(await panel.getByRole("alert").count(), 0);
});
