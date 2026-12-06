"use client";

import React, { useRef, useState } from "react";
import {
  Check,
  Copy,
  FileCheck2,
  Search,
  Send,
  ShieldAlert,
  SlidersHorizontal,
  StopCircle,
} from "lucide-react";
import { apiClient, ApiClientError } from "@/lib/api-client";
import type { AskResponse, Citation, EvidenceStatus } from "@/lib/types";
import { cn } from "@/lib/utils";
import { AppShell } from "@/components/layout/app-shell";
import { ProtectedRoute } from "@/components/layout/protected-route";
import { FormattedAnswer } from "@/components/ask/formatted-answer";
import { SourcePreviewPanel } from "@/components/ask/source-preview-panel";
import { Alert } from "@/components/ui/alert";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { EmptyState } from "@/components/ui/empty-state";
import { LoadingSkeleton } from "@/components/ui/loading-skeleton";
import { PageHeader } from "@/components/ui/page-header";
import { StatusBadge, type SemanticStatus } from "@/components/ui/status-badge";

interface QueryTurn {
  id: string;
  question: string;
  response?: AskResponse;
  error?: string;
}

const STATUS_META: Record<
  EvidenceStatus,
  { label: string; status: SemanticStatus }
> = {
  supported: { label: "Supported & Grounded", status: "success" },
  partially_supported: { label: "Partially Supported", status: "warning" },
  conflicting: { label: "Conflicting Evidence", status: "warning" },
  insufficient_evidence: {
    label: "Insufficient Evidence (Abstained)",
    status: "danger",
  },
};

