import assert from "node:assert/strict";
import test from "node:test";
import { build } from "esbuild";
import { decodeSessionEvent, eventErrorContext } from "../src/state/sessionEventDecoder.ts";

const turn = {turn_id:12, branch_id:"main", message_id:"reply", swipe_id:"swipe"};
const segment = {...turn, seg_idx:2, audio_url:"/api/audio/2.wav", display_text:"私密台词"};

test("decoder checks discriminants, nested snapshots, audio inputs and terminal fields", () => {
  for (const value of [null, [], {}, {type:"constructor"}, {type:"__proto__"},
    {type:"turn_started",...turn, turn_id:"12"}, {type:"connected",reply:{...turn,tts_expected:"yes"}},
    {type:"speech_plan",...turn,segments:[1,-1]}, {type:"content_delta",...turn,delta:{}},
    {type:"segment_ready",...segment,audio_url:"https://example.invalid/a"},
    {type:"segment_stream_end",...segment,chunk_count:0.2},
    {type:"segment_stream_chunk",...segment,seq:1,sample_rate:0,pcm_b64:"AAAA"},
    {type:"turn_completed",...turn,usage:{cached_tokens:Infinity}},
    {type:"avatar_state", data:{turn_id:12}}, {type:"song_cue",intro_seg_indices:[]}]) {
    assert.equal(decodeSessionEvent(value),null);
  }
  for (const value of [{type:"turn_aborted",epoch:3}, {type:"connected",reply:null},
    {type:"stream_resync",reply:{...turn,display_text:"续写"}},
    {type:"turn_error",...turn,retry_swipe_id:null}, {type:"segment_ready",...segment,synthesis_ms:null}]) {
    assert.deepEqual(decodeSessionEvent(value),value);
  }
  const error = Object.assign(new Error("private"), {name:"secret"});
  assert.deepEqual(JSON.parse(JSON.stringify(eventErrorContext({type:"private",turn_id:"42"},error))),
    {type:"unknown",error:"Error"});
});

let instance = 0;
async function subscribe(t) {
  const calls = [], logs = [];
  let source;
  const prior = {window:globalThis.window, EventSource:globalThis.EventSource, fetch:globalThis.fetch};
  t.after(() => Object.assign(globalThis,prior));
  globalThis.window = {setTimeout,clearTimeout};
  globalThis.EventSource = class {
    constructor() { source = this; }
    close() {}
  };
  globalThis.fetch = async (_, init) => { logs.push(JSON.parse(init.body)); return {}; };
  const out = await build({stdin:{resolveDir:import.meta.dirname,contents:`
    export {subscribeSessionEvents} from "../src/state/sseClient";
    export * as store from "../src/state/appStore";`},
    platform:"browser", bundle:true, format:"esm", write:false, jsx:"automatic", jsxImportSource:"preact"});
  const {subscribeSessionEvents, store} = await import("data:text/javascript;base64,"+
    Buffer.from(out.outputFiles[0].contents).toString("base64")+"#"+(++instance));
  store.activeCharacterSignal.value = {id:"sample"};
  store.activeSessionSignal.value = {id:"chat",active_branch_id:"main"};
  store.messagesSignal.value = [{id:"reply",swipes:[{id:"swipe",segments:[]}]}];
  const player = {abortAll(){}, abortTurn(){}, enqueue(...args){calls.push(["ready", ...args]);},
    finishStreamSegment(...args){calls.push(["end", ...args]);}};
  t.after(subscribeSessionEvents("chat",{audioPlayer:player,
    onRefreshSession:()=>calls.push(["refresh"]), onSyncSessions:()=>calls.push(["sync"])}));
  const emit = packet => source.onmessage({data:typeof packet === "string" ? packet : JSON.stringify(packet)});
  return {emit,store,player,calls,logs};
}

