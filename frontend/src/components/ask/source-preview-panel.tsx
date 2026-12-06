"use client";

import React from "react";
import { useQuery } from "@tanstack/react-query";
import { BookOpen, ChevronLeft, ChevronRight, X } from "lucide-react";
import { apiClient } from "@/lib/api-client";
import type { Citation } from "@/lib/types";
import { formatBytes } from "@/lib/utils";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { ErrorState } from "@/components/ui/error-state";
import { LoadingSkeleton } from "@/components/ui/loading-skeleton";

function HighlightedText({ text, excerpt }: { text: string; excerpt: string }) {
  if (!excerpt) return <>{text}</>;
  const idx = text.indexOf(excerpt);
  if (idx === -1) return <>{text}</>;
  const before = text.slice(0, idx);
  const match = text.slice(idx, idx + excerpt.length);
  const after = text.slice(idx + excerpt.length);
  return (
    <>
      {before}
      <mark className="rounded-[4px] border border-[var(--warning-border)] bg-[var(--warning-soft)] px-1 py-0.5 text-[#fef08a]">
        {match}
      </mark>
      {after}
    </>
  );
}

export function SourcePreviewPanel({
  citation,
  citationIndex,
  totalCitations,
  onPrevCitation,
  onNextCitation,
  onClose,
}: {
  citation: Citation;
  citationIndex?: number;
  totalCitations?: number;
  onPrevCitation?: () => void;
  onNextCitation?: () => void;
  onClose: () => void;
}) {
  const [activePage, setActivePage] = React.useState<number>(
    citation.page_number || 1,
  );

  React.useEffect(() => {
    setActivePage(citation.page_number || 1);
  }, [citation]);

  const detailQuery = useQuery({
    queryKey: ["document-detail", citation.document_id],
    queryFn: ({ signal }) =>
      apiClient.getDocument(citation.document_id, signal),
  });
  const metaQuery = useQuery({
    queryKey: ["document-meta", citation.document_id],
    queryFn: ({ signal }) =>
      apiClient.getDocumentMetadata(citation.document_id, signal),
  });

  const pages = (detailQuery.data?.text || "").split("\f");
  const totalPages = Math.max(1, pages.length);
  const clampedPage = Math.min(Math.max(1, activePage), totalPages);
  const currentText = pages[clampedPage - 1] ?? "";

  return (
    <aside
      aria-label="Source document preview"
      className="flex h-full flex-col rounded-[10px] border border-[var(--border-strong)] bg-[var(--bg-surface)]"
    >
      <div className="flex items-start justify-between gap-3 border-b border-[var(--border-subtle)] px-5 py-4">
        <div className="min-w-0">
          <div className="flex items-center gap-2">
            <BookOpen
              className="h-4 w-4 shrink-0 text-[var(--accent)]"
              aria-hidden="true"
            />
            <h3 className="truncate text-[14px] font-semibold text-[var(--text-primary)]">
              {citation.document_title}
            </h3>
          </div>
          <p className="mt-1 text-[11px] text-[var(--text-muted)]">
            Cited Page {citation.page_number ?? 1} · Chunk{" "}
            <span className="font-mono">{citation.chunk_id.slice(0, 8)}</span>
          </p>
        </div>
        <Button
          type="button"
          variant="ghost"
          size="icon"
          onClick={onClose}
          aria-label="Close source preview"
        >
          <X className="h-4 w-4" />
        </Button>
      </div>

      <div className="space-y-4 p-5">
        {typeof citationIndex === "number" &&
          typeof totalCitations === "number" &&
          totalCitations > 1 && (
            <div className="flex items-center justify-between rounded-[7px] border border-[var(--border-subtle)] bg-[var(--bg-surface-subtle)] px-3 py-1.5 text-[11px] text-[var(--text-secondary)]">
              <span>
                Citation {citationIndex + 1} of {totalCitations}
              </span>
              <div className="flex items-center gap-1">
                <Button
                  type="button"
                  variant="ghost"
                  size="sm"
                  className="h-6 px-2 text-[11px]"
                  disabled={citationIndex <= 0}
                  onClick={onPrevCitation}
                >
                  Prev Citation
                </Button>
                <Button
                  type="button"
                  variant="ghost"
                  size="sm"
                  className="h-6 px-2 text-[11px]"
                  disabled={citationIndex >= totalCitations - 1}
                  onClick={onNextCitation}
                >
                  Next Citation
                </Button>
              </div>
            </div>
          )}

        {metaQuery.data && (
          <div className="flex flex-wrap gap-1.5">
            <Badge variant="secondary">
              {metaQuery.data.media_type || "document"}
            </Badge>
            <Badge variant="secondary">
              {formatBytes(metaQuery.data.byte_count)}
            </Badge>
            <Badge variant="secondary">
              {metaQuery.data.page_count ?? totalPages} page(s)
            </Badge>
            {Object.entries(metaQuery.data.metadata || {}).map(([k, v]) => (
              <Badge key={k} variant="outline">
                {k}: {v}
              </Badge>
            ))}
          </div>
        )}

        <div className="flex items-center justify-between rounded-[7px] border border-[var(--border-subtle)] bg-[var(--bg-surface-subtle)] px-3 py-1.5 text-[12px] text-[var(--text-secondary)]">
          <span className="tabular-nums font-medium">
            Page {clampedPage} of {totalPages}
          </span>
          <div className="flex items-center gap-1">
            <Button
              type="button"
              variant="ghost"
              size="icon"
              className="h-7 w-7"
              disabled={clampedPage <= 1}
              onClick={() => setActivePage((p) => Math.max(1, p - 1))}
              aria-label="Previous page"
            >
              <ChevronLeft className="h-4 w-4" />
            </Button>
            <Button
              type="button"
              variant="ghost"
              size="icon"
              className="h-7 w-7"
              disabled={clampedPage >= totalPages}
              onClick={() => setActivePage((p) => Math.min(totalPages, p + 1))}
              aria-label="Next page"
            >
              <ChevronRight className="h-4 w-4" />
            </Button>
          </div>
        </div>

        {detailQuery.isLoading ? (
          <LoadingSkeleton rows={6} />
        ) : detailQuery.error ? (
          <ErrorState
            message="Unable to load source document."
            onRetry={() => detailQuery.refetch()}
          />
        ) : (
          <div className="max-h-[460px] overflow-y-auto whitespace-pre-wrap rounded-[8px] border border-[var(--border-subtle)] bg-[var(--bg-app)] p-4 text-[13px] leading-relaxed text-[var(--text-primary)]">
            <HighlightedText text={currentText} excerpt={citation.excerpt} />
          </div>
        )}
      </div>
    </aside>
  );
}

export const SourcePanel = SourcePreviewPanel;
