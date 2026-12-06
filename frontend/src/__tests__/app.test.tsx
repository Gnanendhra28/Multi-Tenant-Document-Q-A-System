import React from "react";
import { describe, expect, it, vi, beforeEach } from "vitest";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { apiClient, ApiClientError, setUnauthorizedHandler } from "@/lib/api-client";
import { GET as getAuthMe } from "@/app/api/auth/me/route";
import { GET as getPlatformMe } from "@/app/api/platform/auth/me/route";
import { GET as platformProxyGet } from "@/app/api/platform/proxy/[...path]/route";
import { GET as tenantProxyGet } from "@/app/api/proxy/[...path]/route";
import { hasUnsafePathSegment, verifySameOriginCsrf } from "@/lib/bff-security";
import { NextRequest } from "next/server";
import { IngestionPipeline } from "@/components/documents/ingestion-pipeline";
import { ProtectedRoute } from "@/components/layout/protected-route";
import { AppShell } from "@/components/layout/app-shell";
import { UploadDialog } from "@/components/documents/upload-dialog";
import { ConfirmDialog } from "@/components/ui/confirm-dialog";
import { EmptyState } from "@/components/ui/empty-state";
import { FilterBar } from "@/components/ui/filter-bar";
import { SearchInput } from "@/components/ui/search-input";
import { StatusBadge } from "@/components/ui/status-badge";
import LoginPage from "@/app/login/page";
import ActivatePage from "@/app/activate/page";
import ResetPasswordPage from "@/app/reset-password/page";
import PlatformLoginPage from "@/app/platform/login/page";
import PlatformConsolePage from "@/app/platform/page";
import DocumentsPage from "@/app/documents/page";
import AskPage from "@/app/ask/page";
import UsagePage from "@/app/usage/page";
import UsersPage from "@/app/users/page";

const pushMock = vi.fn();
const replaceMock = vi.fn();
let mockSearchParams = new URLSearchParams();

vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: pushMock, replace: replaceMock }),
  usePathname: () => "/dashboard",
  useSearchParams: () => mockSearchParams,
}));

const mockAuthState: {
  user: {
    tenant_id: string;
    tenant_name: string;
    user_id: string;
    username: string;
    role: "company_admin" | "member" | "reader" | "platform_owner";
    must_change_password: boolean;
  } | null;
  loading: boolean;
  sessionExpired: boolean;
  setUser: ReturnType<typeof vi.fn>;
  refreshSession: ReturnType<typeof vi.fn>;
  logout: ReturnType<typeof vi.fn>;
} = {
  user: {
    tenant_id: "t-1",
    tenant_name: "Acme",
    user_id: "u-1",
    username: "alice",
    role: "company_admin",
    must_change_password: false,
  },
  loading: false,
  sessionExpired: false,
  setUser: vi.fn(),
  refreshSession: vi.fn(),
  logout: vi.fn(),
};

vi.mock("@/lib/auth-context", () => ({
  useAuth: () => mockAuthState,
}));

vi.mock("next/headers", () => ({
  cookies: async () => ({
    get: () => undefined,
    delete: vi.fn(),
  }),
}));

function renderWithQuery(ui: React.ReactNode) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(<QueryClientProvider client={qc}>{ui}</QueryClientProvider>);
}

beforeEach(() => {
  vi.restoreAllMocks();
  pushMock.mockReset();
  replaceMock.mockReset();
  mockSearchParams = new URLSearchParams();
  mockAuthState.user = {
    tenant_id: "t-1",
    tenant_name: "Acme",
    user_id: "u-1",
    username: "alice",
    role: "company_admin",
    must_change_password: false,
  };
  mockAuthState.loading = false;
});

