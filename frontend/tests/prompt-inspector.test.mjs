import assert from "node:assert/strict";
import { test } from "node:test";
import { openApp } from "./support/browser.mjs";

test("prompt preview explains four layers, prefix changes and filtered candidates in the real dialog", async t => {
  const session = {id: "one", title: "第一段", character_id: "sample", active_branch_id: "main"};
  const hash = "ab".repeat(32);
  const candidate = {id: "walk", source_type: "live", topic_cluster: "散步", final_score: 0.73,
    threshold: 0.42, sem_norm: 0.81, fts_norm: 0.64, recency_factor: 0.77, importance_norm: 0.5,
    source_bias: 0.01, via: "direct"};
  let response = {model_id: "sample", token_scale: 1, total_estimated_tokens: 100, static_prefix_tokens: 60,
    context_budget: {input_limit: 5735, target: 32000, estimated_input: 145, retained_user_messages: 12,
      removed_for_capacity: 4, removed_for_window: 2, song_reduced: true, plugin_omitted: true, summary_pending: true},
    static_prefix_sha256: hash, static_prefix_matches_previous: true, cache_lint: {passed:true, issues:[]},
    token_breakdown: {l1:50,l2:10,l3:30,l4:10}, cache_lint_warnings:[], messages:[], activated_world_info:[],
    activated_capsules:[], retrieval: {mode:"hybrid", query:"去哪里散步", elapsed_ms:7.25,
      selected:[{...candidate,id:"river",text_full:"上次去了河堤"}],
      candidates:[{...candidate,text_preview:"在公园绕了一圈"}, {...candidate,id:"joke",text_preview:"路牌上的玩笑"}, {...candidate,id:"river"}], low_mood_guard:true,
      blocked:[{id:"walk",source_type:"live",reason:"cooldown"},{id:"joke",source_type:"live",reason:"low_mood"}]}};
  let error;
  const page = await openApp(t, {viewport:{width:390,height:844},api(url) {
    if (url.pathname === "/api/sessions") return {json:{sessions:[session]}};
    if (url.pathname === "/api/sessions/one") return {json:{session, active_branch_id:"main",messages:[],branches:[]}};
    if (url.pathname === "/api/chat/inspect") return error ?? {json:response};
  }});
  async function inspect() {
    await page.getByRole("button", {name:"功能",exact:true}).click();
    await page.getByRole("button", {name:"预览发送内容"}).click();
    return page.getByRole("dialog",{name:"待发送的内容"});
  }
  const dialog = await inspect();
  await dialog.getByText(hash, {exact:true}).waitFor({timeout:3500});
  for (const layer of ["L1", "L2", "L3", "L4"]) assert.match(await dialog.innerText(), new RegExp(layer));
  assert.match(await dialog.innerText(), /与上轮一致/);
  assert.match(await dialog.innerText(), /145\s*\/\s*5735/);
  assert.match(await dialog.innerText(), /窗口.*2.*整轮.*4/s);
  assert.match(await dialog.innerText(), /歌单.*插件/s);
  assert.match(await dialog.innerText(), /整理中/);
  assert.match(await dialog.innerText(), /7\.25\s*ms/);
  await dialog.getByRole("list",{name:"进入 L4 的记忆"}).getByText("上次去了河堤",{exact:true}).waitFor({timeout:2500});
  await dialog.getByText("候选明细", {exact:false}).click();
  assert.match(await dialog.getByRole("listitem").filter({hasText:"在公园绕了一圈"}).innerText({timeout:2500}),/冷却/);
  assert.match(await dialog.getByRole("listitem").filter({hasText:"路牌上的玩笑"}).innerText({timeout:2500}),/情绪保护/);
  for (const term of ["冷却","情绪保护","0.73","0.42","散步","0.77","0.50","0.01"]) assert.ok((await dialog.innerText()).includes(term));
  assert.equal(await dialog.evaluate(el => el.scrollWidth <= el.clientWidth + 1), true);
  await dialog.getByRole("button", {name:"关闭"}).click();
  response = {...response, static_prefix_matches_previous:false, cache_lint:{passed:false,issues:[
    {code:"prefix_boundary",block:"L1/L2",message:"前缀边界无效"}]}};
  await inspect();
  await dialog.getByText("前缀边界无效", {exact:false}).waitFor();
  assert.match(await dialog.innerText(), /与上轮不同/);
  await page.keyboard.press("Escape");
  await dialog.waitFor({state:"hidden"});
  error = {status:422, json:{detail:{passed:false,issues:[{code:"dynamic_macro",block:"main",message:"主设定含有时间宏"}]}}};
  await inspect();
  await dialog.getByText("主设定含有时间宏", {exact:false}).waitFor();
  assert.equal(await dialog.getByText(hash, {exact:true}).count(), 0);
  await page.keyboard.press("Escape");
  await dialog.waitFor({state:"hidden"});
  error = {status:422, json:{detail:"上下文长度超出本轮预算，测试私有内容"}};
  await inspect();
  await dialog.getByText(/超出本轮预算/).waitFor({timeout:2500});
  assert.doesNotMatch(await dialog.innerText(), /测试私有内容/);
});
