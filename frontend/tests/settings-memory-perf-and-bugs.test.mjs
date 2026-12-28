import assert from "node:assert/strict";
import {spawnSync} from "node:child_process";
import {fileURLToPath} from "node:url";
import test from "node:test";
import {build} from "esbuild";
import {openApp, selectSettingsTab} from "./support/browser.mjs";

const bundle = await build({
  stdin: {resolveDir: import.meta.dirname, contents: [
    'export {legacyKeywords} from "../src/components/settings/SettingsShared";',
    'export {WorldInfoRow} from "../src/components/settings/WorldInfoTab";',
    'export {cardComparator} from "../src/components/settings/useSettingsLoad";',
    'export {findSettings,settingsGroups} from "../src/components/settings/settingsNavigation";',
  ].join("\n")},
  bundle:true, format:"esm", write:false, jsx:"automatic", jsxImportSource:"preact",
});
const {legacyKeywords, WorldInfoRow, cardComparator, findSettings, settingsGroups} =
  await import("data:text/javascript;base64," + Buffer.from(bundle.outputFiles[0].contents).toString("base64"));
const btn = (page,name) => page.getByRole("button", {name, exact:true});
const dialog = page => page.locator("dialog.apple-settings-dialog");
const session = (id,persona_id) => ({id, title:"会话"+id, character_id:"sample", persona_id,
  active_branch_id:"branch-"+id, profile_id:"cloud::first", preset_id:"one"});
const asJson = json => ({json});
const failed = {status:500,json:{}};
const defer = t => {const work=Promise.withResolvers();t.after(()=>work.resolve());return work;};
async function setup(t, {handle, config={}, sessions=[session("A","alice")], init}={}) {
  const errors=[];
  const cfg={active_character_id:"sample",theme_settings:{avatar_adapter_id:"portrait_2d"},voice_settings:{},
    memory_settings:{engine_version:"legacy"},quick_replies:["原文","第二句"],...config};
  const page=await openApp(t,{init,async api(url,req){
    const path=url.pathname;
    const response=await handle?.(path,req,url,cfg);
    if(response)return response;
    if(path==="/api/config"){
      if(req.method()==="PATCH")Object.assign(cfg,req.postDataJSON());
      return asJson(cfg);
    }
    if(path==="/api/sessions")return asJson({sessions});
    const row=sessions.find(s=>path==="/api/sessions/"+s.id);
    if(row) {
      if(req.method()==="PATCH")Object.assign(row,req.postDataJSON());
      return asJson({session:row,active_branch_id:row.active_branch_id,branches:[],messages:[]});
    }
  }});
  page.on("pageerror",error=>errors.push(error.message));
  t.after(()=>assert.deepEqual(errors,[]));
  page.setDefaultTimeout(5000);
  return page;
}
async function show(page, tab) {
  await page.locator(".top-settings").click();
  if(tab) await selectSettingsTab(page,tab);
}

test("A-10 restore forwards structured warnings, including singular runtime and legacy return",()=>{
  const route=fileURLToPath(new URL("../../backend/routes/memory_v2.py",import.meta.url));
  const code=[
    "import ast,sys,types",
    "tree=ast.parse(open(sys.argv[1],encoding='utf-8').read())",
    "fn=next(n for n in tree.body if isinstance(n,ast.FunctionDef) and n.name=='restore')",
    "fn.decorator_list=[]",
    "exec('from __future__ import annotations\\n'+ast.unparse(fn))",
    "obj=types.SimpleNamespace",
    "warning={'code':'backup_cleanup_failed','kind':'pre_restore'}",
    "for result, expected in [({'cleanup_warnings':[warning]},[warning]),({'cleanup_warning':warning},[warning]),(None,[])]:",
    "    rt=obj(restore_memory_backup=lambda name:result if name=='snap' else None)",
    "    assert restore(obj(app=obj(state=obj(rt=rt))),None,obj(name='snap'))=={'ok':True,'cleanup_warnings':expected}",
  ].join("\n");
  const result=spawnSync("python",["-c",code,route],{encoding:"utf8"});
  assert.equal(result.status,0,result.stderr);
});

test("E-19 only arrays of strings reach the legacy editor",()=>{
  for(const bad of ["null","\"word\"","{}","[","42",null,undefined]) assert.deepEqual(legacyKeywords(bad),[]);
  assert.deepEqual(legacyKeywords('["valid",null,4,"also valid"]'),["valid","also valid"]);
});