describe("Enterprise SaaS Frontend", () => {
  it("renders ingestion pipeline stages accurately including failure state", () => {
    const { rerender } = render(<IngestionPipeline status="pending" />);
    expect(screen.getByLabelText("Ingestion status: pending")).toBeInTheDocument();
    expect(screen.getByText("Queued")).toBeInTheDocument();

    rerender(<IngestionPipeline status="completed" />);
    expect(screen.getByText("Indexed")).toBeInTheDocument();

    rerender(<IngestionPipeline status="failed" />);
    expect(screen.getByText("Failed")).toBeInTheDocument();
  });

  it("enforces RBAC route protection and role-aware grouped navigation", () => {
    mockAuthState.user!.role = "reader";
    render(
      <ProtectedRoute allowedRoles={["company_admin"]}>
        <div>Secret Admin Console</div>
      </ProtectedRoute>,
    );
    expect(screen.getByText(/Access Restricted \(403\)/i)).toBeInTheDocument();
    expect(screen.queryByText("Secret Admin Console")).not.toBeInTheDocument();

    const { rerender } = render(
      <AppShell>
        <div>Body</div>
      </AppShell>,
    );
    expect(screen.getByText("Document Intelligence")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Overview" })).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Documents" })).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Ask" })).toBeInTheDocument();
    expect(screen.queryByText("ADMINISTRATION")).not.toBeInTheDocument();
    expect(screen.queryByRole("link", { name: "Users" })).not.toBeInTheDocument();
    expect(screen.queryByRole("link", { name: "Usage" })).not.toBeInTheDocument();
    expect(screen.queryByRole("link", { name: "System Health" })).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Sign out" })).toBeInTheDocument();

    mockAuthState.user!.role = "company_admin";
    rerender(
      <AppShell>
        <div>Body</div>
      </AppShell>,
    );
    expect(screen.getByText("ADMINISTRATION")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Users" })).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Usage" })).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "System Health" })).toBeInTheDocument();
  });

  it("validates login form with Zod before calling backend", async () => {
    mockAuthState.user = null;
    const loginSpy = vi.spyOn(apiClient, "loginAccount");
    renderWithQuery(<LoginPage />);
    fireEvent.click(screen.getByRole("button", { name: "Sign in" }));
    await waitFor(() => {
      expect(screen.getByText("Tenant name is required")).toBeInTheDocument();
      expect(screen.getByText("Username is required")).toBeInTheDocument();
      expect(screen.getByText("Password is required")).toBeInTheDocument();
    });
    expect(loginSpy).not.toHaveBeenCalled();
  });

  it("normalizes API errors, handles 401 expiration, and retries GET 503 once", async () => {
    const onUnauth = vi.fn();
    setUnauthorizedHandler(onUnauth);
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(
        new Response(JSON.stringify({ detail: "Temporary outage" }), { status: 503 }),
      )
      .mockResolvedValueOnce(
        new Response(JSON.stringify({ documents: 2, indexed: 2, passages: 5 }), {
          status: 200,
          headers: { "x-request-id": "req-123" },
        }),
      );
    vi.stubGlobal("fetch", fetchMock);
    const res = await apiClient.tenantUsage();
    expect(res.documents).toBe(2);
    expect(fetchMock).toHaveBeenCalledTimes(2);

    fetchMock.mockResolvedValueOnce(
      new Response(JSON.stringify({ detail: "Invalid platform credentials" }), { status: 401 }),
    );
    await expect(apiClient.platformLogin({ username: "root", password: "wrong" })).rejects.toBeInstanceOf(ApiClientError);
    expect(onUnauth).toHaveBeenCalledTimes(0);

    fetchMock.mockResolvedValueOnce(
      new Response(JSON.stringify({ detail: "Expired" }), {
        status: 401,
        headers: { "x-request-id": "req-401" },
      }),
    );
    await expect(apiClient.listDocuments()).rejects.toBeInstanceOf(ApiClientError);
    expect(onUnauth).toHaveBeenCalledTimes(1);
    setUnauthorizedHandler(null);
  });

  it("validates uploaded file extensions including DOCX/PPTX/CSV, resolves client MIME fallbacks, and submits valid files", async () => {
    const enqueueSpy = vi.spyOn(apiClient, "enqueueUpload").mockResolvedValue({ id: "job-1", status: "pending" });
    const onUploaded = vi.fn();
    render(<UploadDialog onUploaded={onUploaded} />);
    fireEvent.click(screen.getByRole("button", { name: /Upload Documents/i }));

    const input = document.getElementById("doc-upload-input") as HTMLInputElement;
    expect(input.accept).toContain(".docx");
    expect(input.accept).toContain(".pptx");
    expect(input.accept).toContain(".csv");

    const badFile = new File(["bin"], "malware.exe", { type: "application/octet-stream" });
    fireEvent.change(input, { target: { files: [badFile] } });
    expect(screen.getByRole("alert")).toHaveTextContent(/Invalid file "malware.exe"/i);

    const docxFile = new File(["PK\x03\x04"], "spec.docx", { type: "" });
    const pptxFile = new File(["PK\x03\x04"], "deck.pptx", { type: "application/octet-stream" });
    const csvFile = new File(["a,b\n1,2\n"], "data.csv", { type: "" });
    const pdfFile = new File(["%PDF-1.4 content"], "handbook.pdf", { type: "application/pdf" });
    fireEvent.change(input, { target: { files: [docxFile, pptxFile, csvFile, pdfFile] } });
    fireEvent.click(screen.getByRole("button", { name: /Submit 4 File/i }));
    await waitFor(() => {
      expect(enqueueSpy).toHaveBeenCalledTimes(4);
      expect(onUploaded).toHaveBeenCalled();
    });

    // Verify MIME fallback when browsers omit file.type or send application/octet-stream
    const { resolveUploadMime } = await import("@/lib/api-client");
    expect(resolveUploadMime(docxFile)).toBe("application/vnd.openxmlformats-officedocument.wordprocessingml.document");
    expect(resolveUploadMime(pptxFile)).toBe("application/vnd.openxmlformats-officedocument.presentationml.presentation");
    expect(resolveUploadMime(csvFile)).toBe("text/csv");
    expect(resolveUploadMime(pdfFile)).toBe("application/pdf");

    // Verify Immediate mode distinguishes Indexed, Duplicate (409), and Failed independently
    vi.spyOn(apiClient, "syncUpload")
      .mockResolvedValueOnce({ document_id: "doc-csv", status: "indexed", chunks: 12 })
      .mockRejectedValueOnce(
        new ApiClientError(409, "Document already indexed", "req-dup", {
          code: "DUPLICATE_DOCUMENT",
          stage: "deduplication",
          duplicate: true,
          document_id: "doc-existing",
          chunks: 8,
        }),
      )
      .mockRejectedValueOnce(
        new ApiClientError(422, "Corrupted archive", "req-err", {
          code: "INVALID_FILE_CONTENT",
          stage: "validation",
        }),
      );
    fireEvent.click(screen.getByRole("button", { name: /Immediate/i }));
    fireEvent.change(input, { target: { files: [csvFile, pdfFile, docxFile] } });
    fireEvent.click(screen.getByRole("button", { name: /Submit 3 File/i }));
    await waitFor(() => {
      expect(screen.getByText(/Indexed \(12 chunks\)/)).toBeInTheDocument();
      expect(screen.getByText(/Duplicate — document already indexed \(8 chunks\)/)).toBeInTheDocument();
      expect(screen.getByText(/\[validation\] Corrupted archive/)).toBeInTheDocument();
    });
  });

  it("renders grounded Q&A answers, abstentions, and opens citation source preview", async () => {
    vi.spyOn(apiClient, "ask")
      .mockResolvedValueOnce({
        answer: "Annual leave is 20 days.",
        citations: [
          {
            document_id: "doc-1",
            document_title: "handbook.pdf",
            chunk_id: "chunk-1",
            page_number: 2,
            excerpt: "Annual leave is 20 days.",
          },
          {
            document_id: "doc-1",
            document_title: "handbook.pdf",
            chunk_id: "chunk-2",
            page_number: 1,
            excerpt: "Page 1 overview.",
          },
        ],
        insufficient_evidence: false,
        evidence_status: "supported",
        retrieved_chunk_count: 2,
        model: "mock-evidence-v1",
        usage: { input_tokens: 100, output_tokens: 12 },
      })
      .mockResolvedValueOnce({
        answer: "Only part of the question is supported. Annual leave is 20 days.",
        citations: [
          {
            document_id: "doc-1",
            document_title: "handbook.pdf",
            chunk_id: "chunk-1",
            page_number: 2,
            excerpt: "Annual leave is 20 days.",
          },
        ],
        insufficient_evidence: true,
        evidence_status: "partially_supported",
        retrieved_chunk_count: 1,
        model: "mock-evidence-v1",
        usage: { input_tokens: 60, output_tokens: 18 },
      })
      .mockResolvedValueOnce({
        answer: "The available document evidence is insufficient to answer this question reliably.",
        citations: [],
        insufficient_evidence: true,
        evidence_status: "insufficient_evidence",
        retrieved_chunk_count: 0,
        model: "mock-evidence-v1",
        usage: { input_tokens: 50, output_tokens: 10 },
      });

    vi.spyOn(apiClient, "getDocument").mockResolvedValue({
      id: "doc-1",
      title: "handbook.pdf",
      text: "Page 1 overview.\fPage 2 policy: Annual leave is 20 days.",
    });
    vi.spyOn(apiClient, "getDocumentMetadata").mockResolvedValue({
      document_id: "doc-1",
      status: "indexed",
      chunks: 2,
      title: "handbook.pdf",
      created_at: "2026-12-04T00:00:00Z",
      filename: "handbook.pdf",
      media_type: "application/pdf",
      byte_count: 1024,
      page_count: 2,
      metadata: { department: "hr" },
      model: "local-concepts-v1:384",
    });

    renderWithQuery(<AskPage />);
    const input = screen.getByLabelText("Ask a question");
    fireEvent.change(input, { target: { value: "How many annual leave days?" } });
    fireEvent.click(screen.getByRole("button", { name: "Ask" }));

    await waitFor(() => {
      expect(screen.getByText("Supported & Grounded")).toBeInTheDocument();
      expect(screen.getByText(/Verified Citations \(2\)/)).toBeInTheDocument();
      expect(screen.getByText("Page 2 of 2")).toBeInTheDocument();
      expect(screen.getByText("Citation 1 of 2")).toBeInTheDocument();
    });

    fireEvent.click(screen.getByRole("button", { name: "Next Citation" }));
    await waitFor(() => {
      expect(screen.getByText("Citation 2 of 2")).toBeInTheDocument();
      expect(screen.getByText("Page 1 of 2")).toBeInTheDocument();
    });

    // Partially supported case shows qualification notice, verified partial answer, and citations
    fireEvent.change(input, { target: { value: "What are annual leave days and guaranteed bonuses?" } });
    fireEvent.click(screen.getByRole("button", { name: "Ask" }));
    await waitFor(() => {
      expect(screen.getByText("Partially Supported")).toBeInTheDocument();
      expect(screen.getByText(/Partial support — only the verified supported portion/)).toBeInTheDocument();
      expect(screen.getByText(/Only part of the question is supported\./)).toBeInTheDocument();
    });

    // Follow-up abstention case
    fireEvent.change(input, { target: { value: "What is the office address?" } });
    fireEvent.click(screen.getByRole("button", { name: "Ask" }));
    await waitFor(() => {
      expect(screen.getByText(/Insufficient Evidence \(Abstained\)/)).toBeInTheDocument();
    });
  });

  it("validates admin user password length, blocks company_admin promotion/deletion, confirms revoke, and renders usage dashboard metrics", async () => {
    vi.spyOn(apiClient, "listUsers").mockResolvedValue([
      { id: "u-1", username: "alice", role: "company_admin", status: "active" },
      { id: "u-2", username: "bob", role: "member", status: "active" },
    ]);
    vi.spyOn(apiClient, "listInvites").mockResolvedValue([]);
    vi.spyOn(apiClient, "getAuthCapabilities").mockResolvedValue({ tenant_key_recovery_enabled: false });
    vi.spyOn(apiClient, "createInvite").mockResolvedValue({
      id: "inv-1",
      invite_token: "test-invite-token-1234567890",
      role: "member",
      created_at: 1796388000,
      expires: 1796474400,
    });
    const revokeSpy = vi.spyOn(apiClient, "revokeUser").mockResolvedValue({ status: "ok", id: "u-2" });

    renderWithQuery(<UsersPage />);
    // Create User Role selector contains only member & reader (no company_admin)
    const newRoleSelect = screen.getByLabelText("Role") as HTMLSelectElement;
    expect(Array.from(newRoleSelect.options).map((o) => o.value)).toEqual(["member", "reader"]);
    expect(screen.queryByText("Tenant Recovery Root Key")).not.toBeInTheDocument();

    fireEvent.change(screen.getByLabelText("Username"), { target: { value: "charlie" } });
    fireEvent.change(screen.getByLabelText("Password"), { target: { value: "short" } });
    fireEvent.click(screen.getByRole("button", { name: "Create User" }));
    await waitFor(() => {
      expect(screen.getByText("Password must be at least 12 characters")).toBeInTheDocument();
    });

    fireEvent.click(screen.getByRole("button", { name: "Generate Invite Link" }));
    await waitFor(() => {
      expect(screen.getByText(/Single-use invite generated/i)).toBeInTheDocument();
    });

    await waitFor(() => {
      expect(screen.getByText("Platform Managed")).toBeInTheDocument();
      expect(screen.getByLabelText("Revoke bob")).toBeInTheDocument();
      expect(screen.queryByLabelText("Revoke alice")).not.toBeInTheDocument();
    });
    fireEvent.click(screen.getByLabelText("Revoke bob"));
    expect(screen.getByText("Revoke Tenant Account")).toBeInTheDocument();
    expect(revokeSpy).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole("button", { name: "Revoke User" }));
    await waitFor(() => {
      expect(revokeSpy).toHaveBeenCalledWith("u-2");
    });

    vi.spyOn(apiClient, "llmUsage").mockResolvedValue({
      tenant_id: "t-1",
      total_requests: 14,
      successful_requests: 13,
      failed_requests: 1,
      input_tokens: 1200,
      output_tokens: 300,
      total_tokens: 1500,
      estimated_cost_usd: 0.0125,
      avg_latency_ms: 42.5,
      by_model: [{ model: "mock-evidence-v1", provider: "mock", requests: 14, total_tokens: 1500, estimated_cost_usd: 0.0125 }],
      by_user: [{ user_id: "u-1", requests: 14, total_tokens: 1500, estimated_cost_usd: 0.0125 }],
      recent: [
        {
          id: "rec-1",
          user_id: "u-1",
          provider: "mock",
          model: "mock-evidence-v1",
          request_id: "req-1",
          input_tokens: 100,
          output_tokens: 20,
          total_tokens: 120,
          estimated_cost_usd: 0.001,
          latency_ms: 12.3,
          success: 1,
          error_code: null,
          created_at: new Date().toISOString(),
        },
      ],
    });
    renderWithQuery(<UsagePage />);
    await waitFor(() => {
      expect(screen.getByText("1,500")).toBeInTheDocument();
      expect(screen.getByText("$0.0125")).toBeInTheDocument();
      expect(screen.getByRole("group", { name: "Date range filter" })).toBeInTheDocument();
    });
  });

  it("filters documents cleanly by title and file type including DOCX, PPTX, and CSV without deleting records", async () => {
    vi.spyOn(apiClient, "listDocuments").mockResolvedValue([
      { id: "d-1", title: "acme-handbook.pdf" },
      { id: "d-2", title: "training-ledger.txt" },
      { id: "d-3", title: "security-spec.docx" },
      { id: "d-4", title: "q4-roadmap.pptx" },
      { id: "d-5", title: "incidents.csv" },
    ]);
    vi.spyOn(apiClient, "listJobs").mockResolvedValue([]);

    renderWithQuery(<DocumentsPage />);
    await waitFor(() => {
      expect(screen.getByText("acme-handbook.pdf")).toBeInTheDocument();
      expect(screen.getByText("training-ledger.txt")).toBeInTheDocument();
      expect(screen.getByText("security-spec.docx")).toBeInTheDocument();
      expect(screen.getByText("q4-roadmap.pptx")).toBeInTheDocument();
      expect(screen.getByText("incidents.csv")).toBeInTheDocument();
    });

    const typeFilter = within(screen.getByRole("group", { name: "File type filter" }));
    fireEvent.click(typeFilter.getByRole("button", { name: /CSV/i }));
    expect(screen.queryByText("acme-handbook.pdf")).not.toBeInTheDocument();
    expect(screen.queryByText("security-spec.docx")).not.toBeInTheDocument();
    expect(screen.getByText("incidents.csv")).toBeInTheDocument();

    fireEvent.click(typeFilter.getByRole("button", { name: /DOCX/i }));
    expect(screen.queryByText("incidents.csv")).not.toBeInTheDocument();
    expect(screen.getByText("security-spec.docx")).toBeInTheDocument();

    fireEvent.click(typeFilter.getByRole("button", { name: /PPTX/i }));
    expect(screen.queryByText("security-spec.docx")).not.toBeInTheDocument();
    expect(screen.getByText("q4-roadmap.pptx")).toBeInTheDocument();
  });

  it("renders Inspect and Delete icon actions, confirms document deletion, and hides Delete for reader", async () => {
    vi.spyOn(apiClient, "listDocuments").mockResolvedValue([
      { id: "d-1", title: "acme-handbook.pdf" },
    ]);
    vi.spyOn(apiClient, "listJobs").mockResolvedValue([]);
    const getDocSpy = vi.spyOn(apiClient, "getDocument").mockResolvedValue({
      id: "d-1",
      title: "acme-handbook.pdf",
      text: "Handbook text",
    });
    vi.spyOn(apiClient, "getDocumentMetadata").mockResolvedValue({
      document_id: "d-1",
      status: "indexed",
      chunks: 1,
      title: "acme-handbook.pdf",
      created_at: "2026-01-01T00:00:00Z",
      filename: "acme-handbook.pdf",
      media_type: "application/pdf",
      byte_count: 100,
      page_count: 1,
      metadata: {},
      model: "local",
    });
    const deleteSpy = vi
      .spyOn(apiClient, "deleteDocument")
      .mockResolvedValue({ status: "deleted", id: "d-1", title: "acme-handbook.pdf" });

    const { unmount } = renderWithQuery(<DocumentsPage />);
    const inspectBtn = await screen.findByRole("button", {
      name: "Inspect acme-handbook.pdf",
    });
    const deleteBtn = screen.getByRole("button", {
      name: "Delete acme-handbook.pdf",
    });
    expect(inspectBtn).toBeInTheDocument();
    expect(deleteBtn).toBeInTheDocument();

    fireEvent.click(inspectBtn);
    await waitFor(() => expect(getDocSpy).toHaveBeenCalledWith("d-1", expect.anything()));

    fireEvent.click(deleteBtn);
    expect(
      await screen.findByText(/Permanently delete "acme-handbook.pdf"/i),
    ).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Delete Document" }));

    await waitFor(() => expect(deleteSpy).toHaveBeenCalledWith("d-1"));
    unmount();

    // Reader must see Inspect icon button but NOT Delete icon button
    const prevRole = mockAuthState.user!.role;
    mockAuthState.user = { ...mockAuthState.user!, role: "reader" };
    try {
      renderWithQuery(<DocumentsPage />);
      expect(
        await screen.findByRole("button", { name: "Inspect acme-handbook.pdf" }),
      ).toBeInTheDocument();
      expect(
        screen.queryByRole("button", { name: "Delete acme-handbook.pdf" }),
      ).not.toBeInTheDocument();
    } finally {
      mockAuthState.user = { ...mockAuthState.user!, role: prevRole };
    }
  });

  it("paginates lists at 10 rows per page cleanly", async () => {
    const twelveDocs = Array.from({ length: 12 }, (_, idx) => ({
      id: `doc-${idx + 1}`,
      title: `policy-document-${String(idx + 1).padStart(2, "0")}.pdf`,
    }));
    vi.spyOn(apiClient, "listDocuments").mockResolvedValue(twelveDocs);
    vi.spyOn(apiClient, "listJobs").mockResolvedValue([]);

    renderWithQuery(<DocumentsPage />);

    expect(await screen.findByText("policy-document-01.pdf")).toBeInTheDocument();
    expect(screen.getByText("policy-document-10.pdf")).toBeInTheDocument();
    expect(screen.queryByText("policy-document-11.pdf")).not.toBeInTheDocument();
    expect(screen.getByText("Page 1 / 2")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Next documents page" }));

    expect(await screen.findByText("policy-document-11.pdf")).toBeInTheDocument();
    expect(screen.getByText("policy-document-12.pdf")).toBeInTheDocument();
    expect(screen.queryByText("policy-document-01.pdf")).not.toBeInTheDocument();
    expect(screen.getByText("Page 2 / 2")).toBeInTheDocument();
  });

  it("renders reusable dark design system primitives accessibly", () => {
    const onConfirm = vi.fn();
    const onFilter = vi.fn();
    const onSearch = vi.fn();

    const { unmount } = render(
      <div>
        <StatusBadge status="success" label="Healthy" />
        <SearchInput value="query" onChange={onSearch} aria-label="Reusable search" />
        <FilterBar
          ariaLabel="Type filter"
          value="all"
          onChange={onFilter}
          options={[
            { value: "all", label: "All", count: 2 },
            { value: "pdf", label: "PDF", count: 1 },
          ]}
        />
        <EmptyState title="Nothing yet" description="No entries found." />
      </div>,
    );

    expect(screen.getByText("Healthy")).toBeInTheDocument();
    expect(screen.getByText("Nothing yet")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: /PDF/i }));
    expect(onFilter).toHaveBeenCalledWith("pdf");
    unmount();

    render(
      <ConfirmDialog
        open
        onOpenChange={() => {}}
        title="Confirm Action"
        description="Proceed with operation?"
        confirmLabel="Proceed"
        onConfirm={onConfirm}
      />,
    );
    fireEvent.click(screen.getByRole("button", { name: "Proceed" }));
    expect(onConfirm).toHaveBeenCalledTimes(1);
  });

  it("supports invite onboarding deep-link prefill and Zod validation on /login", async () => {
    mockAuthState.user = null;
    mockSearchParams = new URLSearchParams("invite=secret-invite-token-123456");
    const acceptSpy = vi.spyOn(apiClient, "acceptInvite").mockResolvedValue({
      user: {
        tenant_id: "t-1",
        tenant_name: "Acme",
        user_id: "u-9",
        username: "new.member",
        role: "member",
      },
    });

    renderWithQuery(<LoginPage />);
    const tokenInput = screen.getByLabelText("Invite Token") as HTMLInputElement;
    expect(tokenInput.value).toBe("secret-invite-token-123456");

    fireEvent.change(screen.getByLabelText("Choose Username"), { target: { value: "new.member" } });
    fireEvent.change(screen.getByLabelText("Create Password (min 12 chars)"), { target: { value: "short" } });
    fireEvent.click(screen.getByRole("button", { name: /Activate Account/i }));
    await waitFor(() => {
      expect(screen.getByText("Password must be at least 12 characters")).toBeInTheDocument();
    });
    expect(acceptSpy).not.toHaveBeenCalled();

    fireEvent.change(screen.getByLabelText("Create Password (min 12 chars)"), {
      target: { value: "strong-invite-pass-2026" },
    });
    fireEvent.click(screen.getByRole("button", { name: /Activate Account/i }));
    await waitFor(() => {
      expect(acceptSpy).toHaveBeenCalledWith({
        invite_token: "secret-invite-token-123456",
        username: "new.member",
        password: "strong-invite-pass-2026",
      });
    });
  });

  it("returns 200 { user: null } from /api/auth/me when unauthenticated to avoid console 401 noise", async () => {
    const res = await getAuthMe();
    expect(res.status).toBe(200);
    await expect(res.json()).resolves.toEqual({ user: null });
  });

  it("blocks cross-origin CSRF POSTs and unsafe path traversal segments in BFF security helpers", () => {
    const crossOriginReq = new NextRequest("http://127.0.0.1:3000/api/proxy/v1/ask", {
      method: "POST",
      headers: { host: "127.0.0.1:3000", origin: "https://evil.example.com" },
    });
    const blocked = verifySameOriginCsrf(crossOriginReq);
    expect(blocked?.status).toBe(403);

    const spoofedProxyReq = new NextRequest("http://127.0.0.1:3000/api/proxy/v1/ask", {
      method: "POST",
      headers: { host: "127.0.0.1:3000", "x-forwarded-host": "evil.example.com", origin: "https://evil.example.com" },
    });
    expect(verifySameOriginCsrf(spoofedProxyReq)?.status).toBe(403);

    const crossSiteFetchReq = new NextRequest("http://127.0.0.1:3000/api/proxy/v1/ask", {
      method: "POST",
      headers: { host: "127.0.0.1:3000", "sec-fetch-site": "cross-site" },
    });
    expect(verifySameOriginCsrf(crossSiteFetchReq)?.status).toBe(403);

    const crossRefererReq = new NextRequest("http://127.0.0.1:3000/api/proxy/v1/ask", {
      method: "POST",
      headers: { host: "127.0.0.1:3000", referer: "https://evil.example.com/attack.html" },
    });
    expect(verifySameOriginCsrf(crossRefererReq)?.status).toBe(403);

    const sameOriginReq = new NextRequest("http://127.0.0.1:3000/api/proxy/v1/ask", {
      method: "POST",
      headers: { host: "127.0.0.1:3000", origin: "http://127.0.0.1:3000" },
    });
    expect(verifySameOriginCsrf(sameOriginReq)).toBeNull();

    expect(hasUnsafePathSegment(["v1", "documents", "..", "openapi.json"])).toBe(true);
    expect(hasUnsafePathSegment(["v1", "documents", "123"])).toBe(false);
  });

  it("renders structured Markdown headings, bullets, numbered steps, bold emphasis, and [1] citation chips cleanly in AskPage", async () => {
    vi.spyOn(apiClient, "ask").mockResolvedValueOnce({
      answer:
        "The workflow turns raw data into a validated model. [1]\n\n### Workflow Steps\n- **Frame**: define the target. [1]\n- **Train**: fit models on training data. [1]\n1. Deploy and monitor [1]",
      citations: [
        {
          document_id: "doc-1",
          document_title: "ml-guide.pdf",
          chunk_id: "chunk-1",
          page_number: 1,
          excerpt: "The workflow turns raw data into a validated model.",
        },
      ],
      insufficient_evidence: false,
      evidence_status: "supported",
      retrieved_chunk_count: 1,
      model: "qwen2.5:3b",
      usage: { input_tokens: 120, output_tokens: 45 },
    });

    const { default: AskPage } = await import("@/app/ask/page");
    renderWithQuery(<AskPage />);
    const textarea = screen.getByLabelText("Ask a question");
    fireEvent.change(textarea, { target: { value: "what is machine learning workflow" } });
    fireEvent.click(screen.getByRole("button", { name: /^Ask$/i }));

    await waitFor(() => {
      expect(screen.getByText("Workflow Steps")).toBeInTheDocument();
      expect(screen.getByText("Frame")).toBeInTheDocument();
      expect(screen.getByText("Deploy and monitor")).toBeInTheDocument();
      expect(screen.getAllByText("[1]").length).toBeGreaterThanOrEqual(2);
    });
  });

  it("enforces HttpOnly cookie security options and forwards client IP headers in BFF helpers", async () => {
    const { authCookieOptions, forwardedClientHeaders } = await import("@/lib/bff-security");
    const httpsReq = new NextRequest("https://qa.example.com/api/auth/login", {
      method: "POST",
      headers: { "x-forwarded-proto": "https", "x-forwarded-for": "203.0.113.42" },
    });
    const opts = authCookieOptions(httpsReq, 3600);
    expect(opts.httpOnly).toBe(true);
    expect(opts.sameSite).toBe("lax");
    expect(opts.path).toBe("/");
    expect(opts.maxAge).toBe(3600);
    expect(opts.secure).toBe(true);
    expect(forwardedClientHeaders(httpsReq)["X-Forwarded-For"]).toBe("203.0.113.42");

    const httpReq = new NextRequest("http://localhost:3000/api/auth/login", { method: "POST" });
    expect(authCookieOptions(httpReq, 3600).secure).toBe(false);

    vi.stubEnv("QA_ENV", "production");
    vi.stubEnv("QA_COOKIE_SECURE", "0");
    expect(() => authCookieOptions(httpReq, 3600)).toThrow(/QA_COOKIE_SECURE=1/);
    vi.stubEnv("QA_COOKIE_SECURE", "1");
    expect(authCookieOptions(httpsReq, 3600).secure).toBe(true);
    vi.unstubAllEnvs();
  });

  it("hides Tenant Root Key on /login by default and reveals recovery controls only when enabled", async () => {
    mockSearchParams = new URLSearchParams("");
    mockAuthState.user = null;
    vi.spyOn(apiClient, "getAuthCapabilities").mockResolvedValueOnce({ tenant_key_recovery_enabled: false });
    const { unmount } = render(<LoginPage />);

    const pwInput = screen.getByLabelText("Password") as HTMLInputElement;
    expect(pwInput.type).toBe("password");
    fireEvent.click(screen.getByRole("button", { name: "Show password" }));
    expect(pwInput.type).toBe("text");

    expect(screen.queryByRole("tab", { name: /Tenant Key/i })).not.toBeInTheDocument();
    expect(screen.queryByText(/Break-Glass Tenant Root Key Recovery/i)).not.toBeInTheDocument();
    unmount();

    vi.spyOn(apiClient, "getAuthCapabilities").mockResolvedValueOnce({ tenant_key_recovery_enabled: true });
    render(<LoginPage />);
    const toggleBtn = await screen.findByRole("button", { name: /Break-Glass Tenant Root Key Recovery/i });
    fireEvent.click(toggleBtn);
    expect(screen.getByRole("button", { name: /Exchange Recovery Key/i })).toBeInTheDocument();
  });

  it("enforces strict BFF boundary isolation between /api/proxy and /api/platform/proxy", async () => {
    const platRes = await getPlatformMe();
    expect(platRes.status).toBe(200);
    await expect(platRes.json()).resolves.toEqual({ owner: null });

    const req = new NextRequest("http://127.0.0.1:3000/api/proxy/v1/platform/tenants");
    const blockedTenantToPlat = await tenantProxyGet(req, { params: Promise.resolve({ path: ["v1", "platform", "tenants"] }) });
    expect(blockedTenantToPlat.status).toBe(404);

    const req2 = new NextRequest("http://127.0.0.1:3000/api/platform/proxy/v1/documents");
    const blockedPlatToTenant = await platformProxyGet(req2, { params: Promise.resolve({ path: ["v1", "documents"] }) });
    expect(blockedPlatToTenant.status).toBe(404);
  });

  it("renders Company Admin activation, Password Reset, and Platform Console workflows cleanly", async () => {
    mockSearchParams = new URLSearchParams("token=act-token-1234567890");
    const actSpy = vi.spyOn(apiClient, "activateCompanyAdmin").mockResolvedValue({
      user: { tenant_id: "t-2", tenant_name: "Nova", user_id: "u-9", username: "nova.owner", role: "company_admin" },
    });
    const { unmount } = render(<ActivatePage />);
    fireEvent.change(screen.getByLabelText("Create Password (min 12 chars)"), { target: { value: "NovaStrongPass2026!" } });
    fireEvent.change(screen.getByLabelText("Confirm Password"), { target: { value: "NovaStrongPass2026!" } });
    fireEvent.click(screen.getByRole("button", { name: /Activate Company Admin/i }));
    await waitFor(() => expect(actSpy).toHaveBeenCalledWith({ activation_token: "act-token-1234567890", password: "NovaStrongPass2026!" }));
    unmount();

    mockSearchParams = new URLSearchParams("token=rst-token-1234567890");
    const rstSpy = vi.spyOn(apiClient, "submitPasswordReset").mockResolvedValue({
      user: { tenant_id: "t-2", tenant_name: "Nova", user_id: "u-5", username: "m1", role: "member" },
    });
    const { unmount: unmountRst } = render(<ResetPasswordPage />);
    fireEvent.change(screen.getByLabelText("New Password (min 12 chars)"), { target: { value: "ResetStrongPass2026!" } });
    fireEvent.change(screen.getByLabelText("Confirm Password"), { target: { value: "ResetStrongPass2026!" } });
    fireEvent.click(screen.getByRole("button", { name: /Reset Password & Sign in/i }));
    await waitFor(() => expect(rstSpy).toHaveBeenCalledWith({ reset_token: "rst-token-1234567890", new_password: "ResetStrongPass2026!" }));
    unmountRst();

    vi.spyOn(apiClient, "platformMe").mockResolvedValue({ owner: { user_id: "p-1", username: "root.owner", role: "system_owner" } });
    vi.spyOn(apiClient, "platformListTenants").mockResolvedValue([
      {
        id: "t-1",
        name: "AcmeCo",
        status: "active",
        created_at: 1796388000,
        company_admin_id: "u-1",
        company_admin_username: "alice",
        company_admin_status: "active",
        user_count: 3,
        document_count: 5,
        llm_request_count: 12,
      },
    ]);
    vi.spyOn(apiClient, "platformHealth").mockResolvedValue({
      status: "healthy",
      api: "healthy",
      database: "healthy",
      redis: "healthy",
      worker: "healthy",
      worker_heartbeat_age_s: 2,
      stale_jobs: 0,
      llm_status: "healthy",
      llm_providers: {},
      jobs: { pending: 0, processing: 0, completed: 5, failed: 0 },
      metrics: { total_tenants: 1, active_tenants: 1, suspended_tenants: 0, total_users: 3, total_documents: 5, total_llm_requests: 12 },
    });
    vi.spyOn(apiClient, "platformAuditLogs").mockResolvedValue([]);
    const delSpy = vi.spyOn(apiClient, "platformDeleteTenant").mockResolvedValue({ status: "deleted", id: "t-1" });
    renderWithQuery(<PlatformConsolePage />);
    await waitFor(() => {
      expect(screen.getByText("Multi-Tenant Control Console")).toBeInTheDocument();
      expect(screen.getByText("AcmeCo")).toBeInTheDocument();
    });
    fireEvent.click(screen.getByLabelText("Delete AcmeCo"));
    expect(screen.getByText("Delete Company Workspace")).toBeInTheDocument();
    expect(delSpy).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Delete Company" }));
    await waitFor(() => expect(delSpy).toHaveBeenCalledWith("t-1"));

    render(<PlatformLoginPage />);
    expect(screen.getByRole("button", { name: /Sign in to Platform/i })).toBeInTheDocument();
  });

  it("forces password change UI gate when session has must_change_password=true", () => {
    mockAuthState.user!.must_change_password = true;
    render(
      <ProtectedRoute>
        <div>Workspace Content</div>
      </ProtectedRoute>,
    );
    expect(screen.getByText("Password Update Required")).toBeInTheDocument();
    expect(screen.queryByText("Workspace Content")).not.toBeInTheDocument();
  });
});
