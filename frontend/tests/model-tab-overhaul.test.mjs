import assert from "node:assert/strict";
import test from "node:test";
import {openApp, selectSettingsTab} from "./support/browser.mjs";
import {filterModels, isConnectionDirty, keyConsoleFor, modelBadges, pageSize, thinkingOptions}
  from "../src/components/settings/model/modelOptions.ts";

const gateway = {template:"custom", group:"custom", name:"兼容网关", protocol:"openai_compat",
  dialect:"standard", dialects:[{id:"standard",label:"标准兼容"},{id:"qwen",label:"通义千问"}],
  base_url:"https://gateway.test/v1", key_console_url:"https://untrusted.test", default_models:[]};
const templates = [gateway, ...["global","aggregate_local","domestic"].map(group => ({
  template:group, group, name:group, base_url:"https://" + group + ".test", key_console_url:"https://console.test/key",
  protocol:"openai_compat", default_models:[],
}))];
const basic = {id:"basic", name:"文本模型", enabled:true, capabilities:{vision:"unsupported",thinking:"unsupported"}};
const large = {id:"vision-large", name:"图文模型", enabled:true, reasoning_effort:"medium", capabilities:{
  vision:"supported", thinking:"required", supported_modes:["auto","native_on","native_off"], supported_efforts:["low","high"],
  cache:"automatic", context_window:1048576, sources:{context_window:"catalog"}}};
const cloud = {id:"cloud", name:"测试渠道", template:"custom", vendor_dialect:"standard", protocol:"openai_compat",
  base_url:gateway.base_url, enabled:true, requires_key:true, has_api_key:true, models:[large,basic]};
const button = (scope, name) => scope.getByRole("button",{name,exact:true});
const row = (page, name) => page.getByRole("article",{name,exact:true});
async function choose(scope, control, option) {
  await scope.getByLabel(control,{exact:true}).click();
  await scope.getByRole("option",{name:option,exact:true}).click();
}

// Simulate a transport that delivers an already-buffered reply after abort.
function holdTests() {
  window.probes = [];
  const fetch = window.fetch;
  window.fetch = (url, init) => {
    if (!String(url).endsWith("/test")) return fetch(url, init);
    const {promise,resolve} = Promise.withResolvers();
    const payload = JSON.parse(init.body);
    window.probes.push({payload, signal:init.signal, finish:ms =>
      resolve(Response.json({ok:true,model_id:payload.model_id,latency_ms:ms}))});
    return promise;
  };
}

async function setup(t, {models = cloud.models, conflict, holdWrite, init, references = false, extraProvider, intercept} = {}) {
  const provider = structuredClone({...cloud, models});
  const config = {providers:extraProvider ? [provider,extraProvider] : [provider], active_provider_id:provider.id, active_model_id:large.id,
    theme_settings:{bg_mode:"plain"}, voice_settings:{}, ...(references && {
      summarizer_provider_id:provider.id, summarizer_model_id:large.id,
      vision_settings:{vision_provider_id:provider.id,vision_model_id:large.id},
    })};
  const session = {id:"one",character_id:"sample",active_branch_id:"main",profile_id:"cloud::vision-large"};
  const writes = [], reads = [];
  let version = 1;
  const page = await openApp(t, {init,api:async (url,req) => {
    const result = intercept?.(url,req);
    if (result) return result;
    if (url.pathname === "/api/sessions") return {json:{sessions:[session]}};
    if (url.pathname === "/api/sessions/one") {
      if (req.method() === "PATCH") Object.assign(session,req.postDataJSON());
      return {json:{session,messages:[],branches:[],active_branch_id:"main"}};
    }
    if (url.pathname === "/api/config") {
      if (req.method() === "PATCH") Object.assign(config,req.postDataJSON());
      return {json:{...config,providers_revision:"v"+version}};
    }
    if (url.pathname === "/api/providers/templates") return {json:{templates}};
    if (url.pathname !== "/api/providers") return;
    if (req.method() === "POST") {
      const body = req.postDataJSON();
      writes.push(body);
      if (holdWrite) await holdWrite.promise;
      version++;
      if (conflict && writes.length === 1) {
        Object.assign(provider,conflict);
        return {status:409,json:{detail:"stale"}};
      }
      const {model_changes = [], remove_model_ids = [], expected_revision, api_key, ...fields} = body;
      Object.assign(provider,fields);
      for (const change of model_changes) {
        const model = provider.models.find(m => m.id === change.id);
        if (model) Object.assign(model,change);
        else provider.models.push(change);
      }
      provider.models = provider.models.filter(m => !remove_model_ids.includes(m.id));
    } else reads.push(version);
    return {json:{providers:config.providers,revision:"v"+version}};
  }});
  await button(page,"设置").click();
  await selectSettingsTab(page,"model");
  await button(page,"厂商方言").waitFor();
  return {page,writes,reads,provider,save:button(page,"保存设置"),name:page.getByLabel("厂商名称"),
    key:page.locator(".provider-fields input[type=password]"),url:page.locator(".provider-fields input[inputmode=url]")};
}

