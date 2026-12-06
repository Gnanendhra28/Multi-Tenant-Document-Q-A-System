"use client";

import React, { useMemo, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import {
  Bar,
  BarChart,
  CartesianGrid,
  Line,
  LineChart,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from "recharts";
import { Activity, Clock, Coins, Cpu, Layers } from "lucide-react";
import { apiClient } from "@/lib/api-client";
import { useAuth } from "@/lib/auth-context";
import { formatLatency, formatNumber, formatUsd } from "@/lib/utils";
import { AppShell } from "@/components/layout/app-shell";
import { ProtectedRoute } from "@/components/layout/protected-route";
import { ChartContainer } from "@/components/ui/chart-container";
import { EmptyState } from "@/components/ui/empty-state";
import { ErrorState } from "@/components/ui/error-state";
import { FilterBar } from "@/components/ui/filter-bar";
import { LoadingSkeleton } from "@/components/ui/loading-skeleton";
import { MetricCard } from "@/components/ui/metric-card";
import { PageHeader } from "@/components/ui/page-header";
import { DEFAULT_PAGE_SIZE, Pagination } from "@/components/ui/pagination";
import { SectionHeader } from "@/components/ui/section-header";
import { StatusBadge } from "@/components/ui/status-badge";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";

type RangeFilter = "all" | "24h" | "7d" | "30d";

const TOOLTIP_STYLE = {
  backgroundColor: "#19191f",
  borderColor: "#303036",
  borderRadius: "8px",
  color: "#f4f4f5",
  fontSize: "12px",
};

export default function UsagePage() {
  const { user } = useAuth();
  const [range, setRange] = useState<RangeFilter>("all");
  const [eventsPage, setEventsPage] = useState(1);
  const [referenceNowMs, setReferenceNowMs] = useState<number>(() =>
    Date.now(),
  );

  const usageQuery = useQuery({
    queryKey: ["llm-usage"],
    queryFn: ({ signal }) => apiClient.llmUsage(signal),
    enabled: user?.role === "company_admin",
  });

  const data = usageQuery.data;

  const filteredRecent = useMemo(() => {
    const list = data?.recent ?? [];
    if (range === "all") return list;
    const hours = range === "24h" ? 24 : range === "7d" ? 24 * 7 : 24 * 30;
    const cutoff = referenceNowMs - hours * 3600 * 1000;
    return list.filter((r) => {
      const ts = Date.parse(r.created_at);
      return Number.isNaN(ts) || ts >= cutoff;
    });
  }, [data, range, referenceNowMs]);

  const eventSeries = useMemo(
    () =>
      [...filteredRecent].reverse().map((r, idx) => ({
        label: `#${idx + 1}`,
        latency_ms: r.latency_ms,
        tokens: r.total_tokens,
        cost_usd: r.estimated_cost_usd,
      })),
    [filteredRecent],
  );

  const eventsTotalPages = Math.max(
    1,
    Math.ceil(filteredRecent.length / DEFAULT_PAGE_SIZE),
  );
  const safeEventsPage = Math.min(eventsPage, eventsTotalPages);
  const pagedRecent = useMemo(
    () =>
      filteredRecent.slice(
        (safeEventsPage - 1) * DEFAULT_PAGE_SIZE,
        safeEventsPage * DEFAULT_PAGE_SIZE,
      ),
    [filteredRecent, safeEventsPage],
  );

  return (
    <ProtectedRoute allowedRoles={["company_admin"]}>
      <AppShell>
        <div className="space-y-6">
          <PageHeader
            eyebrow="Administration"
            title="Usage"
            description="Tenant-scoped request volume, token consumption, latency telemetry, and estimated LLM spend."
            actions={
              <FilterBar
                ariaLabel="Date range filter"
                value={range}
                onChange={(nextRange) => {
                  setRange(nextRange);
                  setReferenceNowMs(Date.now());
                  setEventsPage(1);
                }}
                options={[
                  { value: "all", label: "All" },
                  { value: "24h", label: "24H" },
                  { value: "7d", label: "7D" },
                  { value: "30d", label: "30D" },
                ]}
              />
            }
          />

          {usageQuery.error && (
            <ErrorState
              message="Failed to load LLM usage metrics."
              onRetry={() => usageQuery.refetch()}
            />
          )}

          {/* Metric Row */}
          <div className="grid gap-4 sm:grid-cols-2 lg:grid-cols-3 xl:grid-cols-6">
            <MetricCard
              label="Total Requests"
              value={formatNumber(data?.total_requests)}
              icon={<Activity className="h-4 w-4" aria-hidden="true" />}
              loading={usageQuery.isLoading}
            />
            <MetricCard
              label="Success / Failed"
              value={`${formatNumber(data?.successful_requests)} / ${formatNumber(data?.failed_requests)}`}
              loading={usageQuery.isLoading}
            />
            <MetricCard
              label="Input / Output"
              value={`${formatNumber(data?.input_tokens)} / ${formatNumber(data?.output_tokens)}`}
              icon={<Layers className="h-4 w-4" aria-hidden="true" />}
              loading={usageQuery.isLoading}
            />
            <MetricCard
              label="Total Tokens"
              value={formatNumber(data?.total_tokens)}
              icon={
                <Cpu
                  className="h-4 w-4 text-[var(--accent)]"
                  aria-hidden="true"
                />
              }
              loading={usageQuery.isLoading}
            />
            <MetricCard
              label="Estimated Cost"
              value={formatUsd(data?.estimated_cost_usd)}
              icon={<Coins className="h-4 w-4" aria-hidden="true" />}
              loading={usageQuery.isLoading}
            />
            <MetricCard
              label="Avg Latency"
              value={formatLatency(data?.avg_latency_ms)}
              icon={<Clock className="h-4 w-4" aria-hidden="true" />}
              loading={usageQuery.isLoading}
            />
          </div>

          {/* Analytics Charts */}
          <div className="grid gap-6 lg:grid-cols-2">
            <ChartContainer
              title="Tokens & Requests by Model"
              description="Cumulative consumption aggregated by provider model."
            >
              {usageQuery.isLoading ? (
                <LoadingSkeleton rows={5} />
              ) : (data?.by_model ?? []).length === 0 ? (
                <EmptyState
                  title="No model usage recorded"
                  description="Run queries on /ask to record tenant token telemetry."
                />
              ) : (
                <ResponsiveContainer width="100%" height="100%">
                  <BarChart data={data?.by_model ?? []}>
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
                    <Tooltip contentStyle={TOOLTIP_STYLE} />
                    <Bar
                      dataKey="total_tokens"
                      name="Total Tokens"
                      fill="#8b9cfb"
                      radius={[4, 4, 0, 0]}
                    />
                    <Bar
                      dataKey="requests"
                      name="Requests"
                      fill="#60a5fa"
                      radius={[4, 4, 0, 0]}
                    />
                  </BarChart>
                </ResponsiveContainer>
              )}
            </ChartContainer>

            <ChartContainer
              title="Inference Latency & Token Trend"
              description={`Recent events in selected window (${filteredRecent.length} records)`}
            >
              {usageQuery.isLoading ? (
                <LoadingSkeleton rows={5} />
              ) : eventSeries.length === 0 ? (
                <EmptyState
                  title="No events in selected range"
                  description="Widen the date range filter or submit new queries."
                />
              ) : (
                <ResponsiveContainer width="100%" height="100%">
                  <LineChart data={eventSeries}>
                    <CartesianGrid
                      strokeDasharray="3 3"
                      stroke="#27272a"
                      vertical={false}
                    />
                    <XAxis
                      dataKey="label"
                      tick={{ fill: "#a1a1aa", fontSize: 11 }}
                      axisLine={{ stroke: "#27272a" }}
                    />
                    <YAxis
                      tick={{ fill: "#a1a1aa", fontSize: 11 }}
                      axisLine={{ stroke: "#27272a" }}
                      unit=" ms"
                    />
                    <Tooltip contentStyle={TOOLTIP_STYLE} />
                    <Line
                      type="monotone"
                      dataKey="latency_ms"
                      name="Latency (ms)"
                      stroke="#8b9cfb"
                      strokeWidth={2}
                      dot={{ r: 3, fill: "#8b9cfb" }}
                    />
                  </LineChart>
                </ResponsiveContainer>
              )}
            </ChartContainer>
          </div>

          {/* Sanitized Event Ledger */}
          <section className="rounded-[10px] border border-[var(--border-subtle)] bg-[var(--bg-surface)]">
            <div className="border-b border-[var(--border-subtle)] px-5 py-4">
              <SectionHeader
                title="Recent Inference Events"
                description="Sanitized accounting ledger — prompts and document contents are never persisted."
              />
            </div>
            <div className="p-5">
              {usageQuery.isLoading ? (
                <LoadingSkeleton rows={4} />
              ) : filteredRecent.length === 0 ? (
                <EmptyState
                  title="No usage records match this filter"
                  description="Select All or submit an LLM query on the Ask workspace."
                />
              ) : (
                <div className="overflow-hidden rounded-[8px] border border-[var(--border-subtle)]">
                  <Table className="table-fixed">
                    <TableHeader>
                      <TableRow className="hover:bg-transparent">
                        <TableHead className="w-[34%]">
                          Provider / Model
                        </TableHead>
                        <TableHead className="w-[120px]">Status</TableHead>
                        <TableHead className="w-[150px]">
                          Tokens (In / Out)
                        </TableHead>
                        <TableHead className="w-[110px]">Latency</TableHead>
                        <TableHead className="w-[100px] text-right">
                          Cost
                        </TableHead>
                      </TableRow>
                    </TableHeader>
                    <TableBody>
                      {pagedRecent.map((rec) => (
                        <TableRow key={rec.id}>
                          <TableCell className="min-w-0 font-medium">
                            <div
                              className="truncate"
                              title={`${rec.provider} · ${rec.model}`}
                            >
                              {rec.provider} ·{" "}
                              <span className="font-mono text-[12px]">
                                {rec.model}
                              </span>
                            </div>
                          </TableCell>
                          <TableCell>
                            <StatusBadge
                              status={rec.success === 1 ? "success" : "danger"}
                              label={
                                rec.success === 1
                                  ? "ok"
                                  : rec.error_code || "failed"
                              }
                            />
                          </TableCell>
                          <TableCell className="tabular-nums text-[var(--text-secondary)]">
                            {formatNumber(rec.input_tokens)} /{" "}
                            {formatNumber(rec.output_tokens)}
                          </TableCell>
                          <TableCell className="tabular-nums text-[var(--text-secondary)]">
                            {formatLatency(rec.latency_ms)}
                          </TableCell>
                          <TableCell className="text-right tabular-nums">
                            {formatUsd(rec.estimated_cost_usd)}
                          </TableCell>
                        </TableRow>
                      ))}
                    </TableBody>
                  </Table>
                  <Pagination
                    page={safeEventsPage}
                    pageSize={DEFAULT_PAGE_SIZE}
                    totalItems={filteredRecent.length}
                    onPageChange={setEventsPage}
                    itemLabel="events"
                  />
                </div>
              )}
            </div>
          </section>
        </div>
      </AppShell>
    </ProtectedRoute>
  );
}
