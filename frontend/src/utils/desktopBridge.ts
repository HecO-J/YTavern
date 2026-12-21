export interface DesktopState {
  mode: "main" | "mini";
  always_on_top: boolean;
  tray_hidden?: boolean;
  minimized?: boolean;
}

interface DesktopApi {
  set_tray_palette?(palette: Record<string, string>): Promise<{ok: boolean}>;
  report_companion_status?(micActive: boolean, visionActive: boolean): Promise<{ok: boolean}>;
  get_window_state(): Promise<DesktopState>;
  toggle_mini_mode(): Promise<DesktopState>;
  set_always_on_top(enabled: boolean): Promise<DesktopState>;
  minimize_to_tray(): Promise<{ok: boolean}>;
  confirm_hide_to_tray?(): Promise<{ok: boolean}>;
  open_logs_dir(): Promise<{ok: boolean}>;
  restart_stage(): Promise<unknown>;
  quit_app(): Promise<{ok: boolean}>;
}

let trayThemeWrite: Promise<unknown> = Promise.resolve();

// WebView2 may expose its bridge after the first paint. Resolve the same CSS
// tokens the browser paints, including OKLCH and translucent separators.
export function syncTrayPalette() {
  const api = getDesktopApi();
  if (!api?.set_tray_palette) return;
  const ctx = document.createElement("canvas").getContext("2d", {willReadFrequently: true});
  if (!ctx) return;
  const css = getComputedStyle(document.documentElement);
  const canvasBg = css.getPropertyValue("--bg-canvas").trim() || "#f8f7f1";
  const tokens = {
    surface: "--tray-surface", text: "--text-primary", muted: "--tray-muted",
    hover: "--accent-soft", accent: "--accent-primary", line: "--border-strong",
  };
  const surface = css.getPropertyValue(tokens.surface).trim();
  const palette: Record<string, string> = {};
  for (const [key, token] of Object.entries(tokens)) {
    ctx.clearRect(0, 0, 1, 1);
    ctx.fillStyle = canvasBg;
    ctx.fillRect(0, 0, 1, 1);
    ctx.fillStyle = surface;
    ctx.fillRect(0, 0, 1, 1);
    ctx.fillStyle = css.getPropertyValue(token).trim();
    ctx.fillRect(0, 0, 1, 1);
    const [r, g, b] = ctx.getImageData(0, 0, 1, 1).data;
    palette[key] = "#" + [r, g, b].map(v => v.toString(16).padStart(2, "0")).join("");
  }
  trayThemeWrite = trayThemeWrite.then(() => api.set_tray_palette?.(palette)).catch(() => {});
}

declare global {
  interface Window { pywebview?: {api?: DesktopApi} }
}

export function getDesktopApi() {
  return typeof window === "undefined" ? undefined : window.pywebview?.api;
}

export function isDesktopApp() {
  return !!getDesktopApi() || (typeof window !== "undefined" &&
    new URLSearchParams(window.location.search).get("desktop") === "1");
}

const browserState: DesktopState = {mode: "main", always_on_top: false};
export async function getWindowState() {
  return await getDesktopApi()?.get_window_state() ?? browserState;
}

export function subscribeDesktopState(callback: (state: DesktopState) => void) {
  let version = 0;
  const refresh = async () => {
    const request = ++version;
    const state = await getWindowState().catch(() => browserState);
    if (request === version) callback(state);
  };
  const observer = new MutationObserver(refresh);
  observer.observe(document.documentElement, {attributes: true, attributeFilter: ["data-desktop-mode"]});
  window.addEventListener("pywebviewready", refresh);
  window.addEventListener("desktopstatechange", refresh);
  void refresh();
  return () => {
    ++version;
    observer.disconnect();
    window.removeEventListener("pywebviewready", refresh);
    window.removeEventListener("desktopstatechange", refresh);
  };
}

export async function toggleMiniMode() {
  const state = await getDesktopApi()?.toggle_mini_mode();
  if (state) window.dispatchEvent(new Event("desktopstatechange"));
  return state ?? browserState;
}

export async function setAlwaysOnTop(enabled: boolean) {
  const state = await getDesktopApi()?.set_always_on_top(enabled);
  if (state) window.dispatchEvent(new Event("desktopstatechange"));
  return state ?? browserState;
}

export const minimizeToTray = async () => await getDesktopApi()?.minimize_to_tray() ?? {ok: false};
export const openLogsDir = async () => await getDesktopApi()?.open_logs_dir() ?? {ok: false};
export const restartStage = async () => await getDesktopApi()?.restart_stage() ?? {ok: false};
export const quitApp = async () => await getDesktopApi()?.quit_app() ?? {ok: false};
