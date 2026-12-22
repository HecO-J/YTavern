import assert from "node:assert/strict";
import test from "node:test";
import { openApp, selectSettingsTab } from "./support/browser.mjs";

async function openMemory(t, permission, tab) {
  const main = {id: "main", title: "日常对话", character_id: "sample", active_branch_id: "branch"};
  const other = {...main, id: "practice", title: "试聊窗口", is_test_session: 1};
  const status = {
    character_id: "sample", primary_session_id: main.id, primary_branch_id: "branch",
    last_settled_seq: 8, last_extracted_seq: 17, pending_retry_count: 3, next_retry_after: "2030-10-10T10:00:00Z",
    last_error: "整理服务暂不可用", last_reflection_date: "2030-10-09", recent_summary: "",
  };
  const config = {
    active_character_id: "sample", active_provider_id: "local", active_model_id: "chat",
    summarizer_provider_id: "", summarizer_model_id: "", theme_settings: {}, voice_settings: {},
    memory_settings: {engine_version: "v2"}, providers: [{id: "local", name: "本机服务", enabled: true,
      models: [{id: "chat", name: "对话", enabled: true}, {id: "summary", name: "精简整理", enabled: true}]}],
  };
  const writes = [], reads = [], snapshots = ["tavern_2030-10-09.db"];
  let reminders = [{id: "past", content: "寄出明信片", status: "resolved", promise_type: "scheduled_event",
    trigger_at: "2030-10-08T10:00:00+08:00", expires_at: "", session_id: main.id}];
  const page = await openApp(t, {viewport: {width: 390, height: 844}, api(url, req) {
    const path = url.pathname, method = req.method();
    if (path === "/api/remote/session") return {json: {remote: permission !== "local", authenticated: true, permission, device: null}};
    if (path === "/api/sessions") return {json: {sessions: [main, other]}};
    if (path === "/api/sessions/main") return {json: {session: main, messages: [], branches: [], active_branch_id: "branch"}};
    if (path === "/api/config") {
      if (method === "PATCH") {
        const body = req.postDataJSON();
        writes.push({path: "config", body});
        Object.assign(config, body);
      }
      return {json: config};
    }
    if (!path.startsWith("/api/memory/v2/")) return;
    assert.equal(url.searchParams.get("character_id"), "sample");
    const name = path.slice("/api/memory/v2/".length);
    if (method === "GET") {
      reads.push(name);
      return {json: {status, profile: {slots: []}, promises: {promises: reminders}, backups: {backups: snapshots}}[name]};
    }
    const body = req.postData() ? req.postDataJSON() : null;
    writes.push({path: name, body});
    if (name === "promises") {
      const promise = {...body, id: "visit", status: "pending", session_id: status.primary_session_id};
      reminders = [...reminders, promise];
      return {json: {promise}};
    }
    if (name === "promises/visit" && method === "DELETE") reminders = reminders.filter(row => row.id !== "visit");
    if (name === "primary") {
      status.primary_session_id = body.session_id;
      return {json: status};
    }
    if (name === "sleep") {
      if (writes.filter(r => r.path === "sleep").length === 1) return {json: {ok: false, detail: "尚无可整理的完整对话"}};
      Object.assign(status, {pending_retry_count:0, last_error:"", next_retry_after:""});
      return {json:{ok:true,detail:"记忆整理完成"}};
    }
    if (name === "migrate_legacy") return {json: {count: body.mode === "import_impressions" ? 2 : 0}};
    if (name === "backups") {
      snapshots.unshift("tavern_2030-10-10.db");
      return {json: {backups: snapshots}};
    }
    return {json: {ok: true}};
  }});
  await page.getByRole("button", {name: "设置", exact: true}).click();
  await selectSettingsTab(page, "memory");
  await page.getByRole("tablist", {name: "记忆管理"}).getByRole("tab", {name: tab}).click();
  return {page, writes, reads, other};
}

test("context limits validate the whole form before saving one partial patch", async t => {
  const {page, writes} = await openMemory(t, "local", "备份与迁移");
  const region = page.getByRole("form", {name:"对话上下文"});
  await region.waitFor({timeout:4000});
  const total = region.getByRole("spinbutton", {name:"整轮输入上限"});
  const rounds = region.getByRole("spinbutton", {name:"原话轮数"});
  assert.equal(await total.inputValue(), "32000");
  assert.equal(await rounds.inputValue(), "80");
  await region.getByRole("button", {name:"沿用旧窗口"}).click();
  assert.equal(await rounds.inputValue(), "40");
  assert.equal(await region.getByRole("spinbutton", {name:"原话长度"}).inputValue(), "10000");
  assert.equal(writes.length, 0);
  await region.getByRole("button", {name:"填入默认值"}).click();
  const save = region.getByRole("button", {name:"保存预算"});
  await rounds.fill("11");
  await save.click();
  assert.equal(writes.length, 0);
  await rounds.fill("48");
  await total.fill("24000");
  await save.click();
  await t.waitFor(() => assert.equal(writes.length, 1));
  assert.deepEqual(writes[0].body.memory_settings, {max_context_tokens:24000, max_window_turns:48});
  assert.ok(await region.evaluate(el => el.scrollWidth <= el.clientWidth + 1));
});

