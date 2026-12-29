export interface SpeechSegment {
  id?: string;
  swipe_id: string;
  seg_idx: number;
  revision: number;
  display_text: string;
  tts_text: string;
  emotion_id: string;
  intent?: string;
  speed: number;
  pause_after_ms: number;
  duration_ms: number;
  synthesis_ms?: number;
  audio_url: string;
}

export interface ChatAttachment {
  id: string;
  draft_token?: string;
  parser_id?: string;
  kind: "image" | "text";
  name: string;
  stored_name?: string;
  mime: string;
  size: number;
  url: string;
  preview_text?: string;
}

export interface Usage {
  prompt_tokens: number;
  cached_tokens: number;
  completion_tokens: number;
  cache_write_tokens?: number;
  reasoning_tokens?: number;
}

export interface SwipeItem extends Usage {
  id: string;
  message_id: string;
  swipe_index: number;
  reply_status?: "stopped" | "interrupted" | "failed" | "retry_failed";
  reply_notice?: string;
  thought_text: string;
  raw_content: string;
  display_text: string;
  attachments?: ChatAttachment[];
  model_id: string;
  created_at?: string;
  segments: SpeechSegment[];
}

export interface MessageEdit {
  raw_content: string;
  thought_text: string;
  expected_swipe_id: string;
  expected_text: string;
  expected_thought: string;
}

export interface MessageItem {
  source?: "chat" | "proactive" | "screen_watch" | "sing_outro";
  id: string;
  session_id: string;
  branch_id: string;
  seq: number;
  role: "user" | "assistant" | "system";
  active_swipe_index: number;
  is_hidden: number;
  created_at: string;
  updated_at: string;
  swipes: SwipeItem[];
}

export interface BranchItem {
  id: string;
  session_id: string;
  parent_branch_id: string | null;
  fork_message_id: string | null;
  fork_message_seq?: number | null;
  message_count?: number;
  name: string;
  is_checkpoint: number;
  created_at: string;
}

export interface SessionInfo {
  last_user_interaction_at?: string;
  id: string;
  title: string;
  character_id: string;
  persona_id: string;
  preset_id: string;
  profile_id: string;
  active_branch_id: string;
  author_note: string;
  author_note_depth: number;
  author_note_role: string;
  greeting_index: number;
  is_test_session?: number;
  is_primary_companion?: number;
  library_state?: "active" | "archived" | "trash";
  last_interaction_at: string;
  created_at: string;
  updated_at: string;
  message_count?: number;
  last_message_preview?: string;
  branch_count?: number;
}

export interface SessionDetailResponse {
  session: SessionInfo;
  active_branch_id: string;
  branches: BranchItem[];
  messages: MessageItem[];
  history_cursor?: string;
}

export interface CacheLint {
  passed: boolean;
  issues: Array<{code: string; block: string; message: string}>;
}

export interface RetrievalCandidate {
  id: string;
  text_preview?: string;
  source_type: "live" | "seed";
  topic_cluster: string;
  final_score: number;
  threshold: number;
  sem_norm: number;
  fts_norm: number;
  recency_factor?: number;
  importance_norm?: number;
  source_bias?: number;
  via: "direct" | "association";
}

export interface RetrievalInspection {
  flow?: import("./context").RecallTrace;
  mode: string;
  elapsed_ms: number;
  query: string;
  skip_reason?: string;
  low_mood_guard: boolean;
  candidates: RetrievalCandidate[];
  selected: Array<RetrievalCandidate & {text_full: string}>;
  blocked: Array<{id: string; source_type: string; reason: string}>;
}

export interface ContextBudgetSummary {
  target: number;
  input_limit: number;
  estimated_input: number;
  retained_user_messages: number;
  removed_for_window: number;
  removed_for_capacity: number;
  summary_pending: boolean;
  song_reduced: boolean;
  plugin_omitted: boolean;
  model_context_window?: number;
  model_input_limit?: number;
  reserved_output_tokens?: number;
  safety_margin_tokens?: number;
  capacity_source?: import("./provider").CapabilitySource;
  window_strategy?: "legacy_half" | "watermark";
  max_allowed_context_tokens?: number;
  max_allowed_window_tokens?: number;
  max_allowed_window_turns?: number;
}

export interface PromptInspectResponse {
  context_budget?: ContextBudgetSummary | null;
  model_id: string;
  provider_type: string;
  token_scale: number;
  total_estimated_tokens: number;
  static_prefix_tokens: number;
  static_prefix_message_count?: number;
  static_prefix_sha256?: string;
  previous_static_prefix_sha256?: string | null;
  static_prefix_matches_previous?: boolean | null;
  cache_lint?: CacheLint;
  retrieval?: RetrievalInspection;
  token_breakdown: Record<string, number>;
  activated_world_info: string[];
  activated_world_info_details?: Array<{ label: string; matched_keys: string[] }>;
  activated_capsules: string[];
  activated_capsule_details?: Array<{ id: string; summary_text: string; score: number; matched_keywords: string[]; source: string }>;
  cache_lint_warnings: string[];
  messages: Array<{ role: string; content: string }>;
}
