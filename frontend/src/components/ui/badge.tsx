import * as React from "react";
import { cva, type VariantProps } from "class-variance-authority";
import { cn } from "@/lib/utils";

const badgeVariants = cva(
  "inline-flex items-center gap-1.5 rounded-[6px] border px-2 py-0.5 text-[11px] font-medium leading-4 tracking-[0.01em] whitespace-nowrap",
  {
    variants: {
      variant: {
        default:
          "border-[var(--accent-border)] bg-[var(--accent-soft)] text-[#c7d0fe]",
        secondary:
          "border-[var(--border-subtle)] bg-[var(--bg-surface-subtle)] text-[var(--text-secondary)]",
        success:
          "border-[var(--success-border)] bg-[var(--success-soft)] text-[#4ade80]",
        warning:
          "border-[var(--warning-border)] bg-[var(--warning-soft)] text-[#facc15]",
        danger:
          "border-[var(--danger-border)] bg-[var(--danger-soft)] text-[#f87171]",
        info: "border-[var(--info-border)] bg-[var(--info-soft)] text-[#93c5fd]",
        outline:
          "border-[var(--border-strong)] bg-transparent text-[var(--text-secondary)]",
      },
    },
    defaultVariants: {
      variant: "default",
    },
  },
);

export interface BadgeProps
  extends
    React.HTMLAttributes<HTMLSpanElement>,
    VariantProps<typeof badgeVariants> {}

export function Badge({ className, variant, ...props }: BadgeProps) {
  return (
    <span className={cn(badgeVariants({ variant }), className)} {...props} />
  );
}