for (const permission of ["local", "full_control", "chat_only"]) {
  test(`unfinished topic reminders default off and respect ${permission} permissions`, async t => {
    const {page, writes} = await openMemory(t, permission, "备份与迁移");
    await page.getByRole("heading", {name: "实验性功能", exact: true}).waitFor();
    const toggle = page.getByRole("checkbox", {name: "未完话题自动回看", exact: true});
    assert.equal(await toggle.isChecked(), false);
    const hint = await toggle.evaluate(el => document.getElementById(el.getAttribute("aria-describedby"))?.textContent);
    assert.match(hint, /同一天.*2 小时.*额外.*已.*完/s);
    if (permission === "chat_only") {
      assert.equal(await toggle.isDisabled(), true);
      assert.equal(writes.length, 0);
      return;
    }
    for (const enabled of [true, false]) {
      await toggle.click();
      await t.waitFor(async () => assert.equal(await toggle.isChecked(), enabled));
      assert.deepEqual(writes.at(-1), {path: "config", body: {
        expected_character_id: "sample", memory_settings: {revisit_thought_enabled: enabled},
      }});
    }
    assert.equal(writes.length, 2);
  });
}

test("memory retry explains the cooldown, preserves a failed attempt and clears after recovery", async t => {
  const {page} = await openMemory(t,"full_control","核心档案");
  await page.getByRole("button",{name:"查看整理状态",exact:true}).click({timeout:2500});
  const hint = page.getByText(/空闲时不会继续重试/);
  await hint.waitFor();
  assert.match(await hint.textContent(),/2030.+继续聊天/);
  const retry = page.getByRole("button",{name:"立即整理",exact:true});
  await retry.click();
  await page.getByText("尚无可整理的完整对话",{exact:true}).waitFor();
  await hint.waitFor();
  await retry.click();
  await page.getByText("记忆整理完成",{exact:true}).waitFor();
  await hint.waitFor({state:"detached"});
  await page.getByText("整理服务暂不可用",{exact:true}).waitFor({state:"detached"});
});

test("an editable phone schedules a reminder in local time and cancels only after confirmation", async t => {
  const {page, writes} = await openMemory(t, "full_control", "挂念与提醒");
  await page.getByText("寄出明信片", {exact: true}).waitFor();
  assert.equal(await page.getByRole("button", {name: "取消挂念", exact: true}).count(), 0);
  await page.getByLabel("挂念内容", {exact: true}).fill("复诊后问候");
  await page.getByText(/已关闭，挂念仅记下/).waitFor();
  await page.getByLabel("提醒时间", {exact:false}).fill("2000-01-01T00:00");
  await page.getByText(/提醒时间已过/).waitFor();
  assert.equal(await page.getByRole("button", {name:"添加挂念", exact:true}).isDisabled(), true);
  await page.getByRole("combobox", {name: "挂念类型", exact: true}).selectOption("care_followup");
  await page.getByLabel("提醒时间", {exact: false}).fill("2030-10-20T09:40");
  await page.getByLabel("到期时间", {exact: false}).fill("2030-10-20T08:40");
  const add = page.getByRole("button", {name: "添加挂念", exact: true});
  assert.equal(await add.isDisabled(), true);
  await page.getByLabel("到期时间", {exact: false}).fill("2030-10-20T10:40");
  await add.click();
  await page.getByText("复诊后问候", {exact: true}).waitFor();
  await page.getByText("挂念已记下，当前不会主动提醒。",{exact:true}).waitFor();
  const [{path, body}] = writes;
  assert.equal(path, "promises");
  assert.equal(body.promise_type, "care_followup");
  const epoch = await page.evaluate(() => new Date(2030, 9, 20, 9, 40).getTime());
  assert.match(body.trigger_at, /[+-]\d\d:\d\d$/);
  assert.equal(Date.parse(body.trigger_at), epoch);
  assert.equal(Date.parse(body.expires_at), epoch + 3600000);
  const cancel = page.getByRole("button", {name: "取消挂念", exact: true});
  await cancel.click();
  await page.getByRole("button", {name: "保留挂念", exact: true}).click();
  assert.equal(writes.length, 1);
  await cancel.click();
  await page.getByRole("button", {name: "确认取消挂念", exact: true}).click();
  await page.getByText("复诊后问候", {exact: true}).waitFor({state: "detached"});
  assert.equal(writes[1].path, "promises/visit");
});

