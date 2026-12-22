import { signal } from "@preact/signals";
import type { ChatAttachment } from "../types";
import { safeUploadUrl } from "../utils/safeUrl";
import { legacyKey, readProfileItem, writeProfileItem } from "../utils/profileStorage";

interface Draft {
  text: string;
  attachments: ChatAttachment[];
}

const empty = (): Draft => ({ text: "", attachments: [] });
export const composerDraft = signal<Draft>(empty());
export const draftStorageWarning = signal("");
let activeKey = "";
// Keep edits available across conversations when browser storage is full or disabled.
const unsaved = new Map<string, Draft>();

const draftPrefix = "ytavern.draft.";
const lastSessionPrefix = "ytavern.last-session.";

function draftKey(characterId: string, sessionId: string): string {
  return draftPrefix + JSON.stringify([characterId, sessionId]);
}

function readDraft(key: string): Draft {
  const pending = unsaved.get(key);
  if (pending) return pending;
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
  draftStorageWarning.value = unsaved.has(key) ? "草稿暂时只能保留在当前窗口，关闭前请复制留存。" : "";
}

function save(key: string, draft: Draft): void {
  try {
    writeProfileItem(window.localStorage, key, draft.text || draft.attachments.length ? JSON.stringify(draft) : null);
    unsaved.delete(key);
  } catch {
    unsaved.set(key, draft);
  }
  if (key === activeKey) showDraft(key, draft);
}

export function lastConversation(characterId: string): string | null {
  try { return readProfileItem(window.localStorage, lastSessionPrefix + characterId); } catch { return null; }
}

export function openConversationDraft(characterId: string, sessionId: string): void {
  const key = draftKey(characterId, sessionId);
  if (key === activeKey) return;
  activeKey = key;
  showDraft(key, readDraft(key));
  try { writeProfileItem(window.localStorage, lastSessionPrefix + characterId, sessionId); } catch { /* Optional. */ }
}

export function closeConversationDraft(): void {
  activeKey = "";
  showDraft("", empty());
}

export function peekConversationDraft(characterId: string, sessionId: string | null): Draft {
  return sessionId && activeKey === draftKey(characterId, sessionId) ? composerDraft.peek() : empty();
}

export function updateComposerDraft(patch: Partial<Draft>): void {
  if (activeKey) save(activeKey, { ...composerDraft.peek(), ...patch });
}

export function clearSentDraft(characterId: string, sessionId: string, sent: Draft): void {
  const key = draftKey(characterId, sessionId);
  const latest = readDraft(key);
  const text = latest.text === sent.text ? "" : latest.text;
  const sentIds = new Set(sent.attachments.map(a => a.id));
  const attachments = latest.attachments.filter(a => !sentIds.has(a.id));
  if (text !== latest.text || attachments.length !== latest.attachments.length) save(key, { text, attachments });
}

export function forgetConversationDraft(characterId: string, sessionId: string): void {
  save(draftKey(characterId, sessionId), empty());
}

/** Unknown storage state is a reason to keep a file. Check other open and saved drafts first. */
export function draftStillReferences(attachment: ChatAttachment): boolean {
  const present = (draft: Draft) => draft.attachments.some(item => item.id === attachment.id ||
    (!!attachment.stored_name && item.stored_name === attachment.stored_name));
  if (present(composerDraft.peek()) || Array.from(unsaved.values()).some(present)) return true;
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
    showDraft(activeKey, readDraft(activeKey));
  }
}
