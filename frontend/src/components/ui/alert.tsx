import * as React from "react";
import { cn } from "@/lib/utils";

const variantStyles = {
  info: "border-[var(--info-border)] bg-[var(--info-soft)] text-[var(--text-primary)]",
  success:
    "border-[var(--success-border)] bg-[var(--success-soft)] text-[#86efac]",
  warning:
    "border-[var(--warning-border)] bg-[var(--warning-soft)] text-[#fde047]",
  danger:
    "border-[var(--danger-border)] bg-[var(--danger-soft)] text-[#fca5a5]",
};

export function Alert({
  variant = "info",
  className,
  ...props
}: React.HTMLAttributes<HTMLDivElement> & {
  variant?: keyof typeof variantStyles;
}) {
  return (
    <div
      role="alert"
      className={cn(
        "rounded-[8px] border px-3.5 py-2.5 text-[13px] leading-relaxed",
        variantStyles[variant],
        className,
      )}
      {...props}
    />
  );
}
