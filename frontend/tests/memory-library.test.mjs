import assert from "node:assert/strict";
import test from "node:test";
import {openApp,selectSettingsTab} from "./support/browser.mjs";

async function fixture(t,{width=1440,height=900,permission="local",temporary=false,conflict=false,lostAck=false}={}) {
  const errors=[],requests=[],writes=[],inspections=[];
  const session={id:temporary?"side":"main",title:temporary?"支线闲聊":"海边散步",character_id:"sample",active_branch_id:"branch",is_primary_companion:!temporary};
  const sessions=temporary?[session,{...session,id:"main",title:"海边散步",is_primary_companion:true}]:[session];
  const status={character_id:"sample",library_version:1,primary_session_id:"main",primary_branch_id:"branch",primary_memory_enabled:true};
  const me={id:"coffee",kind:"live",text:"每天早上喜欢喝咖啡。",scope:"user",event_date:"2024-02-12",updated_at:"2026-08-20T03:22:00Z",
    category:"background_fact",source:"auto",state:"current",locked:false,favorite:false,version:"initial",
    actions:["correct","evolve","disable","favorite","lock","promote","delete"]};
  const summary={...me,kind:"summary",id:"recent_summary",scope:"unknown",event_date:"",text:"聊到咖啡和旅行计划。",actions:["edit","disable"]};
  const seed={...me,id:"seed",kind:"seed",text:"喜欢靠窗的座位。",source:"seed",actions:["edit","disable","favorite"]};
  const promise={...me,kind:"promise",id:"p1",text:"提醒我跟朋友去看灯塔。",scope:"shared",trigger_at:"2099-08-19T14:30:00+08:00",
    status:"pending",actions:["edit","complete","disable"]};
  const rows=[me,summary,seed,promise,{...me,kind:"slot",id:"slot",text:"喜欢周末去海边。",actions:["edit","disable"]},
    {...me,kind:"live",id:"past",state:"disabled",text:"只在夏天喝冰饮。",actions:["enable"]},
    {...me,kind:"suggestion",id:"ask",state:"pending",text:"已经不喝咖啡了？",actions:["accept","reject","evolve"]}];
  const history=[];
  const page=await openApp(t,{viewport:{width,height},api(url,req){
    const path=url.pathname;
    if(path==="/api/remote/session")return {json:{remote:permission!=="local",authenticated:true,permission,device:null}};
    if(path==="/api/sessions")return {json:{sessions}};
    if(path==="/api/sessions/"+session.id)return {json:{session,active_branch_id:"branch",messages:[],branches:[]}};
    if(path==="/api/config")return {json:{active_character_id:"sample",theme_settings:{},voice_settings:{},memory_settings:{engine_version:"v2"}}};
    if(path==="/api/chat/inspect"){
      const body=req.postDataJSON();inspections.push(body);
      return {json:{workbench:{character_id:"sample",branch_id:"branch",model_configured:true},messages:[],retrieval:{selected:[{id:me.id,source_type:"live",text_full:me.text}]}}};
    }
    if(!path.startsWith("/api/memory/v2/"))return;
    if(path.endsWith("/status"))return {json:status};
    if(path.endsWith("/backups"))return {json:{backups:[]}};
    assert.equal(req.method(),"POST");
    assert.equal(url.searchParams.has("q"),false);
    assert.equal(url.searchParams.get("character_id"),"sample");
    const body=req.postDataJSON();
    const item=rows.find(row=>row.kind===body.kind&&row.id===body.id);
    if(path.endsWith("/library")){
      requests.push(body);
      const {q,scope,state="current",kind,source}=body;
      const matches=rows.filter(row=>(!q||row.text.includes(q))&&(!scope||scope===row.scope)&&(!kind||kind===row.kind)&&(!source||source===row.source));
      const items=matches.filter(row=>state==="all"||state===row.state||state==="favorite"&&row.favorite);
      const counts=Object.fromEntries(["current","all","pending","disabled","favorite","dormant","history"].map(k=>[k,
        matches.filter(row=>k==="all"||k===row.state||k==="favorite"&&row.favorite).length]));
      return {json:{...status,revision:"list",items,total:items.length,counts,next_cursor:""}};
    }
    if(path.endsWith("/detail")){
      const allow=permission!=="chat_only";
      return {json:{item:{...item,actions:allow?item.actions.filter(a=>a!=="delete"||permission==="local"):[]},
        history:allow&&item===me?history:[],revision:"list",related:[],evidence:allow&&item===me&&!history.length?[{date:"2024-02-12",role:"user",text:"早晨常喝咖啡。"}]:[]}};
    }
    if(path.endsWith("/change")){
      writes.push(body);
      if(lostAck&&writes.length===1)return {status:503,json:{}};
      if(conflict==="branch")status.primary_branch_id="another-branch";
      if(conflict&&writes.length===1){item.version="new";item.text="另一台设备的修改";return {status:409,json:{detail:"已在别处修改"}};}
      let result=item;
      if(body.action==="create"){result={...me,...body,id:"new",source:"manual"};rows.push(result);}
      else if(body.action==="delete"){rows.splice(rows.indexOf(item),1);result=null;}
      else {
        if(body.action==="restore")item.text=history[0].text;
        else {
          history.unshift({text:item.text,id:"v1",action:body.action,restorable:true,created_at:"2026-08-20"});
          if(body.text)item.text=body.text;
          if(body.action==="favorite")item.favorite=true;
          if(body.action==="disable")item.state="disabled";
          item.actions.push("restore");
        }
        item.version="new";
      }
      return {json:{item:result,revision:"new",undo_id:body.action==="correct"?"v1":"",message:"本条更改已保存",related:item===me?[summary]:[]}};
    }
  }});
  page.on("pageerror",e=>errors.push(e.message));
  const button=name=>page.getByRole("button",{name,exact:true});
  await button("设置").click();
  await selectSettingsTab(page,"memory");
  await page.getByRole("tab",{name:"全部记忆"}).waitFor({timeout:3500});
  await page.getByText(me.text,{exact:true}).first().waitFor({timeout:3500});
  t.after(()=>assert.deepEqual(errors,[]));
  return {page,writes,requests,inspections,me,promise,button,revoke:()=>{permission="chat_only";}};
}

