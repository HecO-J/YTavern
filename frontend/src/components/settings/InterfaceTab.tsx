import { useEffect, useRef, useState } from "preact/hooks";
import { api } from "../../services/api";
import { useImageSelection } from "../../hooks/useImageSelection";
import { DEFAULT_APPEARANCE, currentScene, selectedWallpaper } from "../../utils/appearance";
import { resolveAppearanceMode } from "../../hooks/useThemeEffect";
import { runSafeViewTransition } from "../../utils/viewTransition";
import { activeCharacterSignal, captureCharacterContext, configSignal, patchVisualConfigOptimistic } from "../../state/appStore";
import type {
  ChatLayoutMode,
  SingingBarAnchor,
  ThemePack,
  ThemeSettings,
  ThemesManifest,
  TopBarStyle,
  UiStyleId,
  WallpaperOption,
} from "../../types";
import { uiError } from "../../utils/uiError";
import { AppleSelect } from "../AppleSelect";
import { TermTip } from "../TermTip";
import { UiIcon } from "../UiIcon";
import type { SettingsTabContextProps } from "./SettingsShared";

interface InterfaceTabProps extends SettingsTabContextProps {
  ready: boolean;
  page: "interface" | "background";
  themes: ThemesManifest | null;
  activePack?: ThemePack;
  onThemesUpdated: (th: ThemesManifest) => void;
}

const UI_STYLES: ReadonlyArray<{ id: UiStyleId; name: string; note: string }> = [
  { id: "classic", name: "清朗", note: "简洁明快 · 宋体标题" },
  { id: "porcelain", name: "青瓷", note: "宣纸微纹 · 墨青暖漆" },
  { id: "starlight", name: "琉璃", note: "液态玻璃 · 光学折射" },
  { id: "ephemera", name: "素笺", note: "古铜画框 · 朱砂印章" },
];

const ACCENTS = [
  { id: "apple_blue", label: "鸢羽蓝", color: "#245e73" },
  { id: "yousa_gold", label: "麦穗金", color: "#92662b" },
  { id: "crimson", label: "海棠红", color: "#a15a64" },
  { id: "sage", label: "雨竹青", color: "#467963" },
  { id: "indigo", label: "薄暮靛", color: "#676490" },
] as const;

const MODES = [
  { id: "light", label: "浅色" },
  { id: "dark", label: "深色" },
  { id: "system", label: "跟随系统" },
  { id: "day_night", label: "昼夜氛围" },
] as const;

const LAYOUT_MODES: ReadonlyArray<{ id: ChatLayoutMode; label: string }> = [
  { id: "bubble", label: "常规气泡" },
  { id: "galgame", label: "剧场字幕" },
];

const TOP_BAR_STYLES: ReadonlyArray<{ id: TopBarStyle; label: string }> = [
  { id: "pinned", label: "贴顶通栏" },
  { id: "floating", label: "悬浮顶栏" },
];

const SINGING_ANCHORS: ReadonlyArray<{ value: SingingBarAnchor; label: string; hint: string }> = [
  { value: "composer", label: "输入框上方（默认）", hint: "常规聊天流内完整显示歌词与进度" },
  { value: "top_center", label: "顶端居中（胶囊）", hint: "贴合在顶栏正下方，点击可展开歌词" },
  { value: "top_left", label: "左上角", hint: "停靠在画面左上角" },
  { value: "top_right", label: "右上角", hint: "停靠在画面右上角" },
  { value: "bottom_left", label: "左下角", hint: "停靠在画面左下角" },
  { value: "bottom_right", label: "右下角", hint: "自动避让右下角形象按钮" },
];

const SLIDERS = [
  { key: "font_size_px", label: "正文字号", min: 13, max: 22, step: 1, unit: "px" },
  { key: "chat_max_width_px", label: "聊天列宽", min: 560, max: 1400, step: 20, unit: "px" },
  { key: "bubble_radius_px", label: "气泡圆角", min: 8, max: 26, step: 1, unit: "px" },
  { key: "scrim_opacity", label: "气泡底色浓度", min: .78, max: .96, step: .02, unit: "%", term: "scrim_opacity" as const },
  { key: "bg_opacity", label: "壁纸浓度", min: .1, max: 1, step: .05, unit: "%" },
  { key: "bg_blur_px", label: "壁纸虚化", min: 0, max: 28, step: 1, unit: "px" },
] as const;

