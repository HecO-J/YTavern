import assert from "node:assert/strict";
import test from "node:test";
import {openApp, selectSettingsTab} from "./support/browser.mjs";
import {budgetFields, budgetPresets, changedSettings, fieldsForStrategy, readSettings} from "../src/components/context/contextFlow.ts";

const million = {max_context_tokens:1048576, max_window_tokens:524288, max_window_turns:2560, window_strategy:"watermark"};

test("all chat tiers use the correct strategy, bounds and three chat-only fields", () => {
  assert.deepEqual(budgetFields.map(f=>f.name), ["max_context_tokens","max_window_tokens","max_window_turns"]);
  assert.deepEqual(budgetPresets.map(({id,settings:s})=>[id,s.max_context_tokens,s.max_window_tokens,s.max_window_turns,s.window_strategy]), [
    ["economy_32k",32000,16000,80,"legacy_half"],
    ["long_128k",131072,65536,320,"watermark"],
    ["extended_256k",262144,131072,640,"watermark"],
    ["full_1m",1048576,524288,2560,"watermark"],
  ]);
  const limits = strategy=>fieldsForStrategy(strategy).map(f=>[f.min,f.max]);
  assert.deepEqual(limits("legacy_half"),[[2048,131072],[1,131072],[12,512]]);
  assert.deepEqual(limits("watermark"),[[2048,1048576],[1,1048576],[12,2560]]);
  const base=readSettings({summarizer_max_context_tokens:8888});
  assert.equal("summarizer_max_context_tokens" in base,false);
  assert.deepEqual(changedSettings(base,readSettings(million)),million);
  assert.deepEqual(changedSettings(readSettings(million),base),budgetPresets[0].settings);
});

const conversationId="main";
async function fixture(t,{permission="local",protocol="openai_compat",capabilities,mode="auto",width=1280,messages=[],
    model="chat",dialect,effort}={}) {
  const requests=[],writes=[],memoryReads=[],errors=[];
  const session={id:conversationId,character_id:"sample",title:"日常",active_branch_id:"b",preset_id:"p",profile_id:"bound::"+model};
  const config={active_character_id:"sample",theme_settings:{},voice_settings:{},active_preset_id:"p",
    active_provider_id:"default",active_model_id:"other",memory_settings:{engine_version:"v2",window_strategy:"legacy_half"},
    providers:[{id:"default",protocol:"anthropic",models:[{id:"other"}]},
      {id:"bound",protocol,vendor_dialect:dialect,models:[{id:model,thinking_mode:mode,reasoning_effort:effort,capabilities}]}]};
  const preset={id:"p",name:"预设",prompts:[],prompt_order:[],temperature:0.8,top_p:0.9,max_tokens:2048};
  const page=await openApp(t,{viewport:{width,height:844},api(url,req) {
    const path=url.pathname;
    if(path==="/api/remote/session") return {json:{remote:permission!=="local",authenticated:true,permission,device:null}};
    if(path==="/api/sessions") return {json:{sessions:[session]}};
    if(path==="/api/sessions/main") return {json:{session,active_branch_id:"b",messages,branches:[]}};
    if(path==="/api/presets") return {json:{presets:[preset]}};
    if(path==="/api/presets/p") return {json:preset};
    if(path==="/api/config") {
      if(req.method()==="PATCH") {
        const changes=req.postDataJSON().memory_settings;
        writes.push(changes);
        Object.assign(config.memory_settings,changes);
      }
      return {json:config};
    }
    if(path.startsWith("/api/memory/v2/")) {
      memoryReads.push(path);
      return {json:{character_id:"sample",primary_session_id:"main",primary_branch_id:"b",items:[],slots:[],backups:[]}};
    }
    if(path==="/api/chat/inspect") {
      const body=req.postDataJSON();
      requests.push(body);
      const draft=body.context_draft ?? million;
      return {json:{
        workbench:{character_id:"sample",branch_id:"b",model_configured:true,selected_count:0,candidate_count:0},
        context_budget:{target:draft.max_context_tokens,model_context_window:200000,capacity_source:"catalog",
          input_limit:Math.min(190000,draft.max_context_tokens),estimated_input:4321,window_strategy:draft.window_strategy,
          reserved_output_tokens:8000,safety_margin_tokens:2000,retained_user_messages:4},
        total_estimated_tokens:4000,static_prefix_tokens:2000,token_breakdown:{history:4000},cache_lint_warnings:[],
        activated_world_info:["私有设定"],activated_capsules:[],
        // Simulate a server that returns text even for a statistics-only request.
        messages:[{role:"user",content:"私有提示原文"}],
      }};
    }
  }});
  page.on("pageerror",e=>errors.push(e.message));
  t.after(()=>assert.deepEqual(errors,[]));
  const button=name=>page.getByRole("button",{name,exact:true});
  async function settings(tab) {
    await button("设置").click();
    await selectSettingsTab(page,tab);
  }
  return {page,requests,writes,memoryReads,button,settings};
}

