export type PlatformType = "mobile" | "pc";
export type ModeType = "offline" | "llm";
export type ToolActionType = "audit" | "delta" | "impact";
export type OutcomeActionType =
  | "audit"
  | "delta"
  | "impact"
  | "ask_platform"
  | "need_profile"
  | "clarify_target"
  | "clarify_conflict";

export type RunStateType =
  | "accepted"
  | "planned"
  | "running"
  | "completed"
  | "clarification"
  | "failed"
  | "cancelled";

export interface HealthInfo {
  status: string;
  service: string;
  version: string;
  split: string;
  policy_source: string;
  policy_digest: string;
  limits_px: Record<PlatformType, number>;
  default_mode: ModeType;
  supported_modes: ModeType[];
  llm_configured: boolean;
  llm_model: string | null;
}

export interface BundleMeta {
  id: string;
  display_name: string;
  versions: string[];
  deliver_effects: string[];
  previous_deliver_effects: string[];
  known_textures: string[];
  bundle_digest: string;
}

export interface BundlesResponse {
  split: string;
  limits_px: Record<PlatformType, number>;
  bundles: BundleMeta[];
}

export interface EvidenceRecord {
  item: string;
  issue_type?: "missing" | "oversize" | "impact";
  asset_id?: string;
  width?: number;
  height?: number;
  limit_px?: number;
  exists_in_current?: boolean;
  affected_count?: number;
  affected_effects?: string[];
  paths: string[][];
  previous_state?: string;
  rule_basis?: string;
  suggestion?: string;
}

export interface ToolCallRecord {
  tool: string;
  args: Record<string, unknown>;
  duration_ms: number;
  cache_hit: boolean;
  retried: boolean;
  item_count: number;
}

export interface ErrorDetail {
  code: string;
  message: string;
  retryable: boolean;
  request_id: string;
}

export interface RunStatusResponse {
  run_id: string;
  request_id: string;
  session_id: string;
  state: RunStateType;
  stage: string;
  action: OutcomeActionType | null;
  bundle: string;
  bundle_display_name: string | null;
  platform: PlatformType | null;
  target_texture: string | null;
  items: string[];
  evidence: EvidenceRecord[];
  summary: string;
  scope_note: string;
  mode: ModeType;
  candidates: string[];
  sampling_checklist: string[];
  tool_calls: ToolCallRecord[];
  timings_ms: Record<string, number>;
  error: ErrorDetail | null;
  created_at: string;
  finished_at: string | null;
}

export interface RunEvent {
  run_id: string;
  seq: number;
  type: string;
  payload: Record<string, unknown>;
  timestamp: string;
}

export interface DebugOptions {
  delay_ms?: number;
  fault?: "tool_timeout" | "corrupt_snapshot" | "transient_once" | null;
}

export interface RunCreatePayload {
  request_id: string;
  session_id: string;
  bundle: string;
  platform?: PlatformType | null;
  question?: string | null;
  action?: ToolActionType | null;
  texture?: string | null;
  mode: ModeType;
  debug?: DebugOptions | null;
}

export interface RunAcceptedResponse {
  run_id: string;
  request_id: string;
  session_id: string;
  state: RunStateType;
  deduplicated: boolean;
}

export interface DiagnosticResponse {
  lookup_id: string;
  log_file: string;
  records: Array<Record<string, unknown>>;
}