test("P0-05 card compares immutable subtrees and WorldInfoRow skips all 1499 untouched records",()=>{
  const entries=Array.from({length:1500},(_,i)=>({uid:i,content:"段落"+i}));
  const data={nickname:"原名",character_book:{entries}};
  const dirty=cardComparator({data});
  assert.equal(dirty({data:structuredClone(data)}),false);
  assert.equal(dirty({data:{...data,nickname:"改名"}}),true);
  assert.equal(dirty({data:{...data,nickname:"原名"}}),false);
  const edited=entries.slice();
  edited[759]={...entries[759],content:"替换"};
  assert.equal(dirty({data:{...data,character_book:{entries:edited}}}),true);
  const changes=entries.filter((entry,idx)=>{
    const row=new WorldInfoRow({entry,idx,update(){}});
    return row.shouldComponentUpdate({entry:edited[idx],idx,update(){}});
  });
  assert.deepEqual(changes,[entries[759]]);
});

test("drawer paints navigation and the first controls before lower sections, then releases idle nodes",async t=>{
  const page=await setup(t,{config:{memory_settings:{engine_version:"v2"}}});
  assert.equal(await dialog(page).locator("*").count(),0);
  const first=await page.evaluate(async()=>{
    const dlg=document.querySelector(".apple-settings-dialog");
    const then=performance.now();
    document.querySelector(".top-settings").click();
    await new Promise(resolve=>queueMicrotask(resolve));
    await Promise.resolve();
    return {open:dlg.open,nav:dlg.querySelectorAll(".settings-nav-item").length,
      first:!!dlg.querySelector(".appearance-group"),later:!!dlg.querySelector("[type=range]"),
      elapsed:performance.now()-then};
  });
  t.diagnostic("click to synchronous modal feedback "+first.elapsed.toFixed(2)+"ms");
  assert.deepEqual([first.open,first.nav,first.first,first.later],[true,17,true,false]);
  await dialog(page).locator("input[type=range]").first().waitFor();
  await page.keyboard.press("Escape");
  await dialog(page).locator(".settings-nav-rail").waitFor({state:"detached"});
  assert.equal(await dialog(page).locator("*").count(),0);
});

test("P1-19 finder jumps to a field and preserves view state and last ordinary tab",async t=>{
  const categories=settingsGroups({configured:true,isRemote:false,hasCompanion:true}).flatMap(g=>g.items);
  assert.equal(findSettings(categories,"字体",false)[0].anchor,"正文字号");
  const page=await setup(t);
  await show(page,"sessions");
  const filter=page.getByRole("searchbox",{name:"搜索对话标题"});
  await filter.fill("会话");
  await page.keyboard.press("Control+k");
  const finder=page.getByRole("dialog",{name:"搜索设置"});
  await finder.getByRole("combobox").fill("字体");
  await finder.getByRole("combobox").press("Enter");
  await page.waitForFunction(()=>document.activeElement?.type==="range");
  await page.locator("#settings-panel").evaluate(el=>{el.scrollTop=120;});
  await selectSettingsTab(page,"sessions");
  assert.equal(await filter.inputValue(),"会话");
  await page.locator("#settings-cat-theme").click();
  assert.ok(await page.locator("#settings-panel").evaluate(el=>el.scrollTop)>50);
  await selectSettingsTab(page,"sessions");
  await btn(dialog(page),"完成").click();
  await dialog(page).locator(".settings-nav-rail").waitFor({state:"detached"});
  await show(page);
  assert.equal(await filter.inputValue(),"会话");
});