test("connection equality ignores UI state and surrounding spaces, key links require a trusted HTTPS origin", () => {
  for (const [key, value] of Object.entries({name:"B",base_url:"https://b.test",protocol:"gemini",vendor_dialect:"qwen",api_key:"dummy"}))
    assert.equal(isConnectionDirty(cloud,{...cloud,[key]:value}),true,key);
  assert.equal(isConnectionDirty(cloud,{...cloud,name:" 测试渠道 ",api_key:" ",base_url:cloud.base_url+" ",
    testing:true,query:"abc"}),false);
  assert.equal(keyConsoleFor(gateway.base_url,templates),undefined);
  assert.equal(keyConsoleFor("https://domestic.test:443/v1",templates),"https://console.test/key");
  for (const address of ["https://domestic.test.bad.test","http://domestic.test","https://x@domestic.test",""]) {
    assert.equal(keyConsoleFor(address,templates),undefined);
  }
});

test("probe guidance tracks quick and configured modes in both directions", async t => {
  const {page}=await setup(t);
  const note=page.locator(".model-probe-mode .panel-note");
  const quick="尽可能关闭思考（强制思考模型除外），仅验基础连通；实际聊天耗时可能随思考强度变化。";
  assert.equal(await note.innerText(),quick);
  await choose(page,"测试模式","按当前配置实测（含思考参数）");
  assert.equal(await note.innerText(),"按当前思考强度与扩展参数真实测试，结果与耗时更贴近实际聊天。");
  await choose(page,"测试模式","快速测连（尽可能关闭思考）");
  assert.equal(await note.innerText(),quick);
});

test("grouped templates, reversible connection edits, no-op saves and gateway dialect changes", async t => {
  const {page,writes,save,name,url} = await setup(t);
  await button(page,"添加服务").click();
  assert.deepEqual(await page.locator(".apple-select-group").allTextContents(),["国内主流","海外主流","聚合与本地","自定义网关"]);
  await page.keyboard.press("Escape");
  await name.fill("临时名称");
  assert.ok(await save.isEnabled());
  await name.fill(cloud.name);
  await url.fill(cloud.base_url+" ");
  assert.ok(await save.isDisabled());
  await save.dispatchEvent("click");
  await choose(page,"厂商方言","通义千问");
  assert.equal(writes.length,0);
  assert.ok(await button(page,"测试连接").isDisabled());
  await save.click();
  await page.locator(".model-save-result").waitFor();
  assert.equal(writes.length,1);
  assert.equal(writes[0].vendor_dialect,"qwen");
  assert.equal(writes[0].expected_revision,"v1");
  assert.ok(!("models" in writes[0]));
  assert.ok(await save.isDisabled());
});

test("a pending quick probe survives filtering, no-op saves, a rename and changing a different model", async t => {
  const {page,writes,name,save,url} = await setup(t,{init:holdTests});
  await button(page,"测试连接").click();
  assert.deepEqual(await page.evaluate(()=>window.probes[0].payload),{model_id:large.id,mode:"quick"});
  await save.dispatchEvent("click");
  await url.fill(cloud.base_url+" ");
  await page.getByRole("searchbox",{name:"搜索模型"}).fill("文本");
  assert.equal(await row(page,large.id).count(),0);
  assert.ok(await save.isDisabled());
  await name.fill("改名后的渠道");
  await save.click();
  await page.locator(".model-save-result").waitFor();
  await choose(row(page,basic.id),"识图设置","识图 · 支持");
  await t.waitFor(() => assert.equal(writes.length,2));
  assert.deepEqual(writes[1].model_changes,[{id:basic.id,vision_override:true}]);
  assert.equal(writes[1].expected_revision,"v2");
  await page.locator(".model-test-result").getByText(/已等待 [1-9]/).waitFor();
  assert.ok(await button(page,"取消测试").isEnabled());
  assert.equal(await page.evaluate(()=>window.probes[0].signal.aborted),false);
  await page.evaluate(()=>window.probes[0].finish(41));
  await page.locator(".model-test-result").getByText(/连接成功（41 ms）/).waitFor();
});