const record=(page,text)=>page.locator(".ml-entry").filter({hasText:text});
const editor=page=>page.getByRole("dialog",{name:"修改记忆",exact:true});
const panel=page=>page.getByRole("region",{name:"记忆详情"});
const openEntry=(page,text)=>record(page,text).locator(".ml-open").click();

test("update filters include the local offsets of both day boundaries, event dates omit them",async t=>{
  const {page,button,requests}=await fixture(t);
  await button("筛选").click();
  await page.getByLabel("更新开始日期").fill("2025-03-09");
  await page.getByLabel("更新结束日期").fill("2025-11-02");
  await t.waitFor(()=>assert.equal(requests.at(-1).date_to,"2025-11-02"));
  const [start,end]=await page.evaluate(()=>[
    -new Date(2025,2,9).getTimezoneOffset(),-new Date(2025,10,2,23,59,59).getTimezoneOffset(),
  ]);
  assert.equal(requests.at(-1).date_from_offset,start||0);
  assert.equal(requests.at(-1).date_to_offset,end||0);
  await button("时间轴").click();
  await t.waitFor(()=>assert.equal(requests.at(-1).view,"timeline"));
  assert.equal(requests.at(-1).date_from_offset,undefined);
  assert.equal(requests.at(-1).date_to_offset,undefined);
});

