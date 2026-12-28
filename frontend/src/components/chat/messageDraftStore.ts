import { signal, type Signal } from "@preact/signals";
import { useCallback, useLayoutEffect, useMemo, useRef } from "preact/hooks";
import type { MessageEdit, MessageItem, SwipeItem } from "../../types";

export type SaveMessageEdit = (id: string, edit: MessageEdit) => Promise<boolean>;
type Mutation = "切换版本中" | "保存中" | "更新可见性中" | "删除中" | "重新生成中";
type Pending = Signal<Mutation | null>;
const pendingRows = new Map<string, Pending>();

// A pending operation outlives its row when the view or session changes.
// Only the affected row subscribes. Synchronous guards also cover double clicks.
export function useMessageMutation(scope: string, id: string) {
  const key = JSON.stringify([scope, id]);
  const state = useMemo(() => pendingRows.get(key) ?? signal<Mutation | null>(null), [key]);
  async function run(label: Mutation, action: () => unknown) {
    if (pendingRows.has(key)) return;
    pendingRows.set(key, state);
    state.value = label;
    try {
      await action();
    } finally {
      pendingRows.delete(key);
      state.value = null;
    }
  }
  return {pending: state.value, run};
}

interface Draft {
  scope: string;
  key: string;
  id: string;
  values: Signal<MessageEdit>;
  saving: Signal<boolean>;
  failed: Signal<boolean>;
}

// Keep unsaved text in memory only. Retain the original optimistic concurrency
// fields, even after a refresh or a conflicting edit from another device.
const drafts = new Map<string, Draft>();
const openEditors = new Map<string, {active: Signal<Draft | null>; users: number}>();
const MAX_INACTIVE_DRAFTS = 32;

function dirty(draft: Draft) {
  const edit = draft.values.peek();
  return edit.raw_content !== edit.expected_text || edit.thought_text !== edit.expected_thought;
}

function closeEditor(draft: Draft) {
  const owner = openEditors.get(draft.scope);
  if (owner?.active.peek() !== draft) return;
  openEditors.delete(draft.scope);
  owner.active.value = null;
}

function discard(draft: Draft) {
  if (drafts.get(draft.key) !== draft) return;
  drafts.delete(draft.key);
  closeEditor(draft);
}

// Map order is recency of use. A mounted editor or outstanding save never
// competes for an inactive slot, even when switching views during a request.
function trimInactive() {
  if (drafts.size <= MAX_INACTIVE_DRAFTS) return;
  const inactive: Draft[] = [];
  for (const draft of drafts.values()) {
    const owner = openEditors.get(draft.scope);
    if (draft.saving.peek() || (owner?.users && owner.active.peek() === draft)) continue;
    inactive.push(draft);
  }
  for (let i = 0; i < inactive.length - MAX_INACTIVE_DRAFTS; i++) discard(inactive[i]);
}

function release(draft: Draft) {
  if (!draft.saving.peek() && !dirty(draft)) return discard(draft);
  drafts.delete(draft.key);
  drafts.set(draft.key, draft);
  trimInactive();
}

export function forgetDeletedDrafts(scope: string, deleted: Set<string>) {
  for (const draft of drafts.values()) {
    if (draft.scope === scope && deleted.has(draft.id)) discard(draft);
  }
}

export function unsavedEdits(scope: string, id: string) {
  return Array.from(drafts.values())
    .filter(draft => draft.scope === scope && draft.id === id && dirty(draft))
    .map(draft => draft.values.peek());
}

