const recent = new Map<string, number>();
const windowMs = 60_000;

// Filter before serializing or retaining a deduplication key. The backend also
// redacts logs, but credentials should never enter a diagnostic request.
function clean(value: string, limit: number) {
  return value.slice(0, 8192)
    .replace(/\bdata:(?:image|audio)\/[^\s"']+/gi, "[媒体]")
    .replace(/\b(authorization|(?:set-)?cookie|x-api-key|x-goog-api-key|api[_-]?(?:key|token)|(?:access|refresh|auth|session|device)[_-]?token|token|password|secret|pair[_-]?(?:code|secret)|prompt|messages|chat_history|content|text|ref_text)["'\\]*\s*[:=][^\r\n]*/gi, "$1=[已隐藏]")
    .replace(/([?&](?:key|q|filename|keyword)=)[^&#\s"']+/gi, "$1[已隐藏]")
    .replace(/\bBearer[ \t]+\S+/gi, "Bearer [已隐藏]")
    .replace(/\b(?:sk-|gh[pousr]_|github_pat_|AIza)[a-zA-Z0-9_-]+/g, "[已隐藏]")
    .replace(/(?:[a-z]:[\\/]+Users[\\/]+|\/(?:Users|home)\/)[^\\/:"<>\r\n]+/gi, "[用户目录]")
    .replace(/[\x00-\x1f\x7f]/g, " ").slice(0, limit);
}

export function reportClientError(module: string, message: string, detail: unknown = "") {
  const entry = {
    level: "ERROR", module: clean(module, 64), message: clean(message, 512),
    detail: clean(detail instanceof Error ? detail.stack || detail.message : typeof detail === "string" ? detail : "", 1200),
  };
  const now = Date.now();
  for (const [key, time] of recent) if (now - time >= windowMs) recent.delete(key);
  const key = JSON.stringify([entry.module, entry.message, entry.detail]);
  if (!entry.message || recent.has(key) || recent.size >= 20) return;
  recent.set(key, now);
  // Reporting a network failure must never generate another unhandled rejection.
  void fetch("/api/logs/client", {method: "POST", headers: {"Content-Type": "application/json"},
    body: JSON.stringify(entry)}).catch(() => {});
}

export function installClientLogReporter() {
  const error = (event: ErrorEvent) => reportClientError("frontend", event.message || "页面出错", event.error);
  const rejection = (event: PromiseRejectionEvent) => {
    const reason: unknown = event.reason;
    reportClientError("frontend", reason instanceof Error ? reason.message :
      typeof reason === "string" ? reason : "页面操作失败", reason);
  };
  window.addEventListener("error", error);
  window.addEventListener("unhandledrejection", rejection);
  return () => {
    window.removeEventListener("error", error);
    window.removeEventListener("unhandledrejection", rejection);
  };
}