test("stream reconciliation and whole-clip replay share one target and keep chunk count", async t => {
  const {emit,calls,store} = await subscribe(t);
  emit({...segment,type:"segment_stream_end",chunk_count:7});
  emit({...segment,type:"segment_ready"});
  assert.deepEqual(calls.map(c => c[0]),["end","ready"]);
  assert.equal(calls[0][3],7);
  assert.deepEqual(calls[0][1],calls[1][1]);
  assert.equal(store.messagesSignal.value[0].swipes[0].segments.length,1);
});

test("malformed JSON and consumer exceptions stay separate and logs contain only safe identifiers", async t => {
  const {emit,store,player,logs} = await subscribe(t);
  emit("{private");
  emit({...turn,type:"turn_started"});
  player.enqueue = () => { throw new TypeError("private credential"); };
  emit({...segment,type:"segment_ready"});
  emit({...turn,type:"content_delta",delta:"继续"});
  assert.equal(store.streamingContentSignal.value,"继续");
  assert.deepEqual(logs.map(l => JSON.parse(l.detail)),[
    {type:"unknown",error:"SyntaxError"}, {type:"segment_ready",error:"TypeError",turn_id:12,seg_idx:2},
  ]);
  assert.doesNotMatch(JSON.stringify(logs),/private|credential|私密台词|swipe|reply/);
});

for (const type of ["turn_completed","turn_aborted","turn_error"]) {
  test(type+" handler failure still closes the matching turn and refreshes", async t => {
    const {emit,store,player,calls,logs} = await subscribe(t);
    emit({...turn,type:"turn_started"});
    player.finishLiveTurn = player.abortTurn = () => { throw new RangeError("secret"); };
    emit({...turn,type,last_voice_seg_idx:2});
    assert.equal(store.isBusySignal.value,false);
    assert.equal(store.streamingTurnIdSignal.value,null);
    assert.ok(calls.some(c => c[0] === "sync"));
    assert.equal(JSON.parse(logs[0].detail).type,type);
    emit({...turn,type:"turn_started",turn_id:13});
    assert.equal(store.streamingTurnIdSignal.value,13);
  });
}

test("rejected terminal bodies release only a matching turn without applying their data", async t => {
  const {emit,store,calls} = await subscribe(t);
  for (const [i,type] of ["turn_completed","turn_skipped","turn_error","error","message_truncated","turn_aborted"].entries()) {
    const target = {...turn,turn_id:12+i,epoch:4};
    emit({...target,type:"turn_started"});
    const bad = {...target,type,usage:{cached_tokens:"bad"},keep_generated:42,display_text:"untrusted"};
    for (const invalid of [{epoch:3},{epoch:"4"},{turn_id:99},{branch_id:"other"}]) {
      emit({...bad,...invalid});
      assert.equal(store.streamingTurnIdSignal.value,target.turn_id);
    }
    calls.length = 0;
    emit(bad);
    assert.equal(store.isBusySignal.value,false);
    assert.equal(store.streamingTurnIdSignal.value,null);
    assert.equal(store.messagesSignal.value[0].swipes[0].display_text,undefined);
    assert.deepEqual(calls,[["refresh"],["sync"]]);
  }
});

test("epoch 3 cannot abort or play audio over epoch 4, including after snapshot recovery", async t => {
  const {emit,store,calls,player} = await subscribe(t);
  player.enqueueStreamChunk = () => calls.push(["chunk"]);
  player.abortAll = () => calls.push(["abort"]);
  emit({type:"connected",reply:{...turn,epoch:4}});
  calls.length = 0;
  emit({type:"turn_aborted",epoch:3});
  emit({...turn,type:"turn_aborted",epoch:3});
  emit({...segment,type:"segment_ready",epoch:3});
  emit({...segment,type:"segment_stream_chunk",epoch:3,seq:0,sample_rate:16000,pcm_b64:"AAAA"});
  emit({...turn,type:"content_delta",epoch:3,delta:"old"});
  assert.deepEqual(calls,[]);
  assert.equal(store.messagesSignal.value[0].swipes[0].segments.length,0);
  assert.equal(store.streamingContentSignal.value,"");
  assert.equal(store.isBusySignal.value,true);
  emit({...segment,type:"segment_ready",epoch:4});
  assert.equal(calls[0][0],"ready");
  emit({...turn,type:"turn_aborted",epoch:5});
  assert.equal(store.isBusySignal.value,false);
  emit({...turn,type:"turn_started",turn_id:13,epoch:4});
  assert.equal(store.isBusySignal.value,false);
});