test("recent changes filter the last action and do not carry it to the timeline",async t=>{
  const {page,button,requests}=await fixture(t);
  await button("最近变化").click();
  await button("筛选").click();
  await page.getByRole("combobox",{name:"最近操作"}).selectOption("automatic");
  await t.waitFor(()=>assert.equal(requests.at(-1).activity,"automatic"));
  await button("时间轴").click();
  await t.waitFor(()=>assert.equal(requests.at(-1).view,"timeline"));
  assert.equal(requests.at(-1).activity,undefined);
});

test("a correction checks related records and undoes exactly its own change",async t=>{
  const {page,writes,requests,me,button}=await fixture(t);
  await page.getByRole("searchbox",{name:"搜索记忆"}).fill("咖啡");
  await t.waitFor(()=>assert.equal(requests.at(-1).q,"咖啡"));
  await record(page,me.text).getByRole("button",{name:"修改"}).click();
  await editor(page).getByLabel("记忆内容").fill("喜欢咖啡的是我的室友。");
  await editor(page).getByRole("button",{name:"保存修改"}).click();
  await button("撤销本条修改").waitFor();
  assert.equal(writes[0].action,"correct");
  assert.equal(writes[0].version,"initial");
  assert.equal(writes[0].locked,true);
  assert.match(writes[0].request_id,/^[0-9a-f]{32}$/);
  await panel(page).getByRole("button",{name:/聊到咖啡和旅行计划/}).click();
  await panel(page).getByText("聊到咖啡和旅行计划。",{exact:true}).first().waitFor();
  await button("返回上一条").click();
  await button("撤销本条修改").click();
  await t.waitFor(()=>assert.equal(writes.length,2));
  assert.equal(writes[1].action,"restore");
  assert.equal(writes[1].id,"coffee");
  assert.equal(writes[1].history_id,"v1");
  assert.equal(writes[1].version,"new");
  assert.equal(me.text,"每天早上喜欢喝咖啡。");
});

test("creates by hand, searches state, and previews without composer content",async t=>{
  const {page,button,me,inspections,writes}=await fixture(t,{temporary:true});
  await button("记一件事").click();
  const create=page.getByRole("dialog",{name:"记一件事"});
  await create.getByLabel("记忆内容").fill("我爱喝淡茶。");
  await create.getByRole("button",{name:"保存记忆"}).click();
  await t.waitFor(()=>assert.equal(writes.at(-1)?.action,"create"));
  assert.equal(writes[0].version,"list");
  await button("返回列表").click();
  await openEntry(page,me.text);
  await panel(page).getByText("早晨常喝咖啡。",{exact:true}).waitFor();
  await panel(page).getByRole("button",{name:/海边散步.*试算/}).click();
  await page.getByRole("textbox",{name:"试算提问"}).fill("喝点什么？");
  await button("离线试算").click();
  await panel(page).getByText(/本次试算已选中/).first().waitFor();
  assert.equal(inspections[0].session_id,"main");
  assert.deepEqual(inspections[0].attachments,[]);
  assert.equal(inspections[0].draft_text,"喝点什么？");
  await button("返回列表").click();
  await page.getByRole("button",{name:/已停用/}).first().click();
  await openEntry(page,"只在夏天喝冰饮。");
  await panel(page).getByRole("button",{name:"恢复使用"}).click();
  await t.waitFor(()=>assert.equal(writes.at(-1).action,"enable"));
});

