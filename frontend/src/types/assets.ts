export interface PersonaItem {
  id: string;
  name: string;
  description: string;
  avatar_url: string;
  injection_mode: string;
  injection_depth: number;
}

export interface EmotionRecipeItem {
  id: string;
  label: string;
  ref_wav_rel: string;
  ref_text: string;
  anchor_alpha: number;
  default_speed: number;
  temperature: number;
  top_k: number;
  top_p: number;
  target_dbfs: number;
  default_pause_ms: number;
  cosyvoice_pause_ms?: number | null;
  instruct_text?: string;
  instruct_llm_scale?: number;
  description: string;
}

export interface PresetSummary {
  id: string;
  file_stem: string;
  name: string;
  source: string;
  has_override?: boolean;
  has_base?: boolean;
  prompt_count: number;
  cache_lint_warnings: string[];
}

export interface PresetPromptBlock {
  identifier: string;
  original_identifier?: string;
  name: string;
  role: string;
  marker: boolean;
  injection_position: number;
  injection_depth: number;
  injection_order?: number;
  forbid_overrides?: boolean;
  content: string;
}

export interface PresetDetail {
  id: string;
  name: string;
  source: string;
  raw_st_extras?: Record<string, unknown>;
  temperature: number;
  top_p: number;
  frequency_penalty: number;
  presence_penalty: number;
  max_tokens: number;
  squash_system_messages?: boolean;
  soft_content_char_limit: number;
  strip_stage_actions_for_tts: boolean;
  prompts: PresetPromptBlock[];
  prompt_order: Array<{
    character_id: number;
    order: Array<{ identifier: string; enabled: boolean }>;
  }>;
  regex_rules?: Array<{
    name?: string;
    scriptName?: string;
    scope?: string;
    pattern?: string;
    replacement?: string;
    findRegex?: string;
    replaceString?: string;
    disabled?: boolean;
    enabled?: boolean;
  }>;
  cache_lint_warnings?: string[];
}

export interface CapsuleItem {
  id: string;
  session_id: string;
  branch_id: string;
  leaf_msg_id: string;
  start_seq: number;
  end_seq: number;
  summary_text: string;
  keywords_json: string;
  is_pinned: number;
  embedding_model: string;
  has_embedding?: boolean;
  created_at: string;
}

export interface GlobalImpressionItem {
  id: string;
  character_id: string;
  source_session_id: string;
  source_session_title: string;
  source_capsule_id: string;
  summary_text: string;
  keywords_json: string;
  created_at: string;
  updated_at: string;
}

export interface MemoryStatusInfo {
  visible_messages: number;
  visible_turns: number;
  uncompressed_messages: number;
  uncompressed_turns: number;
  min_keep_turns: number;
  max_keep_turns: number;
  latest_capsule_end_seq: number;
  total_capsules: number;
  pinned_capsules: number;
  rag_capsules: number;
  embedded_capsules?: number;
  embedder_model?: string;
  embedder_ready?: boolean;
  can_manual_compress: boolean;
  inflight_summarizing: boolean;
  default_summarizer_prompt?: string;
  recall_mode?: string;
  rag_token_budget?: number;
}

export interface CharacterCard {
  _meta?: { can_undo?: boolean; revision?: string };
  spec?: string;
  spec_version?: string;
  data: {
    name?: string;
    nickname?: string;
    personality?: string;
    description?: string;
    scenario?: string;
    first_mes?: string;
    alternate_greetings?: string[];
    mes_example?: string;
    system_prompt?: string;
    post_history_instructions?: string;
    character_book?: Record<string, unknown>;
    [key: string]: unknown;
  };
}

export interface WorldInfoEntry {
  uid?: number | string;
  comment?: string;
  content: string;
  keys?: string[] | string;
  key?: string[] | string;
  secondary_keys?: string[] | string;
  keysecondary?: string[] | string;
  constant?: boolean;
  selective?: boolean;
  disable?: boolean;
  enabled?: boolean;
  position?: number;
  depth?: number;
  order?: number;
  probability?: number;
  [key: string]: unknown;
}

export interface WorldInfoBook {
  name?: string;
  version?: number;
  entries: WorldInfoEntry[];
}

