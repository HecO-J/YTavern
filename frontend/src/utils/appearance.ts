import type { PortraitTheme, ThemePack, ThemeSettings, ThemesManifest } from "../types";
import { packAssetUrl } from "../services/apiAssets";

export const DEFAULT_APPEARANCE = {
  ui_style: "ephemera", font_size_px: 15, chat_max_width_px: 840, bubble_radius_px: 19,
  scrim_opacity: .88, bg_opacity: .92, bg_blur_px: 0,
} as const;

type Scene = Exclude<ThemeSettings["bg_mode"], "custom">;
const hasWallpaper = (mode: ThemeSettings["bg_mode"]) => mode === "studio" || mode === "wallpaper" || mode === "custom";

function scene(wallpaper: boolean, character: boolean): Scene {
  return character ? (wallpaper ? "studio" : "cutout") : (wallpaper ? "wallpaper" : "clean");
}

export function currentScene(settings?: ThemeSettings): Scene {
  const mode = settings?.bg_mode || "studio";
  // Previous desktop versions showed the Unity character over any selected background.
  const character = mode === "cutout" || (settings?.show_studio_cutout !== false
    && (mode === "studio" || settings?.avatar_adapter_id === "unity_stage" || settings?.avatar_adapter_id === "live2d_web"));
  return scene(hasWallpaper(mode), character);
}

export function selectedWallpaper(stored: string | undefined, pack: ThemePack | undefined, themes: ThemesManifest | null, characterId?: string) {
  const url = packAssetUrl(stored, characterId);
  // A wallpaper chosen from this gallery can also be the other mode's default.
  if (url && pack?.alt_wallpapers?.some(w => w.url === url)) return url;
  if (!url || themes?.packs.some(p => p.wallpaper_url === url)) return pack?.wallpaper_url || "";
  return url;
}

export function portraitOptions(themes: ThemesManifest | null, defaultUrl: string) {
  return [
    {id: "cutout", label: "角色立绘", url: defaultUrl},
    ...(themes?.portrait_themes || []).map(item => ({
      id: item.id, label: item.outfit_name || item.name, url: item.portrait_url,
    })),
    {id: "waist", label: "半身 Q 版立绘", url: themes?.shared?.pet_waist_url || ""},
    {id: "chibi", label: "Q 版全身站姿", url: themes?.shared?.chibi_url || ""},
    ...(themes?.custom_portraits || []),
  ].filter(item => item.url);
}

/** Switch the visible illustration and palette together. The last 3D outfit stays available. */
export function portraitThemePatch(theme: PortraitTheme | null, pack?: ThemePack): Partial<ThemeSettings> {
  return {
    avatar_adapter_id: "portrait_2d", bg_mode: "studio", show_studio_cutout: true,
    portrait_2d_url: theme?.portrait_url || "", bg_image_url: theme?.wallpaper_url || "",
    accent_color_id: theme?.accent_color_id || "apple_blue", bg_focal: theme?.focalPoint || pack?.focalPoint || "50% 45%",
    ...(theme && {appearance: theme.themeMode}),
  };
}
