import * as React from "react";
import {
  AlertCircle,
  CheckCircle2,
  Clock,
  Info,
  Loader2,
  ShieldAlert,
} from "lucide-react";
import { Badge } from "@/components/ui/badge";

export type SemanticStatus =
  | "success"
  | "warning"
  | "danger"
  | "info"
  | "neutral"
  | "loading";

const ICON_MAP: Record<
  SemanticStatus,
  React.ComponentType<{ className?: string }>
> = {
  success: CheckCircle2,
  warning: AlertCircle,
  danger: ShieldAlert,
  info: Info,
  neutral: Clock,
  loading: Loader2,
};

const VARIANT_MAP = {
  success: "success",
  warning: "warning",
  danger: "danger",
  info: "info",
  neutral: "secondary",
  loading: "default",
} as const;

export function StatusBadge({
  status,
  label,
  className,
}: {
  status: SemanticStatus;
  label: string;
  className?: string;
}) {
  const Icon = ICON_MAP[status];
  return (
    <Badge variant={VARIANT_MAP[status]} className={className}>
      <Icon
        aria-hidden="true"
        className={
          status === "loading" ? "h-3 w-3 animate-spin" : "h-3 w-3 shrink-0"
        }
      />
      <span>{label}</span>
    </Badge>
  );
}
