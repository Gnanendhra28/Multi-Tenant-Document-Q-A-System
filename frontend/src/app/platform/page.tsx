"use client";

import React, { useEffect, useState } from "react";
import { useRouter } from "next/navigation";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import {
  Activity,
  Building2,
  Check,
  Copy,
  FileText,
  LogOut,
  Plus,
  RefreshCw,
  Shield,
  ShieldCheck,
  ShieldOff,
  Trash2,
  UserCog,
  Users,
} from "lucide-react";
import { apiClient, ApiClientError } from "@/lib/api-client";
import type { PlatformOwner, PlatformTenantItem } from "@/lib/types";
import { formatLatency, formatNumber } from "@/lib/utils";
import { Alert } from "@/components/ui/alert";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { ConfirmDialog } from "@/components/ui/confirm-dialog";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { EmptyState } from "@/components/ui/empty-state";
import { ErrorState } from "@/components/ui/error-state";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { LoadingSkeleton } from "@/components/ui/loading-skeleton";
import { MetricCard } from "@/components/ui/metric-card";
import { PageHeader } from "@/components/ui/page-header";
import { DEFAULT_PAGE_SIZE, Pagination } from "@/components/ui/pagination";
import { SectionHeader } from "@/components/ui/section-header";
import { Skeleton } from "@/components/ui/skeleton";
import { StatusBadge, type SemanticStatus } from "@/components/ui/status-badge";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";

function toStatus(state: string): SemanticStatus {
  if (state === "healthy" || state === "active" || state === "closed")
    return "success";
  if (state === "degraded" || state === "pending" || state === "half_open")
    return "warning";
  if (
    state === "suspended" ||
    state === "unavailable" ||
    state === "open" ||
    state === "disabled"
  )
    return "danger";
  return "neutral";
}