test("manual cancellation stays live while saving and late completion cannot overwrite a configured row test", async t => {
  const holdWrite = Promise.withResolvers();
  const {page,name,save,writes} = await setup(t,{init:holdTests,holdWrite});
  await button(page,"测试连接").click();
  await name.fill("正在保存");
  await save.click();
  await t.waitFor(()=>assert.equal(writes.length,1));
  await button(page,"取消测试").click();
  await page.locator(".model-test-result").getByText("已取消测试。").waitFor();
  assert.equal(await page.evaluate(()=>window.probes[0].signal.aborted),true);
  holdWrite.resolve();
  await page.locator(".model-save-result").waitFor();
  await choose(page,"测试模式","按当前配置实测（含思考参数）");
  await button(row(page,basic.id),"测连").click();
  assert.deepEqual(await page.evaluate(()=>window.probes[1].payload),{model_id:basic.id, mode:"configured"});
  await page.evaluate(()=>window.probes[1].finish(12));
  const result = page.locator(".model-test-result");
  await result.getByText(/basic 连接成功（12 ms）/).waitFor();
  await page.evaluate(async () => { window.probes[0].finish(999); await new Promise(requestAnimationFrame); });
  assert.match(await result.innerText(),/basic 连接成功（12 ms）/);
  assert.doesNotMatch(await result.innerText(),/999/);
});

test("editing any effective connection parameter or the target model aborts with a visible reason", async t => {
  const {page,url,key} = await setup(t,{init:holdTests});
  for (const [edit,revert] of [
    [()=>url.fill("https://gateway.test/v2"), ()=>url.fill(cloud.base_url)],
    [()=>key.fill("dummy"), ()=>key.fill("")],
    [()=>choose(page,"厂商方言","通义千问"), ()=>choose(page,"厂商方言","标准兼容")],
    [()=>choose(page,"接口类型","Gemini"), ()=>choose(page,"接口类型","OpenAI 兼容")],
  ]) {
    await button(page,"测试连接").click();
    await edit();
    await page.locator(".model-test-result").getByText(/连接设置已更改，已取消/).waitFor();
    assert.equal(await page.evaluate(()=>window.probes.at(-1).signal.aborted),true);
    await revert();
  }
  await button(page,"测试连接").click();
  await choose(row(page,large.id),"思考强度","高 · high");
  await page.locator(".model-test-result").getByText(/测试模型已更改，已取消/).waitFor();
  assert.equal(await page.evaluate(()=>window.probes.at(-1).signal.aborted),true);
});

test("a conversation switch changes the top probe target but leaves an explicit row probe pinned", async t => {
  const {page} = await setup(t,{init:holdTests});
  await button(page,"测试连接").click();
  await button(row(page,basic.id),"设为对话").click();
  await page.locator(".model-test-result").getByText(/测试模型已更改，已取消/).waitFor();
  assert.equal(await page.evaluate(()=>window.probes[0].signal.aborted),true);
  await button(row(page,basic.id),"测连").click();
  await button(row(page,large.id),"设为对话").click();
  await button(row(page,large.id),"对话模型").waitFor();
  assert.equal(await page.evaluate(()=>window.probes[1].signal.aborted),false);
  await page.evaluate(()=>window.probes[1].finish(23));
  await row(page,basic.id).getByText(/basic 连接成功（23 ms）/).waitFor();
});

test("dynamic efforts preserve legacy values, suppress off on required models and write only explicit choices", async t => {
  const legacy = ["native_on","tag_fallback"].map(mode => ({...basic,id:mode,thinking_mode:mode}));
  const {page,writes} = await setup(t,{models:[large,...legacy]});
  for (const [id,value] of [[large.id,"medium"],["native_on","native_on"],["tag_fallback","tag_fallback"]]) {
    const picker = button(row(page,id),"思考强度");
    assert.equal(await picker.innerText(),value+"（旧配置）");
    await picker.click();
    await page.getByRole("option",{name:value+"（旧配置）"}).waitFor();
    if (id === large.id) {
      assert.equal(await page.getByRole("option",{name:/关闭/}).count(),0);
      assert.equal(await page.getByRole("option",{name:"开启原生思考"}).count(),1);
    }
    await page.keyboard.press("Escape");
  }
  assert.equal(writes.length,0);
  const off = thinkingOptions({...large,reasoning_effort:"",thinking_mode:"native_off"});
  assert.match(off.label,/旧配置/);
  assert.ok(!off.options.some(o=>o.value === "native_off"));
  await choose(row(page,large.id),"思考强度","低 · low");
  await t.waitFor(()=>assert.equal(writes.length,1));
  assert.deepEqual(writes[0].model_changes,[{id:large.id,thinking_mode:"auto",reasoning_effort:"low"}]);
  assert.equal(writes[0].models,undefined);
});

