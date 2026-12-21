import { requestJson } from "./apiHttp";
import type { PluginList, SettingValue } from "../types/plugins";

const base = "/api/plugins";
const path = (id: string) => base + "/" + encodeURIComponent(id);
const json = (method: string, value: unknown): RequestInit => ({
  method, headers: { "Content-Type": "application/json" }, body: JSON.stringify(value),
});

let pendingSettings: Promise<void> = Promise.resolve();

export const plugins = {
  list: () => pendingSettings.then(() => requestJson<PluginList>(base)),
  settingsSettled: () => pendingSettings,
  import: (file: File) => requestJson(base + "/import", { method: "POST", body: file }),
  enable: (id: string, approved: boolean, fingerprint?: string) => requestJson(path(id) + "/enable",
    json("POST", { approve_permissions: approved, expected_fingerprint: fingerprint })),
  disable: (id: string) => requestJson(path(id) + "/disable", { method: "POST" }),
  disableAll: () => requestJson(base + "/disable_all", { method: "POST" }),
  uninstall: (id: string, purge: boolean) => requestJson(path(id) + "?purge_data=" + purge, { method: "DELETE" }),
  settings: (id: string, patch: Record<string, SettingValue>) => {
    const write = pendingSettings.then(() => requestJson(path(id) + "/settings", json("PUT", patch)));
    pendingSettings = write.then(() => {}, () => {});
    return write;
  },
  action: (id: string, action: string) => requestJson<{audio_url?: string}>(path(id) + "/actions/" + encodeURIComponent(action), json("POST", {})),
  asset: (id: string, slot: string, file: File, text: string) => {
    const params = new URLSearchParams({filename: file.name, ref_text: text});
    return requestJson(path(id) + "/assets/" + encodeURIComponent(slot) + "?" + params, {method: "POST", body: file});
  },
  async export(id: string, includeData: boolean) {
    const response = await fetch(path(id) + "/export", json("POST", { include_data: includeData }));
    if (!response.ok) throw new Error((await response.json()).detail || "导出失败");
    const url = URL.createObjectURL(await response.blob());
    const link = document.createElement("a");
    link.href = url;
    const stamp = new Date().toISOString().replace(/[-:.]/g, "");
    link.download = id + (includeData ? ".private-" + stamp : ".share") + ".ytplugin.zip";
    link.click();
    window.setTimeout(() => URL.revokeObjectURL(url), 30000);
  },
};