test("card mounts embedded editors only on expansion, debounces storage and retains both conflict versions",async t=>{
  let conflict=false;
  const data={nickname:"初始",character_book:{entries:Array.from({length:80},(_,i)=>({content:"文字"+i}))}};
  const page=await setup(t,{handle(path,req){
    if(path!=="/api/character")return;
    if(req.method()==="PUT"){conflict=true;return {status:409,json:{detail:"角色档案已在其他页面更新，请先复制草稿，再重新载入档案。"}};}
    return asJson({data:conflict?{nickname:"服务器姓名"}:data,_meta:{revision:conflict?"2":"1"}});
  }});
  await show(page,"card");
  const name=page.getByLabel("昵称",{exact:true});
  await name.waitFor();
  const embedded=page.getByLabel("条目内容 1",{exact:true});
  assert.equal(await embedded.count(),0);
  const calls=await name.evaluate(async input=>{
    const original=JSON.stringify;
    let full=0;
    JSON.stringify=function(value,...rest){
      if(value?.character_book || value?.data?.character_book) full++;
      return original(value,...rest);
    };
    for(let i=0;i<10;i++){
      input.value="本地"+i;
      input.dispatchEvent(new Event("input",{bubbles:true}));
      await Promise.resolve();
    }
    JSON.stringify=original;
    return full;
  });
  assert.equal(calls,0);
  await page.waitForFunction(()=>sessionStorage.getItem("yt:card-draft:sample")?.includes("本地9"));
  await page.getByText(/档案内的世界书（80/).click();
  await embedded.waitFor();
  await page.getByText(/档案内的世界书（80/).click();
  await embedded.waitFor({state:"detached"});
  await btn(page,"保存角色档案").click();
  assert.match(await page.getByLabel("服务器版本",{exact:true}).inputValue(),/服务器姓名/);
  assert.match(await page.getByLabel("本地草稿",{exact:true}).inputValue(),/本地9/);
  await btn(page,"保留本地草稿并继续编辑").click();
  assert.equal(await name.inputValue(),"本地9");
});

test("WorldInfo edits on previously skipped siblings always use the current book",async t=>{
  let saved;
  const entries=Array.from({length:1500},(_,uid)=>({uid,content:"原文"+uid,keys:["词"]}));
  const page=await setup(t,{handle(path,req){
    if(path!=="/api/world_info")return;
    if(req.method()==="PUT")saved=req.postDataJSON();
    return asJson(saved||{entries});
  }});
  await show(page,"world_info");
  const body=page.getByLabel("词条正文");
  await body.nth(0).fill("一");
  await body.nth(1).fill("二");
  await btn(page,"保存世界设定").click();
  await t.waitFor(()=>assert.equal(saved?.entries.length,1500));
  assert.deepEqual(saved.entries.slice(0,2).map(e=>e.content),["一","二"]);
});

test("E-01 legacy session switch hides old controls through a failed read and retry",async t=>{
  const gate=defer(t);
  let fail=true;
  const page=await setup(t,{sessions:[session("A","alice"),session("B","bob")],async handle(path,req,url){
    if(path==="/api/global_impressions")return asJson({impressions:[]});
    if(path.startsWith("/api/memory/status/"))return asJson({total_capsules:1,pinned_capsules:0});
    if(path.startsWith("/api/capsules/")){
      const id=path.at(-1);
      assert.equal(url.searchParams.get("branch_id"),"branch-"+id);
      if(id==="B"&&fail){await gate.promise;return failed;}
      return asJson({capsules:[{id,summary_text:"旧版-"+id,keywords_json:"null"}]});
    }
  }});
  await show(page,"memory");
  await page.getByText("旧版-A").waitFor();
  await selectSettingsTab(page,"sessions");
  await btn(dialog(page),"打开").click();
  await page.getByText("已切换至「会话B」").waitFor();
  await selectSettingsTab(page,"memory");
  await page.getByText("正在读取对话记忆…").waitFor();
  assert.equal(await page.getByText("旧版-A").count(),0);
  assert.equal(await btn(page,"置顶").count(),0);
  gate.resolve();
  await btn(page,"重新读取对话记忆").waitFor();
  assert.equal(await btn(page,"编辑").count(),0);
  fail=false;
  await btn(page,"重新读取对话记忆").click();
  await page.getByText("旧版-B").waitFor();
});

test("E-02/E-03 persona editor follows the session, keeps separate drafts and disarms delete",async t=>{
  const writes=[];
  const people=[{id:"alice",name:"甲",description:""},{id:"bob",name:"乙",description:""}];
  const page=await setup(t,{sessions:[session("A","alice"),session("B","bob")],handle(path,req){
    if(path==="/api/personas")return asJson({personas:people});
    if(path.startsWith("/api/personas/")){writes.push(path);return asJson({persona:req.postDataJSON()});}
  }});
  await show(page,"persona");
  const name=dialog(page).locator('.settings-tab-stage input[type="text"]').first();
  await name.fill("甲草稿");
  await selectSettingsTab(page,"sessions");
  await btn(dialog(page),"打开").click();
  await page.getByText("已切换至「会话B」").waitFor();
  await selectSettingsTab(page,"persona");
  assert.equal(await name.inputValue(),"乙");
  await name.fill("乙保存");
  await btn(page,"保存身份").click();
  await page.getByText("用户人设已保存").waitFor();
  assert.deepEqual(writes,["/api/personas/bob"]);
  await btn(page,"删除身份").click();
  await btn(page,"确认删除").waitFor();
  await btn(page,"选择用户人设").click();
  await page.getByRole("option",{name:/甲/}).click();
  await t.waitFor(async()=>assert.equal(await name.inputValue(),"甲草稿"));
  assert.equal(await btn(page,"确认删除").count(),0);
});

