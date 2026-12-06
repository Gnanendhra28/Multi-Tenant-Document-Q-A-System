import type {
  AskRequest,
  AskResponse,
  DocumentDetail,
  DocumentItem,
  DocumentMetadata,
  EnqueueResponse,
  IngestionJob,
  InviteCreateResponse,
  InviteItem,
  InviteRole,
  LLMUsageSummary,
  ManageableUserRole,
  PlatformAuditLog,
  PlatformHealth,
  PlatformOwner,
  PlatformProvisionResponse,
  PlatformReplaceAdminResponse,
  PlatformTenantItem,
  PlatformTenantUserItem,
  SearchHit,
  SearchRequest,
  SessionUser,
  SystemHealth,
  TenantStatus,
  TenantUsage,
  UploadResponse,
  UserAccount,
  UserPasswordResetResponse,
  UserRole,
} from "./types";

export class ApiClientError extends Error {
  status: number;
  detail: string;
  requestId: string | null;
  code: string | null;
  stage: string | null;
  duplicate: boolean;
  documentId: string | null;
  chunks: number | null;

  constructor(
    status: number,
    detail: string,
    requestId: string | null = null,
    meta?: {
      code?: string | null;
      stage?: string | null;
      duplicate?: boolean;
      document_id?: string | null;
      chunks?: number | null;
    },
  ) {
    super(detail);
    this.name = "ApiClientError";
    this.status = status;
    this.detail = detail;
    this.requestId = requestId;
    this.code = meta?.code ?? null;
    this.stage = meta?.stage ?? null;
    this.duplicate = Boolean(meta?.duplicate);
    this.documentId = meta?.document_id ?? null;
    this.chunks = typeof meta?.chunks === "number" ? meta.chunks : null;
  }
}

type UnauthorizedHandler = () => void;
let unauthorizedHandler: UnauthorizedHandler | null = null;

export function setUnauthorizedHandler(handler: UnauthorizedHandler | null) {
  unauthorizedHandler = handler;
}

async function requestJson<T>(
  path: string,
  options: RequestInit & { retries?: number } = {},
): Promise<T> {
  const { retries = 0, ...init } = options;
  const maxAttempts =
    init.method && init.method !== "GET" ? 1 : 1 + Math.max(0, retries);

  let lastError: unknown;
  for (let attempt = 0; attempt < maxAttempts; attempt++) {
    try {
      const res = await fetch(path, { ...init, credentials: "same-origin" });
      const requestId = res.headers.get("x-request-id");
      if (!res.ok) {
        if (
          res.status === 401 &&
          unauthorizedHandler &&
          !path.startsWith("/api/auth/login") &&
          !path.startsWith("/api/auth/accept-invite") &&
          !path.startsWith("/api/auth/activate-admin") &&
          !path.startsWith("/api/auth/reset-password") &&
          !path.startsWith("/api/auth/me") &&
          !path.startsWith("/api/proxy/v1/me/password") &&
          !path.startsWith("/api/platform/")
        ) {
          unauthorizedHandler();
        }
        const body = await res
          .json()
          .catch(() => ({ detail: res.statusText || "Request failed" }));
        const err = new ApiClientError(
          res.status,
          body.detail || "Request failed",
          requestId,
          {
            code: body.code,
            stage: body.stage,
            duplicate: body.duplicate,
            document_id: body.document_id,
            chunks: body.chunks,
          },
        );
        if (attempt + 1 < maxAttempts && [502, 503, 504].includes(res.status)) {
          lastError = err;
          await new Promise((r) => setTimeout(r, 250 * (attempt + 1)));
          continue;
        }
        throw err;
      }
      return (await res.json()) as T;
    } catch (err) {
      if (err instanceof ApiClientError) throw err;
      if ((err as Error)?.name === "AbortError") throw err;
      lastError = new ApiClientError(503, "Network or server error");
      if (attempt + 1 >= maxAttempts) throw lastError;
    }
  }
  throw lastError;
}

