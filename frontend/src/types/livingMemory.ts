export type SlotStatus = "active" | "draft" | "superseded";
export type SlotType = "hard_fact" | "taboo" | "long_term_trait" | "reflection";
export interface ProfileSlot {
  id: string; slot_type: SlotType; content: string; status: SlotStatus;
  user_locked: boolean | number; evidence_count: number;
}
export type ItemCategory = "core_fact" | "milestone" | "one_off_event" | "background_fact" | "inside_joke";
export interface MemoryItem {
  id: string; source_type: "live" | "seed"; category: ItemCategory; text_full: string; embed_text: string;
  durability: "durable_trait" | "temporary_state" | "milestone_event";
  subject_scope: "self" | "user" | "shared" | "third_party";
  topic_cluster: string; cue_tags: string[]; importance: number; confidence: "confirmed" | "low_confidence";
  user_locked: boolean | number; superseded_by: string | null; is_archived_dormant: boolean | number;
  recall_count: number; evidence_count: number;
}
export interface MemoryPromise {
  on_primary?: number;
  id: string; content: string; trigger_at: string; expires_at: string; session_id: string;
  promise_type: "scheduled_event" | "care_followup";
  status: "pending" | "notified" | "resolved" | "expired";
}
export interface LivingStatus {
  library_version?: number;
  primary_memory_enabled?: boolean;
  character_id: string; primary_session_id: string; primary_branch_id: string;
  last_settled_seq: number; last_extracted_seq: number; pending_retry_count: number; next_retry_after: string;
  last_error: string; last_reflection_date: string; recent_summary: string;
}
