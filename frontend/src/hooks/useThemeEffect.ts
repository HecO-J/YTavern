import { writeProfileItem } from "../utils/profileStorage";
import { useEffect, useLayoutEffect, useState } from "preact/hooks";
import type { ChatLayoutMode, ThemeSettings, UserConfig } from "../types";
import { DEFAULT_APPEARANCE } from "../utils/appearance";
import {syncTrayPalette} from "../utils/desktopBridge";
import { runSafeViewTransition } from "../utils/viewTransition";

const DAY_START = 7;
const NIGHT_START = 19;

export function resolveAppearanceMode(appearance: ThemeSettings["appearance"], now = new Date()): "light" | "dark" {
  if (appearance === "dark" || appearance === "light") return appearance;
  if (appearance === "day_night") return now.getHours() >= DAY_START && now.getHours() < NIGHT_START ? "light" : "dark";
  if (window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches) return "dark";
  return "light";
}

function useLocalDayNight(enabled: boolean) {
  const [mode, setMode] = useState(() => resolveAppearanceMode("day_night"));
  useLayoutEffect(() => {
    if (!enabled) return;
    let timer: number;
    let disposed = false;
    let current = resolveAppearanceMode("day_night");
    setMode(current);
    const sync = () => {
      window.clearTimeout(timer);
      const now = new Date();
      const nextMode = resolveAppearanceMode("day_night", now);
      if (current !== nextMode) {
        current = nextMode;
        runSafeViewTransition(() => { if (!disposed) setMode(current); });
      }
      // Use local wall time, including the next morning across daylight saving changes.
      const next = new Date(now);
      const hour = now.getHours();
      next.setHours(hour < DAY_START ? DAY_START : hour < NIGHT_START ? NIGHT_START : 24 + DAY_START, 0, 0, 0);
      timer = window.setTimeout(sync, next.getTime() - now.getTime());
    };
    sync();
    document.addEventListener("visibilitychange", sync);
    window.addEventListener("desktopvisibilitychange", sync);
    window.addEventListener("focus", sync);
    window.addEventListener("pageshow", sync);
    return () => {
      disposed = true;
      window.clearTimeout(timer);
      document.removeEventListener("visibilitychange", sync);
      window.removeEventListener("desktopvisibilitychange", sync);
      window.removeEventListener("focus", sync);
      window.removeEventListener("pageshow", sync);
    };
  }, [enabled]);
  return mode;
}

export function useThemeEffect(config: UserConfig | null, layoutOverride?: ChatLayoutMode) {
  const appearance = config?.theme_settings.appearance || "light";
  const uiStyle = config?.theme_settings.ui_style || DEFAULT_APPEARANCE.ui_style;
  const topBarStyle = config?.theme_settings.top_bar_style || "pinned";
  const chatLayoutMode = layoutOverride || config?.theme_settings.chat_layout_mode || "bubble";
  const [systemMode, setSystemMode] = useState(() => resolveAppearanceMode("system"));
  const dayNightMode = useLocalDayNight(appearance === "day_night");
  const mode = appearance === "day_night" ? dayNightMode : appearance === "system" ? systemMode : appearance;
  useLayoutEffect(() => {
    if (appearance !== "system") return;
    const media = window.matchMedia("(prefers-color-scheme: dark)");
    const changed = () => setSystemMode(media.matches ? "dark" : "light");
    changed();
    media.addEventListener("change", changed);
    return () => media.removeEventListener("change", changed);
  }, [appearance]);
  // Wallpaper variables live on the image layer so a child measuring layout
  // before this effect cannot start a transition from the fallback opacity.
  useLayoutEffect(() => {
    if (!config) return;
    const t = config.theme_settings;
    const root = document.documentElement;
    root.dataset.theme = mode;
    root.dataset.accent = t.accent_color_id || "apple_blue";
    root.dataset.uiStyle = uiStyle;
    root.dataset.topBar = t.top_bar_style || "pinned";
    root.dataset.layout = chatLayoutMode;
    root.style.setProperty("--bubble-opacity", String(Math.min(.96, Math.max(.78, t.scrim_opacity ?? DEFAULT_APPEARANCE.scrim_opacity))));
    root.style.setProperty("--cutout-opacity", String(t.cutout_opacity ?? 1.0));
    root.style.setProperty("--cutout-scale", `${Number(t.cutout_scale ?? 70)}vh`);
    root.style.setProperty(
        "--chat-max-width",
        Number(t.chat_max_width_px) >= 1400 ? "100%" : `${Number(t.chat_max_width_px || DEFAULT_APPEARANCE.chat_max_width_px)}px`
    );
    root.style.setProperty("--bubble-radius", `${Number(t.bubble_radius_px ?? DEFAULT_APPEARANCE.bubble_radius_px)}px`);
    root.style.setProperty("--chat-font-size", `${Number(t.font_size_px ?? DEFAULT_APPEARANCE.font_size_px)}px`);
    root.style.setProperty("--mascot-size", `${Number(t.corner_mascot_size ?? 112)}px`);
  }, [config?.theme_settings, mode, chatLayoutMode]);
  const accent = config?.theme_settings.accent_color_id;
  useEffect(() => {
    if (!config) return;
    try {
      writeProfileItem(localStorage, "ytavern_appearance", appearance);
      writeProfileItem(localStorage, "ytavern_accent", accent || "apple_blue");
      writeProfileItem(localStorage, "ytavern_ui_style", uiStyle);
      writeProfileItem(localStorage, "ytavern_top_bar_style", topBarStyle);
    } catch {
      // ignore storage restrictions
    }
  }, [!!config, appearance, accent, uiStyle, topBarStyle, chatLayoutMode]);
  useEffect(()=>{
    if (!config) return;
    syncTrayPalette();
    window.addEventListener("pywebviewready",syncTrayPalette);
    return ()=>window.removeEventListener("pywebviewready",syncTrayPalette);
  },[!!config,mode,accent,uiStyle]);
  return mode;
}
