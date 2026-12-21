import assert from "node:assert/strict";
import {existsSync} from "node:fs";
import {spawnSync} from "node:child_process";
import {fileURLToPath} from "node:url";
import test from "node:test";
import {openApp} from "./support/browser.mjs";

function attachBridge() {
  window.pywebview={api:{
    get_window_state:async()=>({mode:"main",always_on_top:false}),
    set_tray_palette:async p=>{window.trayTheme={palette:p,mode:document.documentElement.dataset.theme};return {ok:true};},
  }};
  window.dispatchEvent(new Event("pywebviewready"));
}

function contrast(a,b) {
  function lum(color) {
    const rgb=Buffer.from(color.slice(1),"hex");
    return [...rgb].reduce((sum,byte,i)=>{
      const v=byte/255;
      return sum+[.2126,.7152,.0722][i]*(v<=.04045?v/12.92:((v+.055)/1.055)**2.4);
    },0);
  }
  const [low,high]=[lum(a),lum(b)].sort((x,y)=>x-y);
  return (high+.05)/(low+.05);
}

function checkPalette(palette, name) {
  assert.deepEqual(Object.keys(palette).sort(),["accent","hover","line","muted","surface","text"]);
  assert.ok(Object.values(palette).every(c=>/^#[\da-f]{6}$/i.test(c)));
  assert.notEqual(palette.hover,palette.surface);
  for (const ink of [palette.text,palette.muted]) {
    for (const bg of [palette.surface,palette.hover]) {
      const ratio=contrast(ink,bg);
      assert.ok(ratio>=4.5, `${name} ${ink} on ${bg} has contrast ${ratio.toFixed(2)}`);
    }
  }
}

test("every style keeps ten distinct readable tray palettes after conversion to 8-bit RGB",async t=>{
  const page=await openApp(t,{desktop:true});
  await page.evaluate(attachBridge);
  for(const style of ["ephemera","classic","porcelain","starlight"]){
    const palettes=[];
    for(const mode of ["light","dark"]){
      for(const accent of ["apple_blue","yousa_gold","crimson","sage","indigo"]){
        await page.evaluate(({style,mode,accent})=>{
          Object.assign(document.documentElement.dataset,{uiStyle:style,theme:mode,accent});
          window.trayTheme=null;
          window.dispatchEvent(new Event("pywebviewready"));
        },{style,mode,accent});
        await page.waitForFunction(()=>window.trayTheme);
        const {palette}=await page.evaluate(()=>window.trayTheme);
        checkPalette(palette,`${style} ${mode} ${accent}`);
        palettes.push(palette);
      }
    }
    assert.equal(new Set(palettes.map(p=>p.accent)).size,10,style);
    assert.equal(new Set(palettes.map(p=>p.surface)).size,10,style);
  }
});

test("desktop receives the rendered menu palette for five accents in both system appearances", async t=>{
  const theme={appearance:"system",accent_color_id:"apple_blue",bg_mode:"plain"};
  const page=await openApp(t,{desktop:true,api(url){
    if(url.pathname==="/api/config") return {json:{theme_settings:theme,voice_settings:{}}};
  }});
  const palettes=[];
  for(const accent of ["apple_blue","yousa_gold","crimson","sage","indigo"]){
    theme.accent_color_id=accent;
    await page.reload();
    await page.waitForFunction(id=>document.documentElement.dataset.accent===id,accent);
    // Simulate WebView2 injecting its bridge after the config response.
    await page.evaluate(attachBridge);
    for(const mode of ["light","dark"]){
      await page.emulateMedia({colorScheme:mode});
      await page.waitForFunction(m=>window.trayTheme?.mode===m,mode);
      const {palette}=await page.evaluate(()=>window.trayTheme);
      checkPalette(palette,`${mode} ${accent}`);
      palettes.push(palette);
    }
  }
  assert.equal(new Set(palettes.map(p=>p.accent)).size,10);
  assert.equal(new Set(palettes.map(p=>p.surface)).size,10);
  for(const [mode,opposite] of [["light","dark"],["dark","light"]]){
    theme.appearance=mode;
    await page.emulateMedia({colorScheme:opposite});
    await page.reload();
    await page.waitForFunction(m=>document.documentElement.dataset.theme===m,mode);
    await page.evaluate(attachBridge);
    await page.waitForFunction(m=>window.trayTheme?.mode===m,mode);
    const actual=await page.evaluate(()=>window.trayTheme.palette);
    assert.deepEqual(actual,palettes[mode==="light"?8:9]);
  }
  const repo=fileURLToPath(new URL("../../",import.meta.url));
  const python=fileURLToPath(new URL("../../.venv/Scripts/python.exe",import.meta.url));
  if(process.platform==="win32" && existsSync(python)){
    const available=spawnSync(python,["-B","-c","import pystray"],{cwd:repo});
    if(available.status===0){
      const result=spawnSync(python,["-B","-X","utf8","-m","tools.test_desktop_tray"],{
        cwd:repo,input:JSON.stringify(palettes),encoding:"utf8",timeout:35000});
      assert.equal(result.status,0,result.stderr || result.error?.message);
    }
  }
});