test("E-10 inactive timeline uses the returned active branch rather than array order",async t=>{
  const branches=["old","not-active","winner"].map(id=>({id,name:"分支"+id}));
  const page=await setup(t,{sessions:[session("A","alice"),session("B","bob")],handle(path){
    if(path==="/api/sessions/B/branches")return asJson({active_branch_id:"old",branches});
    if(path==="/api/sessions/B/branches/old")return asJson({active_branch_id:"winner",branches:branches.slice(1)});
  }});
  await show(page,"sessions");
  await dialog(page).locator('.record-disclosure[aria-expanded=false]').first().click();
  const row=page.locator(".branch-record").filter({hasText:"分支old"});
  await btn(row,"删除").click();
  await btn(row,"确认删除").click();
  const links=page.locator('a[href*="sessions/B/export"][href$="branch_id=winner"]');
  await t.waitFor(async()=>assert.equal(await links.count(),2));
});


test("E-12/E-13 late preset writes preserve new typing, failed activation keeps selection and delete target follows the record",async t=>{
  const gates=[];
  let fail=true;
  const presets=["one","two"].map(id=>({id,name:"预设"+id,temperature:0.5,prompt_count:0,prompts:[],
    has_override:true,has_base:id==="one",cache_lint_warnings:["整理建议"]}));
  const page=await setup(t,{async handle(path,req){
    if(path==="/api/presets")return asJson({presets});
    if(path.startsWith("/api/presets/")){
      if(req.method()!=="GET"){
        const gate=defer(t);gates.push(gate);await gate.promise;
      }
      return asJson(presets.find(p=>path.includes("/"+p.id)));
    }
    if(path==="/api/sessions/A"&&req.method()==="PATCH"&&fail)return failed;
  }});
  await show(page,"preset");
  const selected=btn(page,"当前启用预设");
  const temp=dialog(page).locator('input[type=number]').first();
  await temp.fill("0.6");
  for(const [i,label] of ["保存预设","整理顺序","还原默认"].entries()){
    await btn(page,label).first().click();
    await t.waitFor(()=>assert.equal(gates.length,i+1));
    await temp.fill("0."+(7+i));
    if(label==="还原默认")presets[0].has_base=false;
    gates[i].resolve();
    await page.waitForLoadState("networkidle");
    assert.equal(await temp.inputValue(),"0."+(7+i));
  }
  await btn(dialog(page),"删除").click();
  await selected.click();
  await page.getByRole("option",{name:/预设two/}).click();
  await page.getByText(/切换预设失败/).waitFor();
  assert.match(await selected.textContent(),/预设one/);
  fail=false;
  await selected.click();
  await page.getByRole("option",{name:/预设two/}).click();
  await page.getByText(/已切换至「预设two」/).waitFor();
  assert.equal(await btn(page,"确认删除").count(),0);
  assert.match(await selected.textContent(),/预设two/);
});

test("E-15 both legacy add forms reject duplicate synchronous submits and retain newer input",async t=>{
  const gates=[defer(t),defer(t)], calls=[0,0];
  const page=await setup(t,{async handle(path,req){
    if(path==="/api/memory/status/A")return asJson({can_manual_compress:false});
    const index=["/api/capsules/A","/api/global_impressions"].indexOf(path);
    if(index<0)return;
    const item={id:"new"+index,keywords_json:'"wrong"',summary_text:"保存成功"+index};
    if(req.method()==="GET")return asJson(index?{impressions:[]}:{capsules:[]});
    calls[index]++;await gates[index].promise;
    return asJson(index?{impression:item}:{capsule:item});
  }});
  await show(page,"memory");
  for(const [i,placeholder] of [/例如：约定/,/写下要在其他/].entries()){
    const text=page.getByPlaceholder(placeholder);
    await text.fill("提交"+i);
    const section=dialog(page).locator("section").filter({has:text});
    const add=btn(section,"添加");
    await add.evaluate(el=>{el.click();el.click();});
    await t.waitFor(()=>assert.equal(calls[i],1));
    await text.fill("后续"+i);
    gates[i].resolve();
    await section.getByText("保存成功"+i).waitFor();
    assert.equal(await text.inputValue(),"后续"+i);
    assert.equal(calls[i],1);
  }
});