test("1M draft is atomic, reversible, statistics-only and compares against the effective model limit", async t=>{
  const {page,requests,writes,button,settings}=await fixture(t,{width:360});
  await settings("context");
  const studio=page.locator(".cw");
  await studio.locator(".cw-amount").waitFor();
  await studio.locator('[data-node="budget"]').press("Enter");
  const target=studio.getByRole("spinbutton",{name:"整轮输入上限"});
  assert.equal(await target.getAttribute("max"),"131072");
  await button("满血 1M").click();
  assert.equal(await target.inputValue(),"1048576");
  assert.equal(await target.getAttribute("max"),"1048576");
  assert.match(await studio.innerText(),/高低水位分段封窗.*冷缓存.*首字.*费用.*前缀缓存/s);
  assert.match(await studio.locator('[data-node="budget"]').innerText(),/待试算/);
  await studio.locator(".cw-amount").waitFor();
  const {recall_flow,...draft}=requests.at(-1).context_draft;
  assert.deepEqual(draft,million);
  assert.deepEqual(recall_flow.edges,[["in","out"]]);
  for (const [id,label,value] of [["model","模型标称容量","200,000"],["target","聊天预算目标","1,048,576"],
    ["budget","有效输入上限","190,000"],["input","本轮预估输入","4,321"]]) {
    const node=studio.locator('[data-node="'+id+'"]');
    assert.equal(await node.locator(".cc-title").textContent(),label);
    assert.equal(await node.locator(".cc-result").textContent(),value+" token");
    assert.equal(await studio.locator(".cw-budget dt").filter({hasText:label}).evaluate(el=>el.nextElementSibling.textContent),value+" token");
  }
  assert.match(await studio.locator(".cw-budget").innerText(),/内置目录/);
  assert.ok(await studio.evaluate(el=>el.scrollWidth<=el.clientWidth+1));
  await button("撤销").click();
  assert.equal(await target.inputValue(),"32000");
  assert.equal(await button("撤销").isDisabled(),true);
  assert.equal(await button("经济日常 32K").getAttribute("aria-pressed"),"true");
  await button("重做").click();
  await button("调整原话窗口 ›").click();
  const turns=studio.getByRole("spinbutton",{name:"原话轮数"});
  assert.equal(await turns.inputValue(),"2560");
  await turns.fill("2561");
  assert.equal(await button("试算对比").isDisabled(),true);
  await button("撤销").click();
  assert.equal(await turns.inputValue(),"2560");
  await button("试算对比").click();
  assert.ok(requests.every(r=>r.include_messages===false));
  assert.deepEqual(writes,[]);
  await button("应用到所有角色").click();
  await t.waitFor(()=>assert.deepEqual(writes,[million]));
  await button("本轮输入").click();
  await studio.getByText(/查看待发送内容/).click();
  assert.equal(requests.at(-1).include_messages,true);
  await studio.getByText("私有提示原文").waitFor();
});