test("full control switches the primary conversation, changes the sleeping model and receives real sleep results", async t => {
  const {page, writes, reads, other} = await openMemory(t, "full_control", "备份与迁移");
  await page.getByText("整理服务暂不可用", {exact: true}).waitFor();
  await page.getByRole("combobox", {name: "选择主陪伴对话", exact: true}).selectOption(other.id);
  await page.getByRole("button", {name: "设为主陪伴对话", exact: true}).click();
  assert.equal(writes.length, 0);
  await page.getByRole("button", {name: "确认切换", exact: true}).click();
  await page.getByRole("button", {name: "设为主陪伴对话", exact: true}).waitFor();
  assert.deepEqual(writes[0], {path: "primary", body: {session_id: other.id}});
  const model = page.getByRole("combobox", {name: "后台睡眠整理模型", exact: true});
  await model.selectOption({label: "精简整理"});
  await t.waitFor(() => assert.deepEqual(writes[1], {path: "config", body: {expected_character_id: "sample", summarizer_provider_id: "local", summarizer_model_id: "summary"}}));
  await model.selectOption({label: "跟随对话模型"});
  await t.waitFor(() => assert.deepEqual(writes[2], {path: "config", body: {expected_character_id: "sample", summarizer_provider_id: "", summarizer_model_id: ""}}));
  await page.getByRole("button", {name: "立即整理", exact: true}).click();
  await page.getByText("尚无可整理的完整对话", {exact: true}).waitFor();
  await page.getByRole("button", {name: "导入旧印象", exact: true}).click();
  await page.getByText(/已导入 2 条旧印象/).waitFor();
  assert.equal(writes.find(row => row.path === "migrate_legacy").body.mode, "import_impressions");
  assert.equal(await page.getByRole("button", {name: "清空并重新开始", exact: true}).count(), 0);
  assert.equal(reads.includes("backups"), false);
});

test("only a local device can start fresh, and clearing still requires explicit confirmation", async t => {
  const {page, writes} = await openMemory(t, "local", "备份与迁移");
  await page.getByRole("button", {name: "清空并重新开始", exact: true}).click();
  await page.getByRole("button", {name: "先保留", exact: true}).click();
  assert.equal(writes.length, 0);
  await page.getByRole("button", {name: "清空并重新开始", exact: true}).click();
  await page.getByRole("button", {name: "确认清空", exact: true}).click();
  await t.waitFor(() => assert.equal(writes.at(-1).body?.mode, "fresh_start"));
  assert.equal(writes.length, 1);
});

test("local snapshots can be created and restored only after choosing and confirming the named file", async t => {
  const {page, writes} = await openMemory(t, "local", "备份与迁移");
  await page.getByText("tavern_2030-10-09.db", {exact: true}).waitFor();
  await page.getByRole("button", {name: "创建今日快照", exact: true}).click();
  await page.getByText("tavern_2030-10-10.db", {exact: true}).waitFor();
  const older = page.getByRole("listitem").filter({hasText: "tavern_2030-10-09.db"});
  await older.getByRole("button", {name: "还原快照", exact: true}).click();
  await older.getByRole("button", {name: "取消还原", exact: true}).click();
  assert.deepEqual(writes.map(row => row.path), ["backups"]);
  await older.getByRole("button", {name: "还原快照", exact: true}).click();
  await older.getByRole("button", {name: "确认还原", exact: true}).click();
  await t.waitFor(() => assert.deepEqual(writes.at(-1), {path: "backups/restore", body: {name: "tavern_2030-10-09.db"}}));
});

for (const action of ["primary","backups/restore"]) {
  test(`after closing settings a confirmed ${action} still refreshes the conversation`, async t => {
    const {page,other} = await openMemory(t,"local","备份与迁移");
    const sent = Promise.withResolvers(), release = Promise.withResolvers();
    await page.route("**/api/memory/v2/" + action + "?*", async route => {
      sent.resolve();await release.promise;await route.fallback();
    });
    if (action === "primary") {
      await page.getByRole("combobox",{name:"选择主陪伴对话"}).selectOption(other.id);
      await page.getByRole("button",{name:"设为主陪伴对话",exact:true}).click();
      await page.getByRole("button",{name:"确认切换"}).click();
    } else {
      await page.getByRole("button",{name:"还原快照",exact:true}).click();
      await page.getByRole("button",{name:"确认还原"}).click();
    }
    await sent.promise;
    await page.keyboard.press("Escape");
    await page.getByRole("dialog",{name:"设置"}).waitFor({state:"hidden"});
    const refreshed = page.waitForRequest(req => action === "primary" ? new URL(req.url()).pathname === "/api/sessions" :
      req.isNavigationRequest(),{timeout:3500});
    release.resolve();
    await refreshed;
  });
}
