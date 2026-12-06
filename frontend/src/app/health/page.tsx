"use client";

import React from "react";
import { useQuery } from "@tanstack/react-query";
import { Activity, Database, RefreshCw, Server } from "lucide-react";
import { apiClient } from "@/lib/api-client";
import { useAuth } from "@/lib/auth-context";
import { formatNumber } from "@/lib/utils";
import { AppShell } from "@/components/layout/app-shell";
import { ProtectedRoute } from "@/components/layout/protected-route";
import { Button } from "@/components/ui/button";
import { ErrorState } from "@/components/ui/error-state";
import { LoadingSkeleton } from "@/components/ui/loading-skeleton";
import { MetricCard } from "@/components/ui/metric-card";
import { PageHeader } from "@/components/ui/page-header";
import { SectionHeader } from "@/components/ui/section-header";
import { StatusBadge, type SemanticStatus } from "@/components/ui/status-badge";

function toSemanticStatus(state: string): SemanticStatus {
  if (state === "healthy") return "success";
  if (state === "degraded") return "warning";
  if (state === "unavailable") return "danger";
  if (state === "checking") return "loading";
  return "neutral";
}

export default function SystemHealthPage() {
  const { user } = useAuth();

  const healthQuery = useQuery({
    queryKey: ["system-health"],
    queryFn: ({ signal }) => apiClient.systemHealth(signal),
    enabled: user?.role === "company_admin",
    refetchInterval: 10_000,
  });

  const data = healthQuery.data;
  const lastChecked =
    healthQuery.dataUpdatedAt > 0
      ? new Date(healthQuery.dataUpdatedAt).toLocaleTimeString([], {
          hour: "2-digit",
          minute: "2-digit",
          second: "2-digit",
        })
      : null;

  const subsystems = [
    {
      label: "Tenant API Service",
      detail: "Authenticated API reachability for workspace",
      status: data?.api ?? (healthQuery.isLoading ? "checking" : "unavailable"),
      icon: Server,
    },
    {
      label: "Tenant Database Scope",
      detail: "PostgreSQL RLS / SQLite availability",
      status:
        data?.database ?? (healthQuery.isLoading ? "checking" : "unavailable"),
      icon: Database,
    },
    {
      label: "Tenant Ingestion Queue",
      detail: data
        ? `${data.stale_jobs} stale queued job(s) in workspace`
        : "Workspace queue health",
      status: data
        ? data.stale_jobs > 0
          ? "degraded"
          : "healthy"
        : healthQuery.isLoading
          ? "checking"
          : "unavailable",
      icon: Activity,
    },
  ];

  return (
    <ProtectedRoute allowedRoles={["company_admin"]}>
      <AppShell
        statusIndicator={
          data ? (
            <StatusBadge
              status={toSemanticStatus(data.status)}
              label={`Tenant: ${data.status}`}
            />
          ) : healthQuery.isLoading ? (
            <StatusBadge status="loading" label="Checking health" />
          ) : (
            <StatusBadge status="danger" label="Probe failed" />
          )
        }
      >
        <div className="space-y-6">
          <PageHeader
            eyebrow="Administration"
            title="Tenant Health"
            description={
              <>
                Tenant-scoped status from <code>/v1/system/health</code>
                {lastChecked ? ` · Last checked at ${lastChecked}` : ""}.
              </>
            }
            actions={
              <Button
                variant="outline"
                size="sm"
                onClick={() => healthQuery.refetch()}
                disabled={healthQuery.isFetching}
              >
                <RefreshCw className="h-3.5 w-3.5" aria-hidden="true" />
                Refresh
              </Button>
            }
          />

          {healthQuery.error && (
            <ErrorState
              message="Unable to load tenant health status."
              onRetry={() => healthQuery.refetch()}
            />
          )}

          {healthQuery.isLoading ? (
            <LoadingSkeleton rows={4} />
          ) : (
            <>
              <div className="grid gap-4 sm:grid-cols-3">
                {subsystems.map((sub) => {
                  const Icon = sub.icon;
                  return (
                    <div
                      key={sub.label}
                      className="rounded-[10px] border border-[var(--border-subtle)] bg-[var(--bg-surface)] p-4"
                    >
                      <div className="flex items-start justify-between gap-2">
                        <div className="flex items-center gap-2 text-[13px] font-semibold">
                          <Icon
                            className="h-4 w-4 text-[var(--accent)]"
                            aria-hidden="true"
                          />
                          {sub.label}
                        </div>
                        <StatusBadge
                          status={toSemanticStatus(sub.status)}
                          label={sub.status}
                        />
                      </div>
                      <p className="mt-2 text-[12px] text-[var(--text-secondary)]">
                        {sub.detail}
                      </p>
                    </div>
                  );
                })}
              </div>

              <section className="rounded-[10px] border border-[var(--border-subtle)] bg-[var(--bg-surface)] p-5">
                <SectionHeader
                  title="Workspace Ingestion Jobs"
                  description="Per-company job queue counters (isolated from other tenants and platform internals)."
                />
                <div className="mt-4 grid gap-4 sm:grid-cols-4">
                  <MetricCard
                    label="Pending"
                    value={formatNumber(data?.jobs.pending ?? 0)}
                  />
                  <MetricCard
                    label="Processing"
                    value={formatNumber(data?.jobs.processing ?? 0)}
                  />
                  <MetricCard
                    label="Completed"
                    value={formatNumber(data?.jobs.completed ?? 0)}
                  />
                  <MetricCard
                    label="Failed"
                    value={formatNumber(data?.jobs.failed ?? 0)}
                  />
                </div>
              </section>
            </>
          )}
        </div>
      </AppShell>
    </ProtectedRoute>
  );
}
