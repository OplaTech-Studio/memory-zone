export interface MemoryFact {
  uuid: string;
  source_node_uuid: string;
  source_node_name: string;
  target_node_uuid: string;
  target_node_name: string;
  name: string;
  fact: string;
  created_at: string;
}

export interface Project {
  id: string;
  name: string;
  created_at: string;
}

export interface MemoryEntity {
  uuid: string;
  name: string;
  summary: string;
  created_at: string;
  labels?: string[];
}

export interface Episode {
  uuid: string;
  name: string;
  source: string;
  source_description: string;
  created_at: string;
  content: string;
}

export interface Community {
  uuid: string;
  name: string;
  summary: string | null;
  created_at: string;
}

export interface Stats {
  entity_count: number;
  relationship_count: number;
  episode_count: number;
  /** This project's build spend, measured from the model endpoint's usage field. */
  total_tokens_used: number;
  input_tokens: number;
  output_tokens: number;
  /** Times this project's memory has been read. Exact. */
  retrieval_calls: number;
  /** Estimated total size of the blocks returned (characters/4). */
  retrieval_tokens: number;
  /** null when nothing has been read yet — absence, not zero. */
  retrieval_tokens_per_call: number | null;
}

export interface ApiKey {
  id: string;
  prefix: string;
  name: string;
  created_at: string;
}

/**
 * Replaces the old TokenSavingsMetrics ({saved, percent, showSavings}), which drove a
 * "Context Saved — 34%" card. That percentage was not measured. It came from a loop in the
 * browser that assumed a memory-less agent resends its entire episode history every turn,
 * costed with characters/4, against a hardcoded 900 tokens per retrieval — a constant this
 * project's own notes record as ~4,400 once someone measured it, so the percentage was
 * inflated several-fold. Its own comment admitted the graph build cost was excluded because
 * including it "was stuck at 0%", which is fitting the formula to the wanted answer.
 *
 * The quantity it claimed to show is also unobservable from here: it belongs to the calling
 * agent's token ledger, spent in another process on another key. What replaces it is what this
 * service can actually see — the measured cost of reading this project's memory.
 */
export interface RetrievalCostMetrics {
  /** Times memory has been read. Exact count from the server. */
  calls: number;
  /** Estimated tokens per read (characters/4), or null when never read. */
  perCall: number | null;
  /** Estimated total handed to callers so far. */
  total: number;
}

export type TabKey =
  | "graph"
  | "memories"
  | "episodes"
  | "knowledge"
  | "code"
  | "sagas"
  | "communities"
  | "keys"
  | "projects";
