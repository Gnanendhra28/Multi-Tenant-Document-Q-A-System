"use client";

import React, { Suspense, useEffect, useMemo, useRef, useState } from "react";
import { useSearchParams } from "next/navigation";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { FileText, RefreshCw, Search } from "lucide-react";
import { apiClient, ApiClientError } from "@/lib/api-client";
import { useAuth } from "@/lib/auth-context";
import type { DocumentItem, SearchHit } from "@/lib/types";
import { formatBytes } from "@/lib/utils";
import { AppShell } from "@/components/layout/app-shell";
import { ProtectedRoute } from "@/components/layout/protected-route";
import { DocumentRow } from "@/components/documents/document-row";
import { IngestionPipeline } from "@/components/documents/ingestion-pipeline";
import { UploadDialog } from "@/components/documents/upload-dialog";
import { Alert } from "@/components/ui/alert";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { ConfirmDialog } from "@/components/ui/confirm-dialog";
import { EmptyState } from "@/components/ui/empty-state";
import { ErrorState } from "@/components/ui/error-state";
import { FilterBar } from "@/components/ui/filter-bar";
import { LoadingSkeleton } from "@/components/ui/loading-skeleton";
import { PageHeader } from "@/components/ui/page-header";
import { DEFAULT_PAGE_SIZE, Pagination } from "@/components/ui/pagination";
import { SearchInput } from "@/components/ui/search-input";
import { SectionHeader } from "@/components/ui/section-header";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";

