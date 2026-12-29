import assert from "node:assert/strict";
import test from "node:test";
import {openApp, selectSettingsTab} from "./support/browser.mjs";

async function modelSettings(t) {
  const template = {template:"custom", name:"新服务", protocol:"openai_compat", base_url:"https://new.test", default_models: []};
  const providers = ["A", "B"].map(id=>({id, name:"服务" + id, protocol:"openai_compat",
    base_url:"https://" + id + ".test", models:[{id:"sample", name:"样例", enabled:true, supports_vision:true}],
    enabled:true, requires_key:true, has_api_key:true}));
  const writes = [];
  const page = await openApp(t, {api(url, req) {
    if (url.pathname === "/api/providers/templates") return {json:{templates:[template]}};
    if (url.pathname === "/api/providers") {
      if (req.method() === "POST") {
        const {api_key, model_changes = [], ...data} = req.postDataJSON();
        writes.push(req.postDataJSON());
        const i = providers.findIndex(p=>p.id === data.id);
        const previous = providers[i] ?? {models:[]};
        const models = previous.models.map(model => ({...model, ...model_changes.find(m => m.id === model.id)}));
        providers[i < 0 ? providers.length : i] = {...previous, ...data, models};
      }
      return {json:{providers}};
    }
    if (url.pathname.endsWith("/fetch_models")) {
      const models = [...providers[0].models,{id:"latest", name:"读取到的模型", enabled:true}];
      providers[0] = {...providers[0], models};
      return {json:{models,fetched_count:1}};
    }
  }});
  await page.getByRole("button",{name:"设置",exact:true}).click();
  await selectSettingsTab(page,"model");
  const key = page.locator('.provider-fields input[type="password"]');
  await key.waitFor();
  return {page, key, writes};
}

test("adding a service and switching destination clears unrelated password drafts and deletion state", async t => {
  const {page,key,writes} = await modelSettings(t);
  const secret = crypto.randomUUID();
  await key.fill(secret);
  await page.getByRole("button",{name:"添加服务"}).click();
  await page.getByRole("option",{name:"新服务"}).click();
  await page.getByRole("button",{name:"放弃修改"}).click();
  await page.getByRole("button",{name:"新服务",pressed:true}).waitFor();
  assert.equal(await key.inputValue(),"");
  const save = page.getByRole("button",{name:"保存设置"});
  assert.equal(await save.isDisabled(),true);
  // Invoke the handler even though a normal click can't reach a disabled button.
  await save.dispatchEvent("click");
  await page.getByLabel("厂商名称").fill("新服务（已改名）");
  assert.equal(await save.isEnabled(),true);
  assert.equal(writes.length,1);
  await save.click();
  await t.waitFor(()=>assert.equal(writes.length,2));
  assert.equal(writes[1].name,"新服务（已改名）");
  assert.equal(writes[1].id,writes[0].id);
  await page.getByRole("button",{name:"新服务（已改名）",pressed:true}).waitFor();
  assert.equal(await save.isDisabled(),true);
  assert.ok(writes.every(body=>!body.api_key));
  await page.getByRole("button",{name:"移除厂商"}).click();
  await page.getByRole("button",{name:"服务A"}).click();
  assert.equal(await page.getByRole("button",{name:"确认删除"}).count(),0);
  await key.fill(secret);
  const endpoint = page.locator('.provider-fields input[type="text"]').last();
  await endpoint.fill("https://different.test/v1");
  assert.equal(await key.inputValue(),"");
  assert.equal(await page.getByRole("button",{name:"测试连接"}).isDisabled(),true);
  await page.getByText(/更换服务地址/).waitFor();
});

test("model flags cannot silently save the address draft and fetching models does not write back a stale snapshot", async t => {
  const {page,writes} = await modelSettings(t);
  const endpoint = page.locator('.provider-fields input[type="text"]').last();
  await endpoint.fill("https://draft.test");
  await page.getByRole("button",{name:"识图设置"}).click();
  await page.getByRole("option",{name:"识图 · 不支持"}).click();
  await t.waitFor(()=>assert.equal(writes.length,1));
  assert.equal(writes[0].base_url,"https://A.test");
  assert.equal(writes[0].models,undefined);
  assert.deepEqual(writes[0].model_changes,[{id:"sample",vision_override:false}]);
  assert.equal(await endpoint.inputValue(),"https://draft.test");
  await endpoint.fill("https://A.test");
  await page.getByRole("button",{name:"获取模型"}).click();
  await page.getByText("读取到的模型").waitFor();
  assert.equal(writes.length,1);
});
