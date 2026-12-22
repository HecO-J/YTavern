import assert from "node:assert/strict";
import test from "node:test";
import {openApp} from "./support/browser.mjs";

const button=(page,name)=>page.getByRole("button",{name,exact:true});
const item={kind:"live",id:"tea",text:"喜欢茉莉茶",version:"v1",state:"current",status:"active",
  scope:"user",source:"manual",actions:["disable"],updated_at:"",event_date:"",event_year:null,
  favorite:false,locked:false,expires_at:"",trigger_at:""};
const conversation="main";
const userText="周末我们去看油菜花吧。";
async function fixture(t,{permission="local",primary=true,trial=false,hidden=false,long=false,galgame=false,phone=false}={}){
  const session={id:conversation,title:"山间散步",character_id:"sample",active_branch_id:"branch",
    is_primary_companion:+primary,is_test_session:+trial};
  const base={session_id:conversation,branch_id:"branch",active_swipe_index:0};
  const messages=[
    {...base,id:"m1",seq:1,role:"user",swipes:[{id:"s1",swipe_index:0,
      display_text:userText+(long?"原话".repeat(1200):""),raw_content:"私人附件",segments:[]}]},
    {...base,id:"m2",seq:2,role:"assistant",is_hidden:+hidden,swipes:[{id:"s2",swipe_index:0,
      display_text:"要不要带点茶水？",thought_text:"不应被带入的推理",raw_content:"私人附件",segments:[]}]},
  ];
  const status={library_version:1,character_id:"sample",primary_session_id:conversation,primary_branch_id:"branch",primary_memory_enabled:true};
  const config={active_character_id:"sample",memory_settings:{engine_version:"v2"},
    theme_settings:{chat_layout_mode:galgame?"galgame":"bubble"},voice_settings:{}};
  const reads=[],writes=[],details=[],failures=[];
  let result={recorded:true,items:[{id:item.id,kind:item.kind,text:item.text,changed:false}]};
  const page=await openApp(t,{viewport:phone?{width:360,height:700}:undefined,api(url,req){
    const path=url.pathname;
    if(path==="/api/remote/session")return {json:{remote:permission!=="local",permission,authenticated:true,device:null}};
    if(path==="/api/sessions")return {json:{sessions:[session]}};
    if(path==="/api/sessions/"+conversation)return {json:{session,active_branch_id:"branch",branches:[],messages}};
    if(path==="/api/config")return {json:config};
    if(path==="/api/chat/memory-trace"){
      reads.push(req.postDataJSON());
      if(result===403)return {status:403,json:{detail:"当前设备无法查看回复带入的记忆。"}};
      return result?{json:result}:{status:503,json:{detail:"临时无法核对"}};
    }
    if(!path.startsWith("/api/memory/v2/"))return;
    if(path.endsWith("/library/change")){
      writes.push(req.postDataJSON());
      return {json:{item,related:[],message:"已保存",revision:"r1",undo_id:""}};
    }
    if(path.endsWith("/library/detail")){
      details.push(req.postDataJSON());
      return {json:{item,history:[],related:[],evidence:[],revision:"r1"}};
    }
    return {json:{...status,items:[item],slots:[],counts:{all:1,current:1},total:1,next_cursor:"",revision:"r1"}};
  }});
  page.setDefaultTimeout(5000);
  page.on("pageerror",e=>failures.push(e.message));
  t.after(()=>assert.deepEqual(failures,[]));
  const menu=async(role="assistant")=>{
    await (galgame?button(page,"更多操作"):page.locator(".role-"+role+" .message-more")).click();
  };
  return {page,reads,writes,details,menu,setResult:value=>{result=value;}};
}

test("main reply opens a swipe-specific receipt and its current memory without writing",async t=>{
  const {page,reads,writes,details,menu}=await fixture(t,{phone:true});
  await menu();
  await button(page,"带入的记忆").click();
  const dialog=page.getByRole("dialog",{name:"带入的记忆"});
  await dialog.getByText(item.text,{exact:true}).waitFor();
  assert.deepEqual(reads,[{character_id:"sample",session_id:conversation,branch_id:"branch",message_id:"m2",swipe_id:"s2"}]);
  assert.ok(await dialog.evaluate(d=>d.scrollWidth<=d.clientWidth&&d.getBoundingClientRect().width<=innerWidth));
  await button(dialog,"查看当前记忆").click();
  await page.locator(".memory-library .ml-detail").getByText(item.text,{exact:true}).first().waitFor();
  assert.deepEqual(details[0],{kind:"live",id:"tea"});
  assert.deepEqual(writes,[]);
});

