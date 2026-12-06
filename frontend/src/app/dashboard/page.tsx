"use client";

import React from "react";
import Link from "next/link";
import { useQuery } from "@tanstack/react-query";
import {
  Activity,
  ArrowUpRight,
  CheckCircle2,
  Coins,
  Cpu,
  FileText,
  MessageSquareText,
  Upload,
} from "lucide-react";
import {
  Bar,
  BarChart,
  CartesianGrid,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from "recharts";
import { apiClient } from "@/lib/api-client";
import { useAuth } from "@/lib/auth-context";
import { formatNumber, formatUsd } from "@/lib/utils";
import { AppShell } from "@/components/layout/app-shell";
import { ProtectedRoute } from "@/components/layout/protected-route";
import { ChartContainer } from "@/components/ui/chart-container";
import { EmptyState } from "@/components/ui/empty-state";
import { ErrorState } from "@/components/ui/error-state";
import { LoadingSkeleton } from "@/components/ui/loading-skeleton";
import { MetricCard } from "@/components/ui/metric-card";
import { PageHeader } from "@/components/ui/page-header";
import { SectionHeader } from "@/components/ui/section-header";
import { StatusBadge } from "@/components/ui/status-badge";
import { Button } from "@/components/ui/button";

export default function DashboardPage() {
  const { user } = useAuth();
  const isAdmin = user?.role === "company_admin";

  const docsQuery = useQuery({
    queryKey: ["documents"],
    queryFn: ({ signal }) => apiClient.listDocuments(100, 0, signal),
    enabled: !!user,
  });
  const jobsQuery = useQuery({
    queryKey: ["jobs"],
    queryFn: ({ signal }) => apiClient.listJobs(50, signal),
    enabled: !!user,
  });
  const healthQuery = useQuery({
    queryKey: ["health"],
    queryFn: ({ signal }) => apiClient.health(signal),
    enabled: !!user,
  });
  const usageQuery = useQuery({
    queryKey: ["tenant-usage"],
    queryFn: ({ signal }) => apiClient.tenantUsage(signal),
    enabled: isAdmin,
  });
  const llmUsageQuery = useQuery({
    queryKey: ["llm-usage"],
    queryFn: ({ signal }) => apiClient.llmUsage(signal),
    enabled: isAdmin,
  });

  const docs = docsQuery.data ?? [];
  const jobs = jobsQuery.data ?? [];
  const completedJobs = jobs.filter((j) => j.status === "completed").length;
  const activeJobs = jobs.filter(
    (j) => j.status === "pending" || j.status === "processing",
  ).length;
  const failedJobs = jobs.filter((j) => j.status === "failed").length;

  const totalDocs = usageQuery.data?.documents ?? docs.length;
  const indexedDocs = usageQuery.data?.indexed ?? docs.length;
  const sysOk = healthQuery.data?.status === "ok";

  const headerStatus = healthQuery.isLoading ? (
    <StatusBadge status="loading" label="Checking API" />
  ) : sysOk ? (
    <StatusBadge status="success" label="API Available" />
  ) : (
    <StatusBadge status="danger" label="API Unavailable" />
  );

  return (
    <ProtectedRoute>
      <AppShell statusIndicator={headerStatus}>
        <div className="space-y-6">
          <PageHeader
            eyebrow="Workspace"
            title="Overview"
            description={
              <>
                Live tenant intelligence and ingestion telemetry for{" "}
                <span className="font-medium text-[var(--text-primary)]">
                  {user?.tenant_name}
                </span>
                .
              </>
            }
            actions={
              <>
                {user?.role !== "reader" && (
                  <Button size="sm" asChild>
                    <Link href="/documents">
                      <Upload className="h-3.5 w-3.5" aria-hidden="true" />
                      Upload Document
                    </Link>
                  </Button>
                )}
                <Button variant="outline" size="sm" asChild>
                  <Link href="/ask">
                    <MessageSquareText
                      className="h-3.5 w-3.5"
                      aria-hidden="true"
                    />
                    Ask
                  </Link>
                </Button>
              </>
            }
          />

          {(docsQuery.error || jobsQuery.error) && (
            <ErrorState
              message="Unable to load complete tenant overview from the backend."
              onRetry={() => {
                docsQuery.refetch();
                jobsQuery.refetch();
              }}
            />
          )}

          {/* Compact Metric Panels */}
          <div className="grid gap-4 sm:grid-cols-2 lg:grid-cols-3 xl:grid-cols-5">
            <MetricCard
              label="Total Documents"
              value={formatNumber(totalDocs)}
              subtitle={
                usageQuery.data
                  ? `${formatNumber(usageQuery.data.passages)} passages`
                  : "Tenant-scoped repository"
              }
              icon={<FileText className="h-4 w-4" aria-hidden="true" />}
              loading={docsQuery.isLoading}
            />
            <MetricCard
              label="Indexed Documents"
              value={formatNumber(indexedDocs)}
              subtitle={`${completedJobs} completed job${completedJobs === 1 ? "" : "s"}`}
              icon={
                <CheckCircle2
                  className="h-4 w-4 text-[var(--success)]"
                  aria-hidden="true"
                />
              }
              loading={docsQuery.isLoading || (isAdmin && usageQuery.isLoading)}
            />
            <MetricCard
              label="Active Ingestion Jobs"
              value={formatNumber(activeJobs)}
              subtitle={`${failedJobs} failed · ${jobs.length} total`}
              icon={
                <Activity
                  className="h-4 w-4 text-[var(--accent)]"
                  aria-hidden="true"
                />
              }
              loading={jobsQuery.isLoading}
            />
            <MetricCard
              label="Query Count & Tokens"
              value={
                isAdmin
                  ? formatNumber(llmUsageQuery.data?.total_requests)
                  : "Admin"
              }
              subtitle={
                isAdmin
                  ? `${formatNumber(llmUsageQuery.data?.total_tokens)} total tokens`
                  : "Usage aggregates require admin"
              }
              icon={<Cpu className="h-4 w-4" aria-hidden="true" />}
              loading={isAdmin && llmUsageQuery.isLoading}
            />
            <MetricCard
              label="Estimated Cost"
              value={
                isAdmin
                  ? formatUsd(llmUsageQuery.data?.estimated_cost_usd)
                  : "—"
              }
              subtitle={
                sysOk ? "API probe healthy" : "Service status unavailable"
              }
              icon={<Coins className="h-4 w-4" aria-hidden="true" />}
              loading={isAdmin && llmUsageQuery.isLoading}
            />
          </div>

          {/* Main Activity Panels */}
          <div className="grid items-stretch gap-6 lg:grid-cols-2">
            {/* Recent Documents */}
            <section className="flex h-full min-w-0 flex-col rounded-[10px] border border-[var(--border-subtle)] bg-[var(--bg-surface)]">
              <div className="border-b border-[var(--border-subtle)] px-5 py-4">
                <SectionHeader
                  title="Recent Documents"
                  description="Latest documents stored in this isolated tenant."
                  actions={
                    <Link
                      href="/documents"
                      className="inline-flex items-center gap-1 text-[12px] font-medium text-[var(--accent)] hover:underline"
                    >
                      View all
                      <ArrowUpRight
                        className="h-3.5 w-3.5"
                        aria-hidden="true"
                      />
                    </Link>
                  }
                />
              </div>
              <div className="flex-1 p-5">
                {docsQuery.isLoading ? (
                  <LoadingSkeleton rows={3} />
                ) : docs.length === 0 ? (
                  <EmptyState
                    icon={<FileText className="h-4 w-4" />}
                    title="No documents uploaded"
                    description="Upload PDF or text files to index passages for semantic Q&A."
                  />
                ) : (
                  <div className="divide-y divide-[var(--border-subtle)]">
                    {docs.slice(0, 10).map((doc) => {
                      const ext = doc.title.includes(".")
                        ? doc.title.split(".").pop()?.toUpperCase() || "DOC"
                        : "DOC";
                      return (
                        <div
                          key={doc.id}
                          className="flex min-h-[58px] items-center justify-between gap-3 py-2.5"
                        >
                          <div className="flex min-w-0 items-center gap-2.5">
                            <FileText
                              className="h-4 w-4 shrink-0 text-[var(--accent)]"
                              aria-hidden="true"
                            />
                            <div className="min-w-0">
                              <div
                                className="truncate text-[13px] font-medium text-[var(--text-primary)]"
                                title={doc.title}
                              >
                                {doc.title}
                              </div>
                              <div className="font-mono text-[11px] text-[var(--text-muted)]">
                                {ext} · {doc.id.slice(0, 8)}…
                              </div>
                            </div>
                          </div>
                          <Link
                            href={`/documents?doc=${encodeURIComponent(doc.id)}`}
                            className="shrink-0 text-[12px] font-medium text-[var(--accent)] hover:underline"
                          >
                            Inspect
                          </Link>
                        </div>
                      );
                    })}
                  </div>
                )}
              </div>
            </section>

            {/* Recent Ingestion Activity */}
            <section className="flex h-full min-w-0 flex-col rounded-[10px] border border-[var(--border-subtle)] bg-[var(--bg-surface)]">
              <div className="border-b border-[var(--border-subtle)] px-5 py-4">
                <SectionHeader
                  title="Recent Ingestion Activity"
                  description="Asynchronous worker submissions and completion status."
                  actions={
                    <Link
                      href="/documents"
                      className="inline-flex items-center gap-1 text-[12px] font-medium text-[var(--accent)] hover:underline"
                    >
                      Queue
                      <ArrowUpRight
                        className="h-3.5 w-3.5"
                        aria-hidden="true"
                      />
                    </Link>
                  }
                />
              </div>
              <div className="flex-1 p-5">
                {jobsQuery.isLoading ? (
                  <LoadingSkeleton rows={3} />
                ) : jobs.length === 0 ? (
                  <EmptyState
                    icon={<Activity className="h-4 w-4" />}
                    title="No ingestion jobs yet"
                    description="Jobs appear here when documents are submitted via /v1/jobs."
                  />
                ) : (
                  <div className="divide-y divide-[var(--border-subtle)]">
                    {jobs.slice(0, 10).map((job) => (
                      <div
                        key={job.id}
                        className="flex min-h-[58px] items-center justify-between gap-3 py-2.5"
                      >
                        <div className="min-w-0">
                          <div
                            className="truncate text-[13px] font-medium text-[var(--text-primary)]"
                            title={job.filename || job.id}
                          >
                            {job.filename || job.id}
                          </div>
                          <div className="truncate text-[11px] text-[var(--text-muted)]">
                            Attempts: {job.attempts}
                            {job.failure ? ` · ${job.failure}` : ""}
                          </div>
                        </div>
                        <StatusBadge
                          status={
                            job.status === "completed"
                              ? "success"
                              : job.status === "failed"
                                ? "danger"
                                : job.status === "processing"
                                  ? "loading"
                                  : "warning"
                          }
                          label={job.status}
                        />
                      </div>
                    ))}
                  </div>
                )}
              </div>
            </section>
          </div>

          {/* Model Usage Chart (only when backed by actual admin data) */}
          {isAdmin && (llmUsageQuery.data?.by_model?.length ?? 0) > 0 && (
            <ChartContainer
              title="Tenant Token Consumption by Model"
              description="Live distribution from /v1/usage/llm across active models."
              heightClassName="h-64"
            >
              <ResponsiveContainer width="100%" height="100%">
                <BarChart data={llmUsageQuery.data?.by_model ?? []}>
                  <CartesianGrid
                    strokeDasharray="3 3"
                    stroke="#27272a"
                    vertical={false}
                  />
                  <XAxis
                    dataKey="model"
                    tick={{ fill: "#a1a1aa", fontSize: 11 }}
                    axisLine={{ stroke: "#27272a" }}
                  />
                  <YAxis
                    tick={{ fill: "#a1a1aa", fontSize: 11 }}
                    axisLine={{ stroke: "#27272a" }}
                  />
                  <Tooltip
                    contentStyle={{
                      backgroundColor: "#19191f",
                      borderColor: "#303036",
                      borderRadius: "8px",
                      color: "#f4f4f5",
                      fontSize: "12px",
                    }}
                  />
                  <Bar
                    dataKey="total_tokens"
                    name="Total Tokens"
                    fill="#8b9cfb"
                    radius={[4, 4, 0, 0]}
                  />
                </BarChart>
              </ResponsiveContainer>
            </ChartContainer>
          )}
        </div>
      </AppShell>
    </ProtectedRoute>
  );
}