test("usage packets merge real counters by swipe and survive a plain same-session history refresh", async t => {
  const {emit,store,logs} = await subscribe(t);
  const start = {...turn,epoch:3};
  const usage = {...start,type:"usage",usage:{cache_write_tokens:75}};
  assert.deepEqual(decodeSessionEvent(usage),usage);
  for (const metric of ["cache_write_tokens","reasoning_tokens"]) {
    for (const value of [-1,"0",Infinity,0.5]) {
      assert.equal(decodeSessionEvent({...usage,usage:{[metric]:value}}),null);
      assert.equal(decodeSessionEvent({...usage,type:"turn_completed",usage:{[metric]:value}}),null);
    }
  }
  emit({...start,type:"turn_started"});
  for (const change of [{epoch:2},{turn_id:11},{turn_id:13},{message_id:"stale"},{swipe_id:"other"},
      {session_id:"sample-other"},{branch_id:"other"}]) emit({...usage,...change});
  assert.equal(store.usageReceipts.peek().size,0);
  emit(usage);
  emit({...start,type:"usage",reasoning_tokens:0});
  assert.deepEqual(store.usageReceipts.peek().get(turn.swipe_id),{cache_write_tokens:75,reasoning_tokens:0});
  emit({...start,type:"turn_completed",display_text:"回答",usage:{reasoning_tokens:48,completion_tokens:125}});
  const swipe = store.messagesSignal.peek()[0].swipes[0];
  assert.equal(swipe.cache_write_tokens,75);
  assert.equal(swipe.reasoning_tokens,48);
  assert.equal(swipe.completion_tokens,125);
  const session = {...store.activeSessionSignal.peek(),character_id:"sample"};
  const row = {id:turn.message_id,session_id:session.id,branch_id:"main",swipes:[{id:turn.swipe_id,segments:[]}]};
  store.applySessionDetailToStore({session,branches:[],messages:[row]});
  assert.deepEqual(store.usageReceipts.peek().get(turn.swipe_id),{cache_write_tokens:75,reasoning_tokens:48});
  emit({...usage,usage:{cache_write_tokens:999}});
  assert.equal(store.usageReceipts.peek().get(turn.swipe_id).cache_write_tokens,75);
  assert.deepEqual(logs,[]);
  for (let i=0;i<70;i++) store.rememberUsage("s"+i,{reasoning_tokens:i});
  assert.equal(store.usageReceipts.peek().size,64);
  assert.equal(store.usageReceipts.peek().has(turn.swipe_id),false);
  assert.deepEqual(store.usageReceipts.peek().get("s69"),{reasoning_tokens:69});
  store.forgetUsage([{swipes:[{id:"s69"}]}]);
  assert.equal(store.usageReceipts.peek().has("s69"),false);
  store.applySessionDetailToStore({session:{...session,id:"another"},branches:[],messages:[]});
  assert.equal(store.usageReceipts.peek().size,0);
});

test("completion without text can supply a receipt without inventing missing counters", async t => {
  const {emit,store} = await subscribe(t);
  emit({...turn,type:"turn_started"});
  emit({...turn,type:"turn_completed",usage:{cache_write_tokens:0}});
  assert.deepEqual(store.usageReceipts.peek().get(turn.swipe_id),{cache_write_tokens:0});
  const flat = {...turn,turn_id:13,swipe_id:"second",type:"turn_completed",reasoning_tokens:19};
  assert.equal(decodeSessionEvent({...flat,reasoning_tokens:"19"}),null);
  emit(flat);
  assert.deepEqual(store.usageReceipts.peek().get("second"),{reasoning_tokens:19});
  store.resetPendingTurn();
  assert.equal(store.usageReceipts.peek().size,0);
});
