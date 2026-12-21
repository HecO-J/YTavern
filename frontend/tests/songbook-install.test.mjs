import assert from "node:assert/strict";
import test from "node:test";
import {openApp} from "./support/browser.mjs";

test("empty request panel imports audio with optional lyrics, without opening settings or starting playback", async t => {
  const session = {id:"chat",active_branch_id:"main",character_id:"sample",title:"对话"};
  const song = {id:"s",character_id:"sample",title:"山风",kind:"song",aliases:[],full_audio:"full.wav",lrc_file:"song.lrc",vocal_audio:""};
  const songs = [], uploads = [], otherActions = [];
  const page = await openApp(t,{api(url,req) {
    const path = url.pathname;
    if (path === "/api/sessions") return {json:{sessions:[session]}};
    if (path === "/api/sessions/chat") return {json:{session,messages:[],branches:[],active_branch_id:"main"}};
    if (path === "/api/songs") return {json:{songs}};
    if (path === "/api/songs/batch_upload") {
      assert.equal(url.searchParams.get("character_id"), "sample");
      uploads.push(req.postDataBuffer().toString("utf8"));
      if (uploads.length === 1) return {status:503,json:{}};
      songs.push(song);
      return {json:{imported:[song],matched_lrc:1,skipped:[],errors:[]}};
    }
    if (path.startsWith("/api/songs/") || req.method() === "PATCH") otherActions.push(path);
  }});
  const entry = page.getByRole("button",{name:"音乐与点歌",exact:true});
  assert.ok(await entry.locator("span").isVisible());
  await entry.click();
  const panel = page.getByRole("dialog",{name:"音乐与点歌"});
  await panel.getByRole("button",{name:"点歌",exact:true}).click();
  await panel.getByText(/导入原曲就能点歌/).waitFor();
  for (const [width,height] of [[1440,900],[1024,768],[768,1024],[390,844],[844,390],[380,540]]) {
    await page.setViewportSize({width,height});
    const box = await panel.boundingBox();
    assert.ok(box.x >= 0 && box.x + box.width <= width && box.y + box.height <= height, JSON.stringify({width,height,box}));
    assert.equal(await panel.evaluate(el => el.scrollWidth), await panel.evaluate(el => el.clientWidth));
  }
  const audio = {name:"山风.wav",mimeType:"audio/wav",buffer:Buffer.from("sample audio")};
  const lyrics = {name:"山风.lrc",mimeType:"text/plain",buffer:Buffer.from("[00:01.00]山风")};
  async function pick(files) {
    const chooser = page.waitForEvent("filechooser");
    await panel.getByRole("button",{name:"导入歌曲"}).click();
    await (await chooser).setFiles(files);
  }
  await pick([lyrics]);
  await panel.getByText(/请选择 MP3/).waitFor();
  assert.equal(uploads.length,0);
  await pick([audio]);
  await panel.getByText(/导入歌曲失败/).waitFor();
  await pick([lyrics,audio]);
  await panel.getByText("导入 1 首，配对歌词 1 份").waitFor();
  assert.ok(uploads[1].indexOf("山风.wav") < uploads[1].indexOf("山风.lrc"));
  await panel.getByRole("button",{name:"开始演唱"}).waitFor();
  assert.match(await panel.innerText(), /导入纯人声后可清唱。已有同步歌词/);
  assert.match(await panel.innerText(), /接唱、合唱已关闭/);
  assert.equal(await page.getByRole("dialog",{name:"设置"}).count(), 0);
  assert.deepEqual(otherActions,[]);
});

test("empty songbook installs only on click, reports failure and retries without reopening", async t => {
  let installs = 0;
  let state = "idle";
  const page = await openApp(t, {api(url,req) {
    if (url.pathname === "/api/songs") return {json:{songs:[]}};
    if (url.pathname === "/api/songs/separation_status") return {json:{
      runtime_installed:state==="ready", runtime_device:"cpu",
      active_song_id:"", queue:[], progress:0, error:"",
    }};
    if (url.pathname === "/api/songs/separation/install") {
      assert.equal(req.headers()["x-tavern-install"], "1");
      if (req.method()==="GET") return {json:{state}};
      assert.equal(req.method(), "POST");
      assert.equal(req.postData(), null);
      installs++;
      state = "running";
      return {json:{state}};
    }
  }});
  await page.getByRole("button",{name:"音乐与点歌",exact:true}).click();
  await page.getByRole("button",{name:"点歌",exact:true}).click();
  await page.getByRole("button",{name:"管理曲库"}).click();
  const book = page.getByRole("region",{name:"演唱曲库"});
  await book.getByText("离线处理组件",{exact:true}).waitFor();
  const install = book.getByRole("button",{name:"安装人声提取工具",exact:true});
  assert.equal(await install.isVisible(), false);
  await book.getByText("离线处理组件",{exact:true}).click();
  await install.waitFor();
  assert.equal(installs,0);
  await install.click();
  await book.getByText("正在安装人声分离 / 去混响组件…",{exact:true}).waitFor();
  state = "failed";
  await book.getByRole("button",{name:"重试安装"}).click();
  await book.getByText("正在安装人声分离 / 去混响组件…",{exact:true}).waitFor();
  state = "ready";
  await book.getByText(/人声分离已就绪/).waitFor();
  assert.equal(installs,2);
});