test("a returning remote device cannot keep a stale reply receipt after revocation",async t=>{
  const {page,menu,setResult}=await fixture(t,{permission:"full_control"});
  await menu();
  await button(page,"带入的记忆").click();
  const dialog=page.getByRole("dialog",{name:"带入的记忆"});
  await dialog.getByText(item.text,{exact:true}).waitFor();
  setResult(403);
  await page.evaluate(()=>window.dispatchEvent(new Event("focus")));
  await dialog.getByText("当前设备无法查看").waitFor();
  assert.equal(await dialog.getByText(item.text,{exact:true}).count(),0);
  assert.equal(await button(dialog,"查看当前记忆").count(),0);
});

test("remember a visible user message only after reviewing the draft",async t=>{
  const {page,reads,writes,menu}=await fixture(t);
  await menu("user");
  assert.equal(await button(page,"带入的记忆").count(),0);
  await button(page,"记住这件事").click();
  const editor=page.locator(".ml-editor textarea").first();
  assert.equal(await editor.inputValue(),userText);
  assert.deepEqual(writes,[]);
  await button(page,"保存记忆").click();
  await page.locator(".ml-editor").waitFor({state:"detached"});
  assert.equal(writes.length,1);
  const [write]=writes;
  assert.deepEqual([write.kind,write.action,write.version,write.message_id,write.swipe_id,write.text],
    ["live","create","r1","m1","s1",userText]);
  assert.ok(!JSON.stringify(write).includes("私人附件"));
  assert.deepEqual(reads,[]);
});

test("selected text stays scoped to the same visible message",async t=>{
  const {page,writes,menu}=await fixture(t);
  const excerpt="去看油菜花";
  await page.locator(".role-user .bubble-text").evaluate((el,text)=>{
    const walker=document.createTreeWalker(el,NodeFilter.SHOW_TEXT);
    while(walker.nextNode()){
      const node=walker.currentNode;
      const start=node.data.indexOf(text);
      if(start<0)continue;
      window.getSelection().setBaseAndExtent(node,start,node,start+text.length);
      break;
    }
  },excerpt);
  await menu("user");
  await button(page,"记住选中文段").click();
  assert.equal(await page.locator(".ml-editor textarea").first().inputValue(),excerpt);
  assert.deepEqual(writes,[]);
});

test("long messages require an explicit excerpt, edited quotes drop evidence",async t=>{
  const {page,writes,menu}=await fixture(t,{long:true});
  await menu("user");
  await button(page,"记住这件事").click();
  const next=button(page,"下一步");
  assert.ok(await next.isDisabled());
  await page.locator("#chat-memory-quote").evaluate(el=>{el.focus();el.setSelectionRange(0,5);});
  await next.click();
  const editor=page.locator(".ml-editor textarea").first();
  assert.equal(await editor.inputValue(),userText.slice(0,5));
  await editor.fill("改成去喝茶");
  await button(page,"保存记忆").click();
  await page.locator(".ml-editor").waitFor({state:"detached"});
  assert.deepEqual([writes[0].text,writes[0].message_id,writes[0].swipe_id],["改成去喝茶",undefined,undefined]);
});

test("missing, incomplete and changed records stay distinct in galgame mode",async t=>{
  const {page,menu,setResult}=await fixture(t,{galgame:true});
  const dialog=page.getByRole("dialog",{name:"带入的记忆"});
  for(const [result,word] of [
    [{recorded:false,items:[]},"当时没有记录"],
    [{recorded:true,items:[]},"没有带入完整的长期记忆条目"],
    [{recorded:true,incomplete:true,items:[]},"有记录已移除"],
    [{recorded:true,items:[{...item,changed:true}]},"内容后来发生了变化"],
    [null,"临时无法核对"],
  ]){
    setResult(result);
    await menu();
    await button(page,"带入的记忆").click();
    await dialog.getByText(word).waitFor();
    assert.ok(!(await dialog.innerText()).includes(item.text));
    if(!result){
      setResult({recorded:true,items:[]});
      await button(dialog,"重新读取").click();
      await dialog.getByText("没有带入完整的长期记忆条目").waitFor();
    }
    await page.keyboard.press("Escape");
    await dialog.waitFor({state:"detached"});
  }
});

test("no personal memory actions on private branches, trials, hidden replies or chat-only devices",async t=>{
  for(const options of [{primary:false},{trial:true},{hidden:true},{permission:"chat_only"}]){
    const {page,menu,reads,writes}=await fixture(t,options);
    await menu();
    await button(page,"复制文本").waitFor();
    for(const label of ["带入的记忆","记住这件事"])assert.equal(await button(page,label).count(),0);
    assert.deepEqual([...reads,...writes],[]);
  }
});
