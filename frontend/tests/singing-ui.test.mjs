import assert from "node:assert/strict";
import test from "node:test";
import {openApp} from "./support/browser.mjs";

function pcm(seconds) {
  const samples = seconds*8000;
  const b = Buffer.alloc(44+samples*2);
  b.write("RIFF"); b.writeUInt32LE(b.length-8,4); b.write("WAVEfmt ",8);
  b.writeUInt32LE(16,16); b.writeUInt16LE(1,20); b.writeUInt16LE(1,22);
  b.writeUInt32LE(8000,24); b.writeUInt32LE(16000,28); b.writeUInt16LE(2,32);
  b.writeUInt16LE(16,34); b.write("data",36); b.writeUInt32LE(samples*2,40);
  return b;
}

test("mini-window requests a character song, shows its lyrics, stops quietly and waits for a late intro", async t=>{
  const session = {id:"chat",active_branch_id:"main",character_id:"sample",title:"对话"};
  const song = {id:"one",character_id:"sample",title:"测试歌曲",aliases:[],kind:"song",
    full_audio:"sample.wav",vocal_audio:"vocals.wav",duration_s:8,highlight_start_s:1,highlight_end_s:4,
    allow_spontaneous:true,lrc_file:"song.lrc",vocal_status:"ready"};
  const events=[];
  let lastCue;
  const page=await openApp(t,{desktop:true,viewport:{width:380,height:540},init:() => {
    // Let the real intro audio clock advance even when the QA host has no output device.
    const BrowserAudioContext = window.AudioContext;
    window.AudioContext = class extends BrowserAudioContext {
      constructor(options) { super({...options, sinkId:{type:"none"}}); }
    };
    window.pywebview={api:{get_window_state:async()=>({mode:"mini",always_on_top:false})}};
    window.EventSource=class {constructor(){
      window.emitSongEvent=data=>this.onmessage?.({data:JSON.stringify(data)});
      window.disconnectSongEvents=()=>this.onerror?.({});
    }close(){}};
    const start = AudioBufferSourceNode.prototype.start;
    AudioBufferSourceNode.prototype.start = function(...args) {
      this.addEventListener("ended",()=>window.introEnded=true,{once:true});
      return start.apply(this,args);
    };
  }, api(url,req){
    const p=url.pathname;
    if(p==="/api/sessions")return {json:{sessions:[session]}};
    if(p==="/api/sessions/chat")return {json:{session,messages:[],branches:[],active_branch_id:"main"}};
    if(p==="/api/audio/intro.wav")return {body:pcm(1),contentType:"audio/wav"};
    if(!p.startsWith("/api/songs")) return;
    assert.equal(url.searchParams.get("character_id"),"sample");
    if(p==="/api/songs")return {json:{songs:[song]}};
    if(p.endsWith("/cue")){
      const body=req.postDataJSON();
      lastCue={...body,song_id:"one",cue_id:"manual",turn_id:9,intro_seg_indices:[],
        start_s:0,end_s:8,has_lrc:true,title:song.title,vocal_clip_key:"song:sample:one:vocal",
        audio_url:"/api/songs/one/audio/full?character_id=sample"};
      return {json:lastCue};
    }
    if (p.endsWith("/audio/full")) return {body:pcm(8),contentType:"audio/wav"};
    if (p.endsWith("/lyrics")) return {json:{lyrics:[{time_s:.1,text:"第一行"},{time_s:4,text:"第二行"}]}};
    if (p.endsWith("/event")) {events.push(req.postDataJSON()); return {json:{ok:true,outro:false}};}
    if (p.endsWith("/separation_status"))return {json:{runtime_installed:true,active_song_id:"",queue:[],progress:0,error:""}};
  }});
  await page.getByRole("button",{name:"音乐与点歌",exact:true}).click();
  await page.getByRole("button",{name:"点歌",exact:true}).click();
  await page.getByRole("button",{name:"开始演唱",exact:true}).click();
  const bar=page.getByRole("region",{name:"正在演唱"});
  await bar.getByText("第一行").waitFor();
  const bounds=await bar.boundingBox();
  assert.ok(bounds.x>=0 && bounds.x+bounds.width<=380 && bounds.y+bounds.height<=540);
  const stopped=page.waitForResponse(r=>r.url().includes("/api/songs/event"));
  await bar.getByRole("button",{name:"停止演唱"}).click();
  await bar.waitFor({state:"hidden"});
  await stopped;
  assert.deepEqual(events.map(e=>e.outcome),["stopped"]);

  await page.waitForFunction(()=>typeof window.emitSongEvent==="function");
  await page.evaluate(cue=>{
    window.emitSongEvent({type:"turn_started",turn_id:11,message_id:"ai"});
    window.emitSongEvent({...cue,turn_id:11,type:"song_cue",cue_id:"auto",intro_seg_indices:[2]});
    window.emitSongEvent({type:"turn_completed",turn_id:11});
  },lastCue);
  assert.equal(await bar.count(),0);
  await page.evaluate(()=>emitSongEvent({type:"tts_error",turn_id:11,seg_idx:2}));
  await bar.getByText("第一行").waitFor();
  await page.evaluate(()=>emitSongEvent({type:"turn_aborted"}));
  await bar.waitFor({state:"hidden"});

  await page.evaluate(cue=>{
    window.emitSongEvent({type:"turn_started",turn_id:12,message_id:"ai2"});
    window.emitSongEvent({...cue,turn_id:12,type:"song_cue",cue_id:"with-intro",intro_seg_indices:[1]});
    window.emitSongEvent({type:"segment_stream_end",turn_id:12,seg_idx:1,message_id:"ai2",audio_url:"/api/audio/intro.wav"});
    window.emitSongEvent({type:"turn_completed",turn_id:12});
  },lastCue);
  await bar.waitFor();
  assert.equal(await page.evaluate(()=>window.introEnded),true,"play the committed intro WAV before singing if its chunks did not arrive");
  await bar.getByRole("button",{name:"停止演唱"}).click();

  await page.evaluate(cue=>{
    window.emitSongEvent({type:"turn_started",turn_id:13,message_id:"ai3"});
    window.emitSongEvent({...cue,turn_id:13,type:"song_cue",cue_id:"lost",intro_seg_indices:[1]});
    window.disconnectSongEvents();
    window.emitSongEvent({type:"tts_error",turn_id:13,seg_idx:1});
  },lastCue);
  assert.equal(await bar.count(),0,"a late terminal packet cannot restart a cue cancelled by disconnection");

  await page.evaluate(cue=>{
    window.emitSongEvent({type:"turn_started",turn_id:14,message_id:"ai4"});
    window.emitSongEvent({...cue,turn_id:14,type:"song_cue",cue_id:"cancel-intro",intro_seg_indices:[2]});
    window.emitSongEvent({type:"turn_completed",turn_id:14});
  },lastCue);
  await page.getByRole("region",{name:"等待报幕"}).getByRole("button",{name:"取消演唱"}).click();
  await page.evaluate(()=>emitSongEvent({type:"tts_error",turn_id:14,seg_idx:2}));
  assert.equal(await bar.count(),0,"a user can cancel while waiting for synthesis");

  await page.getByRole("button",{name:"音乐与点歌",exact:true}).click();
  await page.getByRole("button",{name:"管理曲库",exact:true}).click();
  const manager=page.getByRole("region",{name:"演唱曲库"});
  await manager.getByRole("button",{name:/展开 测试歌曲/}).click();
  await manager.getByText("曲目信息与高级操作").click();
  await manager.getByLabel("曲名",{exact:true}).waitFor();
  assert.equal(await manager.getByLabel("曲名",{exact:true}).inputValue(),"测试歌曲");
});

