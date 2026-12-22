import assert from "node:assert/strict";
import test from "node:test";
import {openApp,selectSettingsTab} from "./support/browser.mjs";

async function fixture(t,width=1280,height=850,permission="local") {
  const requests=[],writes=[],errors=[];
  const session={id:"main",title:"海边散步",character_id:"sample",active_branch_id:"branch",is_primary_companion:1};
  const config={active_character_id:"sample",theme_settings:{},voice_settings:{},memory_settings:{engine_version:"v2"}};
  const live={id:"lighthouse",source_type:"live",category:"milestone",text_full:"约好周六去灯塔",cue_tags:["灯塔"],final_score:0.83};
  const seed={...live,id:"seed_beach",source_type:"seed",text_full:"喜欢海边的小路",final_score:0.75};
  const page=await openApp(t,{viewport:{width,height},api(url,req) {
    const path=url.pathname;
    if (path==="/api/remote/session") return {json:{remote:permission!=="local",authenticated:true,permission,device:null}};
    if (path==="/api/sessions") return {json:{sessions:[session]}};
    if (path==="/api/sessions/main") return {json:{session,active_branch_id:"branch",messages:[],branches:[]}};
    if (path==="/api/config") {
      if (req.method()==="PATCH") {
        const body=req.postDataJSON();
        writes.push(body);
        Object.assign(config.memory_settings,body.memory_settings);
      }
      return {json:config};
    }
    if (path==="/api/chat/inspect") {
      const body=req.postDataJSON();
      requests.push(body);
      const cfg={...config.memory_settings,...body.context_draft};
      const limit=cfg.recall_flow?.nodes.find(n=>n.type==="limit"&&!n.disabled);
      const items=[live,seed], selected=items.slice(0,limit?.value??2);
      const used=selected.map((_,i)=>i);
      const steps=[{id:"in",input:[0,1],output:[0,1]},...(limit?[{id:limit.id,input:[0,1],output:used}]:[]),
        {id:"out",input:used,output:used}];
      const result={
        context_budget:{estimated_input:2000+used.length*50,input_limit:cfg.max_context_tokens??32000,removed_for_window:0},
        workbench:{character_id:"sample",branch_id:"branch",model_configured:true,window_enabled:true,completed_turns:8,
          retained_history_turns:8,removed_for_budget:0,world_constant_count:2,world_dynamic_count:1,consolidation_enabled:true},
        token_breakdown:{l1:1000,l2:100,l3:900,l4:used.length*50},static_prefix_tokens:1100,
        activated_world_info:["海边"],messages:[{role:"user",content:body.draft_text}],
        retrieval:{flow:{items,steps},candidates:items,selected,blocked:[]},
      };
      if(permission==="chat_only"){
        delete result.messages;
        delete result.activated_world_info;
        delete result.retrieval;
        Object.assign(result.workbench,{redacted:true,candidate_count:items.length,selected_count:used.length});
      }
      return {json:result};
    }
    if (!path.startsWith("/api/memory/v2/")) return;
    if (path.endsWith("/history")) return {json:{items:[live,seed],evidence:[{role:"user",date:"2026-01-02",text:"周六去灯塔吧。"}]}};
    if (path.endsWith("/items/lighthouse")&&req.method()==="PATCH") {
      writes.push(req.postDataJSON());Object.assign(live,req.postDataJSON());return {json:{item:live}};
    }
    return {json:{items:[live,seed],slots:[],character_id:"sample",primary_session_id:"main",primary_branch_id:"branch"}};
  }});
  page.on("pageerror",e=>errors.push(e.message));
  const button=name=>page.getByRole("button",{name,exact:true});
  await button("设置").click();
  await selectSettingsTab(page,"context");
  assert.equal(await page.locator("#settings-panel").getAttribute("aria-label"),"上下文工作台");
  const studio=page.locator(".cw");
  await studio.getByText("2,100",{exact:true}).waitFor({timeout:4500});
  t.after(()=>assert.deepEqual(errors,[]));
  return {page,studio,button,requests,writes,errors};
}

