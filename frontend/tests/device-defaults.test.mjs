import assert from "node:assert/strict";
import test from "node:test";
import {openApp, selectSettingsTab} from "./support/browser.mjs";

test("manual stage and speech choices can return to automatic settings", async t => {
  const config = {
    theme_settings: {avatar_adapter_id:"portrait_2d", stage_quality_auto:true, stage_quality_preset:"eco30"},
    voice_settings: {tts_engine:"auto", auto_play_adaptive:true, auto_play:false, speed_multiplier:1},
  };
  const health = {tts_ready:false, tts_requested_engine:"auto", is_ascii_path:true,
    tts_engines:{cosyvoice3:{installed:false}, gsv:{installed:false}}};
  const page = await openApp(t, {api(url, req) {
    if (url.pathname === "/api/health") return {json:health};
    if (url.pathname === "/api/voice/engine") {
      config.voice_settings.tts_engine = health.tts_requested_engine = req.postDataJSON().engine;
      return {json:{ok:true, health, engine:"none"}};
    }
    if (url.pathname === "/api/config") {
      if (req.method() === "PATCH") {
        const patch = req.postDataJSON();
        Object.assign(config.theme_settings, patch.theme_settings);
        Object.assign(config.voice_settings, patch.voice_settings);
        if (config.theme_settings.stage_quality_auto) config.theme_settings.stage_quality_preset = "eco30";
        if (config.voice_settings.auto_play_adaptive) config.voice_settings.auto_play = false;
      }
      return {json:config};
    }
  }});
  await page.locator(".top-settings").click();
  await selectSettingsTab(page,"stage");
  const quality=page.getByLabel("舞台画质",{exact:true});
  await page.getByText(/720p · 30 帧/).waitFor();
  await quality.click();
  await page.getByRole("option",{name:/超清 2K/}).click();
  await t.waitFor(()=>assert.equal(config.theme_settings.stage_quality_auto,false));
  assert.equal(config.theme_settings.stage_quality_preset,"uhd2k");
  await quality.click();
  await page.getByRole("option",{name:"按设备自动选择"}).click();
  await t.waitFor(()=>assert.equal(config.theme_settings.stage_quality_auto,true));
  await page.getByText(/720p · 30 帧/).waitFor();
  await selectSettingsTab(page,"voice");
  const engines = page.locator(".voice-engine-options");
  await engines.getByRole("button",{name:/关闭（纯文字）/}).click();
  await t.waitFor(()=>assert.equal(config.voice_settings.tts_engine,"none"));
  await engines.getByRole("button",{name:/自动选择/}).click();
  await t.waitFor(()=>assert.equal(config.voice_settings.tts_engine,"auto"));
  const play = page.getByRole("checkbox",{name:"自动朗读",exact:true});
  await play.check();
  await t.waitFor(()=>assert.equal(config.voice_settings.auto_play_adaptive,false));
  assert.equal(config.voice_settings.auto_play,true);
  await page.getByRole("button",{name:"恢复设备推荐的朗读方式"}).click();
  await t.waitFor(()=>assert.equal(config.voice_settings.auto_play_adaptive,true));
  await page.getByText(/已按设备改为手动朗读/).waitFor();
  assert.equal(await play.isChecked(),false);
});
