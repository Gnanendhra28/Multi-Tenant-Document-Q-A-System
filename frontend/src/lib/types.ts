export type UserRole = "company_admin" | "member" | "reader";
export type ManageableUserRole = "member" | "reader";

export interface SessionUser {
  tenant_id: string;
  tenant_name: string;
  user_id: string;
  username: string;
  role: UserRole;
  must_change_password?: boolean;
}

export interface PlatformOwner {
  user_id: string;
  username: string;
  role: "system_owner";
}

export interface DocumentItem {
  id: string;
  title: string;
}

export interface DocumentDetail {
  id: string;
  title: string;
  text: string;
}

export interface DocumentMetadata {
  document_id: string;
  status: "indexed" | "unindexed";
  chunks: number;
  title: string;
  created_at: string;
  filename: string | null;
  media_type: string | null;
  byte_count: number | null;
  page_count: number | null;
  metadata: Record<string, string>;
  model: string | null;
}

export type JobStatus = "pending" | "processing" | "completed" | "failed";

export interface IngestionJob {
  id: string;
  filename?: string;
  mime?: string;
  status: JobStatus;
  attempts: number;
  document_id: string | null;
  failure: string | null;
  correlation?: string;
}

export interface EnqueueResponse {
  id: string;
  status: JobStatus;
  document_id?: string | null;
  chunks?: number;
  duplicate?: boolean;
}

export interface UploadResponse {
  document_id: string;
  status: "indexed" | "unindexed";
  chunks: number;
}

export interface RefinementOptions {
  transform?: boolean;
  rerank?: boolean;
  neighbors?: boolean;
  document_id?: string | null;
  page?: number | null;
  dense_weight?: number;
  bm25_weight?: number;
  contextual?: boolean;
  deduplicate?: boolean;
  neighbor_window?: number;
  multi_query?: boolean;
  conversation_context?: string[] | null;
  metadata_filters?: Record<string, string> | null;
  confidence_threshold?: number | null;
}

export interface SearchRequest {
  query: string;
  method?: "dense" | "bm25" | "hybrid";
  k?: number;
  candidates?: number;
  rrf_k?: number;
  refinement?: RefinementOptions | null;
}

export interface Contribution {
  rank: number;
  raw_score: number;
  contribution: number;
}

export interface SearchHit {
  chunk_id: string;
  document_id: string;
  title: string;
  position: number;
  page: number;
  start_offset: number;
  end_offset: number;
  content: string;
  score: number;
  provenance: Record<string, Contribution>;
}

export interface AskRequest {
  question: string;
  top_k?: number;
  refinement?: RefinementOptions | null;
}

export interface Citation {
  document_id: string;
  document_title: string;
  chunk_id: string;
  page_number: number | null;
  excerpt: string;
}

export type EvidenceStatus =
  | "supported"
  | "partially_supported"
  | "conflicting"
  | "insufficient_evidence";

export interface LLMUsageTokens {
  input_tokens: number | null;
  output_tokens: number | null;
}

export interface AskResponse {
  answer: string;
  citations: Citation[];
  insufficient_evidence: boolean;
  evidence_status: EvidenceStatus;
  retrieved_chunk_count: number;
  model: string;
  usage: LLMUsageTokens;
}

export interface TenantUsage {
  documents: number;
  indexed: number;
  passages: number;
}

export interface LLMUsageByModel {
  model: string;
  provider: string;
  requests: number;
  total_tokens: number;
  estimated_cost_usd: number;
}

export interface LLMUsageByUser {
  user_id: string;
  requests: number;
  total_tokens: number;
  estimated_cost_usd: number;
}

export interface LLMUsageRecent {
  id: string;
  user_id: string | null;
  provider: string;
  model: string;
  request_id: string | null;
  input_tokens: number;
  output_tokens: number;
  total_tokens: number;
  estimated_cost_usd: number;
  latency_ms: number;
  success: number;
  error_code: string | null;
  created_at: string;
}

export interface LLMUsageSummary {
  tenant_id: string;
  total_requests: number;
  successful_requests: number;
  failed_requests: number;
  input_tokens: number;
  output_tokens: number;
  total_tokens: number;
  estimated_cost_usd: number;
  avg_latency_ms: number;
  by_model: LLMUsageByModel[];
  by_user: LLMUsageByUser[];
  recent: LLMUsageRecent[];
}

export interface ProviderHealthEntry {
  calls: number;
  successes: number;
  failures: number;
  retries: number;
  avg_latency_ms: number;
  error_rate: number;
  last_error_code: string | null;
  circuit_state: "closed" | "open" | "half_open";
}

export interface SystemHealth {
  status: "healthy" | "degraded" | "unavailable";
  api: string;
  database: string;
  tenant_id: string;
  stale_jobs: number;
  jobs: Record<"pending" | "processing" | "completed" | "failed", number>;
}

export interface PlatformHealth {
  status: "healthy" | "degraded" | "unavailable";
  api: string;
  database: string;
  redis: string;
  worker: string;
  worker_heartbeat_age_s: number | null;
  stale_jobs: number;
  llm_status: string;
  llm_providers: Record<string, ProviderHealthEntry>;
  jobs: Record<"pending" | "processing" | "completed" | "failed", number>;
  metrics: {
    total_tenants: number;
    active_tenants: number;
    suspended_tenants: number;
    total_users: number;
    total_documents: number;
    total_llm_requests: number;
  };
}

export type AccountStatus = "active" | "pending" | "disabled";

export interface UserAccount {
  id: string;
  username: string;
  role: UserRole;
  status?: AccountStatus;
  must_change_password?: boolean;
}

export interface UserPasswordResetResponse {
  id: string;
  user_id: string;
  reset_token: string;
  expires: number;
}

export type TenantStatus = "active" | "suspended";

export interface PlatformTenantItem {
  id: string;
  name: string;
  status: TenantStatus;
  created_at: number;
  company_admin_id: string | null;
  company_admin_username: string | null;
  company_admin_status: AccountStatus | null;
  user_count: number;
  document_count: number;
  llm_request_count: number;
}

export interface PlatformTenantUserItem {
  id: string;
  username: string;
  role: UserRole;
  status: AccountStatus;
}

export interface PlatformProvisionResponse {
  tenant: {
    id: string;
    name: string;
    status: TenantStatus;
    created_at: number;
  };
  company_admin: {
    id: string;
    username: string;
    role: "company_admin";
    status: "pending";
  };
  activation_token: string;
  expires: number;
}

export interface PlatformReplaceAdminResponse {
  tenant_id: string;
  company_admin: {
    id: string;
    username: string;
    role: "company_admin";
    status: "pending";
  };
  activation_token: string;
  expires: number;
}

export interface PlatformAuditLog {
  id: string;
  actor_id: string | null;
  action: string;
  target_tenant_id: string | null;
  target_account_id: string | null;
  metadata: Record<string, unknown>;
  created_at: number;
}

export type InviteRole = "member" | "reader";

export interface InviteItem {
  id: string;
  role: InviteRole;
  created_by: string;
  created_at: number;
  expires: number;
  used_at: number | null;
  used_by: string | null;
}

export interface InviteCreateResponse {
  id: string;
  invite_token: string;
  role: InviteRole;
  created_at: number;
  expires: number;
}