test("manual model addition defers vision detection and supports explicit true, false and automatic overrides", async t => {
  const {page,writes} = await setup(t);
  const id = "my-manual-vision-model";
  await page.getByLabel("模型 ID",{exact:true}).fill(id);
  await button(page,"添加模型").click();
  const added = row(page,id);
  await added.getByText("识图 · 未确认",{exact:true}).waitFor();
  assert.deepEqual(writes[0].model_changes,[{id,name:id,enabled:true}]);
  assert.ok(await button(added,"设为视觉辅助").isDisabled());
  for (const [label,value] of [["支持",true],["不支持",false],["自动",null]]) {
    const count = writes.length;
    await choose(added,"识图设置","识图 · "+label);
    await t.waitFor(()=>assert.equal(writes.length,count+1));
    assert.deepEqual(writes.at(-1).model_changes,[{id,vision_override:value}]);
  }
});

test("capacity provenance, ID and name search, capability filters and bounded rendering for large directories", async t => {
  const models = [large,basic,...Array.from({length:1000},(_,i)=>({...basic,id:"other-"+i,name:"其他模型"}))];
  const {page,save,writes} = await setup(t,{models});
  const view = page.locator(".model-row");
  assert.equal(await view.count(),pageSize);
  assert.match(await row(page,large.id).innerText(),/1M\+.*厂商规则/);
  assert.match(await row(page,large.id).innerText(),/自动缓存/);
  await button(page,"下一页").click();
  assert.equal(await view.count(),pageSize);
  const search = page.getByRole("searchbox",{name:"搜索模型"});
  for (const term of ["图文","VISION-LARGE"]) {
    await search.fill(term);
    assert.equal(await view.count(),1);
    assert.equal(await row(page,large.id).count(),1);
  }
  await search.fill("");
  for (const label of ["1M+","可识图","支持思考"]) {
    await button(page,label).click();
    assert.equal(await view.count(),1);
    assert.equal(await row(page,large.id).count(),1);
  }
  await button(page,"全部").click();
  assert.equal(await view.count(),pageSize);
  assert.ok(await save.isDisabled());
  assert.deepEqual(writes,[]);
  const gemini = {...cloud,protocol:"gemini",models:[{...basic,input_token_limit:1_000_000}]};
  assert.equal(filterModels(gemini,"","1M+").length,1);
  assert.match(modelBadges(gemini,gemini.models[0]).capacity,/输入上限.*远端拉取/);
  assert.match(modelBadges(cloud,{...basic,context_window_override:2048}).capacity,/手动覆盖/);
});

test("deletion names all affected roles and cannot follow another model through a filter", async t => {
  const {page,writes} = await setup(t,{references:true});
  const target = row(page,large.id);
  await button(target,"删除模型").click();
  await target.getByText(/当前会话、全局默认、记忆摘要、视觉辅助正在使用/).waitFor();
  const search = page.getByRole("searchbox",{name:"搜索模型"});
  await search.fill("basic");
  assert.equal(await button(page,"确认删除").count(),0);
  await search.fill("");
  await button(target,"删除模型").click();
  await button(target,"确认删除").click();
  await target.waitFor({state:"detached"});
  assert.deepEqual(writes[0].remove_model_ids,[large.id]);
  assert.equal(writes[0].models,undefined);
  assert.equal(writes[0].expected_revision,"v1");
});