export function useMessageEditor(onSave: SaveMessageEdit, scope: string, messages: MessageItem[], loaded: boolean) {
  const owner = useMemo(() => openEditors.get(scope) ?? {active: signal<Draft | null>(null), users: 0}, [scope]);
  const {active} = owner;
  // Focus belongs to this view's click, never to the persisted draft.
  const focusRequested = useRef<Draft | null>(null);
  useLayoutEffect(() => {
    owner.users++;
    return () => {
      focusRequested.current = null;
      const draft = active.peek();
      if (--owner.users === 0 && draft) release(draft);
    };
  }, [owner]);
  useLayoutEffect(() => {
    if (!loaded || !drafts.size) return;
    const missing = new Set<string>();
    for (const draft of drafts.values()) if (draft.scope === scope) missing.add(draft.id);
    if (!missing.size) return;
    for (const message of messages) {
      if (missing.delete(message.id) && !missing.size) return;
    }
    forgetDeletedDrafts(scope, missing);
  }, [scope, messages, loaded]);

  const suspend = useCallback(() => {
    const draft = active.peek();
    if (!draft) return;
    closeEditor(draft);
    release(draft);
  }, [active]);
  const startEdit = useCallback((id: string, swipe: SwipeItem) => {
    const previous = active.peek();
    const key = JSON.stringify([scope, id, swipe.id]);
    let draft = drafts.get(key);
    if (!draft) {
      const text = swipe.raw_content || swipe.display_text || "";
      const thought = swipe.thought_text || "";
      draft = {scope, key, id, saving: signal(false), failed: signal(false), values: signal({
        raw_content: text, thought_text: thought,
        expected_swipe_id: swipe.id, expected_text: text, expected_thought: thought,
      })};
      drafts.set(key, draft);
    }
    focusRequested.current = draft;
    openEditors.set(scope, owner);
    active.value = draft;
    // Protect the draft being reopened before trimming the previous one.
    if (previous && previous !== draft) release(previous);
  }, [scope, owner]);

  const draft = active.value;
  const editor = useMemo(() => {
    if (!draft) return null;
    const swipeId = draft.values.peek().expected_swipe_id;
    return {
      id: draft.id, swipeId, suspend,
      takeFocusRequest() {
        if (focusRequested.current !== draft) return false;
        focusRequested.current = null;
        return true;
      },
      // Subscribe the fields themselves, not the entire transcript.
      get edit() { return draft.values.value; },
      get saving() { return draft.saving.value; },
      get failed() { return draft.failed.value; },
      cancel() {
        if (!draft.saving.peek()) discard(draft);
      },
      change(field: "raw_content" | "thought_text", value: string) {
        if (draft.saving.peek()) return;
        draft.values.value = {...draft.values.peek(), [field]: value};
      },
      async save() {
        if (draft.saving.peek() || drafts.get(draft.key) !== draft) return;
        draft.saving.value = true;
        draft.failed.value = false;
        let ok = false;
        try {
          ok = await onSave(draft.id, draft.values.peek());
        } catch {
          // The local error also covers callers that reject instead of returning false.
        } finally {
          draft.saving.value = false;
          if (ok) discard(draft);
          else {
            draft.failed.value = true;
            if (drafts.get(draft.key) === draft && (!owner.users || active.peek() !== draft)) release(draft);
          }
        }
      },
    };
  }, [draft, owner, suspend, onSave]);
  return {startEdit, editor};
}

export function useEditorFocus(editor: ReturnType<typeof useMessageEditor>["editor"] | undefined, identity: string) {
  const open = !!editor;
  const input = useRef<HTMLTextAreaElement>(null);
  const trigger = useRef<HTMLButtonElement>(null);
  const wasOpen = useRef<string | null>(null);
  useLayoutEffect(() => {
    const closing = !open && wasOpen.current === identity;
    wasOpen.current = open ? identity : null;
    if (editor?.takeFocusRequest()) input.current?.focus();
    else if (closing) {
      // The save action clears its pending flag in the following microtask.
      // On compact screens the original editor trigger lived in a closed menu.
      const frame = requestAnimationFrame(() => {
        const button = trigger.current;
        if (!button || document.activeElement !== document.body) return;
        const visible = button.getClientRects().length && !button.disabled
          ? button : button.parentElement?.querySelector<HTMLButtonElement>(".message-more");
        visible?.focus({preventScroll: true});
      });
      return () => cancelAnimationFrame(frame);
    }
  }, [open, identity]);
  return {input, trigger};
}