test("concurrent edits keep the draft and show newer text before retry",async t=>{
  const {page,me,writes}=await fixture(t,{conflict:true});
  await record(page,me.text).getByRole("button",{name:"修改"}).click();
  await editor(page).getByLabel("记忆内容").fill("我现在只喝茶。");
  await editor(page).getByText("后来情况变了",{exact:true}).click();
  await editor(page).getByRole("button",{name:"保存修改"}).click();
  await editor(page).getByText("另一台设备的修改",{exact:true}).waitFor();
  assert.equal(await editor(page).getByLabel("记忆内容").inputValue(),"我现在只喝茶。");
  assert.equal(writes.length,1);
  assert.equal(writes[0].action,"evolve");
  assert.equal(writes[0].event_date,undefined);
  assert.equal(await editor(page).getByRole("button",{name:"保存修改"}).isEnabled(),false);
  await editor(page).getByRole("button",{name:"已核对，按最新版本继续编辑"}).click();
  await editor(page).getByLabel("生效日期（选填）").fill("2026-08-20");
  await editor(page).getByRole("button",{name:"保存修改"}).click();
  await t.waitFor(()=>assert.equal(writes.length,2));
  assert.equal(writes[1].version,"new");
  assert.equal(writes[1].event_date,"2026-08-20");
  assert.notEqual(writes[0].request_id,writes[1].request_id);
});

test("a primary branch change cannot be acknowledged away as an ordinary text conflict",async t=>{
  const {page,me,writes}=await fixture(t,{conflict:"branch"});
  await record(page,me.text).getByRole("button",{name:"修改"}).click();
  await editor(page).getByLabel("记忆内容").fill("这句话仅适用于原主线。");
  await editor(page).getByRole("button",{name:"保存修改"}).click();
  await editor(page).getByText(/主线已变化/).waitFor();
  assert.equal(await editor(page).getByRole("button",{name:"保存修改"}).isEnabled(),false);
  assert.equal(await editor(page).getByLabel("记忆内容").inputValue(),"这句话仅适用于原主线。");
  assert.equal(writes.length,1);
});

test("loss of a result retains the draft and reuses the same request id on retry",async t=>{
  const {page,button,writes}=await fixture(t,{lostAck:true});
  await button("记一件事").click();
  const dialog=page.getByRole("dialog",{name:"记一件事"});
  await dialog.getByLabel("记忆内容").fill("岛上的第一盏灯。");
  await button("保存记忆").click();
  await dialog.getByText(/没有收到保存结果/).waitFor();
  assert.equal(await dialog.getByLabel("记忆内容").inputValue(),"岛上的第一盏灯。");
  await button("保存记忆").click();
  await t.waitFor(()=>assert.equal(writes.length,2));
  assert.deepEqual(writes[0],writes[1]);
});

test("revoking remote write access clears the open draft and proof",async t=>{
  const {page,writes,me,revoke}=await fixture(t,{permission:"full_control"});
  await openEntry(page,me.text);
  await panel(page).getByText("早晨常喝咖啡。").waitFor();
  assert.equal(await panel(page).getByRole("button",{name:"删除记录"}).count(),0);
  await panel(page).getByRole("button",{name:"修改",exact:true}).click();
  await editor(page).getByLabel("记忆内容").fill("未提交的私密草稿");
  revoke();
  await page.evaluate(()=>window.dispatchEvent(new Event("focus")));
  await editor(page).waitFor({state:"detached"});
  await openEntry(page,me.text);
  await panel(page).getByText(me.text,{exact:true}).first().waitFor();
  assert.equal(await panel(page).getByText("早晨常喝咖啡。").count(),0);
  assert.equal(await panel(page).getByRole("button",{name:/试算|修改/}).count(),0);
  assert.deepEqual(writes,[]);
});

test("keyboard navigation keeps dirty edits and restores focus to the selected record",async t=>{
  const {page,me,button,writes}=await fixture(t);
  const tab=label=>page.getByRole("tab",{name:label,exact:true});
  await tab("全部记忆").focus();
  await page.keyboard.press("ArrowRight");
  assert.equal(await tab("约定与提醒").getAttribute("aria-selected"),"true");
  await page.keyboard.press("Home");
  await record(page,me.text).waitFor();
  const open=record(page,me.text).locator(".ml-open");
  await open.focus();await page.keyboard.press("Enter");
  const modify=panel(page).getByRole("button",{name:"修改",exact:true});
  await modify.focus();await page.keyboard.press("Enter");
  const field=editor(page).getByLabel("记忆内容");
  await field.fill("我今天不喝咖啡了。");
  await page.keyboard.press("Escape");
  await button("继续编辑").click();
  assert.equal(await field.inputValue(),"我今天不喝咖啡了。");
  await page.keyboard.press("Escape");
  await button("放弃草稿").click();
  await button("返回列表").focus();await page.keyboard.press("Enter");
  await t.waitFor(async()=>assert.equal(await open.evaluate(el=>el===document.activeElement),true));
  assert.deepEqual(writes,[]);
});

