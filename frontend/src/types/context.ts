import type { PromptInspectResponse, RetrievalCandidate } from "./chat";
export type { ContextBudgetSummary } from "./chat";

export type NodeType = "source" | "sink" | "score" | "limit" | "kind" | "category";
export interface RecallNode {
  id: string;
  type: NodeType;
  value?: number | "seed" | "live" | import("./livingMemory").ItemCategory;
  disabled?: boolean;
}
export type Link = [string, string];
export interface RecallFlow { nodes: RecallNode[]; edges: Link[] }
export interface ContextDraft {
  max_context_tokens: number;
  max_window_tokens: number;
  max_window_turns: number;
  recall_flow: RecallFlow;
  window_strategy?: "legacy_half" | "watermark";
  summarizer_max_context_tokens?: number;
}

export interface RecallTrace {
  items: Array<RetrievalCandidate & { text_full: string }>;
  steps: Array<{id: string; input: number[]; output: number[]}>;
}

export interface ContextPreview extends Partial<PromptInspectResponse> {
  token_breakdown: PromptInspectResponse["token_breakdown"];
  workbench: {
    redacted?: boolean;
    selected_count?: number;
    candidate_count?: number;
    character_id: string;
    branch_id: string;
    model_configured: boolean;
    plugins_skipped: boolean;
    window_enabled: boolean;
    consolidation_enabled: boolean;
    completed_turns: number;
    retained_history_turns: number;
    removed_for_budget: number;
    window_due: boolean;
    history_truncated: boolean;
    world_constant_count: number;
    world_dynamic_count: number;
  };
}
