import { signal } from "@preact/signals";
import type { ChatAttachment } from "../types";
import { safeUploadUrl } from "../utils/safeUrl";
import { legacyKey, readProfileItem, writeProfileItem } from "../utils/profileStorage";

export interface Draft {
  text: string;
  attachments: ChatAttachment[];
}

const empty = (): Draft => ({ text: "", attachments: [] });
export const composerDraft = signal<Draft>(empty());
export const draftStorageWarning = signal("");
let activeKey = "";
interface FailedSend { draft: Draft; notice: string; restored: boolean }
const failures = new Map<string, FailedSend[]>();
export const failedSendSignal = signal<FailedSend | null>(null);

export function rememberFailedSend(characterId: string, sessionId: string, failure: FailedSend) {
  const key = draftKey(characterId, sessionId);
  const entries = (failures.get(key) ?? []).filter(item => item.draft !== failure.draft);
  failures.set(key, [...entries, failure]);
  if (key === activeKey) failedSendSignal.value = failure;
}

function removeFailure(key: string, draft: Draft) {
  const entries = failures.get(key);
  if (!entries) return;
  const remaining = entries.filter(item => item.draft !== draft);
  if (remaining.length) failures.set(key, remaining);
  else failures.delete(key);
  if (key === activeKey) failedSendSignal.value = remaining.at(-1) ?? null;
}

export function dismissFailedSend() {
  const failure = failedSendSignal.peek();
  if (failure) removeFailure(activeKey, failure.draft);
}

export function confirmSentDraft(characterId: string, sessionId: string, sent: Draft) {
  removeFailure(draftKey(characterId, sessionId), sent);
}

// Keep edits available across conversations when browser storage is full or disabled.
const unsaved = new Map<string, Draft>();
interface DraftWrite { key: string; draft: Draft; timer?: number }
let pending: DraftWrite | undefined;
const storageWarning = "草稿暂时只能保留在当前窗口，关闭前请复制留存。";

const draftPrefix = "ytavern.draft.";
const lastSessionPrefix = "ytavern.last-session.";

function draftKey(characterId: string, sessionId: string): string {
  return draftPrefix + JSON.stringify([characterId, sessionId]);
}

function readDraft(key: string): Draft {
  if (pending?.key === key) return pending.draft;
  const local = unsaved.get(key);
  if (local) return local;
  try {
    const raw = readProfileItem(window.localStorage, key);
    if (raw) {
      const data = JSON.parse(raw);
      if (typeof data?.text === "string" && Array.isArray(data.attachments)) {
        return { text: data.text, attachments: data.attachments.filter((a: ChatAttachment | null) =>
          a && typeof a.id === "string" && typeof a.name === "string" && (a.kind === "image" || a.kind === "text")
          && (!a.url || !!safeUploadUrl(a.url))) };
      }
    }
  } catch { /* Empty or unreadable storage should still allow typing. */ }
  return empty();
}

function showDraft(key: string, draft: Draft): void {
  composerDraft.value = draft;
  draftStorageWarning.value = unsaved.has(key) ? storageWarning : "";
}

function cancelPending() {
  if (pending?.timer !== undefined) globalThis.clearTimeout(pending.timer);
  pending = undefined;
}

function save(key: string, draft: Draft): void {
  if (pending?.key === key) cancelPending();
  try {
    writeProfileItem(window.localStorage, key, draft.text || draft.attachments.length ? JSON.stringify(draft) : null);
    unsaved.delete(key);
  } catch {
    unsaved.set(key, draft);
  }
  if (key === activeKey) draftStorageWarning.value = unsaved.has(key) ? storageWarning : "";
}

export function flushConversationDraft(): void {
  if (pending) save(pending.key, pending.draft);
}

export function lastConversation(characterId: string): string | null {
  try { return readProfileItem(window.localStorage, lastSessionPrefix + characterId); } catch { return null; }
}