test("E-18/E-21/P0-05 pairing polling, copy failure, dirty fields and stale reads respect newer writes",async t=>{
  const delayed=defer(t), portSaved=defer(t);
  const settings={enabled:true,port:18791,easytier_enabled:false,easytier_peers:["tcp://prior:1234"]};
  let reads=0,polls=0,pair=false;
  function response() {
    const error=settings.port===19876;
    return asJson({remote_settings:structuredClone(settings),status:{enabled:true,listener_running:!error,
      listener_port:settings.port,listener_error:error?"监听失败":"",lan_ips:["192.168.0.10"]}});
  }
  const page=await setup(t,{async handle(path,req){
    if(path==="/api/remote/status"){
      const result=response();
      if(++reads===2)await delayed.promise;
      return result;
    }
    if(path==="/api/remote/devices"){
      if(pair)polls++;
      return asJson({devices:polls?[{id:"new",name:"新设备",platform:"android",permission:"chat_only"}]:[]});
    }
    if(path==="/api/remote/settings"){
      Object.assign(settings,req.postDataJSON());
      if(req.postDataJSON().port)await portSaved.promise;
      return response();
    }
    if(path==="/api/remote/pair"){
      pair=true;
      return asJson({ticket:{pair_code:"654321",expires_at:Date.now()/1000+40},qr_payload:{remote_port:settings.port}});
    }
  }});
  await show(page,"remote");
  await btn(page,"添加手机").click();
  await page.getByText("654321").waitFor();
  await page.evaluate(()=>{
    Object.defineProperty(navigator,"clipboard",{value:undefined,configurable:true});
    document.execCommand=cmd=>{
      window.copied=cmd==="copy" && !!document.activeElement.closest("dialog[open]") &&
        document.activeElement.value==="654321";
      return false;
    };
  });
  await btn(page,"复制 6 位码").click();
  await page.getByText(/复制失败/).waitFor();
  assert.equal(await page.evaluate(()=>window.copied),true);
  assert.equal(await dialog(page).locator("textarea:not([id])").count(),0);
  await page.getByText("新设备").waitFor();
  assert.ok(polls>0);
  await dialog(page).locator(".remote-advanced-summary").click();
  const port=page.locator("#remote-listen-port"), peers=page.locator("#remote-easytier-peers");
  await port.fill("19876");
  await peers.fill("tcp://later:2222");
  assert.equal(await page.locator(".remote-pair-card").count(),0);
  await btn(page,"刷新列表").click();
  await t.waitFor(()=>assert.equal(reads,2));
  await page.getByLabel("仅息屏不休眠").check();
  await t.waitFor(()=>assert.equal(settings.prevent_sleep,true));
  await btn(page,"保存端口").click();
  await t.waitFor(()=>assert.equal(settings.port,19876));
  await port.fill("18791");
  portSaved.resolve();
  await page.getByText("启动异常").waitFor();
  delayed.resolve();
  await page.waitForLoadState("networkidle");
  assert.equal(await port.inputValue(),"18791");
  assert.equal(await peers.inputValue(),"tcp://later:2222");
  assert.equal(await btn(page,"添加手机").isDisabled(),true);
  assert.equal(await page.getByText("启动异常").count(),1);
});

test("P1-20 quick reply drafts cover reorder, mode, delete and invalid batch JSON across leave attempts",async t=>{
  const writes=[];
  const page=await setup(t,{handle(path,req){
    if(path==="/api/config" && req.method()==="PATCH")writes.push(req.postDataJSON());
  }});
  await show(page,"quick");
  await page.getByTitle("实际发送内容",{exact:true}).first().fill("新文");
  await btn(page,"发送模式").first().click();
  await page.getByRole("option",{name:"填入",exact:true}).click();
  await page.getByTitle("下移",{exact:true}).first().click();
  await btn(dialog(page),"删").first().click();
  assert.equal(writes.length,0);
  await btn(page,"批量编辑").click();
  const batch=page.getByPlaceholder(/每行写一条回复/);
  const edited=JSON.parse(await batch.inputValue());
  assert.equal(edited.length,1);
  assert.deepEqual([edited[0].text,edited[0].send_mode],["新文","fill"]);
  await batch.fill("[invalid");
  await btn(page,"逐条编辑").click();
  assert.equal(await batch.inputValue(),"[invalid");
  await page.locator("#settings-cat-model").click();
  await btn(page,"保存并继续").click();
  assert.equal(await batch.inputValue(),"[invalid");
  await batch.fill(JSON.stringify(["保留"]));
  await page.keyboard.press("Escape");
  await btn(page,"保存并继续").click();
  await dialog(page).waitFor({state:"hidden"});
  assert.equal(writes.length,1);
  assert.equal(writes[0].quick_replies[0].text,"保留");
});

