"use client";

import React from "react";
import {
  Eye,
  FileCode2,
  FileSpreadsheet,
  FileText,
  Presentation,
  Trash2,
} from "lucide-react";
import type { DocumentItem, IngestionJob } from "@/lib/types";
import { cn } from "@/lib/utils";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { StatusBadge } from "@/components/ui/status-badge";
import { TableCell, TableRow } from "@/components/ui/table";

export function DocumentRow({
  doc,
  job,
  selected,
  onSelect,
  canDelete = false,
  onDelete,
}: {
  doc: DocumentItem;
  job?: IngestionJob;
  selected: boolean;
  onSelect: (id: string) => void;
  canDelete?: boolean;
  onDelete?: (doc: DocumentItem) => void;
}) {
  const lower = (doc.title || "").toLowerCase();
  const mime = (job?.mime || "").toLowerCase();
  const fileType =
    lower.endsWith(".pdf") || mime === "application/pdf"
      ? "PDF"
      : lower.endsWith(".docx") || mime.includes("wordprocessingml")
        ? "DOCX"
        : lower.endsWith(".pptx") || mime.includes("presentationml")
          ? "PPTX"
          : lower.endsWith(".csv") ||
              mime === "text/csv" ||
              mime === "application/csv" ||
              mime === "application/vnd.ms-excel"
            ? "CSV"
            : lower.endsWith(".txt") || mime === "text/plain"
              ? "TXT"
              : "DOC";
  const Icon =
    fileType === "PDF" || fileType === "DOCX"
      ? FileText
      : fileType === "PPTX"
        ? Presentation
        : fileType === "CSV"
          ? FileSpreadsheet
          : FileCode2;

  const jobStatus = job?.status;
  const badge =
    jobStatus === "failed"
      ? { status: "danger" as const, label: "Failed" }
      : jobStatus === "processing"
        ? { status: "loading" as const, label: "Processing" }
        : jobStatus === "pending"
          ? { status: "warning" as const, label: "Queued" }
          : { status: "success" as const, label: "Indexed" };

  return (
    <TableRow
      className={cn(
        "cursor-pointer",
        selected &&
          "bg-[var(--accent-soft)]/50 hover:bg-[var(--accent-soft)]/60",
      )}
      onClick={() => onSelect(doc.id)}
    >
      <TableCell className="min-w-0">
        <div className="flex min-w-0 items-center gap-3">
          <div className="flex h-8 w-8 shrink-0 items-center justify-center rounded-[7px] border border-[var(--border-subtle)] bg-[var(--bg-surface-subtle)] text-[var(--accent)]">
            <Icon className="h-4 w-4" aria-hidden="true" />
          </div>
          <div className="min-w-0 flex-1 overflow-hidden">
            <div
              className="truncate font-medium text-[var(--text-primary)]"
              title={doc.title}
            >
              {doc.title}
            </div>
            <div className="truncate font-mono text-[11px] text-[var(--text-muted)]">
              {doc.id.slice(0, 12)}…
            </div>
          </div>
        </div>
      </TableCell>
      <TableCell className="whitespace-nowrap">
        <Badge variant="outline">{fileType}</Badge>
      </TableCell>
      <TableCell className="whitespace-nowrap">
        <StatusBadge status={badge.status} label={badge.label} />
      </TableCell>
      <TableCell className="text-right">
        <div className="inline-flex items-center justify-end gap-1">
          <Button
            type="button"
            variant={selected ? "secondary" : "ghost"}
            size="icon"
            title={selected ? "Selected document" : "Inspect document"}
            aria-label={`Inspect ${doc.title}`}
            onClick={(e) => {
              e.stopPropagation();
              onSelect(doc.id);
            }}
          >
            <Eye className="h-4 w-4" aria-hidden="true" />
          </Button>
          {canDelete && onDelete && (
            <Button
              type="button"
              variant="ghost"
              size="icon"
              title="Delete document"
              aria-label={`Delete ${doc.title}`}
              className="text-[var(--text-secondary)] hover:bg-[var(--danger-soft)] hover:text-[#fca5a5]"
              onClick={(e) => {
                e.stopPropagation();
                onDelete(doc);
              }}
            >
              <Trash2 className="h-4 w-4" aria-hidden="true" />
            </Button>
          )}
        </div>
      </TableCell>
    </TableRow>
  );
}
