import assert from "node:assert/strict";
import test from "node:test";
import {runInNewContext} from "node:vm";
import {build} from "esbuild";
import {openApp, selectSettingsTab} from "./support/browser.mjs";

const song = {id:"track", character_id:"sample", title:"山路", aliases:[], kind:"song",
  full_audio:"mix.wav", vocal_audio:"voice.wav", vocal_source:"manual", vocal_offset_ms:100,
  lrc_file:"", plain_draft:true, duration_s:6, vocal_duration_s:6, highlight_start_s:1, highlight_end_s:2};
const status = {runtime_installed:true, lyrics_installed:true, active_song_id:"", queue:[], progress:0};
const button = (page,name)=>page.getByRole("button",{name,exact:true});

async function book(t, api, init) {
  const page=await openApp(t,{init,api(url,req){
    const p=url.pathname;
    if (p==="/api/songs") return api(p,req) ?? {json:{songs:[song]}};
    return api(p,req) ?? (p==="/api/songs/separation_status" ? {json:status} : undefined);
  }});
  await button(page,"设置").click();
  await selectSettingsTab(page,"songs");
  return page;
}

test("partial success retries only alignment and retains newer unsaved text",async t=>{
  const writes=[], delayed=Promise.withResolvers();
  t.after(()=>delayed.resolve());
  const page=await book(t,(p,req)=>{
    if (p.endsWith("/lyrics")) return {json:{raw_text:"原文",lyrics:[]}};
    if (p.endsWith("/lyrics/edit")) {
      writes.push(req.postDataJSON());
      return delayed.promise;
    }
    if (p.endsWith("/align")) {
      writes.push(req.postDataJSON());
      if (writes.length===2) return {json:{...status,align_queued:false,align_error:"任务被拒绝"}};
      if (writes.length===3) return {json:{error:"队列不可用"}};
      return {json:{...status,queue:["track"],align_queued:true}};
    }
  });
  await button(page,"展开 山路").click();
  await button(page,"编辑 / 选段").click();
  const input=page.getByLabel("歌词文本",{exact:true});
  await input.fill("送去对轴的版本");
  await page.getByLabel("改用原曲对轴").check();
  await button(page,"保存并字字对轴").click();
  await t.waitFor(()=>assert.equal(writes.length,1));
  await input.fill("之后的修改");
  delayed.resolve({json:{song,lyrics_saved:true,queued_align:false,align_queued:false,align_error:"组件未就绪"}});
  await page.getByText(/歌词已保存，对轴未排队。组件未就绪/).waitFor();
  for (const error of ["任务被拒绝","队列不可用"]) {
    await button(page,"重试对轴").click();
    await page.getByText("歌词已保存，对轴未排队。"+error).waitFor();
  }
  await button(page,"重试对轴").click();
  await button(page,"重试对轴").waitFor({state:"detached"});
  assert.equal(await input.inputValue(),"之后的修改");
  assert.equal(writes[0].text,"送去对轴的版本");
  assert.equal(writes[0].align,true);
  assert.deepEqual(writes.slice(1),Array(3).fill({audio_source:"full",prefer_cpu:false,pause_tts_for_gpu:true}));
});

test("direct save stays committed when the editor reload fails",async t=>{
  const writes=[];
  const page=await book(t,(p,req)=>{
    if (p.endsWith("/lyrics")) return writes.length ? {status:500,json:{detail:"读取失败"}} : {json:{raw_text:"原文",lyrics:[]}};
    if (p.endsWith("/lyrics/edit")) {
      writes.push(req.postDataJSON());
      return {json:{song,lyrics_saved:true}};
    }
  });
  await button(page,"展开 山路").click();
  await button(page,"编辑 / 选段").click();
  const input=page.getByLabel("歌词文本",{exact:true});
  await input.fill("新稿");
  await button(page,"直接保存歌词").click();
  await page.getByText("歌词已保存，刷新列表失败",{exact:true}).waitFor();
  assert.equal(await input.inputValue(),"新稿");
  assert.deepEqual(writes,[{text:"新稿",align:false}]);
});

test("replacing a vocal at the same path and saved zero clears its draft offset",async t=>{
  let track={...song,vocal_offset_ms:0,vocal_revision:"first"};
  const page=await book(t,p=>{
    if (p==="/api/songs") return {json:{songs:[track]}};
    if (p.endsWith("/vocal")) {
      track={...track,vocal_revision:"second"};
      return {json:track};
    }
  });
  await button(page,"展开 山路").click();
  await page.getByText("曲目信息与高级操作",{exact:true}).click();
  const slider=page.getByRole("slider",{name:/口型人声偏移/});
  await slider.press("End");
  assert.notEqual(await slider.inputValue(),"0");
  await button(page,"替换纯人声").click();
  await page.getByLabel("歌词或纯人声文件").setInputFiles({name:"voice.wav",mimeType:"audio/wav",buffer:Buffer.alloc(44)});
  await page.getByText("纯人声已导入",{exact:true}).waitFor();
  await t.waitFor(async()=>assert.equal(await slider.inputValue(),"0"));
});