export default function PlatformConsolePage() {
  const router = useRouter();
  const queryClient = useQueryClient();

  const [owner, setOwner] = useState<PlatformOwner | null>(null);
  const [authChecked, setAuthChecked] = useState(false);
  const [companiesPage, setCompaniesPage] = useState(1);
  const [auditPage, setAuditPage] = useState(1);

  const [companyName, setCompanyName] = useState("");
  const [adminUsername, setAdminUsername] = useState("");
  const [creating, setCreating] = useState(false);

  const [actionError, setActionError] = useState<string | null>(null);
  const [actionSuccess, setActionSuccess] = useState<string | null>(null);
  const [issuedActivation, setIssuedActivation] = useState<{
    companyName: string;
    username: string;
    token: string;
    expires: number;
  } | null>(null);
  const [copied, setCopied] = useState<"link" | "token" | null>(null);

  const [statusTarget, setStatusTarget] = useState<PlatformTenantItem | null>(
    null,
  );
  const [updatingStatus, setUpdatingStatus] = useState(false);

  const [deleteTarget, setDeleteTarget] = useState<PlatformTenantItem | null>(
    null,
  );
  const [deletingCompany, setDeletingCompany] = useState(false);

  const [replaceTarget, setReplaceTarget] = useState<PlatformTenantItem | null>(
    null,
  );
  const [replaceMode, setReplaceMode] = useState<"new" | "promote">("new");
  const [replaceNewUsername, setReplaceNewUsername] = useState("");
  const [replacePromoteUserId, setReplacePromoteUserId] = useState("");
  const [replacing, setReplacing] = useState(false);

  useEffect(() => {
    let active = true;
    apiClient
      .platformMe()
      .then((res) => {
        if (!active) return;
        if (!res.owner) {
          router.replace("/platform/login");
          return;
        }
        setOwner(res.owner);
        setAuthChecked(true);
      })
      .catch(() => {
        if (active) router.replace("/platform/login");
      });
    return () => {
      active = false;
    };
  }, [router]);

  const tenantsQuery = useQuery({
    queryKey: ["platform-tenants"],
    queryFn: ({ signal }) => apiClient.platformListTenants(signal),
    enabled: !!owner,
  });

  const healthQuery = useQuery({
    queryKey: ["platform-health"],
    queryFn: ({ signal }) => apiClient.platformHealth(signal),
    enabled: !!owner,
    refetchInterval: 15_000,
  });

  const auditQuery = useQuery({
    queryKey: ["platform-audit"],
    queryFn: ({ signal }) => apiClient.platformAuditLogs(50, signal),
    enabled: !!owner,
  });

  const targetUsersQuery = useQuery({
    queryKey: ["platform-tenant-users", replaceTarget?.id],
    queryFn: ({ signal }) =>
      apiClient.platformListTenantUsers(replaceTarget!.id, signal),
    enabled: !!owner && !!replaceTarget,
  });

  const handleLogout = async () => {
    await apiClient.platformLogout().catch(() => null);
    queryClient.clear();
    router.replace("/platform/login");
  };

  const handleCreateCompany = async (e: React.FormEvent) => {
    e.preventDefault();
    setActionError(null);
    setActionSuccess(null);
    if (!companyName.trim() || !adminUsername.trim()) {
      setActionError(
        "Company name and initial Company Admin username are required.",
      );
      return;
    }
    setCreating(true);
    try {
      const res = await apiClient.platformCreateTenant({
        name: companyName.trim(),
        admin_username: adminUsername.trim(),
      });
      setIssuedActivation({
        companyName: res.tenant.name,
        username: res.company_admin.username,
        token: res.activation_token,
        expires: res.expires,
      });
      setCompanyName("");
      setAdminUsername("");
      setActionSuccess(
        `Provisioned "${res.tenant.name}" and issued activation invite for "${res.company_admin.username}".`,
      );
      queryClient.invalidateQueries({ queryKey: ["platform-tenants"] });
      queryClient.invalidateQueries({ queryKey: ["platform-health"] });
      queryClient.invalidateQueries({ queryKey: ["platform-audit"] });
    } catch (err) {
      setActionError(
        err instanceof ApiClientError ? err.detail : "Failed to create company",
      );
    } finally {
      setCreating(false);
    }
  };

  const handleToggleCompanyStatus = async () => {
    if (!statusTarget) return;
    const nextStatus =
      statusTarget.status === "active" ? "suspended" : "active";
    setActionError(null);
    setActionSuccess(null);
    setUpdatingStatus(true);
    try {
      await apiClient.platformUpdateTenantStatus(statusTarget.id, nextStatus);
      setActionSuccess(
        nextStatus === "suspended"
          ? `Suspended "${statusTarget.name}" and revoked active workspace sessions.`
          : `Reactivated "${statusTarget.name}".`,
      );
      setStatusTarget(null);
      queryClient.invalidateQueries({ queryKey: ["platform-tenants"] });
      queryClient.invalidateQueries({ queryKey: ["platform-health"] });
      queryClient.invalidateQueries({ queryKey: ["platform-audit"] });
    } catch (err) {
      setActionError(
        err instanceof ApiClientError ? err.detail : "Status update failed",
      );
    } finally {
      setUpdatingStatus(false);
    }
  };

  const handleDeleteCompany = async () => {
    if (!deleteTarget) return;
    setActionError(null);
    setActionSuccess(null);
    setDeletingCompany(true);
    try {
      await apiClient.platformDeleteTenant(deleteTarget.id);
      setActionSuccess(
        `Deleted company "${deleteTarget.name}" and purged its workspace data.`,
      );
      setDeleteTarget(null);
      queryClient.invalidateQueries({ queryKey: ["platform-tenants"] });
      queryClient.invalidateQueries({ queryKey: ["platform-health"] });
      queryClient.invalidateQueries({ queryKey: ["platform-audit"] });
    } catch (err) {
      setActionError(
        err instanceof ApiClientError ? err.detail : "Company deletion failed",
      );
    } finally {
      setDeletingCompany(false);
    }
  };

  const handleReplaceAdmin = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!replaceTarget) return;
    setActionError(null);
    setActionSuccess(null);
    const payload =
      replaceMode === "new"
        ? { new_username: replaceNewUsername.trim() }
        : { promote_user_id: replacePromoteUserId };
    if (replaceMode === "new" && !payload.new_username) {
      setActionError("Enter a username for the replacement Company Admin.");
      return;
    }
    if (replaceMode === "promote" && !payload.promote_user_id) {
      setActionError("Select an existing user to appoint as Company Admin.");
      return;
    }
    setReplacing(true);
    try {
      const res = await apiClient.platformReplaceCompanyAdmin(
        replaceTarget.id,
        payload,
      );
      setIssuedActivation({
        companyName: replaceTarget.name,
        username: res.company_admin.username,
        token: res.activation_token,
        expires: res.expires,
      });
      setActionSuccess(
        `Replaced Company Admin for "${replaceTarget.name}". Previous admin disabled and sessions revoked.`,
      );
      setReplaceTarget(null);
      setReplaceNewUsername("");
      setReplacePromoteUserId("");
      queryClient.invalidateQueries({ queryKey: ["platform-tenants"] });
      queryClient.invalidateQueries({ queryKey: ["platform-audit"] });
    } catch (err) {
      setActionError(
        err instanceof ApiClientError
          ? err.detail
          : "Company Admin replacement failed",
      );
    } finally {
      setReplacing(false);
    }
  };

  const copyActivation = async (kind: "link" | "token", val: string) => {
    await navigator.clipboard?.writeText(val);
    setCopied(kind);
    setTimeout(() => setCopied(null), 1500);
  };

  if (!authChecked || !owner) {
    return (
      <div className="flex min-h-screen items-center justify-center bg-[var(--bg-app)] p-6">
        <Skeleton className="h-10 w-56" />
      </div>
    );
  }

  const companies = tenantsQuery.data ?? [];
  const health = healthQuery.data;
  const auditLogs = auditQuery.data ?? [];
  const companiesTotalPages = Math.max(
    1,
    Math.ceil(companies.length / DEFAULT_PAGE_SIZE),
  );
  const safeCompaniesPage = Math.min(companiesPage, companiesTotalPages);
  const pagedCompanies = companies.slice(
    (safeCompaniesPage - 1) * DEFAULT_PAGE_SIZE,
    safeCompaniesPage * DEFAULT_PAGE_SIZE,
  );
  const auditTotalPages = Math.max(
    1,
    Math.ceil(auditLogs.length / DEFAULT_PAGE_SIZE),
  );
  const safeAuditPage = Math.min(auditPage, auditTotalPages);
  const pagedAuditLogs = auditLogs.slice(
    (safeAuditPage - 1) * DEFAULT_PAGE_SIZE,
    safeAuditPage * DEFAULT_PAGE_SIZE,
  );
  const candidates = (targetUsersQuery.data ?? []).filter(
    (u) => u.role !== "company_admin",
  );
  const activationUrl =
    issuedActivation && typeof window !== "undefined"
      ? `${window.location.origin}/activate?token=${encodeURIComponent(issuedActivation.token)}`
      : issuedActivation
        ? `/activate?token=${issuedActivation.token}`
        : "";

  return (
    <div className="min-h-screen bg-[var(--bg-app)] text-[var(--text-primary)]">
      <header className="sticky top-0 z-30 flex h-12 items-center justify-between border-b border-[var(--border-subtle)] bg-[var(--bg-app)]/95 px-4 backdrop-blur-sm lg:px-8">
        <div className="flex items-center gap-2.5">
          <div className="flex h-7 w-7 items-center justify-center rounded-[6px] border border-[var(--accent-border)] bg-[var(--accent-soft)] text-[var(--accent)]">
            <Shield className="h-3.5 w-3.5" aria-hidden="true" />
          </div>
          <span className="text-[13px] font-semibold">
            Platform Control Plane
          </span>
          <Badge variant="default">system_owner</Badge>
        </div>

        <div className="flex items-center gap-3">
          {health && (
            <StatusBadge
              status={toStatus(health.status)}
              label={`Platform: ${health.status}`}
            />
          )}
          <span className="hidden text-[12px] text-[var(--text-secondary)] sm:inline">
            {owner.username}
          </span>
          <Button
            type="button"
            variant="ghost"
            size="sm"
            onClick={handleLogout}
          >
            <LogOut className="h-3.5 w-3.5" aria-hidden="true" />
            Sign out
          </Button>
        </div>
      </header>

      <main className="mx-auto w-full max-w-7xl space-y-6 px-4 py-6 sm:px-6 lg:px-8 lg:py-8">
        <PageHeader
          eyebrow="Platform Governance"
          title="Multi-Tenant Control Console"
          description="Provision isolated companies, manage designated Company Admins, and monitor global infrastructure without tenant document access."
          actions={
            <Button
              type="button"
              variant="outline"
              size="sm"
              onClick={() => {
                tenantsQuery.refetch();
                healthQuery.refetch();
                auditQuery.refetch();
              }}
            >
              <RefreshCw className="h-3.5 w-3.5" aria-hidden="true" />
              Refresh
            </Button>
          }
        />

        {actionError && <Alert variant="danger">{actionError}</Alert>}
        {actionSuccess && <Alert variant="success">{actionSuccess}</Alert>}
        {(tenantsQuery.error || healthQuery.error) && (
          <ErrorState
            message="Unable to load platform telemetry."
            onRetry={() => tenantsQuery.refetch()}
          />
        )}

        {issuedActivation && (
          <div className="space-y-2.5 rounded-[10px] border border-[var(--accent-border)] bg-[var(--accent-soft)] p-4">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <span className="text-[13px] font-semibold text-[var(--text-primary)]">
                Single-Use Company Admin Activation (
                {issuedActivation.companyName} · {issuedActivation.username})
              </span>
              <span className="text-[11px] text-[var(--text-secondary)]">
                Shown once — deliver securely before{" "}
                {new Date(issuedActivation.expires * 1000).toLocaleString()}
              </span>
            </div>
            <div className="flex flex-col gap-2 sm:flex-row sm:items-center">
              <code className="flex-1 truncate rounded-[6px] border border-[var(--border-subtle)] bg-[var(--bg-app)] px-3 py-1.5 text-[12px]">
                {activationUrl}
              </code>
              <div className="flex gap-2 shrink-0">
                <Button
                  type="button"
                  variant="outline"
                  size="sm"
                  onClick={() => copyActivation("link", activationUrl)}
                >
                  {copied === "link" ? (
                    <Check className="h-3.5 w-3.5" />
                  ) : (
                    <Copy className="h-3.5 w-3.5" />
                  )}
                  Copy Link
                </Button>
                <Button
                  type="button"
                  variant="secondary"
                  size="sm"
                  onClick={() =>
                    copyActivation("token", issuedActivation.token)
                  }
                >
                  {copied === "token" ? (
                    <Check className="h-3.5 w-3.5" />
                  ) : (
                    <Copy className="h-3.5 w-3.5" />
                  )}
                  Copy Token
                </Button>
              </div>
            </div>
          </div>
        )}

        {/* Aggregate Platform Metrics */}
        <div className="grid gap-4 sm:grid-cols-2 lg:grid-cols-4">
          <MetricCard
            label="Companies"
            value={formatNumber(
              health?.metrics.total_tenants ?? companies.length,
            )}
            subtitle={`${health?.metrics.active_tenants ?? 0} active · ${health?.metrics.suspended_tenants ?? 0} suspended`}
            icon={<Building2 className="h-4 w-4" />}
          />
          <MetricCard
            label="Total Users"
            value={formatNumber(health?.metrics.total_users ?? 0)}
            subtitle="Provisioned company accounts"
            icon={<Users className="h-4 w-4" />}
          />
          <MetricCard
            label="Total Documents"
            value={formatNumber(health?.metrics.total_documents ?? 0)}
            subtitle="Aggregate count only"
            icon={<FileText className="h-4 w-4" />}
          />
          <MetricCard
            label="Total LLM Requests"
            value={formatNumber(health?.metrics.total_llm_requests ?? 0)}
            subtitle={`Worker: ${health?.worker ?? "checking"} · Redis: ${health?.redis ?? "checking"}`}
            icon={<Activity className="h-4 w-4" />}
          />
        </div>

        {/* Provision Company + Companies Table */}
        <div className="grid items-stretch gap-6 lg:grid-cols-12">
          <section className="flex h-full min-w-0 flex-col rounded-[10px] border border-[var(--border-subtle)] bg-[var(--bg-surface)] p-5 lg:col-span-4">
            <SectionHeader
              title="Create Company"
              description="Atomically provisions a company workspace and issues one Company Admin activation link."
              actions={
                <Plus
                  className="h-4 w-4 text-[var(--accent)]"
                  aria-hidden="true"
                />
              }
            />
            <form onSubmit={handleCreateCompany} className="mt-5 space-y-4">
              <div className="space-y-1.5">
                <Label htmlFor="company-name">Company Name</Label>
                <Input
                  id="company-name"
                  placeholder="AcmeEnterprise"
                  value={companyName}
                  onChange={(e) => setCompanyName(e.target.value)}
                />
              </div>
              <div className="space-y-1.5">
                <Label htmlFor="admin-username">
                  Initial Company Admin Username
                </Label>
                <Input
                  id="admin-username"
                  placeholder="alice.admin"
                  value={adminUsername}
                  onChange={(e) => setAdminUsername(e.target.value)}
                />
              </div>
              <Button type="submit" className="w-full" disabled={creating}>
                {creating ? "Provisioning…" : "Provision Company"}
              </Button>
            </form>
          </section>

          <section className="flex h-full min-w-0 flex-col rounded-[10px] border border-[var(--border-subtle)] bg-[var(--bg-surface)] lg:col-span-8">
            <div className="border-b border-[var(--border-subtle)] px-5 py-4">
              <SectionHeader
                title={`Companies (${companies.length})`}
                description="Lifecycle governance and designated Company Admin tracking."
              />
            </div>
            <div className="p-5">
              {tenantsQuery.isLoading ? (
                <LoadingSkeleton rows={4} />
              ) : companies.length === 0 ? (
                <EmptyState
                  icon={<Building2 className="h-4 w-4" />}
                  title="No companies provisioned"
                  description="Provision the first company workspace on the left."
                />
              ) : (
                <div className="overflow-hidden rounded-[8px] border border-[var(--border-subtle)]">
                  <Table>
                    <TableHeader>
                      <TableRow className="hover:bg-transparent">
                        <TableHead className="whitespace-nowrap">
                          Company
                        </TableHead>
                        <TableHead className="whitespace-nowrap">
                          Status
                        </TableHead>
                        <TableHead className="whitespace-nowrap">
                          Company Admin
                        </TableHead>
                        <TableHead className="whitespace-nowrap text-right">
                          U / D / LLM
                        </TableHead>
                        <TableHead className="whitespace-nowrap text-right">
                          Actions
                        </TableHead>
                      </TableRow>
                    </TableHeader>
                    <TableBody>
                      {pagedCompanies.map((c) => (
                        <TableRow key={c.id}>
                          <TableCell className="whitespace-nowrap font-medium">
                            {c.name}
                          </TableCell>
                          <TableCell className="whitespace-nowrap">
                            <StatusBadge
                              status={toStatus(c.status)}
                              label={c.status}
                            />
                          </TableCell>
                          <TableCell className="whitespace-nowrap">
                            {c.company_admin_username ? (
                              <div className="flex items-center gap-1.5 text-[12px]">
                                <span>{c.company_admin_username}</span>
                                <StatusBadge
                                  status={toStatus(
                                    c.company_admin_status || "active",
                                  )}
                                  label={c.company_admin_status || "active"}
                                />
                              </div>
                            ) : (
                              <span className="text-[12px] text-[var(--warning)]">
                                Unassigned (0 admins)
                              </span>
                            )}
                          </TableCell>
                          <TableCell className="whitespace-nowrap text-right font-mono text-[12px] text-[var(--text-secondary)]">
                            {c.user_count} / {c.document_count} /{" "}
                            {c.llm_request_count}
                          </TableCell>
                          <TableCell className="whitespace-nowrap text-right">
                            <div className="inline-flex items-center gap-1">
                              <Button
                                type="button"
                                variant="ghost"
                                size="sm"
                                aria-label={`Replace admin for ${c.name}`}
                                title="Replace Company Admin"
                                onClick={() => {
                                  setReplaceTarget(c);
                                  setReplaceMode("new");
                                  setReplaceNewUsername("");
                                  setReplacePromoteUserId("");
                                }}
                              >
                                <UserCog
                                  className="h-3.5 w-3.5 text-[var(--accent)]"
                                  aria-hidden="true"
                                />
                              </Button>
                              <Button
                                type="button"
                                variant="ghost"
                                size="sm"
                                aria-label={
                                  c.status === "active"
                                    ? `Suspend ${c.name}`
                                    : `Activate ${c.name}`
                                }
                                title={
                                  c.status === "active"
                                    ? "Suspend Company"
                                    : "Activate Company"
                                }
                                onClick={() => setStatusTarget(c)}
                              >
                                {c.status === "active" ? (
                                  <ShieldOff
                                    className="h-3.5 w-3.5 text-[var(--warning)]"
                                    aria-hidden="true"
                                  />
                                ) : (
                                  <ShieldCheck
                                    className="h-3.5 w-3.5 text-[var(--success)]"
                                    aria-hidden="true"
                                  />
                                )}
                              </Button>
                              <Button
                                type="button"
                                variant="ghost"
                                size="sm"
                                aria-label={`Delete ${c.name}`}
                                title="Delete Company"
                                onClick={() => setDeleteTarget(c)}
                              >
                                <Trash2
                                  className="h-3.5 w-3.5 text-[#f87171]"
                                  aria-hidden="true"
                                />
                              </Button>
                            </div>
                          </TableCell>
                        </TableRow>
                      ))}
                    </TableBody>
                  </Table>
                  <Pagination
                    page={safeCompaniesPage}
                    pageSize={DEFAULT_PAGE_SIZE}
                    totalItems={companies.length}
                    onPageChange={setCompaniesPage}
                    itemLabel="companies"
                  />
                </div>
              )}
            </div>
          </section>
        </div>

        {/* Global Infrastructure Health & Audit Trail */}
        <div className="grid items-stretch gap-6 lg:grid-cols-2">
          <section className="flex h-full min-w-0 flex-col rounded-[10px] border border-[var(--border-subtle)] bg-[var(--bg-surface)] p-5">
            <SectionHeader
              title="Global Infrastructure & LLM Circuit Breakers"
              description="System Owner operational view (worker heartbeat, Redis, DB, and LLM circuits)."
            />
            {health ? (
              <div className="mt-4 space-y-4">
                <div className="grid grid-cols-2 gap-2.5 text-[12px]">
                  <div className="rounded-[6px] border border-[var(--border-subtle)] p-2.5">
                    <div className="text-[var(--text-muted)]">
                      Database / Redis
                    </div>
                    <div className="mt-1 font-medium">
                      {health.database} / {health.redis}
                    </div>
                  </div>
                  <div className="rounded-[6px] border border-[var(--border-subtle)] p-2.5">
                    <div className="text-[var(--text-muted)]">
                      Worker Heartbeat
                    </div>
                    <div className="mt-1 font-medium">
                      {health.worker}
                      {health.worker_heartbeat_age_s !== null
                        ? ` (${health.worker_heartbeat_age_s}s ago)`
                        : ""}
                    </div>
                  </div>
                </div>
                <div className="space-y-1.5">
                  {Object.entries(health.llm_providers).length === 0 ? (
                    <p className="text-[12px] text-[var(--text-muted)]">
                      No LLM provider invocations recorded yet.
                    </p>
                  ) : (
                    Object.entries(health.llm_providers).map(
                      ([name, entry]) => (
                        <div
                          key={name}
                          className="flex items-center justify-between rounded-[6px] border border-[var(--border-subtle)] px-3 py-2 text-[12px]"
                        >
                          <span className="font-mono">{name}</span>
                          <div className="flex items-center gap-3">
                            <span className="text-[var(--text-muted)]">
                              {formatLatency(entry.avg_latency_ms)}
                            </span>
                            <StatusBadge
                              status={toStatus(entry.circuit_state)}
                              label={entry.circuit_state}
                            />
                          </div>
                        </div>
                      ),
                    )
                  )}
                </div>
              </div>
            ) : (
              <LoadingSkeleton rows={3} />
            )}
          </section>

          <section className="flex h-full min-w-0 flex-col rounded-[10px] border border-[var(--border-subtle)] bg-[var(--bg-surface)] p-5">
            <SectionHeader
              title="Platform Audit History"
              description="Immutable governance events across provisioning, suspension, and admin replacement."
            />
            <div className="mt-4 overflow-hidden rounded-[8px] border border-[var(--border-subtle)]">
              <Table className="table-fixed">
                <TableHeader>
                  <TableRow className="hover:bg-transparent">
                    <TableHead>Action</TableHead>
                    <TableHead className="w-[120px]">Tenant</TableHead>
                    <TableHead className="w-[180px] text-right">
                      Timestamp
                    </TableHead>
                  </TableRow>
                </TableHeader>
                <TableBody>
                  {pagedAuditLogs.map((log) => (
                    <TableRow key={log.id}>
                      <TableCell className="min-w-0 font-mono text-[12px]">
                        <div className="truncate" title={log.action}>
                          {log.action}
                        </div>
                      </TableCell>
                      <TableCell className="font-mono text-[11px] text-[var(--text-muted)]">
                        {log.target_tenant_id
                          ? log.target_tenant_id.slice(0, 8) + "…"
                          : "platform"}
                      </TableCell>
                      <TableCell className="text-right text-[11px] text-[var(--text-secondary)]">
                        {new Date(log.created_at * 1000).toLocaleString()}
                      </TableCell>
                    </TableRow>
                  ))}
                </TableBody>
              </Table>
              <Pagination
                page={safeAuditPage}
                pageSize={DEFAULT_PAGE_SIZE}
                totalItems={auditLogs.length}
                onPageChange={setAuditPage}
                itemLabel="events"
              />
            </div>
          </section>
        </div>
      </main>

      <ConfirmDialog
        open={!!statusTarget}
        onOpenChange={(open) => !open && setStatusTarget(null)}
        title={
          statusTarget?.status === "active"
            ? "Suspend Company Workspace"
            : "Reactivate Company Workspace"
        }
        description={
          statusTarget?.status === "active"
            ? `Suspending "${statusTarget.name}" immediately revokes all active user sessions, blocks logins/invites, and pauses background ingestion jobs.`
            : `Reactivate "${statusTarget?.name}" and allow authorized users and queued jobs to resume?`
        }
        confirmLabel={
          statusTarget?.status === "active"
            ? "Suspend Company"
            : "Activate Company"
        }
        destructive={statusTarget?.status === "active"}
        busy={updatingStatus}
        onConfirm={handleToggleCompanyStatus}
      />

      <ConfirmDialog
        open={!!deleteTarget}
        onOpenChange={(open) => !open && setDeleteTarget(null)}
        title="Delete Company Workspace"
        description={
          deleteTarget
            ? `Permanently delete "${deleteTarget.name}" and all associated accounts, documents, passages, ingestion jobs, and usage logs? Platform audit history will be preserved. This cannot be undone.`
            : ""
        }
        confirmLabel="Delete Company"
        destructive
        busy={deletingCompany}
        onConfirm={handleDeleteCompany}
      />

      <Dialog
        open={!!replaceTarget}
        onOpenChange={(open) => !open && setReplaceTarget(null)}
      >
        <DialogContent>
          <DialogHeader>
            <DialogTitle>
              Replace Company Admin ({replaceTarget?.name})
            </DialogTitle>
            <DialogDescription>
              The outgoing Company Admin is demoted to member, disabled, and all
              their active sessions are revoked.
            </DialogDescription>
          </DialogHeader>
          <form onSubmit={handleReplaceAdmin} className="space-y-4">
            <div className="flex gap-2">
              <Button
                type="button"
                size="sm"
                variant={replaceMode === "new" ? "default" : "outline"}
                onClick={() => setReplaceMode("new")}
              >
                Create New Admin
              </Button>
              <Button
                type="button"
                size="sm"
                variant={replaceMode === "promote" ? "default" : "outline"}
                onClick={() => setReplaceMode("promote")}
              >
                Promote Existing User
              </Button>
            </div>

            {replaceMode === "new" ? (
              <div className="space-y-1.5">
                <Label htmlFor="replace-new-username">
                  New Company Admin Username
                </Label>
                <Input
                  id="replace-new-username"
                  placeholder="new.admin"
                  value={replaceNewUsername}
                  onChange={(e) => setReplaceNewUsername(e.target.value)}
                />
              </div>
            ) : (
              <div className="space-y-1.5">
                <Label htmlFor="replace-promote-user">
                  Select Existing Company User
                </Label>
                <select
                  id="replace-promote-user"
                  value={replacePromoteUserId}
                  onChange={(e) => setReplacePromoteUserId(e.target.value)}
                  className="flex h-9 w-full rounded-[7px] border border-[var(--border-subtle)] bg-[var(--bg-surface-subtle)] px-3 text-[13px] text-[var(--text-primary)]"
                >
                  <option value="">Choose user…</option>
                  {candidates.map((u) => (
                    <option key={u.id} value={u.id}>
                      {u.username} ({u.role}, {u.status})
                    </option>
                  ))}
                </select>
              </div>
            )}

            <div className="flex justify-end gap-2">
              <Button
                type="button"
                variant="outline"
                onClick={() => setReplaceTarget(null)}
              >
                Cancel
              </Button>
              <Button type="submit" disabled={replacing}>
                {replacing ? "Replacing…" : "Replace & Issue Activation"}
              </Button>
            </div>
          </form>
        </DialogContent>
      </Dialog>
    </div>
  );
}
