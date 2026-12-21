import assert from "node:assert/strict";
import test from "node:test";
import {openApp, selectSettingsTab} from "./support/browser.mjs";

async function assertThinSelection(button, anchorSelector) {
  const {borderWidth, boxShadow} = await button.evaluate((el, selector) => {
    // Browsers with anchor positioning paint the selection on the container.
    const marker = selector && getComputedStyle(el.closest(selector), "::before");
    const style = marker && marker.content !== "none" && marker.display !== "none"
      ? marker : getComputedStyle(el);
    return {borderWidth: style.borderWidth, boxShadow: style.boxShadow};
  }, anchorSelector);
  if (borderWidth === "0px") {
    assert.match(boxShadow, /inset/);
    assert.deepEqual(boxShadow.match(/-?[\d.]+px/g), ["0px", "0px", "0px", "1px"]);
  } else {
    assert.equal(borderWidth, "1px");
    assert.equal(boxShadow, "none");
  }
}

test("ephemera settings selections have even hairlines in light and dark mode", async t => {
  const page = await openApp(t, {api(url) {
    if (url.pathname === "/api/config") return {json:{theme_settings:{appearance:"system"},voice_settings:{}}};
  }});
  await page.getByRole("button", {name:"设置", exact:true}).click();
  for (const colorScheme of ["light", "dark"]) {
    await page.emulateMedia({colorScheme});
    await page.waitForFunction(theme => document.documentElement.dataset.theme === theme, colorScheme);
    await assertThinSelection(page.locator(".settings-nav-item.is-active"), ".settings-nav-rail");
    await assertThinSelection(page.locator(".settings-subtab-btn.is-active"), ".settings-subtabs");
    const choices = page.locator('.choice-strip button[aria-pressed="true"]');
    await choices.first().waitFor();
    for (const selected of await choices.all()) await assertThinSelection(selected);
  }
});

test("current and previous setting names open the same renamed panels", async t => {
  const page = await openApp(t);
  await page.getByRole("button", {name:"设置", exact:true}).click();
  for (const [name, alias] of [["角色档案", "角色卡"], ["世界设定", "世界书"]]) {
    for (const term of [name, alias]) {
      await page.getByRole("button", {name:"搜索设置"}).click();
      await page.getByRole("combobox", {name:"搜索设置"}).fill(term);
      const selected = page.getByRole("listbox", {name:"匹配的设置"}).getByRole("option", {selected:true});
      assert.equal(await selected.innerText(), name);
      await page.keyboard.press("Enter");
      await page.getByRole("tabpanel", {name, exact:true}).waitFor();
      await page.getByRole("tab", {name, selected:true, exact:true}).waitFor();
    }
  }
});

test("settings search reaches subpages and Escape returns to the drawer without changing settings", async t => {
  const edits = [];
  const page = await openApp(t, {api(url, req) {
    if (url.pathname === "/api/config" && req.method() === "PATCH") edits.push(req.postDataJSON());
    if (url.pathname === "/api/songs") return {json: {songs: []}};
  }});
  await page.getByRole("button", {name:"设置", exact:true}).click();
  const opener = page.getByRole("button", {name:"搜索设置"});
  const search = page.getByRole("combobox", {name:"搜索设置"});
  await opener.click();
  await search.waitFor();
  assert.ok(await search.evaluate(el => document.activeElement === el));
  await search.fill("不存在的配置");
  await page.getByText(/没找到相关设置/).waitFor();
  await search.fill("没声音");
  await page.getByRole("option", {name:/语音朗读/}).waitFor();
  await search.fill("连不上");
  await page.getByRole("option", {name:/对话模型/}).waitFor();
  await page.keyboard.press("Escape");
  await search.waitFor({state:"hidden"});
  assert.ok(await opener.evaluate(el => document.activeElement === el));
  await page.keyboard.press("Control+k");
  await search.fill("音乐库");
  await page.keyboard.press("ArrowDown");
  assert.equal(await search.getAttribute("aria-activedescendant"), "settings-result-songs");
  await assertThinSelection(page.locator('.settings-finder-results button[aria-selected="true"]'));
  await page.keyboard.press("Enter");
  await page.getByRole("tabpanel", {name:"演唱曲库"}).waitFor();
  await opener.click();
  await search.fill("去混响");
  await page.getByRole("option", {name:/演唱曲库/}).waitFor();
  await search.fill("LiVe 2D");
  await page.keyboard.press("Enter");
  await page.getByRole("tabpanel", {name:"2D 立绘"}).waitFor();
  assert.deepEqual(edits, []);
});

test("touch navigation fits the compact drawer and search respects the remote session", async t => {
  const page = await openApp(t, {hasTouch:true, viewport:{width:390,height:844}, api(url) {
    if (url.pathname === "/api/remote/session") return {json:{remote:true, authenticated:true, permission:"full_control"}};
  }});
  await page.getByRole("button", {name:"设置", exact:true}).tap();
  const nav = page.getByRole("tablist", {name:"设置分区"});
  await nav.waitFor();
  await assertThinSelection(nav.locator(".settings-mobile-v2-tab.is-active"));
  await assertThinSelection(page.locator(".settings-subtab-btn.is-active"), ".settings-subtabs");
  for (const [width, height] of [[390,844], [320,600], [844,390]]) {
    await page.setViewportSize({width,height});
    assert.ok(await nav.locator(".settings-mobile-v2-tabs").evaluateAll(rows =>
      rows.length === 4 && rows.every(el => el.scrollWidth <= el.clientWidth+1)), String(width));
    assert.ok(await nav.evaluate(el => el.scrollHeight <= el.parentElement.clientHeight));
  }
  await page.getByRole("button", {name:"搜索设置"}).tap();
  const search = page.getByRole("combobox", {name:"搜索设置"});
  await search.fill("屏幕视觉");
  await page.getByText(/没找到相关设置/).waitFor();
  await search.fill("语速");
  await page.getByRole("option", {name:/语音朗读/}).tap();
  await page.getByRole("tabpanel", {name:"语音朗读"}).waitFor();
});

test("selecting a search result protects unsaved model edits", async t => {
  const providers = [{id:"demo", name:"示例", base_url:"https://example.test", requires_key:true,
    protocol:"openai_compat", enabled:true, models:[{id:"test",name:"示例",enabled:true}]}];
  const page = await openApp(t, {api(url) {
    if (url.pathname === "/api/config") return {json:{theme_settings:{},voice_settings:{},
      active_provider_id:"demo", active_model_id:"test", providers}};
    if (url.pathname === "/api/providers") return {json:{providers}};
  }});
  await page.getByRole("button", {name:"设置", exact:true}).click();
  await selectSettingsTab(page, "model");
  const field = page.locator('.provider-fields input[type="password"]');
  const draft = crypto.randomUUID();
  await field.fill(draft);
  await page.getByRole("button", {name:"搜索设置"}).click();
  await page.getByRole("combobox", {name:"搜索设置"}).fill("壁纸");
  await page.keyboard.press("Enter");
  await page.locator(".unsaved-changes").getByRole("button", {name:"取消"}).click();
  assert.equal(await field.inputValue(), draft);
});