const EXTENSION_MIME_MAP: Record<string, string> = {
  ".pdf": "application/pdf",
  ".txt": "text/plain",
  ".docx":
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
  ".pptx":
    "application/vnd.openxmlformats-officedocument.presentationml.presentation",
  ".csv": "text/csv",
};

export function resolveUploadMime(file: Pick<File, "name" | "type">): string {
  const browserMime = (file.type || "").split(";")[0].trim().toLowerCase();
  if (browserMime && browserMime !== "application/octet-stream") {
    return browserMime;
  }
  const lower = file.name.toLowerCase();
  const dotIdx = lower.lastIndexOf(".");
  if (dotIdx !== -1) {
    const mapped = EXTENSION_MIME_MAP[lower.slice(dotIdx)];
    if (mapped) return mapped;
  }
  return "application/octet-stream";
}

export const apiClient = {
  // Authentication
  loginAccount(
    payload: { tenant: string; username: string; password: string },
    signal?: AbortSignal,
  ) {
    return requestJson<{ user: SessionUser }>("/api/auth/login", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ mode: "account", ...payload }),
      signal,
    });
  },
  loginToken(token: string, signal?: AbortSignal) {
    return requestJson<{ user: SessionUser }>("/api/auth/login", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ mode: "token", token }),
      signal,
    });
  },
  acceptInvite(
    payload: { invite_token: string; username: string; password: string },
    signal?: AbortSignal,
  ) {
    return requestJson<{ user: SessionUser }>("/api/auth/accept-invite", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
      signal,
    });
  },
  activateCompanyAdmin(
    payload: { activation_token: string; password: string },
    signal?: AbortSignal,
  ) {
    return requestJson<{ user: SessionUser }>("/api/auth/activate-admin", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
      signal,
    });
  },
  submitPasswordReset(
    payload: { reset_token: string; new_password: string },
    signal?: AbortSignal,
  ) {
    return requestJson<{ user: SessionUser }>("/api/auth/reset-password", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
      signal,
    });
  },
  getAuthCapabilities(signal?: AbortSignal) {
    return requestJson<{ tenant_key_recovery_enabled: boolean }>(
      "/api/auth/capabilities",
      { signal },
    );
  },
  changeOwnPassword(
    payload: { current_password: string; new_password: string },
    signal?: AbortSignal,
  ) {
    return requestJson<{ status: string }>("/api/proxy/v1/me/password", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
      signal,
    });
  },
  logout() {
    return requestJson<{ status: string }>("/api/auth/logout", {
      method: "POST",
    });
  },
  me(signal?: AbortSignal) {
    return requestJson<{ user: SessionUser | null }>("/api/auth/me", {
      signal,
    });
  },

  // Platform Owner (isolated BFF + cookie boundary)
  platformLogin(
    payload: { username: string; password: string },
    signal?: AbortSignal,
  ) {
    return requestJson<{ owner: PlatformOwner }>("/api/platform/auth/login", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
      signal,
    });
  },
  platformLogout() {
    return requestJson<{ status: string }>("/api/platform/auth/logout", {
      method: "POST",
    });
  },
  platformMe(signal?: AbortSignal) {
    return requestJson<{ owner: PlatformOwner | null }>(
      "/api/platform/auth/me",
      { signal },
    );
  },
  platformListTenants(signal?: AbortSignal) {
    return requestJson<PlatformTenantItem[]>(
      "/api/platform/proxy/v1/platform/tenants",
      { signal, retries: 1 },
    );
  },
  platformCreateTenant(
    payload: {
      name: string;
      admin_username: string;
      expires_in_hours?: number;
    },
    signal?: AbortSignal,
  ) {
    return requestJson<PlatformProvisionResponse>(
      "/api/platform/proxy/v1/platform/tenants",
      {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
        signal,
      },
    );
  },
  platformUpdateTenantStatus(
    tenantId: string,
    status: TenantStatus,
    signal?: AbortSignal,
  ) {
    return requestJson<{ id: string; status: TenantStatus }>(
      `/api/platform/proxy/v1/platform/tenants/${encodeURIComponent(tenantId)}/status`,
      {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ status }),
        signal,
      },
    );
  },
  platformDeleteTenant(tenantId: string, signal?: AbortSignal) {
    return requestJson<{ status: string; id: string }>(
      `/api/platform/proxy/v1/platform/tenants/${encodeURIComponent(tenantId)}`,
      {
        method: "DELETE",
        signal,
      },
    );
  },
  platformListTenantUsers(tenantId: string, signal?: AbortSignal) {
    return requestJson<PlatformTenantUserItem[]>(
      `/api/platform/proxy/v1/platform/tenants/${encodeURIComponent(tenantId)}/users`,
      { signal, retries: 1 },
    );
  },
  platformReplaceCompanyAdmin(
    tenantId: string,
    payload: {
      new_username?: string;
      promote_user_id?: string;
      expires_in_hours?: number;
    },
    signal?: AbortSignal,
  ) {
    return requestJson<PlatformReplaceAdminResponse>(
      `/api/platform/proxy/v1/platform/tenants/${encodeURIComponent(tenantId)}/company-admin/replace`,
      {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
        signal,
      },
    );
  },
  platformHealth(signal?: AbortSignal) {
    return requestJson<PlatformHealth>(
      "/api/platform/proxy/v1/platform/health",
      { signal, retries: 1 },
    );
  },
  platformAuditLogs(limitRows = 50, signal?: AbortSignal) {
    return requestJson<PlatformAuditLog[]>(
      `/api/platform/proxy/v1/platform/audit?limit_rows=${limitRows}`,
      {
        signal,
        retries: 1,
      },
    );
  },

  // Health
  health(signal?: AbortSignal) {
    return requestJson<{ status: string }>("/api/proxy/health", {
      signal,
      retries: 1,
    });
  },
  systemHealth(signal?: AbortSignal) {
    return requestJson<SystemHealth>("/api/proxy/v1/system/health", {
      signal,
      retries: 1,
    });
  },

  // Documents & Ingestion Jobs
  listDocuments(limit = 50, offset = 0, signal?: AbortSignal) {
    return requestJson<DocumentItem[]>(
      `/api/proxy/v1/documents?limit=${limit}&offset=${offset}`,
      {
        signal,
        retries: 1,
      },
    );
  },
  getDocument(id: string, signal?: AbortSignal) {
    return requestJson<DocumentDetail>(
      `/api/proxy/v1/documents/${encodeURIComponent(id)}`,
      {
        signal,
        retries: 1,
      },
    );
  },
  getDocumentMetadata(id: string, signal?: AbortSignal) {
    return requestJson<DocumentMetadata>(
      `/api/proxy/v1/documents/${encodeURIComponent(id)}/metadata`,
      {
        signal,
        retries: 1,
      },
    );
  },
  deleteDocument(id: string) {
    return requestJson<{ status: string; id: string; title: string }>(
      `/api/proxy/v1/documents/${encodeURIComponent(id)}`,
      { method: "DELETE" },
    );
  },
  listJobs(limit = 50, signal?: AbortSignal) {
    return requestJson<IngestionJob[]>(`/api/proxy/v1/jobs?limit=${limit}`, {
      signal,
      retries: 1,
    });
  },
  getJob(id: string, signal?: AbortSignal) {
    return requestJson<IngestionJob>(
      `/api/proxy/v1/jobs/${encodeURIComponent(id)}`,
      { signal, retries: 1 },
    );
  },
  async enqueueUpload(
    file: File,
    signal?: AbortSignal,
  ): Promise<EnqueueResponse> {
    const buffer = await file.arrayBuffer();
    return requestJson<EnqueueResponse>("/api/proxy/v1/jobs", {
      method: "POST",
      headers: {
        "X-Filename": encodeURIComponent(file.name),
        "Content-Type": resolveUploadMime(file),
      },
      body: buffer,
      signal,
    });
  },
  async syncUpload(file: File, signal?: AbortSignal): Promise<UploadResponse> {
    const buffer = await file.arrayBuffer();
    return requestJson<UploadResponse>("/api/proxy/v1/uploads", {
      method: "POST",
      headers: {
        "X-Filename": encodeURIComponent(file.name),
        "Content-Type": resolveUploadMime(file),
      },
      body: buffer,
      signal,
    });
  },

  // Search & RAG Q&A
  search(payload: SearchRequest, signal?: AbortSignal) {
    return requestJson<SearchHit[]>("/api/proxy/v1/search", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
      signal,
    });
  },
  ask(payload: AskRequest, signal?: AbortSignal) {
    return requestJson<AskResponse>("/api/proxy/v1/ask", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
      signal,
    });
  },

  // Admin Usage & User Management
  tenantUsage(signal?: AbortSignal) {
    return requestJson<TenantUsage>("/api/proxy/v1/usage", {
      signal,
      retries: 1,
    });
  },
  llmUsage(signal?: AbortSignal) {
    return requestJson<LLMUsageSummary>("/api/proxy/v1/usage/llm", {
      signal,
      retries: 1,
    });
  },
  listUsers(signal?: AbortSignal) {
    return requestJson<UserAccount[]>("/api/proxy/v1/users", {
      signal,
      retries: 1,
    });
  },
  createUser(
    payload: { username: string; password: string; role: ManageableUserRole },
    signal?: AbortSignal,
  ) {
    return requestJson<{ id: string; role: ManageableUserRole }>(
      "/api/proxy/v1/users",
      {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
        signal,
      },
    );
  },
  updateUserRole(
    userId: string,
    role: ManageableUserRole,
    signal?: AbortSignal,
  ) {
    return requestJson<{
      id: string;
      role: UserRole;
      status: "active" | "disabled";
    }>(`/api/proxy/v1/users/${encodeURIComponent(userId)}`, {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ role }),
      signal,
    });
  },
  resetUserPassword(
    userId: string,
    expires_in_hours = 24,
    signal?: AbortSignal,
  ) {
    return requestJson<UserPasswordResetResponse>(
      `/api/proxy/v1/users/${encodeURIComponent(userId)}/reset-password`,
      {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ expires_in_hours }),
        signal,
      },
    );
  },
  updateUserStatus(
    userId: string,
    status: "active" | "disabled",
    signal?: AbortSignal,
  ) {
    return requestJson<{
      id: string;
      role: UserRole;
      status: "active" | "disabled";
    }>(`/api/proxy/v1/users/${encodeURIComponent(userId)}`, {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ status }),
      signal,
    });
  },
  rotateTenantKey(signal?: AbortSignal) {
    return requestJson<{ tenant_key: string; rotated_at: number }>(
      "/api/proxy/v1/tenant-key/rotate",
      {
        method: "POST",
        signal,
      },
    );
  },
  revokeUser(userId: string, signal?: AbortSignal) {
    return requestJson<{ status: string; id: string }>(
      `/api/proxy/v1/users/${encodeURIComponent(userId)}`,
      {
        method: "DELETE",
        signal,
      },
    );
  },
  listInvites(signal?: AbortSignal) {
    return requestJson<InviteItem[]>("/api/proxy/v1/invites", {
      signal,
      retries: 1,
    });
  },
  createInvite(
    payload: { role: InviteRole; expires_in_hours?: number },
    signal?: AbortSignal,
  ) {
    return requestJson<InviteCreateResponse>("/api/proxy/v1/invites", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
      signal,
    });
  },
  revokeInvite(inviteId: string, signal?: AbortSignal) {
    return requestJson<{ status: string; id: string }>(
      `/api/proxy/v1/invites/${encodeURIComponent(inviteId)}`,
      {
        method: "DELETE",
        signal,
      },
    );
  },
};
