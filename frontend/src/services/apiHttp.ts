export async function requestJson<T>(url: string, init?: RequestInit): Promise<T> {
  const resp = await fetch(url, init);
  if (!resp.ok) {
    let detail: unknown;
    try {
      const data = await resp.json();
      detail = data?.detail;
    } catch {
      // ignore non-json errors
    }
    if ((resp.status === 401 || resp.status === 403) && typeof window !== "undefined" && !url.startsWith("/api/remote/pair/")) {
      window.dispatchEvent?.(new CustomEvent("tavern:remote-unauthorized", { detail: { url, status: resp.status } }));
    }
    const message = typeof detail === "string" && detail ? detail : `HTTP ${resp.status}`;
    throw Object.assign(new Error(message), {status: resp.status, detail});
  }
  return resp.json() as Promise<T>;
}