test("deletion is separate from disabling and requires a second local action",async t=>{
  const {page,me,button,writes}=await fixture(t);
  await openEntry(page,me.text);
  await button("删除记录").click();
  const dialog=page.getByRole("dialog",{name:"删除记录"});
  await dialog.getByText(/无法撤销。原聊天/).waitFor();
  await dialog.getByRole("button",{name:"取消"}).click();
  assert.deepEqual(writes,[]);
  await button("删除记录").click();
  await dialog.getByRole("button",{name:"确认删除"}).click();
  await t.waitFor(()=>assert.equal(writes[0]?.action,"delete"));
  // The other record is visible even before the delete response refreshes the list.
  await record(page,me.text).waitFor({state:"detached"});
  await record(page,"喜欢周末去海边。").waitFor();
  assert.equal(await page.getByText(me.text,{exact:true}).count(),0);
});

test("settings affecting the same reply can be opened without editing the memory",async t=>{
  const {page,me,writes}=await fixture(t);
  await openEntry(page,me.text);
  await panel(page).getByText("还有哪些内容会影响回复？").click();
  await panel(page).getByRole("button",{name:"我的人设"}).click();
  await page.locator('#settings-cat-persona[aria-selected="true"]').waitFor();
  assert.deepEqual(writes,[]);
});

test("reschedules an appointment with an explicit offset and supports confirmation of a conflict",async t=>{
  const {page,promise,writes}=await fixture(t,{permission:"full_control"});
  await record(page,promise.text).getByRole("button",{name:"改时间"}).click();
  await editor(page).getByLabel("提醒时间（本地时间）").fill("2099-08-21T09:30");
  await editor(page).getByRole("button",{name:"保存修改"}).click();
  await t.waitFor(()=>assert.equal(writes.at(-1)?.kind,"promise"));
  assert.match(writes[0].trigger_at,/2099-08-21T09:30:00[+-]\d\d:\d\d/);
  await page.getByRole("button",{name:"返回列表"}).click();
  await page.getByRole("button",{name:/待确认/}).first().click();
  await openEntry(page,"已经不喝咖啡了？");
  await panel(page).getByRole("button",{name:"保留现状"}).click();
  await t.waitFor(()=>assert.equal(writes.at(-1)?.action,"reject"));
});

for(const [width,height] of [[1440,900],[1024,768],[768,1024],[390,844],[360,844],[380,540],[844,390]]){
  test("memory list and timeline respect read-only access and fit "+width+"×"+height,async t=>{
    const {page,button,requests,writes,me}=await fixture(t,{width,height,permission:"chat_only"});
    assert.equal(await button("记一件事").count(),0);
    await button("时间轴").click();
    await t.waitFor(()=>assert.equal(requests.at(-1).view,"timeline"));
    await button("筛选").click();
    const check=async()=>{
      for(const sel of [".apple-settings-dialog","#settings-panel",".memory-library"]){
        assert.ok(await page.locator(sel).evaluate(el=>el.scrollWidth<=el.clientWidth+1),sel);
      }
    };
    await check();
    await openEntry(page,me.text);
    await panel(page).waitFor();
    await check();
    assert.equal(await panel(page).getByRole("button",{name:/修改|删除|收藏|停用|保护/}).count(),0);
    await button("返回列表").click();
    await button("时间轴").waitFor();
    assert.deepEqual(writes,[]);
  });
}
