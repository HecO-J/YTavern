import assert from "node:assert/strict";
import test from "node:test";
import {SongPlayer, SongIntroQueue, findActiveLrcLine} from "../src/services/songPlayer.ts";

const cue = {cue_id:"request", song_id:"sample", mode:"acapella", start_s:20,end_s:40,
  title:"片段",audio_url:"/sample",vocal_clip_key:"song:a:sample:vocal",turn_id:5,intro_seg_indices:[1,2]};
function setup(t) {
  const results=[], clocks=[], ramps=[];
  const audios=[];
  const shape={currentTime:0,paused:true,readyState:4,play:async function(){this.paused=false},pause(){this.paused=true},load(){},removeAttribute(){}};
  const before=globalThis.window;
  globalThis.window={Audio:class {constructor(){audios.push(this);Object.assign(this,shape)}},AudioContext:class {
    currentTime=2; state="running"; destination={};
    createGain(){return {gain:{cancelScheduledValues(){},setValueAtTime(){},linearRampToValueAtTime(...args){ramps.push(args)}},connect(){},disconnect(){}}}
    createMediaElementSource(){return {connect(){},disconnect(){}}}
    async close(){} async resume(){}
  }};
  const player=new SongPlayer({onClock:(c,s)=>clocks.push([c?.vocal_clip_key,s]),onEnd:(c,why,s)=>results.push([why,s]),onState(){},onError:e=>assert.fail(e)});
  t.after(()=>{player.dispose();globalThis.window=before});
  return {player,audios,results,clocks,ramps};
}

test("acapella streams the highlight, fades at its end and reports natural completion once",async t=>{
  const {player,audios,results,clocks,ramps}=setup(t);
  await player.playCue(cue);
  const [audio]=audios;
  assert.equal(audio.currentTime,20);
  assert.deepEqual(clocks.at(-1),["song:a:sample:vocal",20]);
  assert.deepEqual(ramps.at(-1),[0,22]);
  audio.currentTime=40; audio.ontimeupdate();
  assert.deepEqual(results,[["completed",20]]);
  assert.equal(audio.paused,true);
});

test("stop and barge-in report distinct outcomes and stale endings cannot complete the next cue",async t=>{
  const {player,audios,results}=setup(t);
  await player.playCue(cue); const stale=audios[0].onended;
  audios[0].currentTime=23; player.stop("stopped");
  await player.playCue(cue); stale(); audios[1].currentTime=24; player.stop("barge_in");
  assert.deepEqual(results,[["stopped",3],["barge_in",4]]);
});

test("LRC includes the next line before the intro and tracks the final timestamp",()=>{
  const lines=[{time_s:2,text:"一"},{time_s:4,text:"二"}];
  assert.deepEqual(findActiveLrcLine(lines,0),{current:"",next:"一"});
  assert.deepEqual(findActiveLrcLine(lines,2),{current:"一",next:"二"});
  assert.deepEqual(findActiveLrcLine(lines,42),{current:"二",next:""});
});

test("song waits for late synthesis and playback to drain, drops cancelled turns and ignores duplicate cues",()=>{
  let speaking=false;
  const played=[];
  const gate=new SongIntroQueue(()=>speaking,c=>played.push(c.cue_id));
  gate.begin(5); gate.settled(5,1); gate.offer(cue);
  gate.drain(); assert.deepEqual(played,[]);
  speaking=true; gate.settled(5,2); assert.deepEqual(played,[]);
  speaking=false; gate.drain(); gate.offer(cue); assert.deepEqual(played,["request"]);
  gate.begin(6); gate.clear(); gate.offer({...cue,turn_id:6}); gate.drain();
  assert.deepEqual(played,["request"]);
});

test("SongPlayer uses a 50ms clock tick interval for tighter lip-sync", async () => {
  const { SONG_CLOCK_TICK_MS } = await import("../src/services/songPlayer.ts");
  assert.equal(SONG_CLOCK_TICK_MS, 50);
});

test("pausing SongPlayer immediately notifies stage idle (null clip) and resumes cleanly", async t => {
  const {player, audios, clocks} = setup(t);
  await player.playCue(cue);
  assert.equal(clocks.at(-1)[0], "song:a:sample:vocal");
  player.togglePause();
  assert.equal(audios[0].paused, true);
  assert.equal(clocks.at(-1)[0], undefined);
  player.togglePause();
  await new Promise(r => setTimeout(r, 15));
  assert.equal(audios[0].paused, false);
  assert.equal(clocks.at(-1)[0], "song:a:sample:vocal");
});