test("deferred memory return rechecks session, message and active swipe after close",async()=>{
  const bundle=await build({stdin:{resolveDir:import.meta.dirname,contents:`
    export {rememberMemoryOrigin,memoryOrigin} from "../src/components/ChatMemoryDialog";
    export {activeSessionSignal,messagesSignal} from "../src/state/appStore";`},
    bundle:true,write:false,format:"iife",globalName:"memory",jsx:"automatic",jsxImportSource:"preact"});
  const frames=[], scroller={scrollTop:0};
  const memory=runInNewContext(bundle.outputFiles[0].text+"\nmemory",{
    CSS:{escape:id=>id},requestAnimationFrame:fn=>frames.push(fn),
    document:{querySelector:selector=>selector===".galgame-body"?scroller:null},
  });
  const session={id:"chat",active_branch_id:"main",library_state:"active"};
  const swipe={id:"a",swipe_index:0};
  const message={id:"msg",role:"assistant",session_id:session.id,branch_id:"main",updated_at:1,
    active_swipe_index:0,swipes:[swipe,{id:"b",swipe_index:1}]};
  for (const change of ["archived","deleted","hidden","switched","unchanged"]) {
    memory.activeSessionSignal.value=session;
    memory.messagesSignal.value=[message];
    scroller.scrollTop=120;
    memory.rememberMemoryOrigin({message,swipe},"sample");
    const origin=memory.memoryOrigin("sample");
    assert.ok(origin.available);
    origin.back(()=>{scroller.scrollTop=0;});
    if (change==="archived") memory.activeSessionSignal.value={...session,library_state:"archived"};
    if (change==="deleted") memory.messagesSignal.value=[];
    if (change==="hidden") memory.messagesSignal.value=[{...message,is_hidden:true}];
    if (change==="switched") memory.messagesSignal.value=[{...message,active_swipe_index:1}];
    while (frames.length) frames.shift()();
    assert.equal(scroller.scrollTop,change==="unchanged"?120:0,change);
  }
});

for (const tool of ["lyrics","separation"]) {
  test(tool+" install status distinguishes offline, server failure and local restriction",async t=>{
    let code=500;
    const page=await book(t,p=>{
      if (p.endsWith("/separation_status")) return {json:{...status,runtime_installed:tool==="lyrics",lyrics_installed:false}};
      if (p.endsWith("/"+tool+"/install")) return {status:code,json:{detail:"error"}};
    },()=>{
      const fetch=window.fetch;
      window.fetch=(url,...args)=>window.offline && String(url).includes("/install")
        ? Promise.reject(new TypeError("offline")) : fetch(url,...args);
    });
    const retry=button(page,"重新读取提取状态");
    await retry.waitFor();
    await page.evaluate(()=>{window.offline=true;});
    await retry.click();
    await retry.waitFor();
    await page.evaluate(()=>{window.offline=false;});
    code=403;
    await retry.click();
    await page.getByText("离线处理组件",{exact:true}).click();
    await page.getByText(/请在本机酒馆窗口安装/).first().waitFor();
    assert.equal(await retry.count(),0);
  });
}

test("offset loop follows the draft, compares and resets without writing song metadata",async t=>{
  const writes=[];
  const wav=Buffer.alloc(44+6*8000,128);
  wav.write("RIFF");wav.writeUInt32LE(wav.length-8,4);wav.write("WAVEfmt ",8);
  wav.writeUInt32LE(16,16);wav.writeUInt16LE(1,20);wav.writeUInt16LE(1,22);
  wav.writeUInt32LE(8000,24);wav.writeUInt32LE(8000,28);wav.writeUInt16LE(1,32);
  wav.writeUInt16LE(8,34);wav.write("data",36);wav.writeUInt32LE(wav.length-44,40);
  const page=await book(t,(p,req)=>{
    if (req.method()==="PATCH") writes.push(p);
    if (p.endsWith("/audio/full")) return {contentType:"audio/wav",body:wav};
    if (p.endsWith("/vocal-mouth")) return {json:{levels:Array.from({length:60},(_,i)=>i>=27?255:0),fps:10,offset_ms:100}};
  },()=>{
    const NativeAudio=window.Audio;
    window.Audio=function(...args) {
      const audio=new NativeAudio(...args);
      audio.addEventListener("seeking",()=>{window.seeks=(window.seeks||0)+1;});
      return audio;
    };
  });
  await button(page,"展开 山路").click();
  await page.getByText("曲目信息与高级操作",{exact:true}).click();
  const slider=page.getByRole("slider",{name:/口型人声偏移/});
  await slider.press("End");
  await button(page,"循环试听选段").click();
  const meter=page.getByRole("meter");
  await page.waitForFunction(()=>window.seeks>=2);
  await t.waitFor(async()=>assert.equal(await meter.evaluate(el=>el.value),1));
  await button(page,"对比原值").click();
  await t.waitFor(async()=>assert.equal(await meter.evaluate(el=>el.value),0));
  await button(page,"恢复已保存偏移").click();
  assert.equal(await slider.inputValue(),"100");
  await button(page,"停止循环").click();
  await meter.waitFor({state:"detached"});
  assert.deepEqual(writes,[]);
});