test("chat_only never loads the memory graph, exposes plaintext or applies a draft",async t=>{
  const {page,requests,writes,memoryReads,button,settings}=await fixture(t,{permission:"chat_only"});
  await settings("context");
  const studio=page.locator(".cw");
  await studio.locator(".cw-amount").waitFor();
  await button("本轮输入").click();
  assert.equal(await studio.getByText(/查看待发送内容|私有提示原文/).count(),0);
  await button("记忆图谱").click();
  await studio.getByText(/无法查看记忆原文/).waitFor();
  await button("工作流").click();
  await studio.getByLabel("选择子流程").selectOption("budget");
  await button("超长陪伴 256K").click();
  await button("试算对比").click();
  await page.getByText("当前设备只可试算。").waitFor();
  assert.equal(await button("应用到所有角色").count(),0);
  assert.ok(requests.every(r=>r.include_messages===false));
  assert.deepEqual(memoryReads.filter(path=>path.endsWith("/items")),[]);
  assert.deepEqual(writes,[]);
});

test("saving the same preset after returning to the workbench invalidates its preview",async t=>{
  const {page,requests,button,settings}=await fixture(t);
  const pending=Promise.withResolvers(), release=Promise.withResolvers();
  await page.route("**/api/presets/p*",async route=>{
    if(route.request().method()==="PUT") {
      pending.resolve();
      await release.promise;
    }
    await route.fallback();
  });
  await settings("preset");
  await button("保存预设").click();
  await pending.promise;
  await selectSettingsTab(page,"context");
  await page.locator(".cw-amount").waitFor();
  const initial=requests.length;
  release.resolve();
  await t.waitFor(()=>assert.equal(requests.length,initial+1));
  assert.deepEqual(requests.at(-1),requests[initial-1]);
});

test("budget presets and capacity labels keep WCAG contrast across all 40 theme variants",async t=>{
  const {page,settings}=await fixture(t);
  await settings("context");
  await page.locator('.cw [data-node="budget"]').press("Enter");
  await page.locator(".cw-budget").waitFor();
  await page.addStyleTag({content:"* {transition:none!important}"});
  const lowest=await page.evaluate(()=>{
    const ctx=document.createElement("canvas").getContext("2d",{willReadFrequently:true});
    function luminance(...layers) {
      for (const color of layers) {ctx.fillStyle=color;ctx.fillRect(0,0,1,1);}
      const [r,g,b]=[...ctx.getImageData(0,0,1,1).data].map(byte=>{
        const v=byte/255;
        return v<=0.04045?v/12.92:((v+0.055)/1.055)**2.4;
      });
      return 0.2126*r+0.7152*g+0.0722*b;
    }
    const root=document.documentElement;
    let minimum={ratio:Infinity};
    for(const uiStyle of ["classic","porcelain","starlight","ephemera"])
      for(const theme of ["light","dark"])
        for(const accent of ["apple_blue","crimson","yousa_gold","sage","indigo"]) {
          Object.assign(root.dataset,{uiStyle,theme,accent});
          for(const el of document.querySelectorAll(".cw-presets button,.cw-budget dt,.cw-budget dd")) {
            const style=getComputedStyle(el);
            const layers=[];
            for(let node=el; node; node=node.parentElement) {
              layers.unshift(getComputedStyle(node).backgroundColor);
              if(node.tagName==="DIALOG") break;
            }
            for(const wall of ["#fff","#000"]) {
              const bg=luminance(wall,...layers);
              const fg=luminance(style.color);
              const ratio=(Math.max(bg,fg)+0.05)/(Math.min(bg,fg)+0.05);
              if(ratio<minimum.ratio) minimum={ratio,uiStyle,theme,accent,wall,layers,
                label:el.textContent,background:style.backgroundColor,color:style.color};
            }
          }
        }
    return minimum;
  });
  t.diagnostic("Minimum contrast "+lowest.ratio.toFixed(2));
  assert.ok(lowest.ratio>=4.5,JSON.stringify(lowest));
});

