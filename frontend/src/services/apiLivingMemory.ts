import type {LivingStatus, MemoryItem, MemoryPromise, ProfileSlot} from "../types/livingMemory";
import {requestJson} from "./apiHttp";

type Scope = {character: string; signal?: AbortSignal};
type ItemInput = Pick<MemoryItem, "text_full"> & Partial<Pick<MemoryItem, "embed_text" | "category" | "durability"
  | "subject_scope" | "topic_cluster" | "cue_tags" | "importance" | "confidence" | "user_locked">>;
type SlotInput = Pick<ProfileSlot, "slot_type" | "content"> & Partial<Pick<ProfileSlot, "status" | "user_locked">>;
type PromiseInput = Pick<MemoryPromise, "content" | "promise_type" | "trigger_at"> & {expires_at?: string};
type ItemFilters = {source?: string; category?: string; state?: string; q?: string; limit?: string};
const idPath = (path: string, id: string) => path + "/" + encodeURIComponent(id);
export type SnapshotInfo = {kind: "daily" | "manual" | "undo"; saved_at: string};
type BackupList = {backups: string[]; snapshots?: Record<string, SnapshotInfo>};

function call<T>(scope: Scope, path: string, method = "GET", body?: object, filters: Record<string,string | undefined> = {}, token?: string) {
  const query = new URLSearchParams({character_id: scope.character});
  for (const [key, value] of Object.entries(filters)) if (value) query.set(key, value);
  return requestJson<T>(`/api/memory/v2/${path}?${query}`, {
    method, signal: scope.signal,
    ...(body ? {headers: {"Content-Type": "application/json", ...(token ? {"Idempotency-Key":token} : {})},
      body: JSON.stringify(body)} : {}),
  });
}

// Keep the token through a lost reply or reload. Never persist a copy of a memory entry.
const pending = new Map<string, string>();
async function create<T>(scope: Scope, path: string, body: object) {
  const key = "ytavern:memory-create:" + JSON.stringify([scope.character, path]);
  let token = pending.get(key);
  try { token ||= sessionStorage.getItem(key) || undefined; } catch { /* Storage may be disabled. */ }
  if (!token || !/^[a-f0-9]{32}$/.test(token)) {
    token = Array.from(crypto.getRandomValues(new Uint8Array(16)), n => n.toString(16).padStart(2, "0")).join("");
  }
  pending.set(key, token);
  try { sessionStorage.setItem(key, token); } catch { /* In-memory retries still work. */ }
  function clear() {
    if (pending.get(key) === token) pending.delete(key);
    try { if (sessionStorage.getItem(key) === token) sessionStorage.removeItem(key); } catch { /* optional */ }
  }
  try {
    const result = await call<T>(scope, path, "POST", body, {}, token);
    clear();
    return result;
  } catch (error) {
    if ((error as {status?: number}).status === 409) clear();
    throw error;
  }
}

export const livingMemoryApi = {
  status: (s: Scope) => call<LivingStatus>(s, "status"),
  setPrimary: (s: Scope, session_id: string) => call<LivingStatus>(s, "primary", "POST", {session_id}),
  slots: (s: Scope) => call<{slots: ProfileSlot[]}>(s, "profile"),
  addSlot: (s: Scope, body: SlotInput) => create<{slot: ProfileSlot}>(s, "profile", body),
  editSlot: (s: Scope, id: string, body: Partial<SlotInput>) => call<{slot: ProfileSlot}>(s, idPath("profile", id), "PATCH", body),
  deleteSlot: (s: Scope, id: string) => call<{ok: boolean}>(s, idPath("profile", id), "DELETE"),
  items: (s: Scope, filters: ItemFilters) => filters.q?.trim()
    ? call<{items: MemoryItem[]}>(s, "items/search", "POST", Object.fromEntries(
      Object.entries(filters).filter(([,value])=>!!value).map(([key,value])=>[key,key==="limit"?Number(value):value])))
    : call<{items: MemoryItem[]}>(s, "items", "GET", undefined, filters),
  addItem: (s: Scope, body: ItemInput) => create<{item: MemoryItem}>(s, "items", body),
  editItem: (s: Scope, id: string, body: Partial<ItemInput>) => call<{item: MemoryItem}>(s, idPath("items", id), "PATCH", body),
  deleteItem: (s: Scope, id: string) => call<{ok: boolean}>(s, idPath("items", id), "DELETE"),
  history: (s: Scope, id: string) => call<{items: MemoryItem[]}>(s, idPath("items", id) + "/history"),
  trace: (s: Scope, id:string, session:string|null, branch:string) =>
    call<{items: MemoryItem[]; evidence?: Array<{date:string; role:string; text:string}>}>(
      s, idPath("items",id)+"/history", "GET", undefined,
      session && branch ? {session_id:session,branch_id:branch} : {}),
  promises: (s: Scope) => call<{promises: MemoryPromise[]; host_now?: string}>(s, "promises"),
  addPromise: (s: Scope, body: PromiseInput) => create<{promise: MemoryPromise}>(s, "promises", body),
  cancelPromise: (s: Scope, id: string) => call<{ok: boolean}>(s, idPath("promises", id), "DELETE"),
  backups: (s: Scope) => call<BackupList>(s, "backups"),
  backup: (s: Scope) => call<BackupList & {created: string}>(s, "backups", "POST"),
  restore: (s: Scope, name: string) => call<{ok: boolean}>(s, "backups/restore", "POST", {name}),
  migrate: (s: Scope, mode: "fresh_start" | "import_impressions") => call<{count: number}>(s, "migrate_legacy", "POST", {mode}),
  sleep: (s: Scope) => call<{ok: boolean; detail: string}>(s, "sleep", "POST"),
};
