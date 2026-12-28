export type MemoryKind = "live"|"slot"|"seed"|"summary"|"glow"|"promise"|"suggestion";
export type MemoryScope = "user"|"self"|"shared"|"third_party"|"unknown";
export type MemorySource = "manual"|"auto"|"seed"|"unknown";
export type MemoryState = "all"|"current"|"disabled"|"pending"|"history"|"favorite"|"dormant";
export type MemoryView = "list"|"recent"|"timeline";
export type MemoryAction = "create"|"edit"|"correct"|"evolve"|"disable"|"enable"|"lock"|"unlock"|"favorite"|"unfavorite"|
  "restore"|"reset"|"delete"|"complete"|"accept"|"reject"|"confirm"|"promote";
export interface MemoryKey {kind:MemoryKind; id:string}
export interface MemoryQuery {
  view?:MemoryView; kind?:MemoryKind; scope?:MemoryScope; source?:MemorySource; state?:MemoryState;
  activity?:"new"|"changed"|"disabled"|"automatic";
  q?:string; date_from?:string; date_to?:string; limit?:number; cursor?:string;
  date_from_offset?:number; date_to_offset?:number;
}
export interface MemoryEntry extends MemoryKey {
  text:string; version:string; state:MemoryState; status:string; source:MemorySource; scope:MemoryScope;
  created_at?:string; updated_at:string; event_date:string; event_year:number|null; favorite:boolean; locked:boolean; actions:MemoryAction[];
  trigger_at:string; expires_at:string; original?:string; conflict?:boolean; category?:string;
  on_primary?:boolean; missing?:boolean; subject_kind?:MemoryKind;
  last_action?:string;
  slot_type?:string; promise_type?:string; cue_tags?:string[]; importance?:number; durability?:string;
  confidence?:string; topic_cluster?:string; embed_text?:string;
}
export interface MemoryList {
  items:MemoryEntry[]; total:number; counts:Record<MemoryState,number>; next_cursor:string;
  revision:string; primary_session_id:string; primary_branch_id:string; primary_memory_enabled:boolean;
}
export interface MemoryDetail {
  item:MemoryEntry; revision:string;
  history:Array<{id:string;text:string;created_at:string;action:string;restorable:boolean}>;
  evidence:Array<{date:string;role:string;text:string}>; related:MemoryEntry[];
}
export interface MemoryEdit extends MemoryKey {
  version:string; action:MemoryAction; history_id?:string;
  text?:string; scope?:MemoryScope; event_date?:string; trigger_at?:string; expires_at?:string; locked?:boolean;
  category?:string; slot_type?:string; promise_type?:string; cue_tags?:string[]; importance?:number; durability?:string;
  confidence?:string; topic_cluster?:string; embed_text?:string; message_id?:string; swipe_id?:string;
}
export interface MemoryReceipt {
  item:MemoryEntry|null; related:MemoryEntry[]; message:string; revision:string; undo_id:string;
}
