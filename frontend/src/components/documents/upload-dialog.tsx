"use client";

import React, { useState } from "react";
import { FileUp, UploadCloud } from "lucide-react";
import { apiClient, ApiClientError } from "@/lib/api-client";
import { cn, formatBytes } from "@/lib/utils";
import { Alert } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
  DialogTrigger,
} from "@/components/ui/dialog";

const MAX_BYTES = 4_194_304;
const ACCEPTED_EXTENSIONS = [".pdf", ".txt", ".docx", ".pptx", ".csv"] as const;
const ACCEPTED_INPUT =
  ".pdf,.txt,.docx,.pptx,.csv,application/pdf,text/plain," +
  "application/vnd.openxmlformats-officedocument.wordprocessingml.document," +
  "application/vnd.openxmlformats-officedocument.presentationml.presentation," +
  "text/csv,application/csv,application/vnd.ms-excel";

function hasSupportedExtension(name: string): boolean {
  const lower = name.toLowerCase();
  return ACCEPTED_EXTENSIONS.some((ext) => lower.endsWith(ext));
}

interface FileResult {
  name: string;
  status: "indexed" | "queued" | "duplicate" | "error";
  detail: string;
}

export function UploadDialog({
  disabled,
  onUploaded,
}: {
  disabled?: boolean;
  onUploaded: () => void;
}) {
  const [open, setOpen] = useState(false);
  const [files, setFiles] = useState<File[]>([]);
  const [mode, setMode] = useState<"async" | "sync">("async");
  const [uploading, setUploading] = useState(false);
  const [progress, setProgress] = useState(0);
  const [results, setResults] = useState<FileResult[]>([]);
  const [validationError, setValidationError] = useState<string | null>(null);

  const handleSelect = (selected: FileList | null) => {
    setValidationError(null);
    setResults([]);
    if (!selected) return;
    const list = Array.from(selected);
    const invalid = list.find(
      (f) =>
        !hasSupportedExtension(f.name) || f.size === 0 || f.size > MAX_BYTES,
    );
    if (invalid) {
      setValidationError(
        `Invalid file "${invalid.name}". Only non-empty .pdf, .txt, .docx, .pptx, or .csv files up to 4 MB are supported.`,
      );
      setFiles([]);
      return;
    }
    setFiles(list);
  };

  const handleSubmit = async () => {
    if (files.length === 0) return;
    setUploading(true);
    setProgress(0);
    const outcomes: FileResult[] = [];
    for (let i = 0; i < files.length; i++) {
      const f = files[i];
      try {
        if (mode === "async") {
          const job = await apiClient.enqueueUpload(f);
          if (job.duplicate || job.status === "completed") {
            const chunkInfo =
              typeof job.chunks === "number" ? ` (${job.chunks} chunks)` : "";
            outcomes.push({
              name: f.name,
              status: "duplicate",
              detail: `Duplicate — document already indexed${chunkInfo}`,
            });
          } else {
            outcomes.push({
              name: f.name,
              status: "queued",
              detail: `Queued (Job ${job.id.slice(0, 8)}…)`,
            });
          }
        } else {
          const up = await apiClient.syncUpload(f);
          outcomes.push({
            name: f.name,
            status: "indexed",
            detail: `Indexed (${up.chunks} chunks)`,
          });
        }
      } catch (err) {
        if (
          err instanceof ApiClientError &&
          (err.status === 409 ||
            err.duplicate ||
            err.code === "DUPLICATE_DOCUMENT")
        ) {
          const chunkInfo =
            typeof err.chunks === "number" ? ` (${err.chunks} chunks)` : "";
          outcomes.push({
            name: f.name,
            status: "duplicate",
            detail: `Duplicate — document already indexed${chunkInfo}`,
          });
        } else {
          const detail =
            err instanceof ApiClientError
              ? err.stage
                ? `[${err.stage}] ${err.detail}`
                : err.detail
              : "Upload failed";
          outcomes.push({
            name: f.name,
            status: "error",
            detail,
          });
        }
      }
      setProgress(Math.round(((i + 1) / files.length) * 100));
    }
    setResults(outcomes);
    setUploading(false);
    onUploaded();
  };

  return (
    <Dialog open={open} onOpenChange={setOpen}>
      <DialogTrigger asChild>
        <Button size="sm" disabled={disabled}>
          <FileUp className="h-3.5 w-3.5" aria-hidden="true" />
          Upload Documents
        </Button>
      </DialogTrigger>
      <DialogContent>
        <DialogHeader>
          <DialogTitle>Upload Workspace Documents</DialogTitle>
          <DialogDescription>
            Select one or more <code>.pdf</code>, <code>.txt</code>,{" "}
            <code>.docx</code>, <code>.pptx</code>, or <code>.csv</code> files
            (max 4 MB per file).
          </DialogDescription>
        </DialogHeader>

        <div className="space-y-4">
          <label
            htmlFor="doc-upload-input"
            className="flex cursor-pointer flex-col items-center justify-center rounded-[8px] border border-dashed border-[var(--border-strong)] bg-[var(--bg-surface)] px-5 py-7 text-center transition-colors hover:border-[var(--accent)] hover:bg-[var(--bg-surface-subtle)]"
          >
            <UploadCloud
              className="mb-2 h-6 w-6 text-[var(--accent)]"
              aria-hidden="true"
            />
            <span className="text-[13px] font-medium text-[var(--text-primary)]">
              Choose PDF, TXT, DOCX, PPTX, or CSV files
            </span>
            <span className="mt-1 text-[11px] text-[var(--text-muted)]">
              Multiple selection supported
            </span>
            <input
              id="doc-upload-input"
              type="file"
              multiple
              accept={ACCEPTED_INPUT}
              className="sr-only"
              onChange={(e) => handleSelect(e.target.files)}
            />
          </label>

          <div className="flex flex-wrap items-center justify-between gap-2 text-[12px]">
            <span className="font-medium text-[var(--text-secondary)]">
              Ingestion Mode
            </span>
            <div className="inline-flex rounded-[7px] border border-[var(--border-subtle)] bg-[var(--bg-surface)] p-0.5">
              <button
                type="button"
                onClick={() => setMode("async")}
                className={cn(
                  "rounded-[5px] px-2.5 py-1 text-[12px] font-medium transition-colors cursor-pointer",
                  mode === "async"
                    ? "bg-[var(--accent-soft)] text-[var(--text-primary)]"
                    : "text-[var(--text-secondary)] hover:text-[var(--text-primary)]",
                )}
              >
                Large Batch
              </button>
              <button
                type="button"
                onClick={() => setMode("sync")}
                className={cn(
                  "rounded-[5px] px-2.5 py-1 text-[12px] font-medium transition-colors cursor-pointer",
                  mode === "sync"
                    ? "bg-[var(--accent-soft)] text-[var(--text-primary)]"
                    : "text-[var(--text-secondary)] hover:text-[var(--text-primary)]",
                )}
              >
                Immediate
              </button>
            </div>
          </div>

          {validationError && <Alert variant="danger">{validationError}</Alert>}

          {files.length > 0 && (
            <div className="max-h-32 space-y-1 overflow-y-auto rounded-[8px] border border-[var(--border-subtle)] bg-[var(--bg-surface)] p-2.5 text-[12px]">
              {files.map((f) => (
                <div
                  key={f.name}
                  className="flex items-center justify-between gap-2"
                >
                  <span className="truncate font-medium text-[var(--text-primary)]">
                    {f.name}
                  </span>
                  <span className="shrink-0 tabular-nums text-[var(--text-muted)]">
                    {formatBytes(f.size)}
                  </span>
                </div>
              ))}
            </div>
          )}

          {uploading && (
            <div className="space-y-1.5">
              <div className="flex justify-between text-[12px] text-[var(--text-secondary)]">
                <span>Submitting to pipeline…</span>
                <span className="tabular-nums">{progress}%</span>
              </div>
              <div className="h-1.5 w-full overflow-hidden rounded-full bg-[var(--bg-surface)]">
                <div
                  className="h-full bg-[var(--accent)] transition-all"
                  style={{ width: `${progress}%` }}
                />
              </div>
            </div>
          )}

          {results.length > 0 && (
            <div className="space-y-1.5">
              {results.map((r, idx) => (
                <Alert
                  key={`${r.name}-${idx}`}
                  variant={
                    r.status === "error"
                      ? "danger"
                      : r.status === "duplicate"
                        ? "warning"
                        : "success"
                  }
                  className="py-2 text-[12px]"
                >
                  <span className="font-semibold">{r.name}:</span> {r.detail}
                </Alert>
              ))}
            </div>
          )}

          <div className="flex justify-end gap-2 pt-1">
            <Button
              type="button"
              variant="outline"
              size="sm"
              onClick={() => setOpen(false)}
            >
              Close
            </Button>
            <Button
              type="button"
              size="sm"
              disabled={files.length === 0 || uploading}
              onClick={handleSubmit}
            >
              {uploading
                ? "Submitting…"
                : `Submit ${files.length || ""} File(s)`}
            </Button>
          </div>
        </div>
      </DialogContent>
    </Dialog>
  );
}
