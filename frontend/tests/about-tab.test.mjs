import assert from "node:assert/strict";
import test from "node:test";
import { openApp, selectSettingsTab } from "./support/browser.mjs";

const repository = "https://github.com/example/framework";
const initial = {state: "idle", version: "", message: "尚未检查更新", last_checked_at: "", notes: "", url: ""};
const release = {
  state: "available", version: "v0.2.0", message: "发现新版本", last_checked_at: "2026-01-01T00:00:00Z",
  notes: "改善本地加载速度。", url: repository + "/releases/tag/v0.2.0",
};

async function setup(t, {permission = "local", about, ...options} = {}) {
  const remote = permission !== "local";
  const info = {
    name: "YTavern", version: "v0.1.0", api_version: "1.5.0", frontend_version: "1.0.0",
    python_version: "3.11", license: "PolyForm Noncommercial 1.0.0", credits: ["Preact · MIT", "FastAPI · MIT"],
    character: {id: "sample", name: "测试角色", source: "内置"}, repository,
    local: !remote, status: initial,
    update_settings: {channel: "stable", auto_check_enabled: false, auto_update_enabled: false},
    ...about,
  };
  const writes = [];
  const page = await openApp(t, {...options, api(url, req) {
    if (url.pathname === "/api/remote/session") return {json: {remote, permission, authenticated: true}};
    if (url.pathname === "/api/about") return {json: info};
    if (url.pathname === "/api/config") {
      if (req.method() === "PATCH") {
        const patch = req.postDataJSON();
        writes.push(patch.update_settings);
        Object.assign(info.update_settings, patch.update_settings);
      }
      return {json: {
        theme_settings: {avatar_adapter_id: "portrait_2d", bg_mode: "plain"},
        voice_settings: {}, update_settings: info.update_settings,
      }};
    }
    if (url.pathname.startsWith("/api/about/")) {
      writes.push([req.method(), url.pathname]);
      info.status = url.pathname.endsWith("/apply-update")
        ? {...release, state:"applying", message:"正在重启…"} : release;
      return {json: info.status};
    }
  }});
  const open = async () => {
    await page.getByRole("button", {name:"设置", exact:true}).click();
    await selectSettingsTab(page, "about");
    await page.getByRole("region", {name:"关于 YTavern"}).waitFor();
  };
  const pane = page.getByRole("tabpanel", {name:"关于"});
  return {page, pane, open, writes, info};
}

test("About loads local metadata, persists only edited settings and checks on demand", async t => {
  const {page, pane, open, writes} = await setup(t);
  await open();
  assert.equal(await pane.getByRole("region").count(), 2);
  assert.match(await pane.innerText(), /v0\.1\.0/);
  assert.match(await pane.innerText(), /测试角色.*sample.*内置/);
  assert.equal(await pane.getByRole("link", {name:"打开 GitHub 仓库"}).getAttribute("href"), repository);
  await pane.getByText("开源组件与授权说明").click();
  assert.match(await pane.innerText(), /代码许可[\s\S]*仅限非商业使用/);
  assert.equal(await pane.getByRole("link", {name: "PolyForm Noncommercial 1.0.0"}).getAttribute("href"),
    "https://polyformproject.org/licenses/noncommercial/1.0.0.txt");
  await pane.getByText("Preact · MIT").waitFor();
  await pane.getByText(/第三方角色包素材/).waitFor();
  const check = pane.getByRole("checkbox", {name:"启动时自动检查更新"});
  const prepare = pane.getByRole("checkbox", {name:"空闲时自动更新"});
  const channel = pane.getByRole("button", {name:"更新渠道"});
  assert.equal(await check.isChecked(), false);
  assert.equal(await prepare.isChecked(), false);
  assert.equal(await channel.innerText(), "稳定版 (Stable)");
  assert.deepEqual(writes, []);
  await channel.click();
  await pane.getByRole("option", {name:/测试版/}).click();
  await check.check();
  await prepare.check();
  await t.waitFor(() => assert.deepEqual(writes, [{channel:"beta"}, {auto_check_enabled:true}, {auto_update_enabled:true}]));
  await page.getByRole("button", {name:"完成", exact:true}).click();
  await open();
  assert.equal(await check.isChecked(), true);
  assert.equal(await prepare.isChecked(), true);
  assert.equal(await channel.innerText(), "测试版 (Beta)");
  await pane.getByRole("button", {name:"检查更新"}).click();
  await pane.getByText("发现新版本").waitFor();
  assert.match(await pane.innerText(), /改善本地加载速度/);
  assert.match(await pane.innerText(), /2026/);
  assert.equal(await pane.getByRole("link", {name:"前往发布页"}).getAttribute("href"), release.url);
  assert.deepEqual(writes.at(-1), ["POST", "/api/about/check-update"]);
  assert.equal(await pane.getByRole("button", {name:/立即重启/}).count(), 0);
});

test("installed pack versions and repositories are informational and independent of framework updates", async t => {
  const {pane, open, writes} = await setup(t, {about:{pack_updates:[
    {id:"sample", version:"v1.2.3", update_repo:"example/sample", read_only:true},
    {id:"second", version:"", update_repo:"another/publisher", read_only:true},
  ]}});
  await open();
  const packs = pane.getByRole("list", {name:"已安装角色包"});
  const rows = await packs.getByRole("listitem").allTextContents();
  assert.equal(rows.length, 2);
  assert.match(rows[0], /sample.*v1\.2\.3.*example\/sample/);
  assert.match(rows[1], /second.*未标注版本.*another\/publisher/);
  assert.equal(await packs.locator("a,button,input,select").count(), 0);
  assert.equal(await pane.getByRole("link", {name:"打开 GitHub 仓库"}).getAttribute("href"), repository);
  assert.deepEqual(writes, []);
});