function DocumentsInner() {
  const { user } = useAuth();
  const params = useSearchParams();
  const queryClient = useQueryClient();

  const [selectedDocId, setSelectedDocId] = useState<string | null>(
    params.get("doc"),
  );
  const [docFilter, setDocFilter] = useState("");
  const [typeFilter, setTypeFilter] = useState<
    "all" | "pdf" | "txt" | "docx" | "pptx" | "csv"
  >("all");
  const [searchTerm, setSearchTerm] = useState("");
  const [searchMethod, setSearchMethod] = useState<"hybrid" | "dense" | "bm25">(
    "hybrid",
  );
  const [searchHits, setSearchHits] = useState<SearchHit[] | null>(null);
  const [searchError, setSearchError] = useState<string | null>(null);
  const [searching, setSearching] = useState(false);
  const [deleteTarget, setDeleteTarget] = useState<DocumentItem | null>(null);
  const [deleting, setDeleting] = useState(false);
  const [deleteError, setDeleteError] = useState<string | null>(null);
  const [docPage, setDocPage] = useState(1);
  const [jobPage, setJobPage] = useState(1);
  const canModify = user?.role !== "reader";

  useEffect(() => {
    const docParam = params.get("doc");
    if (docParam) setSelectedDocId(docParam);
  }, [params]);

  const docsQuery = useQuery({
    queryKey: ["documents"],
    queryFn: ({ signal }) => apiClient.listDocuments(100, 0, signal),
    enabled: !!user,
  });

  const jobsQuery = useQuery({
    queryKey: ["jobs"],
    queryFn: ({ signal }) => apiClient.listJobs(50, signal),
    enabled: !!user,
    refetchInterval: (query) => {
      const list = query.state.data ?? [];
      return list.some(
        (j) => j.status === "pending" || j.status === "processing",
      )
        ? 500
        : false;
    },
  });

  const docs = useMemo(() => docsQuery.data ?? [], [docsQuery.data]);
  const jobs = useMemo(() => jobsQuery.data ?? [], [jobsQuery.data]);
  const activeJobCount = jobs.filter(
    (j) => j.status === "pending" || j.status === "processing",
  ).length;
  const hasUnclaimedPending = jobs.some(
    (j) => j.status === "pending" && j.attempts === 0,
  );
  const prevActiveCountRef = useRef(0);

  useEffect(() => {
    if (
      prevActiveCountRef.current > 0 &&
      activeJobCount < prevActiveCountRef.current
    ) {
      queryClient.invalidateQueries({ queryKey: ["documents"] });
      queryClient.invalidateQueries({ queryKey: ["tenant-usage"] });
    }
    prevActiveCountRef.current = activeJobCount;
  }, [activeJobCount, queryClient]);

  const detailQuery = useQuery({
    queryKey: ["document-detail", selectedDocId],
    queryFn: ({ signal }) => apiClient.getDocument(selectedDocId!, signal),
    enabled: !!selectedDocId,
  });

  const metaQuery = useQuery({
    queryKey: ["document-meta", selectedDocId],
    queryFn: ({ signal }) =>
      apiClient.getDocumentMetadata(selectedDocId!, signal),
    enabled: !!selectedDocId,
  });

  const runSearch = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!searchTerm.trim()) return;
    setSearching(true);
    setSearchError(null);
    try {
      const hits = await apiClient.search({
        query: searchTerm.trim(),
        method: searchMethod,
        k: 3,
      });
      setSearchHits(hits);
    } catch (err) {
      setSearchError(
        err instanceof ApiClientError ? err.detail : "Search failed",
      );
    } finally {
      setSearching(false);
    }
  };

  const refreshAll = () => {
    queryClient.invalidateQueries({ queryKey: ["documents"] });
    queryClient.invalidateQueries({ queryKey: ["jobs"] });
  };

  const handleDeleteDocument = async () => {
    if (!deleteTarget) return;
    const targetId = deleteTarget.id;
    setDeleting(true);
    setDeleteError(null);
    try {
      await apiClient.deleteDocument(targetId);
      if (selectedDocId === targetId) {
        setSelectedDocId(null);
      }
      setSearchHits(null);
      queryClient.removeQueries({ queryKey: ["document-detail", targetId] });
      queryClient.removeQueries({ queryKey: ["document-meta", targetId] });
      queryClient.invalidateQueries({ queryKey: ["documents"] });
      queryClient.invalidateQueries({ queryKey: ["jobs"] });
      queryClient.invalidateQueries({ queryKey: ["tenant-usage"] });
      setDeleteTarget(null);
    } catch (err) {
      setDeleteError(
        err instanceof ApiClientError
          ? err.detail
          : "Failed to delete document",
      );
    } finally {
      setDeleting(false);
    }
  };

  const filteredDocs = useMemo(() => {
    const term = docFilter.trim().toLowerCase();
    return docs.filter((doc) => {
      const matchesText =
        !term ||
        doc.title.toLowerCase().includes(term) ||
        doc.id.toLowerCase().includes(term);
      const lowerTitle = doc.title.toLowerCase();
      const matchesType =
        typeFilter === "all" || lowerTitle.endsWith(`.${typeFilter}`);
      return matchesText && matchesType;
    });
  }, [docs, docFilter, typeFilter]);

  const docTotalPages = Math.max(
    1,
    Math.ceil(filteredDocs.length / DEFAULT_PAGE_SIZE),
  );
  const safeDocPage = Math.min(docPage, docTotalPages);
  const pagedDocs = useMemo(
    () =>
      filteredDocs.slice(
        (safeDocPage - 1) * DEFAULT_PAGE_SIZE,
        safeDocPage * DEFAULT_PAGE_SIZE,
      ),
    [filteredDocs, safeDocPage],
  );

  const jobTotalPages = Math.max(1, Math.ceil(jobs.length / DEFAULT_PAGE_SIZE));
  const safeJobPage = Math.min(jobPage, jobTotalPages);
  const pagedJobs = useMemo(
    () =>
      jobs.slice(
        (safeJobPage - 1) * DEFAULT_PAGE_SIZE,
        safeJobPage * DEFAULT_PAGE_SIZE,
      ),
    [jobs, safeJobPage],
  );

  return (
    <ProtectedRoute>
      <AppShell>
        <div className="space-y-6">
          <PageHeader
            eyebrow="Workspace"
            title="Documents"
            description="Tenant-scoped repository with isolated PDF, TXT, DOCX, PPTX, and CSV ingestion, pipeline telemetry, and hybrid retrieval."
            actions={
              <>
                <Button variant="outline" size="sm" onClick={refreshAll}>
                  <RefreshCw className="h-3.5 w-3.5" aria-hidden="true" />
                  Refresh
                </Button>
                <UploadDialog
                  disabled={user?.role === "reader"}
                  onUploaded={refreshAll}
                />
              </>
            }
          />

          {user?.role === "reader" && (
            <Alert variant="info">
              Your role is <strong>reader</strong>. Document ingestion and
              deletion are limited to members and company admins.
            </Alert>
          )}

          {deleteError && <Alert variant="danger">{deleteError}</Alert>}

          {(docsQuery.error || jobsQuery.error) && (
            <ErrorState
              message="Failed to load documents or ingestion job status."
              onRetry={refreshAll}
            />
          )}

          {/* Hybrid Retrieval Bar */}
          <section className="rounded-[10px] border border-[var(--border-subtle)] bg-[var(--bg-surface)] p-5">
            <SectionHeader
              title="Semantic & Keyword Retrieval"
              description="Query indexed passages directly via Hybrid RRF, Dense vector, or BM25 sparse search."
            />
            <form
              onSubmit={runSearch}
              className="mt-4 flex flex-col gap-2 sm:flex-row"
            >
              <SearchInput
                aria-label="Search documents"
                placeholder="Search passages across tenant corpus (e.g. annual vacation allowance)…"
                value={searchTerm}
                onChange={setSearchTerm}
                onClear={() => {
                  setSearchTerm("");
                  setSearchHits(null);
                }}
                className="flex-1"
              />
              <select
                aria-label="Retrieval method"
                value={searchMethod}
                onChange={(e) =>
                  setSearchMethod(e.target.value as "hybrid" | "dense" | "bm25")
                }
                className="h-9 rounded-[7px] border border-[var(--border-subtle)] bg-[var(--bg-surface-subtle)] px-3 text-[13px] text-[var(--text-primary)] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--accent)]"
              >
                <option value="hybrid">Hybrid RRF</option>
                <option value="dense">Dense Vector</option>
                <option value="bm25">BM25 Sparse</option>
              </select>
              <Button
                type="submit"
                size="sm"
                className="h-9 px-4"
                disabled={searching || !searchTerm.trim()}
              >
                <Search className="h-3.5 w-3.5" aria-hidden="true" />
                {searching ? "Searching…" : "Search"}
              </Button>
            </form>

            {searchError && (
              <Alert variant="danger" className="mt-3">
                {searchError}
              </Alert>
            )}

            {searchHits && (
              <div className="mt-4 space-y-2">
                {searchHits.length === 0 ? (
                  <p className="text-[12px] text-[var(--text-secondary)]">
                    No matching passages found in this tenant.
                  </p>
                ) : (
                  searchHits.map((hit) => (
                    <div
                      key={hit.chunk_id}
                      className="rounded-[8px] border border-[var(--border-subtle)] bg-[var(--bg-surface-subtle)] p-3"
                    >
                      <div className="flex flex-wrap items-center justify-between gap-2">
                        <button
                          type="button"
                          onClick={() => setSelectedDocId(hit.document_id)}
                          className="text-[13px] font-medium text-[var(--accent)] hover:underline cursor-pointer"
                        >
                          {hit.title} (Page {hit.page})
                        </button>
                        <Badge variant="outline" className="tabular-nums">
                          Score {hit.score.toFixed(4)}
                        </Badge>
                      </div>
                      <p className="mt-1.5 text-[12px] leading-relaxed text-[var(--text-secondary)]">
                        {hit.content}
                      </p>
                    </div>
                  ))
                )}
              </div>
            )}
          </section>

          {/* Documents Repository + Inspector */}
          <div className="grid items-stretch gap-6 lg:grid-cols-2">
            <section className="flex h-full min-w-0 flex-col rounded-[10px] border border-[var(--border-subtle)] bg-[var(--bg-surface)]">
              <div className="space-y-3 border-b border-[var(--border-subtle)] px-5 py-4">
                <SectionHeader
                  title={`Tenant Documents (${filteredDocs.length})`}
                  description="Tenant-owned documents. Inspect extracted text or delete indexed files."
                />
                <div className="flex flex-wrap items-center justify-between gap-2.5">
                  <SearchInput
                    aria-label="Filter documents"
                    placeholder="Filter by title…"
                    value={docFilter}
                    onChange={(val) => {
                      setDocFilter(val);
                      setDocPage(1);
                    }}
                    onClear={() => {
                      setDocFilter("");
                      setDocPage(1);
                    }}
                    className="w-full sm:w-44"
                  />
                  <FilterBar
                    ariaLabel="File type filter"
                    value={typeFilter}
                    onChange={(val) => {
                      setTypeFilter(val);
                      setDocPage(1);
                    }}
                    options={[
                      { value: "all", label: "All", count: docs.length },
                      {
                        value: "pdf",
                        label: "PDF",
                        count: docs.filter((d) =>
                          d.title.toLowerCase().endsWith(".pdf"),
                        ).length,
                      },
                      {
                        value: "txt",
                        label: "TXT",
                        count: docs.filter((d) =>
                          d.title.toLowerCase().endsWith(".txt"),
                        ).length,
                      },
                      {
                        value: "docx",
                        label: "DOCX",
                        count: docs.filter((d) =>
                          d.title.toLowerCase().endsWith(".docx"),
                        ).length,
                      },
                      {
                        value: "pptx",
                        label: "PPTX",
                        count: docs.filter((d) =>
                          d.title.toLowerCase().endsWith(".pptx"),
                        ).length,
                      },
                      {
                        value: "csv",
                        label: "CSV",
                        count: docs.filter((d) =>
                          d.title.toLowerCase().endsWith(".csv"),
                        ).length,
                      },
                    ]}
                  />
                </div>
              </div>

              <div className="flex flex-1 flex-col p-5">
                {docsQuery.isLoading ? (
                  <LoadingSkeleton rows={4} />
                ) : filteredDocs.length === 0 ? (
                  <EmptyState
                    className="flex-1"
                    icon={<FileText className="h-4 w-4" />}
                    title={
                      docs.length === 0
                        ? "No documents uploaded yet"
                        : "No documents match your filter"
                    }
                    description={
                      docs.length === 0
                        ? "Submit a PDF, TXT, DOCX, PPTX, or CSV document to make it searchable."
                        : "Adjust your search or file type filter."
                    }
                  />
                ) : (
                  <div className="flex flex-1 flex-col justify-between overflow-hidden rounded-[8px] border border-[var(--border-subtle)] bg-[var(--bg-surface)]">
                    <Table className="table-fixed">
                      <TableHeader>
                        <TableRow className="hover:bg-transparent">
                          <TableHead>Document</TableHead>
                          <TableHead className="w-[72px]">Type</TableHead>
                          <TableHead className="w-[104px]">Status</TableHead>
                          <TableHead className="w-[88px] text-right">
                            Actions
                          </TableHead>
                        </TableRow>
                      </TableHeader>
                      <TableBody>
                        {pagedDocs.map((doc) => (
                          <DocumentRow
                            key={doc.id}
                            doc={doc}
                            job={jobs.find((j) => j.document_id === doc.id)}
                            selected={selectedDocId === doc.id}
                            onSelect={setSelectedDocId}
                            canDelete={canModify}
                            onDelete={(target) => {
                              setDeleteError(null);
                              setDeleteTarget(target);
                            }}
                          />
                        ))}
                      </TableBody>
                    </Table>
                    <Pagination
                      page={safeDocPage}
                      pageSize={DEFAULT_PAGE_SIZE}
                      totalItems={filteredDocs.length}
                      onPageChange={setDocPage}
                      itemLabel="documents"
                    />
                  </div>
                )}
              </div>
            </section>

            {/* Inspector */}
            <section className="flex h-full min-w-0 flex-col rounded-[10px] border border-[var(--border-subtle)] bg-[var(--bg-surface)]">
              <div className="border-b border-[var(--border-subtle)] px-5 py-4">
                <SectionHeader
                  title="Document Details & Metadata"
                  description={
                    selectedDocId
                      ? metaQuery.data?.title || "Inspecting selected document…"
                      : "Select any document row to inspect metadata and pages."
                  }
                />
              </div>
              <div className="flex flex-1 flex-col p-5">
                {!selectedDocId ? (
                  <EmptyState
                    className="flex-1"
                    icon={<FileText className="h-4 w-4" />}
                    title="No document selected"
                    description="Click Inspect on a document or job row to view extracted metadata and page content."
                  />
                ) : metaQuery.isLoading || detailQuery.isLoading ? (
                  <LoadingSkeleton rows={5} />
                ) : metaQuery.error || detailQuery.error ? (
                  <ErrorState message="Document not found or inaccessible." />
                ) : (
                  <div className="flex flex-1 flex-col space-y-4">
                    <div className="grid grid-cols-2 gap-2.5 sm:grid-cols-4">
                      {[
                        {
                          label: "Status",
                          value: metaQuery.data?.status || "—",
                        },
                        {
                          label: "Chunks",
                          value: metaQuery.data?.chunks ?? "—",
                        },
                        {
                          label: "Pages",
                          value: metaQuery.data?.page_count ?? 1,
                        },
                        {
                          label: "Size",
                          value: formatBytes(metaQuery.data?.byte_count),
                        },
                      ].map((item) => (
                        <div
                          key={item.label}
                          className="rounded-[7px] border border-[var(--border-subtle)] bg-[var(--bg-surface-subtle)] p-2.5"
                        >
                          <div className="text-[11px] text-[var(--text-muted)]">
                            {item.label}
                          </div>
                          <div className="mt-0.5 tabular-nums text-[13px] font-semibold text-[var(--text-primary)]">
                            {item.value}
                          </div>
                        </div>
                      ))}
                    </div>

                    {metaQuery.data?.created_at && (
                      <div className="text-[11px] text-[var(--text-muted)]">
                        Uploaded:{" "}
                        <span className="text-[var(--text-secondary)]">
                          {metaQuery.data.created_at}
                        </span>
                        {metaQuery.data.model
                          ? ` · Model: ${metaQuery.data.model}`
                          : ""}
                      </div>
                    )}

                    {metaQuery.data?.metadata &&
                      Object.keys(metaQuery.data.metadata).length > 0 && (
                        <div className="flex flex-wrap gap-1.5">
                          {Object.entries(metaQuery.data.metadata).map(
                            ([k, v]) => (
                              <Badge key={k} variant="outline">
                                {k}: {v}
                              </Badge>
                            ),
                          )}
                        </div>
                      )}

                    <div className="min-h-[280px] flex-1 max-h-[560px] overflow-y-auto whitespace-pre-wrap rounded-[8px] border border-[var(--border-subtle)] bg-[var(--bg-app)] p-3.5 font-mono text-[12px] leading-relaxed text-[var(--text-secondary)]">
                      {detailQuery.data?.text.replace(
                        /\f/g,
                        "\n\n--- Page Break ---\n\n",
                      )}
                    </div>
                  </div>
                )}
              </div>
            </section>
          </div>

          {/* Ingestion Pipeline Jobs */}
          <section className="min-w-0 rounded-[10px] border border-[var(--border-subtle)] bg-[var(--bg-surface)]">
            <div className="border-b border-[var(--border-subtle)] px-5 py-4">
              <SectionHeader
                title={`Ingestion Job Queue (${jobs.length})`}
                description="Real-time asynchronous pipeline state."
              />
            </div>
            <div className="space-y-3 p-5">
              {hasUnclaimedPending && (
                <Alert variant="warning">
                  Jobs remain <strong>Queued</strong> until a background worker
                  (<code>python -m app.jobs</code>) is running. For instant
                  indexing without a worker process, select{" "}
                  <strong>Immediate (/v1/uploads)</strong> in Upload Documents.
                </Alert>
              )}
              {jobsQuery.isLoading ? (
                <LoadingSkeleton rows={3} />
              ) : jobs.length === 0 ? (
                <EmptyState
                  title="No background jobs recorded"
                  description="Async uploads appear here with live stage tracking."
                />
              ) : (
                <div className="overflow-hidden rounded-[8px] border border-[var(--border-subtle)]">
                  <Table className="table-fixed">
                    <TableHeader>
                      <TableRow className="hover:bg-transparent">
                        <TableHead className="w-[34%]">File</TableHead>
                        <TableHead className="w-[38%]">
                          Pipeline Stage
                        </TableHead>
                        <TableHead className="w-[88px]">Attempts</TableHead>
                        <TableHead className="w-[150px] text-right">
                          Details
                        </TableHead>
                      </TableRow>
                    </TableHeader>
                    <TableBody>
                      {pagedJobs.map((job) => (
                        <TableRow key={job.id}>
                          <TableCell className="min-w-0 font-medium">
                            <div
                              className="truncate"
                              title={job.filename || job.id}
                            >
                              {job.filename || job.id}
                            </div>
                          </TableCell>
                          <TableCell>
                            <IngestionPipeline status={job.status} />
                          </TableCell>
                          <TableCell className="tabular-nums text-[var(--text-secondary)]">
                            {job.attempts}
                          </TableCell>
                          <TableCell className="text-right text-[12px]">
                            {job.failure ? (
                              <span
                                className="block truncate text-[#f87171]"
                                title={job.failure}
                              >
                                {job.failure}
                              </span>
                            ) : job.document_id ? (
                              <button
                                type="button"
                                onClick={() =>
                                  setSelectedDocId(job.document_id)
                                }
                                className="font-medium text-[var(--accent)] hover:underline cursor-pointer"
                              >
                                View Document
                              </button>
                            ) : (
                              <span className="text-[var(--text-muted)]">
                                —
                              </span>
                            )}
                          </TableCell>
                        </TableRow>
                      ))}
                    </TableBody>
                  </Table>
                  <Pagination
                    page={safeJobPage}
                    pageSize={DEFAULT_PAGE_SIZE}
                    totalItems={jobs.length}
                    onPageChange={setJobPage}
                    itemLabel="jobs"
                  />
                </div>
              )}
            </div>
          </section>
        </div>

        <ConfirmDialog
          open={!!deleteTarget}
          onOpenChange={(open) => {
            if (!open && !deleting) {
              setDeleteTarget(null);
            }
          }}
          title="Delete Document"
          description={
            deleteTarget
              ? `Permanently delete "${deleteTarget.title}" and remove all indexed chunks, passages, and ingestion records for your tenant? This cannot be undone.`
              : ""
          }
          confirmLabel="Delete Document"
          destructive
          busy={deleting}
          onConfirm={handleDeleteDocument}
        />
      </AppShell>
    </ProtectedRoute>
  );
}

export default function DocumentsPage() {
  return (
    <Suspense fallback={null}>
      <DocumentsInner />
    </Suspense>
  );
}