export function openConversationDraft(characterId: string, sessionId: string): void {
  const key = draftKey(characterId, sessionId);
  if (key === activeKey) return;
  flushConversationDraft();
  activeKey = key;
  const stored = readDraft(key);
  const failure = failures.get(key)?.at(-1);
  failedSendSignal.value = failure ?? null;
  // Preserve the identity of a restored send across JSON storage round trips.
  const restored = failure?.restored && stored.text === failure.draft.text &&
    stored.attachments.length === failure.draft.attachments.length &&
    stored.attachments.every((file, i) => file.id === failure.draft.attachments[i].id);
  showDraft(key, restored ? failure.draft : stored);
  try { writeProfileItem(window.localStorage, lastSessionPrefix + characterId, sessionId); } catch { /* Optional. */ }
}

export function closeConversationDraft(): void {
  flushConversationDraft();
  activeKey = "";
  failedSendSignal.value = null;
  showDraft("", empty());
}

export function peekConversationDraft(characterId: string, sessionId: string | null): Draft {
  return sessionId && activeKey === draftKey(characterId, sessionId) ? composerDraft.peek() : empty();
}

export function updateComposerDraft(patch: Partial<Draft>): void {
  if (!activeKey) return;
  cancelPending();
  const draft = { ...composerDraft.peek(), ...patch };
  const write: DraftWrite = { key: activeKey, draft };
  pending = write;
  write.timer = globalThis.setTimeout?.(() => {
    if (pending === write) flushConversationDraft();
  }, 200);
  composerDraft.value = draft;
}

export function clearSentDraft(characterId: string, sessionId: string, sent: Draft): void {
  const key = draftKey(characterId, sessionId);
  const latest = key === activeKey ? composerDraft.peek() : readDraft(key);
  const text = latest.text === sent.text ? "" : latest.text;
  const sentIds = new Set(sent.attachments.map(a => a.id));
  const attachments = latest.attachments.filter(a => !sentIds.has(a.id));
  if (text !== latest.text || attachments.length !== latest.attachments.length) {
    const next = { text, attachments };
    save(key, next);
    if (activeKey === key) showDraft(key, next);
  }
}

export function restoreSentDraft(characterId: string, sessionId: string, sent: Draft): boolean {
  const key = draftKey(characterId, sessionId);
  const latest = key === activeKey ? composerDraft.peek() : readDraft(key);
  if (latest.text || latest.attachments.length) return false;
  save(key, sent);
  if (activeKey === key) showDraft(key, sent);
  return true;
}

export function forgetConversationDraft(characterId: string, sessionId: string): void {
  const key = draftKey(characterId, sessionId);
  failures.delete(key);
  if (activeKey === key) failedSendSignal.value = null;
  const draft = empty();
  save(key, draft);
  if (activeKey === key) showDraft(key, draft);
}

/** Unknown storage state is a reason to keep a file. Check other open and saved drafts first. */
export function draftStillReferences(attachment: ChatAttachment): boolean {
  // The attachment that was just removed may still be on disk during debounce.
  flushConversationDraft();
  const present = (draft: Draft) => draft.attachments.some(item => item.id === attachment.id ||
    (!!attachment.stored_name && item.stored_name === attachment.stored_name));
  if (present(composerDraft.peek()) || Array.from(unsaved.values()).some(present)) return true;
  for (const entries of failures.values()) {
    if (entries.some(item => present(item.draft))) return true;
  }
  try {
    for (let i=0; i<localStorage.length; i++) {
      const key = localStorage.key(i);
      if ((key?.startsWith(draftPrefix) || key?.startsWith(legacyKey(draftPrefix)))
        && present(JSON.parse(localStorage.getItem(key) || "null"))) return true;
    }
  } catch { return true; }
  return false;
}

export function syncDraftFromStorage(event: StorageEvent): void {
  if (activeKey && (event.key === null || event.key === activeKey || event.key === legacyKey(activeKey))) {
    if (pending?.key === activeKey) return;
    showDraft(activeKey, readDraft(activeKey));
  }
}
