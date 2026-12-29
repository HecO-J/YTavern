import test from "node:test";
import assert from "node:assert/strict";
import {openApp} from "./support/browser.mjs";

test("model settings keep long IDs, provider actions and open menus inside the settings pane", async t => {
  const id = "large-context-".repeat(8) + "vision";
  const provider = {id: "local", name: "本地服务", protocol: "openai_compat", enabled: true, base_url:"http://localhost:8000",
    models: [{id, name: "测试视觉模型", supports_vision: true, enabled: true, reasoning_effort:"medium",
      capabilities:{context_window:1048576,thinking:"required",supported_modes:["auto","native_on"]}}]};
  const page = await openApp(t, {api(url) {
    if (url.pathname === "/api/providers") return {json:{providers:[provider]}};
    if (url.pathname === "/api/providers/templates") return {json:{templates:[
      {template:"local", group:"aggregate_local", name:"兼容模型服务".repeat(18)}]}};
    if (url.pathname === "/api/config") return {json:{theme_settings:{bg_mode:"plain"},
      voice_settings:{}, active_provider_id:"local", active_model_id:id}};
  }});
  await page.getByRole("button",{name:"设置", exact:true}).click();
  await page.getByRole("tab",{name:"对话模型"}).click();
  await page.locator(".model-row").waitFor();
  await page.emulateMedia({reducedMotion:"reduce"});
  await page.addStyleTag({content:"* {transition:none!important;animation:none!important}"});
  await page.getByLabel("厂商名称").fill("本地服务 2");
  await page.locator(".model-meta summary").click();
  await page.getByRole("button",{name:"删除模型"}).click();
  for (const [width,height] of [[1440,900],[1024,768],[1920,900],[768,1024],[390,844],[360,844],[380,540],[844,390],[320,540]]) {
    await page.setViewportSize({width,height});
    const overflow = await page.locator(".settings-content-pane").evaluate(pane => {
      const rect=pane.getBoundingClientRect();
      const controls = pane.querySelectorAll("button,input,.apple-select-label,.model-name,.model-list-heading b,.pill-badge,.model-delete-warning");
      for (const uiStyle of ["classic","porcelain","starlight","ephemera"]) {
        document.documentElement.dataset.uiStyle = uiStyle;
        for (const el of controls) {
          const box=el.getBoundingClientRect();
          if (box.width && (box.right > rect.right+1 || box.left < rect.left-1 || el.scrollWidth > el.clientWidth+1 ||
            el.matches("button,.apple-select-label") && el.scrollHeight > el.clientHeight+1))
            return [uiStyle,el.className,el.textContent,el.scrollWidth,el.clientWidth];
        }
      }
      return [];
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
    if (width === 1440 || width === 380) {
      const lowest = await page.evaluate(minimumContrast);
      t.diagnostic("Minimum model editor contrast at "+width+" px: "+lowest.ratio.toFixed(2));
      assert.ok(lowest.ratio >= 4.5,JSON.stringify(lowest));
    }
  }
});

// Let Chromium resolve oklch(), color-mix() and translucent settings surfaces.
function minimumContrast() {
  const ctx = document.createElement("canvas").getContext("2d",{willReadFrequently:true});
  function luminance(...colors) {
    for (const color of colors) { ctx.fillStyle=color; ctx.fillRect(0,0,1,1); }
    const [r,g,b] = Array.from(ctx.getImageData(0,0,1,1).data, byte => {
      const v=byte/255;
      return v<=0.04045 ? v/12.92 : ((v+0.055)/1.055)**2.4;
    });
    return 0.2126*r + 0.7152*g + 0.0722*b;
  }
  const root = document.documentElement;
  const nodes = document.querySelectorAll(".provider-editor :is(button,.apple-select-label,.pill-badge,.model-name,.panel-note,.model-delete-warning,.model-pages,.model-list-heading,.field-label,input,summary)");
  let minimum={ratio:Infinity};
  for (const uiStyle of ["classic","porcelain","starlight","ephemera"])
    for (const theme of ["light","dark"])
      for (const accent of ["apple_blue","yousa_gold","crimson","sage","indigo"]) {
        Object.assign(root.dataset,{uiStyle,theme,accent});
        for (const el of nodes) {
          const layers=[];
          for (let p=el; p; p=p.parentElement) {
            layers.unshift(getComputedStyle(p).backgroundColor);
            if (p.tagName === "DIALOG") break;
          }
          // Starlight paints the primary button with an opaque two-color
          // gradient. Check both ends instead of the transparent layer below.
          const gradient=getComputedStyle(el).backgroundImage;
          const stops=gradient.startsWith("linear-gradient") ? gradient.match(/(?:rgb|oklch)\([^)]+\)/g) : null;
          for (const wall of ["#fff","#000"]) for (const stop of stops ?? ["transparent"]) {
            const bg=luminance(wall,...layers,stop);
            const fg=luminance(getComputedStyle(el).color);
            const ratio=(Math.max(bg,fg)+0.05)/(Math.min(bg,fg)+0.05);
            if (ratio<minimum.ratio) minimum={ratio,uiStyle,theme,accent,wall,label:el.className||el.textContent};
          }
        }
      }
  return minimum;
}