test("maintenance keeps the summary budget independent of presets, legacy rollback and defaults",async t=>{
  const {page,writes,button,settings}=await fixture(t,{width:390});
  await settings("memory");
  await page.getByRole("tab",{name:"备份与迁移"}).click();
  const summary=page.getByRole("spinbutton",{name:/后台记忆整理预算/});
  assert.equal(await summary.inputValue(),"32000");
  assert.equal(await summary.getAttribute("min"),"2048");
  assert.equal(await summary.getAttribute("max"),"131072");
  await page.getByText(/256K.*1M.*冷缓存.*费用/).waitFor();
  await button("满血 1M").click();
  await summary.fill("131073");
  await button("保存整理预算").click();
  assert.deepEqual(writes,[]);
  await summary.fill("4096");
  await button("保存整理预算").click();
  await t.waitFor(()=>assert.deepEqual(writes,[{summarizer_max_context_tokens:4096}]));
  await button("保存预算").click();
  await t.waitFor(()=>assert.deepEqual(writes[1],million));
  await button("沿用旧窗口").click();
  assert.equal(await page.getByRole("spinbutton",{name:/原话轮数/}).inputValue(),"40");
  assert.equal(await page.getByRole("spinbutton",{name:/整轮输入上限/}).inputValue(),"1048576");
  await button("填入默认值").click();
  assert.equal(await summary.inputValue(),"4096");
  assert.equal(await page.getByRole("spinbutton",{name:/原话轮数/}).getAttribute("max"),"512");
  assert.equal(writes.length,2);
});

for(const [protocol,expected] of [["openai_compat","OpenAI 兼容协议"],["openai_responses","OpenAI Responses"],
  ["anthropic","Anthropic"],["gemini","Gemini"],["my_provider","自定义协议"]]) {
  test("preset parameters follow the session binding and server capabilities for "+protocol,async t=>{
    const {page,settings}=await fixture(t,{protocol,mode:"native_off",capabilities:{
      thinking:"required",ignored_parameters:["min_p"],forced_parameters:{seed:77},
    }});
    await settings("preset");
    const details=page.locator("details").filter({hasText:"哪些参数会发送给模型？"});
    await details.locator("summary").click();
    const text=await details.innerText();
    assert.ok(text.includes(expected),text);
    if(protocol!=="anthropic") assert.doesNotMatch(text,/Anthropic/);
    assert.match(text,/强制思考.*忽略参数.*min_p.*固定参数.*seed = 77/s);
    if(protocol==="anthropic") assert.match(text,/top_p.*temperature = 1/);
    if(protocol==="openai_responses") assert.match(text,/max_output_tokens.*temperature.*top_p/);
  });
}

test("automatic thinking is explained separately from forced thinking",async t=>{
  const {page,settings}=await fixture(t,{protocol:"anthropic",capabilities:{thinking:"optional"}});
  await settings("preset");
  await page.getByText("哪些参数会发送给模型？").click();
  const hint=await page.getByText(/自动推理模式/).innerText();
  assert.doesNotMatch(hint,/强制思考|temperature = 1/);
});

test("prompt inspector separates estimated input from the usage receipt and nominal capacity",async t=>{
  const {page,button}=await fixture(t,{messages:[{
    id:"reply",role:"assistant",session_id:conversationId,branch_id:"b",active_swipe_index:1,seq:1,
    swipes:[{id:"old",swipe_index:0,display_text:"旧回答",segments:[],reasoning_tokens:50},
      {id:"active",swipe_index:1,display_text:"新回答",segments:[],cache_write_tokens:321,reasoning_tokens:98}],
  }]});
  await button("功能").click();
  await page.getByRole("button",{name:"预览发送内容"}).click();
  const dialog=page.getByRole("dialog",{name:"待发送的内容"});
  await dialog.getByText(/高低水位分段封窗/).waitFor();
  const text=await dialog.innerText();
  assert.match(text,/模型标称容量.*内置目录.*200,000.*聊天预算目标.*1,048,576.*本轮预估输入.*有效输入上限.*4321 \/ 190000/s);
  assert.match(text,/回复预留.*8,000.*安全余量.*2,000.*上轮回复回执.*缓存写入 321 token.*推理 98 token/s);
});