test("workbench is a sibling of memory, has its own help and guards unsaved drafts",async t=>{
  const {page,button,studio,writes}=await fixture(t);
  await page.locator("#settings-cat-memory + #settings-cat-context[aria-selected=true]").waitFor();
  await page.locator(".settings-guide-toggle").click();
  await page.getByRole("region",{name:"上下文工作台使用说明"}).waitFor();
  await selectSettingsTab(page,"memory");
  await page.getByRole("tablist",{name:"记忆管理"}).waitFor();
  assert.equal(await page.locator("#settings-panel").getByText("上下文工作台").count(),0);
  await page.keyboard.press("Control+k");
  const finder=page.getByRole("dialog",{name:"搜索设置"});
  await finder.locator("input").fill("工作流");
  await page.keyboard.press("Enter");
  await studio.getByText("2,100",{exact:true}).waitFor();
  await button("工作流").click();
  await studio.locator(".cc-plus").click();
  await page.getByRole("button",{name:/限制条数.*按原召回顺序/}).click();
  await page.locator("#settings-cat-memory").click();
  await button("继续编辑").click();
  await page.getByRole("slider",{name:"限制条数"}).waitFor();
  await button("完成").click();
  await button("继续编辑").click();
  await page.keyboard.press("Escape");
  await button("继续编辑").click();
  await page.locator("#settings-cat-memory").click();
  await button("放弃修改").click();
  await page.getByRole("tablist",{name:"记忆管理"}).waitFor();
  assert.deepEqual(writes,[]);
});

test("Escape as soon as the workbench enters full screen exits it without closing settings", async t=>{
  const {page,studio,button}=await fixture(t);
  await studio.evaluate(host=>{
    const observer=new MutationObserver(()=>{
      if (!host.classList.contains("cw-full")) return;
      observer.disconnect();
      host.closest("dialog").dispatchEvent(new Event("cancel",{cancelable:true}));
    });
    observer.observe(host,{attributes:true,attributeFilter:["class"]});
  });
  await button("全屏").click();
  await button("全屏").waitFor();
  assert.equal(await page.locator("dialog[open]").count(),1);
});

test("overview drills down, tries a real draft without sending and applies only the changed rule",async t=>{
  const {page,studio,button,requests,writes}=await fixture(t);
  const card=id=>studio.locator('[data-node="'+id+'"]');
  await card("recall").dblclick();
  await studio.locator(".cc-plus").click();
  await page.getByRole("button",{name:/限制条数.*按原召回顺序/}).click();
  const slider=page.getByRole("slider",{name:"限制条数"});
  await slider.fill("1");
  await studio.getByText("2,050",{exact:true}).waitFor();
  await button("全屏").click();
  assert.equal(await page.locator(".apple-settings-dialog").evaluate(e=>e.clientWidth),1280);
  await page.keyboard.press("Escape");
  await button("全屏").waitFor();
  assert.equal(await slider.inputValue(),"1");
  await button("撤销").click();
  assert.equal(await slider.inputValue(),"2");
  await button("重做").click();
  await button("试算对比").click();
  await page.getByText(/移出 · 喜欢海边的小路/).waitFor();
  assert.deepEqual(writes,[]);
  await button("应用到所有角色").click();
  await page.getByText("已应用到所有角色的后续对话。").waitFor();
  assert.equal(writes.length,1);
  assert.deepEqual(Object.keys(writes[0].memory_settings),["recall_flow"]);
  assert.deepEqual(writes[0].memory_settings.recall_flow.edges,[["in","n1"],["n1","out"]]);
  assert.equal(writes[0].expected_character_id,"sample");
  assert.equal(requests[0].context_draft.max_context_tokens,32000);
  assert.deepEqual(requests[0].context_draft.recall_flow.edges,[["in","out"]]);
  assert.ok(requests.every(r=>r.context_draft&&r.character_id==="sample"&&r.session_id==="main"&&r.branch_id==="branch"));
});

