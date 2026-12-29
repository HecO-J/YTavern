import { requestJson } from "./apiHttp";
import type {ProviderItem} from "../types";
import { resolveModelVisionSupport } from "../utils/modelSetup";

export function modelCanSee(provider: ProviderItem | undefined, modelId: string | undefined) {
  const model = provider?.models?.find(m => m.id === modelId);
  const support = resolveModelVisionSupport(provider, model);
  if (support !== "unknown") return support === "supported";
  // An explicit unknown is authoritative. Only legacy responses lack all capability metadata.
  if (model?.capabilities || model?.remote_capabilities || model?.vision_override !== undefined
      || provider?.revision !== undefined || (!model && provider?.models?.length)) return false;
  return provider?.protocol === "anthropic" || provider?.protocol === "gemini"
    || /(?:^|[./_-])(?:vision|4o|claude|gemini|vl|pixtral|gpt-5)(?:[._-]|$)/i.test(modelId || "");
}

export interface VisionFrame {
  source: "screen" | "camera";
  mime: "image/jpeg";
  b64_jpeg: string;
  width: number;
  height: number;
}

export interface VisionTarget {id: string; title: string}
interface ScreenChange {changed: boolean; diff_ratio: number; gray: string; frame?: VisionFrame | null}

function capture<T>(path: string, body: object, signal: AbortSignal) {
  return requestJson<T>("/api/vision/" + path, {
    method: "POST", headers: {"X-Tavern-Vision": "1", "Content-Type": "application/json"},
    cache: "no-store", body: JSON.stringify(body), signal,
  });
}

export const apiVision = {
  listVisionTargets: async (signal?: AbortSignal) =>
    (await requestJson<{targets: VisionTarget[]}>("/api/vision/targets", {
      headers: {"X-Tavern-Vision": "1"}, cache: "no-store", signal,
    })).targets,
  captureScreen: (target: string, signal: AbortSignal) => capture<VisionFrame>("frame", {target}, signal),
  checkScreenChange: (target: string, previous: string | null, threshold: number, signal: AbortSignal) =>
    capture<ScreenChange>("check_screen_change", {target, previous_gray: previous, threshold}, signal),
};