test("a 409 on one model preserves a capacity draft and a separate unsaved connection", async t => {
  const {page,writes,name,key} = await setup(t,{conflict:{models:[large,{...basic,context_window_override:2048}]}});
  await name.fill("尚未保存");
  await key.fill("draft-only");
  const model = row(page,basic.id);
  await model.locator("summary").click();
  const input = model.getByRole("spinbutton",{name:"模型容量"});
  await input.fill("8192");
  await button(model,"保存容量").click();
  await page.locator(".model-service [role=alert]").getByText(/设置冲突/).waitFor();
  assert.equal(await input.inputValue(),"8192");
  await button(model,"保存容量").click();
  await model.getByText(/8,192.*手动覆盖/).waitFor();
  assert.equal(await name.inputValue(),"尚未保存");
  assert.equal(await key.inputValue(),"draft-only");
  assert.deepEqual(writes.map(w=>w.expected_revision),["v1","v2"]);
  assert.ok(writes.every(w=>w.name===cloud.name && !w.api_key && !w.models));
  assert.deepEqual(writes[1].model_changes,[{id:basic.id,context_window_override:8192}]);
});

for (const changedOrigin of [false,true]) {
  test("409 refresh keeps local edits and only same-origin credentials, changedOrigin="+changedOrigin, async t => {
    const address = changedOrigin ? "https://other.test/v2" : "https://gateway.test/v2";
    const {page,reads,writes,name,key,url,save} = await setup(t,{conflict:{base_url:address,models:[large,basic,{...basic,id:"remote"}]}});
    const secret = crypto.randomUUID();
    await name.fill("本地草稿");
    await url.fill(cloud.base_url+" ");
    await key.fill(secret);
    await save.click();
    await row(page,"remote").waitFor();
    await page.locator(".model-service [role=alert]").getByText(/设置冲突|清除密钥草稿/).waitFor();
    assert.equal(reads.at(-1),2);
    assert.equal(await name.inputValue(),"本地草稿");
    assert.equal(await url.inputValue(),address);
    assert.equal(await key.inputValue(),changedOrigin ? "" : secret);
    assert.equal(writes.length,1);
    await save.click();
    await page.locator(".model-save-result").waitFor();
    assert.equal(writes[1].expected_revision,"v2");
    assert.equal(writes[1].api_key,changedOrigin ? undefined : secret);
    assert.equal(await key.inputValue(),"");
    assert.ok(await save.isDisabled());
    if (!changedOrigin) assert.match(await page.locator(".model-save-result").innerText(),/密钥已保存.*当前会话使用模型.*发送或重试/);
  });
}

test("removal waits for a fresh revision and new confirmation after a 503 permission probe", async t => {
  const reload=Promise.withResolvers(), attempts=[];
  t.after(()=>reload.resolve());
  let failed=false, recovering=false;
  const other={...cloud,id:"other",name:"二号"};
  const {page}=await setup(t,{extraProvider:other,intercept(url,req) {
    if (url.pathname==="/api/remote/session") return failed ? {status:503,json:{}}
      : {json:{remote:true,authenticated:true,permission:"full_control"}};
    if (req.method()==="DELETE") {
      attempts.push(url.searchParams.get("expected_revision"));
      return {json:{providers:[other],revision:"v3"}};
    }
    if (recovering && url.pathname==="/api/config") return reload.promise.then(()=>({json:{
      providers:[cloud,other],providers_revision:"v2",theme_settings:{},voice_settings:{},
      active_provider_id:cloud.id,active_model_id:large.id,
    }}));
    if (recovering && url.pathname==="/api/providers") {
      return reload.promise.then(()=>({json:{providers:[cloud,other],revision:"v2"}}));
    }
  }});
  const focus=()=>page.evaluate(()=>window.dispatchEvent(new Event("focus")));
  await button(page,"移除厂商").click();
  await button(page,"确认删除").waitFor();
  failed=true;
  await focus();
  await page.getByText(/模型服务商列表、接口地址与 API 密钥配置已锁定/).waitFor();
  failed=false;
  recovering=true;
  await focus();
  const remove=button(page,"移除厂商");
  await remove.waitFor();
  assert.ok(await remove.isDisabled());
  await page.getByText(/等待.*刷新.*重新确认/).first().waitFor();
  assert.deepEqual(attempts,[]);
  reload.resolve();
  await remove.click();
  assert.deepEqual(attempts,[]);
  await button(page,"确认删除").click();
  await t.waitFor(()=>assert.deepEqual(attempts,["v2"]));
});

