import * as React from "react";
import { cn } from "@/lib/utils";
import { Skeleton } from "@/components/ui/skeleton";

interface MetricCardProps {
  label: string;
  value: React.ReactNode;
  subtitle?: React.ReactNode;
  icon?: React.ReactNode;
  loading?: boolean;
  className?: string;
}

export function MetricCard({
  label,
  value,
  subtitle,
  icon,
  loading = false,
  className,
}: MetricCardProps) {
  return (
    <div
      className={cn(
        "rounded-[10px] border border-[var(--border-subtle)] bg-[var(--bg-surface)] px-4 py-3.5 transition-colors hover:border-[var(--border-strong)]",
        className,
      )}
    >
      <div className="flex items-center justify-between gap-2">
        <span className="text-[12px] font-medium text-[var(--text-secondary)]">
          {label}
        </span>
        {icon && <span className="text-[var(--text-muted)]">{icon}</span>}
      </div>
      <div className="mt-2">
        {loading ? (
          <Skeleton className="h-7 w-24" />
        ) : (
          <div className="tabular-nums text-[24px] font-semibold leading-tight tracking-[-0.02em] text-[var(--text-primary)]">
            {value}
          </div>
        )}
      </div>
      {subtitle && (
        <div className="mt-1.5 text-[11px] text-[var(--text-muted)]">
          {subtitle}
        </div>
      )}
    </div>
  );
}