test("P1-21/E-20 session retry never repeats the default write, summarizer failure is visible",async t=>{
  const providers=[{id:"cloud",name:"云端",requires_key:false,enabled:true,base_url:"https://example.test",
    protocol:"openai_compat",models:["first","second"].map(id=>({id,name:id,enabled:true}))}];
  let defaults=0,switches=0;
  const page=await setup(t,{config:{providers,active_provider_id:"cloud",active_model_id:"first"},handle(path,req){
    if(path==="/api/providers")return asJson({providers});
    if(path==="/api/config"&&req.method()==="PATCH"){
      if(req.postDataJSON().summarizer_model_id)return failed;
      defaults++;
    }
    if(path==="/api/sessions/A"&&req.method()==="PATCH"&&++switches===1)return failed;
  }});
  await show(page,"model");
  await btn(page,"设为对话").click();
  await btn(page,"重试切换当前会话").click();
  await page.getByText(/已切换对话模型为 second/).waitFor();
  assert.deepEqual([defaults,switches],[1,2]);
  await btn(page,"设为摘要").first().click();
  await page.getByText(/摘要模型保存失败/).waitFor();
});

test("P1-22 search retains rows, edits stay on the current page, recall errors report the real cause",async t=>{
  const gate=defer(t), queries=[];
  const status={character_id:"sample",library_version:1,primary_session_id:"A",primary_branch_id:"branch-A",primary_memory_enabled:true};
  const item={id:"1",kind:"live",text:"旧条目",source:"manual",state:"current",scope:"user",updated_at:"2026-01-02",event_date:"",
    actions:["edit"],version:"one",category:"background_fact"};
  const second={...item,id:"2",text:"第二页"};
  let revision="one";
  const page=await setup(t,{config:{memory_settings:{engine_version:"v2"}},async handle(path,req){
    if(path==="/api/memory/v2/status")return asJson(status);
    if(path==="/api/chat/inspect")return {status:503,json:{}};
    if(!path.startsWith("/api/memory/v2/library"))return;
    const body=req.postDataJSON();
    if(path.endsWith("/change")){
      revision="two";second.version="two";second.text=body.text;
      return asJson({item:second,revision,message:"成功",related:[]});
    }
    if(path.endsWith("/detail"))return asJson({item:second,revision,history:[],evidence:[],related:[]});
    queries.push(body);
    if(body.q)await gate.promise;
    return asJson({...status,items:[body.cursor?second:item],total:2,counts:{current:2,all:2},revision,next_cursor:body.cursor?"":"opaque"});
  }});
  await show(page,"memory");
  await page.getByText("旧条目").waitFor();
  await page.getByLabel("搜索记忆").fill("搜索");
  await page.getByText("正在更新搜索结果…").waitFor();
  await t.waitFor(()=>assert.equal(queries.at(-1).q,"搜索"));
  assert.equal(await page.getByText("旧条目").count(),1);
  gate.resolve();
  await btn(page,"下一页").click();
  await page.getByText("第二页").waitFor();
  await page.locator(".ml-entry .ml-edit").click();
  await page.getByLabel("记忆内容",{exact:true}).fill("第二页已更改");
  await btn(page,"保存修改").click();
  await page.locator(".ml-entry").getByText("第二页已更改").waitFor();
  await page.getByRole("button",{name:/会话A.*试算/}).click();
  await page.getByLabel("试算提问").fill("想起什么？");
  await btn(page,"离线试算").click();
  await page.getByText(/试算服务暂时不可用/).waitFor();
  await btn(page,"返回列表").click();
  assert.equal(queries.at(-1).cursor,"opaque");
  assert.equal(await btn(page,"上一页").isEnabled(),true);
});

