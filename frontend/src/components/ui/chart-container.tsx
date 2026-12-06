import * as React from "react";
import { cn } from "@/lib/utils";

interface ChartContainerProps {
  title: string;
  description?: string;
  headerRight?: React.ReactNode;
  children: React.ReactNode;
  heightClassName?: string;
  className?: string;
}

export function ChartContainer({
  title,
  description,
  headerRight,
  children,
  heightClassName = "h-72",
  className,
}: ChartContainerProps) {
  return (
    <section
      className={cn(
        "rounded-[10px] border border-[var(--border-subtle)] bg-[var(--bg-surface)]",
        className,
      )}
    >
      <div className="flex flex-wrap items-start justify-between gap-2 border-b border-[var(--border-subtle)] px-5 py-3.5">
        <div>
          <h3 className="text-[14px] font-semibold tracking-[-0.01em] text-[var(--text-primary)]">
            {title}
          </h3>
          {description && (
            <p className="mt-0.5 text-[12px] text-[var(--text-secondary)]">
              {description}
            </p>
          )}
        </div>
        {headerRight}
      </div>
      <div className={cn("p-5", heightClassName)}>{children}</div>
    </section>
  );
}
