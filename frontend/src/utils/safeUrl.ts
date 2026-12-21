const SAFE_UPLOAD_URL = /^\/(?:api\/)?uploads\/[A-Za-z0-9_\u4e00-\u9fff.-]+$/;

/** Allow only validated local attachment URLs served by this backend. */
export function safeUploadUrl(url: unknown): string {
  if (typeof url !== "string") return "";
  const trimmed = url.trim();
  if (!trimmed || trimmed.includes("..") || trimmed.includes("\\")) return "";
  return SAFE_UPLOAD_URL.test(trimmed) ? trimmed : "";
}