test("P1-19 the native details state survives navigation, and explicit launch shortcuts override last tab",async t=>{
  const page=await setup(t,{handle(path){
    if(path==="/api/capsules/A")return asJson({capsules:[]});
    if(path==="/api/memory/status/A")return asJson({can_manual_compress:false});
    if(path==="/api/global_impressions")return asJson({impressions:[]});
  }});
  await show(page,"memory");
  const advanced=page.locator(".legacy-memory details").first();
  await advanced.locator("summary").click();
  await selectSettingsTab(page,"sessions");
  await selectSettingsTab(page,"memory");
  assert.ok(await advanced.evaluate(el=>el.open));
  await btn(dialog(page),"完成").click();
  await dialog(page).waitFor({state:"hidden"});
  await btn(page,"音乐与点歌").click();
  await btn(page,"管理歌单").click();
  await page.getByRole("region",{name:"背景音乐",exact:true}).waitFor();
});

test("session links run the leave guard, cancellation keeps the editor and acceptance proceeds once",async t=>{
  let opened=0;
  const page=await setup(t,{sessions:[session("A","alice"),session("B","bob")],handle(path){
    if(path==="/api/sessions/B")opened++;
  }});
  await show(page,"quick");
  const field=page.getByTitle("实际发送内容",{exact:true}).first();
  await field.fill("未提交");
  const jump=()=>page.evaluate(()=>window.__TAVERN_OPEN_SESSION__("B","sample"));
  await jump();
  await btn(page.locator(".unsaved-changes"),"取消").click();
  assert.equal(opened,0);
  assert.equal(await field.inputValue(),"未提交");
  await jump();
  await btn(page,"放弃修改").click();
  await t.waitFor(()=>assert.equal(opened,1));
  await dialog(page).waitFor({state:"hidden"});
});

test("song lyrics remain guarded even after leaving the songbook, and can be kept for reopening",async t=>{
  const song={id:"one",title:"测试录音",character_id:"sample",aliases:[],kind:"song",full_audio:"mix.wav",
    vocal_audio:"stem.wav",vocal_revision:"v1",vocal_source:"manual",vocal_offset_ms:0,lrc_file:"lyrics.lrc",
    highlight_start_s:1,highlight_end_s:5,duration_s:60,vocal_duration_s:60,allow_spontaneous:true};
  const page=await setup(t,{handle(path){
    if(path==="/api/songs")return asJson({songs:[song]});
    if(path.endsWith("/separation_status"))return asJson({runtime_installed:true,lyrics_installed:true,queue:[],active_song_id:"",progress:0});
    if(path.endsWith("/lyrics"))return asJson({raw_text:"原文",lyrics:[]});
  }});
  await show(page,"songs");
  const edit=async()=>{
    await btn(page,"展开 测试录音").click();
    const row=page.locator('[data-song-id="one"]');
    await row.getByText("曲目信息与高级操作",{exact:true}).click();
    await btn(row,"编辑 / 选段").click();
    return row.getByLabel("歌词文本",{exact:true});
  };
  await (await edit()).fill("本地编辑");
  await selectSettingsTab(page,"sessions");
  await page.keyboard.press("Escape");
  await btn(page,"返回设置").click();
  assert.equal(await dialog(page).isVisible(),true);
  await btn(dialog(page),"完成").click();
  await btn(page,"保留草稿并继续").click();
  await dialog(page).waitFor({state:"hidden"});
  await show(page,"songs");
  assert.equal(await (await edit()).inputValue(),"本地编辑");
});

test("E-19 Preact boundary lets a failed panel recover in place",async t=>{
  const page=await setup(t);
  const code=await build({stdin:{resolveDir:import.meta.dirname,loader:"tsx",contents:[
    'import {render} from "preact";',
    'import {RecoveryBoundary} from "../src/components/settings/SettingsShared";',
    'let first=true;',
    'function Panel(){if(first){first=false;throw Error("fixture");}return <span>恢复成功</span>;}',
    'render(<RecoveryBoundary><Panel/></RecoveryBoundary>,document.body.appendChild(document.createElement("div")));',
  ].join("\n")},write:false,bundle:true,jsx:"automatic",jsxImportSource:"preact"});
  await page.addScriptTag({content:code.outputFiles[0].text});
  await btn(page,"重新打开").click();
  await page.getByText("恢复成功").waitFor();
});

test("a failed accent preview keeps the drawer's earlier confirmed font size",async t=>{
  const gate=defer(t);
  const patches=[];
  const page=await setup(t,{async handle(path,req,url,cfg){
    if(path!=="/api/config" || req.method()!=="PATCH")return;
    const patch=req.postDataJSON().theme_settings;
    patches.push(patch);
    if(patch.accent_color_id)return failed;
    await gate.promise;
    return asJson({...cfg,theme_settings:{...cfg.theme_settings,...patch}});
  }});
  await show(page);
  const size=dialog(page).getByRole("slider",{name:"正文字号"});
  await size.fill("21");
  await t.waitFor(()=>assert.equal(patches[0]?.font_size_px,21));
  await btn(dialog(page),"海棠红").click();
  gate.resolve();
  await dialog(page).getByText(/外观设置未能保存/).waitFor();
  assert.equal(patches[1].accent_color_id,"crimson");
  await t.waitFor(async()=>assert.equal(await btn(dialog(page),"鸢羽蓝").getAttribute("aria-pressed"),"true"));
  assert.equal(await size.inputValue(),"21");
});