for(const [label,options,expected,excluded] of [
  ["forced GPT-5",{model:"gpt-5",dialect:"openai",mode:"native_off",capabilities:{thinking:"required"}},
    /强制思考.*忽略参数.*temperature.*top_p.*frequency_penalty.*presence_penalty/,/按设置发送/],
  ["Anthropic automatic high",{protocol:"anthropic",effort:"high",capabilities:{thinking:"optional",supported_efforts:["high"]}},
    /已开启原生思考.*忽略参数.*top_p.*固定参数.*temperature = 1/,/互斥/],
  ["Anthropic explicit thinking",{protocol:"anthropic",mode:"native_on"},
    /忽略参数.*top_p.*temperature = 1/,/互斥/],
  ["Anthropic non-thinking",{protocol:"anthropic",mode:"native_off",effort:"high"},
    /temperature 与 top_p 互斥.*保留 temperature.*移除 top_p.*忽略参数.*top_p/,/temperature = 1/],
  ["Kimi K2.5 with thinking off",{dialect:"kimi",model:"kimi-k2.5",mode:"native_off",
    capabilities:{thinking:"optional",thinking_control:"thinking_toggle"}},
    /未启用原生思考.*按设置发送 temperature、top_p、frequency_penalty、presence_penalty/,/锁定|固定参数|忽略参数/],
  ["Kimi K2.5 with partial limits",{dialect:"kimi",model:"kimi-k2.5",mode:"native_off",
    capabilities:{ignored_parameters:["frequency_penalty"],forced_parameters:{temperature:0}}},
    /按设置发送 top_p、presence_penalty.*忽略参数 frequency_penalty.*固定参数 temperature = 0/,/锁定/],
  ["Kimi K2.5 with native thinking enabled",{dialect:"kimi",model:"kimi-k2.5",mode:"native_on",
    capabilities:{thinking:"optional",thinking_control:"thinking_toggle",ignored_parameters:[],forced_parameters:{}}},
    /已开启原生思考。忽略参数 temperature、top_p、frequency_penalty、presence_penalty。/,/按设置发送|厂商锁定|固定参数/],
  ["Kimi K2.5 with a different server thinking control",{dialect:"kimi",model:"kimi-k2.5",mode:"native_on",
    capabilities:{thinking:"optional",thinking_control:"reasoning_effort",ignored_parameters:[],forced_parameters:{}}},
    /已开启原生思考。支持时按设置发送 temperature、top_p、frequency_penalty、presence_penalty。/,/忽略参数|厂商锁定|固定参数/],
  ["Kimi fixed sampling",{dialect:"kimi",model:"kimi-k2.5",capabilities:{forced_parameters:{temperature:1,top_p:0.95},
    ignored_parameters:["frequency_penalty","presence_penalty"]}},
    /采样与惩罚参数由厂商锁定.*忽略参数.*frequency_penalty.*presence_penalty.*固定参数.*temperature = 1.*top_p = 0.95/,/按设置发送/],
]) {
  test("preset shows effective parameters for "+label,async t=>{
    const {page,settings}=await fixture(t,options);
    await settings("preset");
    const details=page.locator("details").filter({hasText:"哪些参数会发送给模型？"});
    await details.locator("summary").click();
    const hint=await details.locator(".panel-note").first().innerText();
    assert.match(hint,expected);
    assert.doesNotMatch(hint,excluded);
  });
}
