"use client";

import React from "react";
import { CheckCircle2, Clock, Loader2, XCircle } from "lucide-react";
import type { JobStatus } from "@/lib/types";
import { cn } from "@/lib/utils";

const STAGES = ["Uploaded", "Queued", "Processing", "Indexed"] as const;

export function IngestionPipeline({ status }: { status: JobStatus }) {
  const isFailed = status === "failed";
  const activeStep =
    status === "completed"
      ? 3
      : status === "processing"
        ? 2
        : status === "pending"
          ? 1
          : 2;

  return (
    <div
      aria-label={`Ingestion status: ${status}`}
      className="flex flex-wrap items-center gap-1 text-[11px]"
    >
      {STAGES.map((label, idx) => {
        const done = !isFailed && idx <= activeStep;
        const current =
          !isFailed && idx === activeStep && status !== "completed";
        const failedAtStage = isFailed && idx === 2;
        return (
          <React.Fragment key={label}>
            <span
              className={cn(
                "inline-flex items-center gap-1 rounded-[5px] border px-2 py-0.5 font-medium",
                failedAtStage
                  ? "border-[var(--danger-border)] bg-[var(--danger-soft)] text-[#f87171]"
                  : done
                    ? "border-[var(--success-border)] bg-[var(--success-soft)] text-[#4ade80]"
                    : "border-[var(--border-subtle)] bg-[var(--bg-surface-subtle)] text-[var(--text-muted)]",
              )}
            >
              {failedAtStage ? (
                <XCircle className="h-3 w-3 shrink-0" aria-hidden="true" />
              ) : current ? (
                <Loader2
                  className="h-3 w-3 shrink-0 animate-spin"
                  aria-hidden="true"
                />
              ) : done ? (
                <CheckCircle2 className="h-3 w-3 shrink-0" aria-hidden="true" />
              ) : (
                <Clock className="h-3 w-3 shrink-0" aria-hidden="true" />
              )}
              {failedAtStage ? "Failed" : label}
            </span>
            {idx < STAGES.length - 1 && (
              <span className="text-[var(--text-muted)]" aria-hidden="true">
                /
              </span>
            )}
          </React.Fragment>
        );
      })}
    </div>
  );
}

export const IngestionStatus = IngestionPipeline;
