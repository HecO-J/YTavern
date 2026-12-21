import test from "node:test";
import assert from "node:assert/strict";
import {openApp} from "./support/browser.mjs";

test("model settings keep long IDs, provider actions and open menus inside the settings pane", async t => {
  const id = "large-context-".repeat(8) + "vision";
  const provider = {id: "local", name: "本地服务", protocol: "openai_compat", enabled: true,
    models: [{id, name: "测试视觉模型", supports_vision: true, enabled: true}]};
  const page = await openApp(t, {api(url) {
    if (url.pathname === "/api/providers") return {json:{providers:[provider]}};
    if (url.pathname === "/api/providers/templates") return {json:{templates:[
      {template:"local", name:"兼容模型服务".repeat(18)}]}};
    if (url.pathname === "/api/config") return {json:{theme_settings:{bg_mode:"plain"},
      voice_settings:{}, active_provider_id:"local", active_model_id:id}};
  }});
  await page.getByRole("button",{name:"设置", exact:true}).click();
  await page.getByRole("tab",{name:"对话模型"}).click();
  await page.locator(".model-row").waitFor();
  for (const width of [1440, 1024, 768, 390, 320]) {
    await page.setViewportSize({width, height:width<500 ? 540 : 900});
    const overflow = await page.locator(".settings-content-pane").evaluate(pane => {
      const rect=pane.getBoundingClientRect();
      return [...pane.querySelectorAll("button, input, .model-name, .model-list-heading b")].filter(el => {
        const box=el.getBoundingClientRect();
        return box.width && (box.right > rect.right+1 || box.left < rect.left-1 || el.scrollWidth>el.clientWidth+1);
      }).map(el => el.textContent || el.tagName);
    });
    assert.deepEqual(overflow,[], "controls and model IDs at " + width);
    const picker=page.getByRole("button",{name:"添加服务"});
    await picker.click();
    const menu=await page.getByRole("listbox").boundingBox();
    const pane=await page.locator(".settings-content-pane").boundingBox();
    assert.ok(menu.x>=pane.x && menu.x+menu.width<=pane.x+pane.width && menu.y>=pane.y &&
      menu.y+menu.height<=pane.y+pane.height, "menu inside the pane at " + width);
    await page.keyboard.press("Escape");
    assert.equal(await picker.evaluate(el=>document.activeElement===el),true);
  }
});
