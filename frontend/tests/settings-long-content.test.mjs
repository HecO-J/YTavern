import assert from "node:assert/strict";
import test from "node:test";
import {openApp, selectSettingsTab} from "./support/browser.mjs";

// Imported cards, personas, prompts and conversation branches can have long
// unbroken identifiers as well as multi-paragraph Chinese text.
const token="ImportedPresetName_".repeat(5);
const words=("这条记忆保留完整文本。"+token+"。").repeat(4);
const session = {
  id: "sample-chat", character_id: "sample", active_branch_id: "main",
  title: token, preset_id: "test", persona_id: "default_user", message_count: 10, branch_count: 2,
};
const branches = [
  {id: "main", name: token, message_count: 2},
  {id: "child", name: token, parent_branch_id: "main", message_count: 2, fork_message_seq: 2},
];
const pack = {id: "sample", display_name: token, app_title: "测试酒馆", card_png_export_available: true};
const persona = {id: "default_user", name: token, description: words};
const preset = {
  id: "test", name: token, source: "user", prompt_count: 2, temperature: .7, top_p: .8, max_tokens: 2048,
  cache_lint_warnings: ["槽位顺序 " + token],
  prompts: [{identifier: token, content: words, name: token}, {identifier: "foo", content: words, name: "Foo"}],
  prompt_order: [{order: [{identifier: token, enabled: true}, {identifier: "foo", enabled: true}]}],
};
const memory = {id: "memo", summary_text: words, keywords_json: JSON.stringify([token]), start_seq: 1, end_seq: 5, is_pinned: true};
const handlers = {
  "/api/characters/active": pack,
  "/api/characters": {characters: [pack]},
  "/api/config": {
    active_character_id: "sample", active_preset_id: "test", voice_settings: {},
    theme_settings: {bg_mode: "plain", avatar_adapter_id: "portrait_2d"},
    memory_settings: {engine_version:"legacy",enable_global_impressions: true, summarizer_prompt: words, min_keep_turns: 3, max_keep_turns: 10},
  },
  "/api/character": {data: {name: token, description: words, personality: words, scenario: words,
    first_mes: words, alternate_greetings: [words, words], mes_example: words}},
  "/api/sessions": {sessions: [session, {...session, id: "secondary"}]},
  "/api/sessions/sample-chat": {session, messages: [], branches, active_branch_id: "main"},
  "/api/sessions/sample-chat/branches": {branches},
  "/api/presets": {presets: [preset]},
  "/api/presets/test": preset,
  "/api/personas": {personas: [persona]},
  "/api/world_info": {name: token, version: 1, entries: [
    {uid: 1, comment: token, keys: [token], content: words, enabled: true},
    {uid: 2, constant: true, comment: token, content: words},
  ]},
  "/api/capsules/sample-chat": {capsules: [memory]},
  "/api/global_impressions": {impressions: [memory]},
  "/api/memory/status/sample-chat": {uncompressed_turns: 3, max_keep_turns: 10, total_capsules: 1, visible_messages: 6, pinned_capsules: 1},
  "/api/logs/sources": {sources: [{id: "backend", name: token}], services: {backend: "ready", voice: "ready", stage: {status: "ready", fps: 60}}},
  "/api/logs/entries": {entries: [{timestamp: new Date().toISOString(), source: "backend", level: "ERROR", message: "Traceback: " + token + "\n" + words}]},
};

test("long imported names and record actions fit every settings page at desktop and mini-window widths",async t=>{
  const page=await openApp(t,{desktop:true,viewport:{width:380,height:540},api(url){

    if(handlers[url.pathname]) return {json:handlers[url.pathname]};
  }});
  await page.getByRole("button",{name:"设置",exact:true}).click();
  await page.locator("dialog[open]").waitFor();
  const pages={card:"保存角色档案",preset:"合并相邻指令",persona:"关于你的背景介绍",world_info:"关键词触发",sessions:"预览",memory:"设为全局",diagnostics:"复制"};
  for(const width of [260,380,1024]){
    await page.setViewportSize({width,height:620});
    for(const [tab,marker] of Object.entries(pages)){
      await selectSettingsTab(page, tab);
      const panel=page.getByRole("tabpanel");
      await panel.getByText(marker,{exact:true}).first().waitFor();
      const layout=await panel.evaluate(root=>{
        const parent=root.getBoundingClientRect();
        const controls=[...root.querySelectorAll("button,input,select,textarea,a")].filter(el=>el.offsetWidth);
        const out=controls.filter(el=>{
          const bounds=el.getBoundingClientRect();
          return bounds.left<parent.left-1 || bounds.right>parent.right+1;
        }).map(el=>el.textContent.trim() || el.tagName);
        const narrowRecords=[...root.querySelectorAll(".settings-record-copy")].filter(el=>{
          const usable=el.parentElement.clientWidth;
          return el.clientWidth+1 < Math.min(usable*.85,150);
        }).map(el=>el.textContent.slice(0,32));
        const overflowingRows=[...root.querySelectorAll(".settings-record-row,.preset-slot-tools,.diagnostic-entries")].filter(el=>{
          return el.scrollWidth > el.clientWidth+1;
        }).map(el=>el.className);
        return {width:root.clientWidth,scroll:root.scrollWidth,out,narrowRecords,overflowingRows};
      });
      assert.ok(layout.scroll<=layout.width+1,tab+" at "+width+"px: "+JSON.stringify(layout));
      assert.deepEqual(layout.out,[],tab+" controls at "+width+"px");
      assert.deepEqual(layout.narrowRecords,[],tab+" record columns at "+width+"px");
      assert.deepEqual(layout.overflowingRows,[],tab+" rows at "+width+"px");
    }
  }
});
