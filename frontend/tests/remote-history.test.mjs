import assert from "node:assert/strict";
import test from "node:test";
import {openApp, selectSettingsTab} from "./support/browser.mjs";

async function history(t, permission, layout = "bubble") {
  const session = {id:"chat", character_id:"sample", active_branch_id:"main", title:"一天"};
  const branches = [{id:"main",name:"春天"}, {id:"other",name:"夏天",is_checkpoint:true}];
  const messages = ["第一句", "", "第三句"].map((display_text,i) => ({
    session_id:session.id, branch_id:session.active_branch_id, id:"m"+i, seq:i+1, role:i ? "assistant" : "user", active_swipe_index:0,
    swipes:[{id:"s"+i, swipe_index:0, display_text,
      segments:i === 2 ? [{seg_idx:1,revision:1,duration_ms:1000}] : []},
      ...(i === 2 ? [{id:"other",swipe_index:1,display_text:"另一个版本",segments:[]}] : [])],
  }));
  return openApp(t,{api({pathname:p}) {
    if (p === "/api/remote/session") return {json:{remote:permission !== "local",authenticated:true,permission}};
    if (p === "/api/config") return {json:{theme_settings:{chat_layout_mode:layout,avatar_adapter_id:"portrait_2d"},voice_settings:{}}};
    if (p === "/api/sessions") return {json:{sessions:[session]}};
    if (p === "/api/sessions/chat") return {json:{session,branches,messages,active_branch_id:"main"}};
    if (p.endsWith("/other/preview")) return {json:{recent:[{id:"old",seq:1,role:"user",display_text:"旧消息"}]}};
  }});
}

for (const permission of ["chat_only","full_control","local"]) {
  const manage = permission !== "chat_only";
  test("message, composer and branch actions respect " + permission, async t => {
    const page = await history(t,permission);
    const last = page.locator('[data-message-id="m2"]');
    await last.getByRole("button",{name:"更多操作"}).click();
    await last.getByText("复制文本",{exact:true}).waitFor();
    await last.getByText("重抽语音",{exact:true}).waitFor();
    for (const name of ["上一版本","重抽","编辑","从这里分支","存为检查点","屏蔽此楼","导出音频与字幕","删除此楼","重新生成"]) {
      assert.equal(await page.getByRole("button",{name,exact:true}).count() > 0,manage,name);
    }
    await page.keyboard.press("Escape");
    await page.locator("#composer-fn-trigger").click();
    await page.getByText("预览发送内容",{exact:true}).waitFor();
    for (const text of ["场景导演便签","保存当前检查点","分叉新时间线"]) {
      assert.equal(await page.getByText(text,{exact:true}).count(),manage ? 1 : 0,text);
    }
    await page.keyboard.press("Escape");
    await page.getByRole("button",{name:"设置",exact:true}).click();
    await selectSettingsTab(page,"sessions");
    const panel = page.locator(".session-timeline");
    const checkpoint = panel.locator(".branch-record").filter({hasText:"夏天"});
    await checkpoint.getByRole("button",{name:"预览"}).click();
    await checkpoint.getByText(/旧消息/).waitFor();
    for (const text of ["重命名","改名","删除","从此创建分支","导出文本","备份对话","导出语音字幕"]) {
      assert.equal(await page.getByRole("tabpanel").getByText(text,{exact:true}).count() > 0,manage,text);
    }
  });
  test("stage history menu respects " + permission, async t => {
    const page = await history(t,permission,"galgame");
    await page.getByRole("button",{name:"更多操作"}).click();
    await page.getByText("复制文本",{exact:true}).waitFor();
    await page.getByText("重抽语音",{exact:true}).waitFor();
    for (const name of ["上一版本","重新生成","编辑台词","从这里分支","存为检查点","导出音频与字幕"]) {
      assert.equal(await page.getByRole("button",{name,exact:true}).count() > 0,manage,name);
    }
  });
}
