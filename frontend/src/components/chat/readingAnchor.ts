import { activeCharacterSignal, activeSessionSignal } from "../../state/appStore";
import type { MessageItem } from "../../types";

export interface ReadingAnchor {
  characterId?: string;
  sessionId: string;
  branchId: string;
  anchorMessageId: string;
  offsetPx: number;
  pinnedToBottom: boolean;
}

type Timeline = Pick<ReadingAnchor, "characterId" | "sessionId" | "branchId">;
const anchors = new Map<string, ReadingAnchor>();

export function timelineOf(message?: MessageItem, characterId?: string): Timeline {
  const active = activeSessionSignal.value;
  const session = !message?.session_id || message.session_id === active?.id ? active : null;
  return {
    characterId: characterId || session?.character_id || activeCharacterSignal.value?.id || "",
    sessionId: message?.session_id || session?.id || "",
    // Inherited rows still carry the branch on which they were written.
    branchId: session?.active_branch_id || message?.branch_id || "",
  };
}

export function timelineKey({characterId, sessionId, branchId}: Timeline) {
  return JSON.stringify([characterId ?? "", sessionId, branchId]);
}

export function readAnchor(scope: Timeline) {
  return anchors.get(timelineKey(scope));
}

export function rememberAnchor(scope: Timeline, anchorMessageId: string, pinnedToBottom: boolean, offsetPx = 0) {
  if (!scope.sessionId || !anchorMessageId) return;
  anchors.set(timelineKey(scope), {...scope, anchorMessageId, pinnedToBottom, offsetPx});
}

// Search page boxes, not every row. The last groups use display: contents
// and have no box of their own. Only inspect rows inside the visible group.
export function visibleAnchor(scroller: HTMLElement, track: HTMLElement) {
  const top = scroller.getBoundingClientRect().top;
  const pages = track.children;
  let lo = 0, hi = pages.length;
  while (lo < hi) {
    const mid = (lo + hi) >> 1;
    const page = pages[mid];
    const box = page.getBoundingClientRect();
    const bottom = box.height ? box.bottom : page.lastElementChild?.getBoundingClientRect().bottom ?? 0;
    if (bottom <= top + 14) lo = mid + 1;
    else hi = mid;
  }
  const group = pages[lo];
  if (!group) return;
  if (group.classList.contains("history-space")) return {placeholder: group};
  for (const item of group.children) {
    if (!(item instanceof HTMLElement) || !item.dataset.messageId) continue;
    const rect = item.getBoundingClientRect();
    if (rect.bottom > top + 14) return {id: item.dataset.messageId, offset: rect.top - top};
  }
}