test("installing enables extraction and a shorter vocal track updates the editable and auditionable range", async t=>{
  let installed=false, extracting=false, generated=false, patch;
  const song={id:"one",character_id:"sample",title:"新曲",aliases:[],kind:"song",full_audio:"one.wav",
    vocal_audio:"",duration_s:15,highlight_start_s:0,highlight_end_s:15,allow_spontaneous:true,lrc_file:"",vocal_status:"none"};
  const page=await openApp(t,{api(url,req){
    const path=url.pathname;
    if(path==="/api/songs")return {json:{songs:[generated ? {...song,vocal_audio:"vocal.wav",vocal_duration_s:10,
      highlight_start_s:1,highlight_end_s:9,vocal_status:"ready"}:song]}};
    if(path==="/api/songs/separation/install"){
      if(req.method()==="POST") installed=true;
      return {json:{state:installed?"ready":"idle"}};
    }
    if(path==="/api/songs/separation_status")return {json:{runtime_installed:installed,runtime_device:"cpu",
      active_song_id:extracting?"one":"",queue:[],progress:extracting?45:0,error:""}};
    if(path.endsWith("/separate_vocals")){extracting=true;return {json:{ok:true}};}
    if(path==="/api/songs/one" && req.method()==="PATCH"){patch=req.postDataJSON();return {json:{...song,...patch}};}
  }});
  await page.getByRole("button",{name:"音乐与点歌",exact:true}).click();
  await page.getByRole("button",{name:"点歌",exact:true}).click();
  await page.getByRole("button",{name:"管理曲库"}).click();
  const manager=page.getByRole("region",{name:"演唱曲库"});
  await manager.getByText("离线处理组件",{exact:true}).click();
  await manager.getByRole("button",{name:"安装人声提取工具"}).click();
  await manager.getByRole("button",{name:/展开 新曲/}).click();
  await manager.getByRole("button",{name:"提取纯人声",exact:true}).click();
  await manager.getByRole("progressbar").waitFor();
  generated=true;
  extracting=false;
  await manager.getByText("曲目信息与高级操作").click();
  const end=manager.getByLabel("清唱终点（秒）");
  await page.waitForFunction(()=>document.querySelector('input[type=number][max="10"]')?.value==="9");
  await manager.getByLabel("别名（用逗号分隔）").fill("新别名");
  const saved=page.waitForResponse(r=>r.request().method()==="PATCH");
  await manager.getByRole("button",{name:"保存曲目"}).click();
  await saved;
  assert.deepEqual(patch.aliases,["新别名"]);
  assert.equal(Object.hasOwn(patch,"highlight_end_s"),false);
  await end.fill("11");
  assert.equal(await manager.getByRole("button",{name:"试听片段"}).isDisabled(),true);
});