test("unbound repository is plain text; major updates only guide the user to the release", async t => {
  const unbound = await setup(t, {about:{repository:""}});
  await unbound.open();
  await unbound.pane.getByText(/尚未绑定公开仓库/).waitFor();
  assert.equal(await unbound.pane.getByRole("link").count(), 0);
  const manual = await setup(t, {about:{status:{...release, state:"manual", message:"请手动更新。"}}});
  await manual.open();
  await manual.pane.getByRole("link", {name:"前往发布页"}).waitFor();
  assert.equal(await manual.pane.getByRole("button", {name:/立即重启/}).count(), 0);
  assert.deepEqual(manual.writes, []);
});

test("a prepared update offers a non-blocking notification and waits for an explicit restart", async t => {
  const {page, pane, writes} = await setup(t, {about:{
    status:{...release, state:"ready", message:"新版本已就绪"},
    update_settings:{channel:"stable", auto_check_enabled:false, auto_update_enabled:true},
  }});
  await page.getByRole("button", {name:"查看更新"}).click();
  const apply = pane.getByRole("button", {name:"立即重启应用更新"});
  await apply.waitFor();
  assert.deepEqual(writes, []);
  await apply.click();
  await pane.getByText("正在重启…").waitFor();
  assert.deepEqual(writes, [["POST", "/api/about/apply-update"]]);
});

for (const permission of ["full_control", "chat_only"]) {
  test(`About remains read-only on ${permission} devices`, async t => {
    const {pane, open, writes} = await setup(t, {
      permission, viewport:{width:390, height:844}, hasTouch:true,
      about:{status:{...release, state:"ready", message:"新版本已就绪"},
        pack_updates:[{id:"sample", version:"v1.2.3", update_repo:"example/sample", read_only:true}]},
    });
    await open();
    await pane.getByText(/远程设备仅可查看/).waitFor();
    assert.doesNotMatch(await pane.innerText(), /example\/sample/);
    for (const name of ["检查更新", "更新渠道"]) assert.ok(await pane.getByRole("button", {name}).isDisabled());
    assert.equal(await pane.locator('input[type="checkbox"]:disabled').count(), 2);
    assert.equal(await pane.getByRole("button", {name:/立即重启/}).count(), 0);
    assert.deepEqual(writes, []);
  });
}

test("About and the full navigation fit all 40 palettes at desktop and touch sizes", async t => {
  const {page, pane, open} = await setup(t, {hasTouch:true, about:{
    character:{id:"pack_".repeat(12), name:"测试角色", source:"本地安装"},
    pack_updates:[{id:"pack_".repeat(12), version:"v1.2.3", update_repo:"example/" + "long".repeat(24), read_only:true}],
    status:{...release, state:"ready", message:"新版本已就绪", notes:"说明文本 " + "a".repeat(140)},
  }});
  await page.emulateMedia({reducedMotion:"reduce"});
  await open();
  await pane.getByText("开源组件与授权说明").click();
  await pane.getByRole("button", {name:"使用说明"}).click();
  for (const [width,height] of [[1440,900], [1024,768], [1920,900], [768,1024], [390,844], [360,844], [844,390]]) {
    await page.setViewportSize({width,height});
    const result = await page.evaluate(async () => {
      await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
      const root = document.documentElement;
      const dialog = document.querySelector(".apple-settings-dialog");
      const rail = dialog.querySelector(".settings-nav-rail");
      const selector = ".settings-content-pane,.settings-group,.apple-select-label,.settings-mobile-v2-tabs,.settings-mobile-nav,.settings-nav-item,.settings-mobile-v2-tab";
      // The base blue palette is the fallback, all remaining choices are CSS overlays.
      const styles = [...document.styleSheets].flatMap(sheet => [...sheet.cssRules].map(rule => rule.cssText)).join("");
      const accents = new Set(["apple_blue", ...Array.from(styles.matchAll(/data-accent="([^"]+)"/g), match => match[1])]);
      let count = 0;
      for (const uiStyle of ["classic", "ephemera", "porcelain", "starlight"]) {
        for (const theme of ["light", "dark"]) for (const accent of accents) {
          Object.assign(root.dataset, {uiStyle, theme, accent});
          count++;
          const items = [root, dialog, ...dialog.querySelectorAll(selector)];
          const clipped = items.find(node => node.clientWidth && (node.scrollWidth > node.clientWidth + 1 ||
            node.matches("button,.apple-select-label,.settings-mobile-nav") && node.scrollHeight > node.clientHeight + 1));
          if (clipped) return [uiStyle,theme,accent,clipped.className,clipped.clientWidth,clipped.scrollWidth,clipped.clientHeight,clipped.scrollHeight];
          if (innerWidth > 768 && innerHeight > 760 && (!rail.clientHeight || rail.scrollHeight > rail.clientHeight + 1))
            return [uiStyle,theme,accent,"rail",rail.clientHeight,rail.scrollHeight];
        }
      }
      return count;
    });
    assert.equal(result, 40, `overflow at ${width}×${height}: ${result}`);
  }
});
