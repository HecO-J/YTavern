import type {MessageItem, SwipeItem} from "../types";
import {captureCharacterContext} from "./appStore";

export interface MemoryAction {
  mode: "trace" | "draft";
  message: MessageItem;
  swipe: SwipeItem;
  selected?: string;
}

export type MemoryLink = { kind: "live" | "seed"; id: string } |
  { kind: "draft"; id: ""; text: string; message_id?: string; swipe_id?: string };

// One handoff, kept only in memory for the lifetime of the open drawer.
let pending: {character: string; target: MemoryLink; current: () => boolean} | undefined;

export function placeMemoryLink(character: string, session: string, target: MemoryLink) {
  pending = {character, target, current:captureCharacterContext(session)};
}

export function discardMemoryLink() {
  pending = undefined;
}

export function takeMemoryLink(character: string): MemoryLink | null {
  const link = pending;
  pending = undefined;
  return link?.character === character && link.current() ? link.target : null;
}