test("professional editor blocks incomplete paths and supports reconnection, undo and keyboard entry",async t=>{
  const {studio,button,page,writes}=await fixture(t,1024,768);
  await studio.locator('[data-node="recall"]').press("Enter");
  await button("专业编辑").click();
  await studio.locator(".cc-plus").click();
  await button("断开连线").click();
  assert.ok(await button("试算对比").isDisabled());
  await button("内置召回的输出端").click();
  await button("合并入选的输入端").click();
  await studio.getByText("2,100",{exact:true}).waitFor();
  await button("＋ 节点").click();
  await page.getByRole("button",{name:/筛选来源.*只保留活记忆/}).click();
  await button("内置召回的输出端").dragTo(button("筛选来源的输入端"));
  await button("筛选来源的输出端").dragTo(button("合并入选的输入端"));
  await studio.getByText("2,100",{exact:true}).waitFor();
  await button("撤销").click();
  assert.ok(await button("试算对比").isDisabled());
  await button("放弃草稿").click();
  assert.deepEqual(writes,[]);
});

test("question, global budget validation, and editing live memory leave the composer untouched", async t=>{
  const {studio,page,button,writes,requests}=await fixture(t);
  await button("修改试算提问").click();
  await page.getByRole("textbox",{name:"试算提问"}).fill("记得灯塔吗？");
  await button("离线试算").click();
  await t.waitFor(()=>assert.equal(requests.at(-1).draft_text,"记得灯塔吗？"));
  await button("本轮输入").click();
  await page.getByText("L3 · 原话与提问").click();
  const turns=page.getByRole("spinbutton",{name:"原话轮数"});
  await turns.fill("1");
  assert.ok(await button("试算对比").isDisabled());
  await turns.fill("35");
  await button("试算对比").click();
  assert.equal(requests.at(-1).context_draft.max_window_turns,35);
  await button("关闭").click();
  await button("放弃草稿").click();
  await button("记忆图谱").click();
  await studio.getByText(/周六去灯塔吧。/).first().waitFor();
  await button("编辑记忆").click();
  await page.getByRole("textbox",{name:"记忆内容"}).fill("周日去灯塔");
  await button("保存记忆").click();
  await studio.getByText(/活记忆已保存/).waitFor();
  assert.deepEqual(writes,[{text_full:"周日去灯塔"}]);
  await page.getByLabel("选择记忆",{exact:true}).selectOption("seed:seed_beach");
  await studio.getByText("出厂记忆 · 只读").waitFor();
  assert.equal(await button("编辑记忆").count(),0);
});

for (const [width,height] of [[1440,900],[768,1024],[390,844],[360,844],[380,540],[844,390]]) {
  test("context workbench fits "+width+"×"+height+" and respects read-only access",async t=>{
    const {page,studio,button,writes}=await fixture(t,width,height,"chat_only");
    await studio.getByText(/只读设备仅显示试算统计/).waitFor();
    for (const label of ["全局总览","工作流","记忆图谱","本轮输入"]) {
      await button(label).click();
      if(label==="本轮输入"){
        await studio.getByText(/本轮预计/).waitFor();
        assert.equal(await studio.getByText(/查看待发送内容/).count(),0);
      }
      if(label==="工作流") await studio.getByText(/最终入选 2 条/).waitFor();
      if (label==="记忆图谱") {
        await studio.getByRole("heading",{name:"活记忆"}).waitFor();
        assert.equal(await button("编辑记忆").count(),0);
      }
      for (const selector of [".apple-settings-dialog","#settings-panel",".cw"]) {
        assert.ok(await page.locator(selector).evaluate(e=>e.scrollWidth<=e.clientWidth+1),label+selector);
      }
    }
    await button("工作流").click();
    await studio.locator(".cc-plus").click();
    await page.getByRole("button",{name:/限制条数.*按原召回顺序/}).click();
    await studio.getByRole("slider",{name:"限制条数"}).press("Home");
    await button("试算对比").click();
    await page.getByText("当前设备只可试算。").waitFor();
    await page.getByRole("row",{name:/入选记忆 2 1/}).waitFor();
    assert.equal(await button("应用到所有角色").count(),0);
    assert.deepEqual(writes,[]);
  });
}
