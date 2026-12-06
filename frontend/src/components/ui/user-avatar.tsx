import * as React from "react";
import { cn } from "@/lib/utils";

export function UserAvatar({
  username,
  className,
}: {
  username: string;
  className?: string;
}) {
  const parts = username
    .trim()
    .split(/[\s._-]+/)
    .filter(Boolean);
  const initials =
    parts.length >= 2
      ? `${parts[0][0]}${parts[1][0]}`.toUpperCase()
      : username.slice(0, 2).toUpperCase() || "U";

  return (
    <span
      aria-hidden="true"
      className={cn(
        "inline-flex h-7 w-7 shrink-0 items-center justify-center rounded-[6px] border border-[var(--accent-border)] bg-[var(--accent-soft)] text-[11px] font-semibold tracking-wide text-[#c7d0fe]",
        className,
      )}
    >
      {initials}
    </span>
  );
}