test("E-16 a late visual save failure cannot roll a newer workspace back",async t=>{
  const gate=defer(t);
  let saves=0;
  const page=await setup(t,{async handle(path,req){
    if(path==="/api/config" && req.method()==="PATCH"){
      saves++;
      await gate.promise;
      return failed;
    }
  }});
  const code=await build({stdin:{resolveDir:import.meta.dirname,loader:"tsx",contents:[
    'import {render} from "preact";',
    'import {InterfaceTab} from "../src/components/settings/InterfaceTab";',
    'import {activeCharacterSignal,configSignal,characterGeneration} from "../src/state/appStore";',
    'const cfg={active_character_id:"sample",theme_settings:{},voice_settings:{}};',
    'activeCharacterSignal.value={id:"sample"}; configSignal.value=cfg;',
    'const root=document.body.appendChild(document.createElement("div"));root.id="appearance-test";',
    'render(<InterfaceTab page="interface" ready config={cfg} updateCfg={async()=>{}} flashStatus={()=>{}}/>,root);',
    'window.preview=()=>configSignal.peek().theme_settings.accent_color_id;',
    'window.replaceWorkspace=()=>{characterGeneration.value++;configSignal.value={...cfg,theme_settings:{accent_color_id:"sage"}};};',
  ].join("\n")},write:false,bundle:true,jsx:"automatic",jsxImportSource:"preact"});
  await page.addScriptTag({content:code.outputFiles[0].text});
  await btn(page.locator("#appearance-test"),"海棠红").evaluate(el=>el.click());
  await t.waitFor(()=>assert.equal(saves,1));
  assert.equal(await page.evaluate(()=>window.preview()),"crimson");
  await page.evaluate(()=>window.replaceWorkspace());
  gate.resolve();
  await page.waitForLoadState("networkidle");
  assert.equal(await page.evaluate(()=>window.preview()),"sage");
});

test("ContextCanvas coalesces drag motion into one transform without reading layout per pointer event",async t=>{
  const page=await setup(t);
  const code=await build({stdin:{resolveDir:import.meta.dirname,loader:"tsx",contents:[
    'import {render} from "preact";',
    'import {ContextCanvas} from "../src/components/context/ContextCanvas";',
    'const host=document.body.appendChild(document.createElement("div"));',
    'host.style.cssText="position:fixed;top:0;left:0;width:820px;z-index:999";',
    'const nodes=["in","out"].map(id=>({id,title:id,hint:"",result:""}));',
    'render(<ContextCanvas nodes={nodes} edges={[["in","out"]]} layoutKey="canvas" selected="" onSelect={()=>{}}/>,host);',
  ].join("\n")},write:false,bundle:true,jsx:"automatic",jsxImportSource:"preact"});
  await page.addScriptTag({content:code.outputFiles[0].text});
  const stage=page.locator(".cc-stage");
  await stage.waitFor();
  const result=await stage.evaluate(async el=>{
    await new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)));
    const layer=el.querySelector(".cc-pan");
    const world=el.querySelector(".cc-world");
    const before=layer.style.transform, diagram=world.innerHTML;
    const rect=el.getBoundingClientRect.bind(el);
    let reads=0;
    el.getBoundingClientRect=()=>{reads++;return rect();};
    el.setPointerCapture=()=>{};
    const send=(type,x)=>el.dispatchEvent(new PointerEvent(type,{bubbles:true,button:0,clientX:x,clientY:10,pointerId:7}));
    send("pointerdown",10);
    for(let i=11;i<=70;i++)send("pointermove",i);
    const deferred=before===layer.style.transform;
    await new Promise(resolve=>requestAnimationFrame(resolve));
    const moved=before!==layer.style.transform;
    send("pointerup",70);
    await Promise.resolve();
    return {reads,deferred,moved,stable:diagram===world.innerHTML};
  });
  assert.deepEqual(result,{reads:1,deferred:true,moved:true,stable:true});
});