export function InterfaceTab({ ready, page, config, themes, activePack, updateCfg, flashStatus, onThemesUpdated }: InterfaceTabProps) {
  const current = captureCharacterContext();
  const [ts, setTs] = useState(config.theme_settings);
  const character = activeCharacterSignal.value;
  const shared = !themes?.pack_id || themes.pack_id === character?.id ? themes?.shared : null;
  const mascotOptions = ([
    { value: "chibi", label: "Q 版全身小人", url: shared?.chibi_url },
    { value: "waist", label: "半身立绘挂件", url: shared?.pet_waist_url },
    { value: "cutout", label: "完整抠图立绘", url: character?.cutout_image_url || shared?.cutout_url },
  ] as const).filter(option => option.url?.trim());
  const available = !!character?.corner_mascot_enabled && mascotOptions.length > 0;
  const mascotVisible = available && ts.show_corner_mascot && mascotOptions.some(item => item.value === ts.corner_mascot_type);
  const [uploading, setUploading] = useState(false);
  const selection = useImageSelection();
  const pending = useRef(0);
  useEffect(() => { if (!pending.current) setTs(config.theme_settings); }, [config.theme_settings]);

  function save(patch: Partial<ThemeSettings>, packId?: string) {
    if (!current()) return;
    if (patch.bg_image_url !== undefined || patch.bg_mode !== undefined) selection.current++;
    setTs(prev => ({ ...prev, ...patch }));
    const isInstantVisual =
      patch.ui_style !== undefined ||
      patch.appearance !== undefined ||
      patch.accent_color_id !== undefined ||
      patch.chat_layout_mode !== undefined ||
      patch.top_bar_style !== undefined ||
      patch.singing_bar_anchor !== undefined;
    pending.current++;
    const change = { theme_settings: patch, ...(packId ? { active_theme_id: packId } : {}) };
    // The shared visual queue rebases newer previews on the last confirmed
    // configuration and owns rollback for this workspace generation.
    const save = isInstantVisual && !packId ? patchVisualConfigOptimistic(change, current) : updateCfg(change);
    void save.catch(err => {
      if (!current()) return;
      flashStatus(uiError("外观设置未能保存。", err));
    }).finally(() => {
      if (--pending.current === 0 && current() && configSignal.value) setTs(configSignal.value.theme_settings);
    });
  }

  const mode = currentScene(ts);
  const characterVisible = mode === "studio" || mode === "cutout";
  const currentUrl = selectedWallpaper(ts.bg_image_url, activePack, themes, config.active_character_id);
  const selectedUrl = mode === "cutout" || mode === "clean" ? "" : currentUrl;
  const options: WallpaperOption[] = [];
  function add(option: WallpaperOption) {
    if (!options.some(o => o.url === option.url)) options.push(option);
  }
  if (activePack?.wallpaper_url) add({
    id: "pack_main", label: activePack.wallpaper_label || activePack.name + "默认壁纸", url: activePack.wallpaper_url,
    thumbnail_url: activePack.thumbnail_url, focalPoint: activePack.focalPoint,
  });
  for (const w of activePack?.alt_wallpapers || []) if (w.url) add(w);
  add({ id: "clean", label: "纯色", url: "" });
  for (const w of themes?.custom_wallpapers || []) add(w);
  const portraitThemes = themes?.portrait_themes || [];
  const themedWall = portraitThemes.find(item => item.wallpaper_url === currentUrl);
  if (themedWall) add({
    id: themedWall.id, label: themedWall.name, url: currentUrl,
    thumbnail_url: themedWall.wallpaper_thumbnail_url, focalPoint: themedWall.focalPoint,
  });
  if (currentUrl) add({ id: "saved", label: "已保存的壁纸", url: currentUrl });

  function chooseWallpaper(w: WallpaperOption) {
    const custom = themes?.custom_wallpapers?.some(item => item.url === w.url);
    save({
      bg_image_url: w.id === "pack_main" ? "" : w.url,
      bg_focal: w.focalPoint || activePack?.focalPoint || "50% 50%",
      bg_mode: w.url ? (characterVisible ? "studio" : custom ? "custom" : "wallpaper") : (characterVisible ? "cutout" : "clean"),
      show_studio_cutout: characterVisible,
    });
  }

  async function upload(file: File) {
    const revision = ++selection.current;
    setUploading(true);
    try {
      const result = await api.uploadWallpaper(file, config.active_character_id);
      const url = result.url || ("bg_image_url" in result && typeof result.bg_image_url === "string" ? result.bg_image_url : "");
      if (url && revision === selection.current) save({ bg_mode: characterVisible ? "studio" : "custom", show_studio_cutout: characterVisible, bg_image_url: url, bg_focal: "50% 50%" });
      onThemesUpdated(await api.getThemes());
      flashStatus("壁纸已上传");
    } catch (err) { flashStatus(uiError("上传失败，请重试。", err)); }
    finally { setUploading(false); }
  }

  function sliders(group: "reading" | "wallpaper") {
    return <div class="form-grid interface-sliders">{SLIDERS.filter(sp => sp.key.startsWith("bg_") === (group === "wallpaper")).map(sp => {
      const val = Number(ts[sp.key] ?? DEFAULT_APPEARANCE[sp.key]);
      const label = sp.unit === "%" ? Math.round(val * 100) + "%" : sp.key === "chat_max_width_px" && val >= 1400 ? "全宽" : val + " px";
      return <label class="field-label reading-slider" key={sp.key}>
        <span>{"term" in sp ? <TermTip id={sp.term} /> : sp.label}<output>{label}</output></span>
        <input aria-label={sp.label} aria-valuetext={label} type="range" min={sp.min} max={sp.max} step={sp.step} value={val}
          onInput={e => { const value = Number(e.currentTarget.value); setTs(prev => ({ ...prev, [sp.key]: value })); }}
          onChange={e => save({ [sp.key]: Number(e.currentTarget.value) })} />
      </label>;
    })}</div>;
  }

  const activeUiStyle: UiStyleId = ts.ui_style || DEFAULT_APPEARANCE.ui_style;
  const activeLayoutMode: ChatLayoutMode = ts.chat_layout_mode || "bubble";
  const activeTopBarStyle: TopBarStyle = ts.top_bar_style || "pinned";
  const activeSingingAnchor: SingingBarAnchor = ts.singing_bar_anchor || "composer";

  return <>
    {page === "interface" && <section class="settings-group appearance-group">
      <h3 class="section-heading">界面外观</h3>
      <p class="panel-note">界面主题适用于所有角色。明暗模式与配色随角色保存。</p>
      <div class="ui-style-grid" role="group" aria-label="界面主题">
        {UI_STYLES.map((style) => {
          const active = activeUiStyle === style.id;
          return (
            <button
              key={style.id}
              type="button"
              class={`ui-style-card is-${style.id}${active ? " is-active" : ""}`}
              aria-pressed={active}
              onClick={() => {
                if (active) return;
                runSafeViewTransition(() => {
                  document.documentElement.dataset.uiStyle = style.id;
                  save({ ui_style: style.id });
                });
              }}
            >
              <span class={`ui-style-preview preview-${style.id}`} aria-hidden="true">
                <i class="pv-bar" />
                <i class="pv-b1" />
                <i class="pv-b2" />
              </span>
              <span class="ui-style-meta">
                <strong>{style.name}</strong>
                <small>{style.note}</small>
              </span>
            </button>
          );
        })}
      </div>
      <div class="appearance-row"><span>明暗模式</span><div class="choice-strip appearance-modes" role="group" aria-label="明暗模式">
        {MODES.map(m => <button key={m.id} type="button" aria-pressed={(ts.appearance || "light") === m.id}
          title={m.id === "day_night" ? "按本地时间自动切换浅色和深色" : undefined}
          onClick={() => {
            const nextResolved = resolveAppearanceMode(m.id);
            runSafeViewTransition(() => {
              document.documentElement.dataset.theme = nextResolved;
              save({ appearance: m.id });
            });
          }}>{m.label}</button>)}
      </div>
        {ts.appearance === "day_night" && <span class="layout-inline-hint">
          本地时间 07:00 切换浅色，19:00 切换深色。默认壁纸随之切换，手选壁纸和纯色保持不变。
        </span>}
      </div>
      {(themes?.packs.length ?? 0) > new Set(themes?.packs.map(p => p.themeMode)).size &&
        <label class="field-label"><span>角色皮肤包</span><AppleSelect ariaLabel="角色皮肤包" value={activePack?.id || ""}
          options={(themes?.packs || []).map(p => ({ value: p.id, label: p.name }))} onChange={id => {
            const pack = themes?.packs.find(p => p.id === id);
            if (pack) save({ appearance: pack.themeMode, bg_image_url: "", bg_focal: pack.focalPoint }, id);
          }} /></label>}
      <div class="appearance-row"><span>主题配色</span><div class="accent-swatch-row" role="group" aria-label="主题配色">
        {ACCENTS.map(c => <button key={c.id} type="button" class="accent-swatch" aria-pressed={(ts.accent_color_id || "apple_blue") === c.id}
          onClick={() => save({ accent_color_id: c.id })}><i class="swatch-dot" style={{ background: c.color }} aria-hidden="true" />{c.label}</button>)}
      </div></div>
      {activeUiStyle === "ephemera" && (ts.accent_color_id || "apple_blue") === "apple_blue" &&
        <p class="panel-note">素笺搭配鸢羽蓝时，印章与主按钮保留朱红色。</p>}
    </section>}

    {page === "background" && <section class="settings-group">
      <header class="panel-heading"><h3 class="section-heading">壁纸</h3>
        <label class="file-btn wallpaper-upload"><UiIcon name="upload" />{uploading ? "上传中…" : "上传壁纸"}
          <input class="visually-hidden" type="file" accept="image/png,image/jpeg,image/webp" disabled={uploading}
            onChange={e => { const file = e.currentTarget.files?.[0]; e.currentTarget.value = ""; if (file) void upload(file); }} />
        </label>
      </header>
      <div class="wallpaper-gallery" role="group" aria-label="选择壁纸">
        {options.map(w => <button type="button" key={w.url} class="wallpaper-choice" aria-pressed={w.url === selectedUrl}
          onClick={() => chooseWallpaper(w)}>
          <span class="wallpaper-preview">{w.url && <img src={w.thumbnail_url || w.url} alt="" loading="lazy" decoding="async" />}</span>
          <span class="wallpaper-caption"><span>{w.label}</span>{w.url === selectedUrl && <UiIcon name="check" />}</span>
        </button>)}
      </div>
      <div class="form-grid">
        <label class="field-label">
          <span>背景样式</span>
          <AppleSelect
            ariaLabel="背景样式"
            value={mode}
            options={[
              { value: "studio", label: "壁纸和立绘" },
              { value: "wallpaper", label: "只看壁纸" },
              { value: "cutout", label: "只看立绘" },
              { value: "clean", label: "纯色" },
            ]}
            onChange={v => save({ bg_mode: v as ThemeSettings["bg_mode"], show_studio_cutout: v === "studio" || v === "cutout" })}
          />
        </label>
        <label class="field-label">
          <span>壁纸大小</span>
          <AppleSelect
            ariaLabel="壁纸大小"
            value={ts.bg_fit}
            options={[
              { value: "cover", label: "铺满窗口" },
              { value: "contain", label: "显示全图" },
            ]}
            onChange={(v) => save({ bg_fit: v as ThemeSettings["bg_fit"] })}
          />
        </label>
      </div>
      {sliders("wallpaper")}
      {activePack?.credit && <details class="art-credits"><summary>素材与致谢</summary><p>{activePack.credit}</p></details>}
    </section>}

    {ready && page === "interface" && <>
      <section class="settings-group">
        <h3 class="section-heading">主界面布局</h3>
        <div class="appearance-row">
          <span>对话形式</span>
          <div class="choice-strip" role="group" aria-label="对话形式">
            {LAYOUT_MODES.map((m) => (
              <button
                key={m.id}
                type="button"
                aria-pressed={activeLayoutMode === m.id}
                onClick={() => save({ chat_layout_mode: m.id })}
              >
                {m.label}
              </button>
            ))}
          </div>
          <span class="layout-inline-hint">（可切换 <TermTip id="galgame_mode" />，快捷键 Alt+G）</span>
        </div>
        <div class="appearance-row">
          <span>顶栏样式</span>
          <div class="choice-strip" role="group" aria-label="顶栏样式">
            {TOP_BAR_STYLES.map((m) => (
              <button
                key={m.id}
                type="button"
                aria-pressed={activeTopBarStyle === m.id}
                onClick={() => save({ top_bar_style: m.id })}
              >
                {m.label}
              </button>
            ))}
          </div>
          <span class="layout-inline-hint">窄屏与迷你窗自动平铺</span>
        </div>
        <label class="field-label">
          <span>歌曲播放器位置（演唱时也可直接拖动吸附）</span>
          <AppleSelect
            ariaLabel="歌曲播放器位置"
            value={activeSingingAnchor}
            options={SINGING_ANCHORS.map((a) => ({ value: a.value, label: a.label, hint: a.hint }))}
            onChange={(v) => save({ singing_bar_anchor: v as SingingBarAnchor })}
          />
        </label>
      </section>

      <section class="settings-group">
        <h3 class="section-heading">阅读排版</h3>
        {sliders("reading")}
      </section>

      <section class="settings-group">
        <header class="panel-heading">
          <h3 class="section-heading">角落小人</h3>
          <label class="live-switch mascot-head-switch">
            <span>显示角落小人</span>
            <input
              type="checkbox"
              checked={mascotVisible}
              disabled={!available}
              aria-describedby={available ? undefined : "mascot-unavailable"}
              onChange={(e) => save({
                show_corner_mascot: e.currentTarget.checked,
                corner_mascot_type: mascotOptions.find(item => item.value === ts.corner_mascot_type)?.value ?? mascotOptions[0].value,
              })}
            />
          </label>
        </header>

        {!available && <p class="panel-note" id="mascot-unavailable">当前角色包没有提供角落小人。</p>}
        {mascotVisible && (
          <>
            <div class="check-options">
              <label>
                <input
                  type="checkbox"
                  checked={Boolean(ts.corner_mascot_stroll)}
                  onChange={(e) => save({ corner_mascot_stroll: e.currentTarget.checked })}
                />
                空闲时走动
              </label>
            </div>
            <div class="form-grid">
              <label class="field-label">
                <span>小人造型</span>
                <AppleSelect
                  ariaLabel="小人造型"
                  value={ts.corner_mascot_type}
                  options={mascotOptions}
                  onChange={(v) => save({ corner_mascot_type: v as ThemeSettings["corner_mascot_type"] })}
                />
              </label>
              <label class="field-label">
                <span>停靠位置</span>
                <AppleSelect
                  ariaLabel="停靠位置"
                  value={ts.corner_mascot_side}
                  options={[
                    { value: "right", label: "右下角" },
                    { value: "left", label: "左下角" },
                  ]}
                  onChange={(v) => save({ corner_mascot_side: v as ThemeSettings["corner_mascot_side"] })}
                />
              </label>
              <label class="field-label">
                <span>小人大小 ({ts.corner_mascot_size}px)</span>
                <input
                  type="range"
                  min="64"
                  max="220"
                  step="4"
                  value={ts.corner_mascot_size}
                  onInput={e => setTs({ ...ts, corner_mascot_size: Number(e.currentTarget.value) })}
                  onChange={e => save({ corner_mascot_size: Number(e.currentTarget.value) })}
                />
              </label>
            </div>
          </>
        )}
      </section>
    </>}
  </>;
}