test("a legacy provider revision cannot authorize removal before a catalogue refresh and confirmation",async t=>{
  const attempts=[];
  const providers=[{...cloud,revision:"item-only"},{...cloud,id:"other",name:"二号"}];
  let reads=0;
  const {page}=await setup(t,{intercept(url,req) {
    if (url.pathname==="/api/config") return {json:{theme_settings:{},voice_settings:{},providers,
      active_provider_id:cloud.id,active_model_id:large.id}};
    if (url.pathname==="/api/providers") return {json:{providers,revision:++reads===1 ? undefined : "v2"}};
    if (req.method()==="DELETE") {
      attempts.push(url.searchParams.get("expected_revision"));
      return {json:{providers:[providers[1]],revision:"v3"}};
    }
  }});
  const remove=button(page,"移除厂商");
  await remove.click();
  await t.waitFor(()=>assert.equal(reads,2));
  await page.getByText(/请核对刷新后的服务列表/).waitFor();
  assert.equal(await button(page,"确认删除").count(),0);
  await remove.click();
  assert.deepEqual(attempts,[]);
  await button(page,"确认删除").click();
  await t.waitFor(()=>assert.deepEqual(attempts,["v2"]));
});

test("a conflicting provider removal reloads the catalogue and retries only on new confirmation", async t => {
  const attempts = [];
  const other = {...cloud,id:"other",name:"二号"};
  const {page} = await setup(t,{extraProvider:other,intercept(url,req) {
    if (url.pathname === "/api/providers/cloud" && req.method() === "DELETE") {
      attempts.push(url.searchParams.get("expected_revision"));
      return attempts.length === 1 ? {status:409,json:{detail:"stale"}} : {json:{providers:[other],revision:"v3"}};
    }
    if (attempts.length === 1 && url.pathname === "/api/providers") {
      return {json:{providers:[{...cloud,name:"已更新"},other],revision:"v2"}};
    }
  }});
  const remove = async () => {
    await button(page,"移除厂商").click();
    await button(page,"确认删除").click();
  };
  await remove();
  await page.locator(".model-service [role=alert]").getByText(/设置冲突/).waitFor();
  await button(page,"已更新").waitFor();
  assert.deepEqual(attempts,["v1"]);
  await remove();
  await button(page,"已更新").waitFor({state:"detached"});
  assert.deepEqual(attempts,["v1","v2"]);
});

for (const disabled of [false,true]) {
  test((disabled ? "disabled binding" : "last model removal")+" blocks sending and preserves the draft", async t => {
    const sent = [];
    const {page} = await setup(t,{models:[{...large,enabled:!disabled}],intercept(url,req) {
      if (url.pathname === "/api/chat/send") sent.push(req.postDataJSON());
    }});
    if (!disabled) {
      const model = row(page,large.id);
      await button(model,"删除模型").click();
      await button(model,"确认删除").click();
      await model.waitFor({state:"detached"});
    }
    const warning = page.getByText("原对话模型已不可用，请为这段对话重新选择模型。",{exact:true}).first();
    await warning.waitFor();
    await button(page,"完成").click();
    const input = page.locator("#chat-composer-input");
    await input.fill("保留草稿");
    await button(page,"发送消息").click();
    await warning.waitFor();
    assert.equal(await input.inputValue(),"保留草稿");
    assert.deepEqual(sent,[]);
  });
}

test("settings and quick menu share the same session write queue", async t => {
  const first = Promise.withResolvers();
  t.after(()=>first.resolve());
  const writes = [];
  let globalSaved = false;
  const {page}=await setup(t,{intercept(url,req) {
    if (req.method()!=="PATCH") return;
    if (url.pathname==="/api/config") globalSaved = true;
    if (url.pathname!=="/api/sessions/one") return;
    const {profile_id}=req.postDataJSON();
    writes.push(profile_id);
    if (writes.length===1) return first.promise.then(()=>({json:{session:{id:"one",profile_id}}}));
  }});
  await button(page,"完成").click();
  await page.locator(".corner-model-tag").click();
  const quick = page.locator(".model-quick-menu");
  await quick.getByRole("menuitemradio",{name:/文本模型/}).click();
  await quick.getByText("仅本会话切换").click();
  await t.waitFor(()=>assert.deepEqual(writes,["cloud::basic"]));
  await page.keyboard.press("Escape");
  await quick.waitFor({state:"detached"});
  await button(page,"设置").click();
  await selectSettingsTab(page,"model");
  await button(row(page,large.id),"对话模型").click();
  assert.ok(await button(row(page,large.id),"对话模型").isDisabled());
  assert.equal(globalSaved,false);
  assert.equal(writes.length,1);
  first.resolve();
  await t.waitFor(()=>assert.deepEqual(writes,["cloud::basic","cloud::vision-large"]));
  assert.ok(globalSaved);
  await button(page,"完成").click();
  assert.equal(await page.locator(".corner-model-tag span").innerText(),large.id);
});