export default function AskPage() {
  const [question, setQuestion] = useState("");
  const [turns, setTurns] = useState<QueryTurn[]>([]);
  const [loading, setLoading] = useState(false);
  const [activeTurnId, setActiveTurnId] = useState<string | null>(null);
  const [activeCitation, setActiveCitation] = useState<Citation | null>(null);
  const [copiedId, setCopiedId] = useState<string | null>(null);

  const [useTransform, setUseTransform] = useState(true);
  const [useRerank, setUseRerank] = useState(true);
  const [useContextual, setUseContextual] = useState(true);
  const [useFollowup, setUseFollowup] = useState(true);

  const abortRef = useRef<AbortController | null>(null);

  const submitQuestion = async () => {
    const cleaned = question.trim();
    if (!cleaned || loading) return;

    const controller = new AbortController();
    abortRef.current = controller;
    const turnId = String(Date.now());
    const history = useFollowup ? turns.slice(-3).map((t) => t.question) : [];

    setTurns((prev) => [...prev, { id: turnId, question: cleaned }]);
    setQuestion("");
    setLoading(true);

    try {
      const response = await apiClient.ask(
        {
          question: cleaned,
          top_k: 3,
          refinement: {
            transform: useTransform,
            multi_query: useTransform,
            rerank: useRerank,
            contextual: useContextual,
            deduplicate: true,
            neighbors: true,
            conversation_context: history.length > 0 ? history : null,
          },
        },
        controller.signal,
      );
      setTurns((prev) =>
        prev.map((t) => (t.id === turnId ? { ...t, response } : t)),
      );
      if (response.citations.length > 0) {
        setActiveTurnId(turnId);
        setActiveCitation(response.citations[0]);
      }
    } catch (err) {
      if ((err as Error).name === "AbortError") {
        setTurns((prev) =>
          prev.map((t) =>
            t.id === turnId ? { ...t, error: "Request cancelled" } : t,
          ),
        );
      } else {
        setTurns((prev) =>
          prev.map((t) =>
            t.id === turnId
              ? {
                  ...t,
                  error:
                    err instanceof ApiClientError ? err.detail : "Query failed",
                }
              : t,
          ),
        );
      }
    } finally {
      setLoading(false);
      abortRef.current = null;
    }
  };

  const handleAsk = async (e: React.FormEvent) => {
    e.preventDefault();
    await submitQuestion();
  };

  const copyAnswer = async (turnId: string, text: string) => {
    await navigator.clipboard?.writeText(text);
    setCopiedId(turnId);
    setTimeout(() => setCopiedId(null), 1500);
  };

  const activeTurnCitations =
    turns.find((t) => t.id === activeTurnId)?.response?.citations ?? [];
  const activeCitationIndex = activeCitation
    ? activeTurnCitations.findIndex(
        (c) =>
          c.chunk_id === activeCitation.chunk_id &&
          c.document_id === activeCitation.document_id,
      )
    : -1;

  const refinementToggles = [
    {
      label: "Query Transform",
      active: useTransform,
      onToggle: () => setUseTransform((v) => !v),
    },
    {
      label: "Cross-Encoder Rerank",
      active: useRerank,
      onToggle: () => setUseRerank((v) => !v),
    },
    {
      label: "Contextual",
      active: useContextual,
      onToggle: () => setUseContextual((v) => !v),
    },
    {
      label: "Follow-up Memory",
      active: useFollowup,
      onToggle: () => setUseFollowup((v) => !v),
    },
  ];

  return (
    <ProtectedRoute>
      <AppShell>
        <div className="space-y-6">
          <PageHeader
            eyebrow="Workspace"
            title="Ask"
            description="Enterprise knowledge search over tenant-indexed sources with verifiable citations and strict abstention."
          />

          {/* Query Composer */}
          <section className="rounded-[10px] border border-[var(--border-subtle)] bg-[var(--bg-surface)] p-4 sm:p-5">
            <form onSubmit={handleAsk} className="space-y-3">
              <textarea
                aria-label="Ask a question"
                rows={3}
                placeholder="Query tenant documents (e.g. What is the annual vacation allowance and manager approval policy?)…"
                value={question}
                onChange={(e) => setQuestion(e.target.value)}
                onKeyDown={(e) => {
                  if (e.key === "Enter" && (e.metaKey || e.ctrlKey)) {
                    e.preventDefault();
                    submitQuestion();
                  }
                }}
                disabled={loading}
                className="w-full resize-y rounded-[8px] border border-[var(--border-subtle)] bg-[var(--bg-surface-subtle)] px-3.5 py-2.5 text-[14px] leading-relaxed text-[var(--text-primary)] placeholder:text-[var(--text-muted)] transition-colors hover:border-[var(--border-strong)] focus-visible:border-[var(--accent)] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--accent)]/40 disabled:opacity-50"
              />

              <div className="flex flex-col justify-between gap-3 sm:flex-row sm:items-center">
                <div
                  className="flex flex-wrap items-center gap-1.5"
                  role="group"
                  aria-label="Retrieval refinement options"
                >
                  <span className="mr-1 inline-flex items-center gap-1 text-[11px] font-medium text-[var(--text-muted)]">
                    <SlidersHorizontal className="h-3 w-3" aria-hidden="true" />
                    Retrieval:
                  </span>
                  {refinementToggles.map((item) => (
                    <button
                      key={item.label}
                      type="button"
                      aria-pressed={item.active}
                      onClick={item.onToggle}
                      className={cn(
                        "rounded-[6px] border px-2.5 py-1 text-[11px] font-medium transition-colors cursor-pointer",
                        item.active
                          ? "border-[var(--accent-border)] bg-[var(--accent-soft)] text-[#c7d0fe]"
                          : "border-[var(--border-subtle)] bg-[var(--bg-surface-subtle)] text-[var(--text-secondary)] hover:text-[var(--text-primary)]",
                      )}
                    >
                      {item.label}
                    </button>
                  ))}
                </div>

                <div className="flex items-center justify-end gap-2">
                  <span className="hidden text-[11px] text-[var(--text-muted)] sm:inline">
                    ⌘/Ctrl + Enter to submit
                  </span>
                  {loading ? (
                    <Button
                      type="button"
                      variant="destructive"
                      size="sm"
                      onClick={() => abortRef.current?.abort()}
                    >
                      <StopCircle className="h-3.5 w-3.5" aria-hidden="true" />
                      Cancel
                    </Button>
                  ) : (
                    <Button type="submit" size="sm" disabled={!question.trim()}>
                      <Send className="h-3.5 w-3.5" aria-hidden="true" />
                      Ask
                    </Button>
                  )}
                </div>
              </div>
            </form>
          </section>

          {/* Answer Results + Optional Right-Side Source Panel */}
          <div
            className={cn(
              "grid items-start gap-6",
              activeCitation ? "lg:grid-cols-12" : "",
            )}
          >
            <div
              className={cn(
                "min-w-0 space-y-4",
                activeCitation ? "lg:col-span-7" : "",
              )}
            >
              {turns.length === 0 ? (
                <EmptyState
                  icon={<Search className="h-4 w-4" />}
                  title="Ask a grounded enterprise question"
                  description="Queries combine Hybrid RRF retrieval, optional cross-encoder reranking, deterministic numerical checks, and database-verified citations. Unsupported queries automatically abstain."
                />
              ) : (
                <div className="space-y-4">
                  {[...turns].reverse().map((turn) => (
                    <article
                      key={turn.id}
                      className="rounded-[10px] border border-[var(--border-subtle)] bg-[var(--bg-surface)]"
                    >
                      {/* Query Header */}
                      <div className="border-b border-[var(--border-subtle)] bg-[var(--bg-surface-subtle)]/60 px-5 py-3">
                        <div className="text-[11px] font-medium uppercase tracking-[0.06em] text-[var(--text-muted)]">
                          Query
                        </div>
                        <h2 className="mt-0.5 text-[14px] font-medium text-[var(--text-primary)]">
                          {turn.question}
                        </h2>
                      </div>

                      <div className="space-y-4 p-5">
                        {turn.error ? (
                          <Alert variant="danger">{turn.error}</Alert>
                        ) : !turn.response ? (
                          <LoadingSkeleton rows={3} />
                        ) : (
                          <>
                            <div className="flex flex-wrap items-center justify-between gap-2">
                              <StatusBadge
                                status={
                                  STATUS_META[turn.response.evidence_status]
                                    .status
                                }
                                label={
                                  STATUS_META[turn.response.evidence_status]
                                    .label
                                }
                              />
                              <div className="flex items-center gap-2 text-[11px] text-[var(--text-muted)]">
                                <span className="font-mono">
                                  {turn.response.model}
                                </span>
                                <span>·</span>
                                <span className="tabular-nums">
                                  {turn.response.retrieved_chunk_count}{" "}
                                  retrieved chunk
                                  {turn.response.retrieved_chunk_count === 1
                                    ? ""
                                    : "s"}
                                </span>
                                <Button
                                  type="button"
                                  variant="ghost"
                                  size="sm"
                                  className="h-7 px-2"
                                  onClick={() =>
                                    copyAnswer(turn.id, turn.response!.answer)
                                  }
                                  aria-label="Copy answer"
                                >
                                  {copiedId === turn.id ? (
                                    <Check className="h-3.5 w-3.5 text-[var(--success)]" />
                                  ) : (
                                    <Copy className="h-3.5 w-3.5" />
                                  )}
                                </Button>
                              </div>
                            </div>

                            {turn.response.evidence_status ===
                              "partially_supported" &&
                            turn.response.citations.length > 0 ? (
                              <div className="space-y-3">
                                <Alert
                                  variant="warning"
                                  className="flex items-start gap-2.5"
                                >
                                  <ShieldAlert
                                    className="mt-0.5 h-4 w-4 shrink-0 text-[var(--warning)]"
                                    aria-hidden="true"
                                  />
                                  <span>
                                    Partial support — only the verified
                                    supported portion is shown with citations
                                    below.
                                  </span>
                                </Alert>
                                <div className="rounded-[8px] border border-[var(--border-subtle)] bg-[var(--bg-app)] p-4">
                                  <FormattedAnswer
                                    answer={turn.response.answer}
                                  />
                                </div>
                              </div>
                            ) : turn.response.insufficient_evidence ? (
                              <Alert
                                variant="warning"
                                className="flex items-start gap-2.5"
                              >
                                <ShieldAlert
                                  className="mt-0.5 h-4 w-4 shrink-0 text-[var(--warning)]"
                                  aria-hidden="true"
                                />
                                <span>{turn.response.answer}</span>
                              </Alert>
                            ) : (
                              <div className="rounded-[8px] border border-[var(--border-subtle)] bg-[var(--bg-app)] p-4">
                                <FormattedAnswer
                                  answer={turn.response.answer}
                                />
                              </div>
                            )}

                            {turn.response.citations.length > 0 && (
                              <div className="space-y-2 pt-1">
                                <div className="text-[11px] font-semibold uppercase tracking-[0.06em] text-[var(--text-muted)]">
                                  Verified Citations (
                                  {turn.response.citations.length})
                                </div>
                                <div className="grid gap-2.5 sm:grid-cols-2">
                                  {turn.response.citations.map((cite, idx) => {
                                    const selected =
                                      activeCitation?.chunk_id ===
                                        cite.chunk_id &&
                                      activeTurnId === turn.id;
                                    return (
                                      <button
                                        key={`${cite.chunk_id}-${idx}`}
                                        type="button"
                                        onClick={() => {
                                          setActiveTurnId(turn.id);
                                          setActiveCitation(cite);
                                        }}
                                        className={cn(
                                          "flex flex-col items-start rounded-[8px] border p-3 text-left transition-colors cursor-pointer",
                                          selected
                                            ? "border-[var(--accent-border)] bg-[var(--accent-soft)]"
                                            : "border-[var(--border-subtle)] bg-[var(--bg-surface-subtle)] hover:border-[var(--border-strong)]",
                                        )}
                                      >
                                        <div className="flex w-full items-center justify-between gap-2">
                                          <span className="flex min-w-0 items-center gap-1.5 text-[12px] font-medium text-[var(--text-primary)]">
                                            <span className="shrink-0 rounded bg-[var(--accent-soft)] px-1.5 py-0.5 font-mono text-[10px] font-semibold text-[#c7d0fe]">
                                              [{idx + 1}]
                                            </span>
                                            <FileCheck2
                                              className="h-3.5 w-3.5 shrink-0 text-[var(--accent)]"
                                              aria-hidden="true"
                                            />
                                            <span className="truncate">
                                              {cite.document_title}
                                            </span>
                                          </span>
                                          <Badge
                                            variant="outline"
                                            className="shrink-0 tabular-nums"
                                          >
                                            p.{cite.page_number ?? 1}
                                          </Badge>
                                        </div>
                                        <p className="mt-1.5 line-clamp-2 text-[12px] leading-relaxed text-[var(--text-secondary)]">
                                          {cite.excerpt}
                                        </p>
                                      </button>
                                    );
                                  })}
                                </div>
                              </div>
                            )}
                          </>
                        )}
                      </div>
                    </article>
                  ))}
                </div>
              )}
            </div>

            {activeCitation && (
              <div className="min-w-0 lg:col-span-5 lg:sticky lg:top-16 lg:self-start">
                <SourcePreviewPanel
                  citation={activeCitation}
                  citationIndex={
                    activeCitationIndex >= 0 ? activeCitationIndex : undefined
                  }
                  totalCitations={activeTurnCitations.length}
                  onPrevCitation={() => {
                    if (activeCitationIndex > 0) {
                      setActiveCitation(
                        activeTurnCitations[activeCitationIndex - 1],
                      );
                    }
                  }}
                  onNextCitation={() => {
                    if (
                      activeCitationIndex >= 0 &&
                      activeCitationIndex < activeTurnCitations.length - 1
                    ) {
                      setActiveCitation(
                        activeTurnCitations[activeCitationIndex + 1],
                      );
                    }
                  }}
                  onClose={() => {
                    setActiveCitation(null);
                    setActiveTurnId(null);
                  }}
                />
              </div>
            )}
          </div>
        </div>
      </AppShell>
    </ProtectedRoute>
  );
}
