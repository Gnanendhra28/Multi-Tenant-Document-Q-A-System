"use client";

import React, { useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useForm } from "react-hook-form";
import { zodResolver } from "@hookform/resolvers/zod";
import { z } from "zod";
import {
  Check,
  Copy,
  KeyRound,
  Link2,
  RotateCw,
  ShieldOff,
  Trash2,
  UserCheck,
  UserPlus,
  Users,
} from "lucide-react";
import { apiClient, ApiClientError } from "@/lib/api-client";
import { useAuth } from "@/lib/auth-context";
import type {
  InviteCreateResponse,
  InviteItem,
  InviteRole,
  ManageableUserRole,
  UserPasswordResetResponse,
  UserRole,
} from "@/lib/types";
import { AppShell } from "@/components/layout/app-shell";
import { ProtectedRoute } from "@/components/layout/protected-route";
import { Alert } from "@/components/ui/alert";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { ConfirmDialog } from "@/components/ui/confirm-dialog";
import { EmptyState } from "@/components/ui/empty-state";
import { ErrorState } from "@/components/ui/error-state";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { LoadingSkeleton } from "@/components/ui/loading-skeleton";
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
import { UserAvatar } from "@/components/ui/user-avatar";

const createUserSchema = z.object({
  username: z.string().min(1, "Username is required").max(120),
  password: z
    .string()
    .min(12, "Password must be at least 12 characters")
    .max(256),
  role: z.enum(["member", "reader"]),
});

type CreateUserForm = z.infer<typeof createUserSchema>;

function roleBadgeVariant(role: UserRole): "default" | "info" | "secondary" {
  if (role === "company_admin") return "default";
  if (role === "member") return "info";
  return "secondary";
}

function inviteState(inv: InviteItem): {
  status: "success" | "warning" | "neutral";
  label: string;
} {
  if (inv.used_at) return { status: "neutral", label: "Used" };
  if (inv.expires * 1000 <= Date.now())
    return { status: "warning", label: "Expired" };
  return { status: "success", label: "Active" };
}

export default function UsersPage() {
  const { user } = useAuth();
  const queryClient = useQueryClient();
  const [actionError, setActionError] = useState<string | null>(null);
  const [actionSuccess, setActionSuccess] = useState<string | null>(null);
  const [revokeTarget, setRevokeTarget] = useState<{
    kind: "user" | "invite";
    id: string;
    label: string;
  } | null>(null);
  const [revoking, setRevoking] = useState(false);

  const [inviteRole, setInviteRole] = useState<InviteRole>("member");
  const [inviteHours, setInviteHours] = useState<number>(72);
  const [creatingInvite, setCreatingInvite] = useState(false);
  const [generatedInvite, setGeneratedInvite] =
    useState<InviteCreateResponse | null>(null);
  const [generatedReset, setGeneratedReset] = useState<{
    username: string;
    data: UserPasswordResetResponse;
  } | null>(null);
  const [copiedField, setCopiedField] = useState<
    "link" | "token" | "tenant_key" | "reset_link" | "reset_token" | null
  >(null);
  const [rotatingKey, setRotatingKey] = useState(false);
  const [rotatedKey, setRotatedKey] = useState<string | null>(null);
  const [usersPage, setUsersPage] = useState(1);
  const [invitesPage, setInvitesPage] = useState(1);

  const isCompanyAdmin = user?.role === "company_admin";

  const usersQuery = useQuery({
    queryKey: ["users"],
    queryFn: ({ signal }) => apiClient.listUsers(signal),
    enabled: isCompanyAdmin,
  });

  const invitesQuery = useQuery({
    queryKey: ["invites"],
    queryFn: ({ signal }) => apiClient.listInvites(signal),
    enabled: isCompanyAdmin,
  });

  const capabilitiesQuery = useQuery({
    queryKey: ["auth-capabilities"],
    queryFn: ({ signal }) => apiClient.getAuthCapabilities(signal),
    enabled: isCompanyAdmin,
  });

  const form = useForm<CreateUserForm>({
    resolver: zodResolver(createUserSchema),
    defaultValues: { username: "", password: "", role: "member" },
  });

  const onSubmit = async (values: CreateUserForm) => {
    setActionError(null);
    setActionSuccess(null);
    try {
      await apiClient.createUser(values);
      setActionSuccess(
        `Provisioned user "${values.username}" with role "${values.role}".`,
      );
      form.reset({ username: "", password: "", role: "member" });
      queryClient.invalidateQueries({ queryKey: ["users"] });
    } catch (err) {
      setActionError(
        err instanceof ApiClientError ? err.detail : "Failed to create user",
      );
    }
  };

  const handleRoleChange = async (userId: string, role: ManageableUserRole) => {
    setActionError(null);
    setActionSuccess(null);
    try {
      await apiClient.updateUserRole(userId, role);
      setActionSuccess(`Updated role to "${role}".`);
      queryClient.invalidateQueries({ queryKey: ["users"] });
    } catch (err) {
      setActionError(
        err instanceof ApiClientError ? err.detail : "Failed to update role",
      );
    }
  };

  const handleToggleUserStatus = async (
    userId: string,
    currentStatus: "active" | "disabled",
    username: string,
  ) => {
    const nextStatus = currentStatus === "active" ? "disabled" : "active";
    setActionError(null);
    setActionSuccess(null);
    try {
      await apiClient.updateUserStatus(userId, nextStatus);
      setActionSuccess(
        nextStatus === "disabled"
          ? `Disabled account "${username}" and revoked its active sessions.`
          : `Re-enabled account "${username}".`,
      );
      queryClient.invalidateQueries({ queryKey: ["users"] });
    } catch (err) {
      setActionError(
        err instanceof ApiClientError
          ? err.detail
          : "Failed to update account status",
      );
    }
  };

  const handleResetPassword = async (userId: string, username: string) => {
    setActionError(null);
    setActionSuccess(null);
    try {
      const res = await apiClient.resetUserPassword(userId);
      setGeneratedReset({ username, data: res });
      setActionSuccess(
        `Issued single-use password reset token for "${username}" and revoked active sessions.`,
      );
      queryClient.invalidateQueries({ queryKey: ["users"] });
    } catch (err) {
      setActionError(
        err instanceof ApiClientError
          ? err.detail
          : "Failed to initiate password reset",
      );
    }
  };

  const handleRotateTenantKey = async () => {
    setActionError(null);
    setActionSuccess(null);
    setRotatingKey(true);
    try {
      const res = await apiClient.rotateTenantKey();
      setRotatedKey(res.tenant_key);
      setActionSuccess(
        "Rotated tenant recovery root key and invalidated previous sessions.",
      );
    } catch (err) {
      setActionError(
        err instanceof ApiClientError
          ? err.detail
          : "Tenant key rotation failed",
      );
    } finally {
      setRotatingKey(false);
    }
  };

  const handleGenerateInvite = async () => {
    setActionError(null);
    setActionSuccess(null);
    setCreatingInvite(true);
    try {
      const created = await apiClient.createInvite({
        role: inviteRole,
        expires_in_hours: inviteHours,
      });
      setGeneratedInvite(created);
      setActionSuccess(`Generated single-use "${created.role}" invite token.`);
      queryClient.invalidateQueries({ queryKey: ["invites"] });
    } catch (err) {
      setActionError(
        err instanceof ApiClientError
          ? err.detail
          : "Failed to generate invite",
      );
    } finally {
      setCreatingInvite(false);
    }
  };

  const handleConfirmRevoke = async () => {
    if (!revokeTarget) return;
    setActionError(null);
    setActionSuccess(null);
    setRevoking(true);
    try {
      if (revokeTarget.kind === "user") {
        await apiClient.revokeUser(revokeTarget.id);
        setActionSuccess(`Revoked user "${revokeTarget.label}".`);
        queryClient.invalidateQueries({ queryKey: ["users"] });
      } else {
        await apiClient.revokeInvite(revokeTarget.id);
        setActionSuccess("Revoked workspace invite.");
        queryClient.invalidateQueries({ queryKey: ["invites"] });
      }
      setRevokeTarget(null);
    } catch (err) {
      setActionError(
        err instanceof ApiClientError ? err.detail : "Revocation failed",
      );
    } finally {
      setRevoking(false);
    }
  };

  const copyValue = async (
    kind: "link" | "token" | "tenant_key" | "reset_link" | "reset_token",
    text: string,
  ) => {
    await navigator.clipboard?.writeText(text);
    setCopiedField(kind);
    setTimeout(() => setCopiedField(null), 1500);
  };

  const accounts = usersQuery.data ?? [];
  const invites = invitesQuery.data ?? [];
  const usersTotalPages = Math.max(
    1,
    Math.ceil(accounts.length / DEFAULT_PAGE_SIZE),
  );
  const safeUsersPage = Math.min(usersPage, usersTotalPages);
  const pagedAccounts = accounts.slice(
    (safeUsersPage - 1) * DEFAULT_PAGE_SIZE,
    safeUsersPage * DEFAULT_PAGE_SIZE,
  );
  const invitesTotalPages = Math.max(
    1,
    Math.ceil(invites.length / DEFAULT_PAGE_SIZE),
  );
  const safeInvitesPage = Math.min(invitesPage, invitesTotalPages);
  const pagedInvites = invites.slice(
    (safeInvitesPage - 1) * DEFAULT_PAGE_SIZE,
    safeInvitesPage * DEFAULT_PAGE_SIZE,
  );
  const recoveryEnabled = Boolean(
    capabilitiesQuery.data?.tenant_key_recovery_enabled,
  );
  const inviteUrl =
    generatedInvite && typeof window !== "undefined"
      ? `${window.location.origin}/login?invite=${encodeURIComponent(generatedInvite.invite_token)}`
      : generatedInvite
        ? `/login?invite=${generatedInvite.invite_token}`
        : "";
  const resetUrl =
    generatedReset && typeof window !== "undefined"
      ? `${window.location.origin}/reset-password?token=${encodeURIComponent(generatedReset.data.reset_token)}`
      : generatedReset
        ? `/reset-password?token=${generatedReset.data.reset_token}`
        : "";

  return (
    <ProtectedRoute allowedRoles={["company_admin"]}>
      <AppShell>
        <div className="space-y-6">
          <PageHeader
            eyebrow="Administration"
            title="Users & Access"
            description="Provision Member and Reader accounts, issue onboarding invites, and manage user status or password resets within your company."
          />

          {actionError && <Alert variant="danger">{actionError}</Alert>}
          {actionSuccess && <Alert variant="success">{actionSuccess}</Alert>}
          {usersQuery.error && (
            <ErrorState
              message="Unable to load tenant accounts."
              onRetry={() => usersQuery.refetch()}
            />
          )}

          {generatedReset && (
            <div className="space-y-2.5 rounded-[8px] border border-[var(--accent-border)] bg-[var(--accent-soft)] p-4">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <span className="text-[12px] font-semibold text-[var(--text-primary)]">
                  Password Reset Token for {generatedReset.username}
                </span>
                <span className="text-[11px] text-[var(--text-secondary)]">
                  Shown once — share cleanly to complete reset on
                  /reset-password
                </span>
              </div>
              <div className="flex flex-col gap-2 sm:flex-row sm:items-center">
                <code className="flex-1 truncate rounded-[6px] border border-[var(--border-subtle)] bg-[var(--bg-app)] px-3 py-1.5 text-[12px]">
                  {resetUrl}
                </code>
                <div className="flex gap-2 shrink-0">
                  <Button
                    type="button"
                    variant="outline"
                    size="sm"
                    onClick={() => copyValue("reset_link", resetUrl)}
                  >
                    {copiedField === "reset_link" ? (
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
                      copyValue("reset_token", generatedReset.data.reset_token)
                    }
                  >
                    {copiedField === "reset_token" ? (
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

          <div className="grid items-stretch gap-6 lg:grid-cols-12">
            {/* Direct Provisioning Form (Member & Reader only) */}
            <section className="flex h-full min-w-0 flex-col rounded-[10px] border border-[var(--border-subtle)] bg-[var(--bg-surface)] p-5 lg:col-span-4">
              <SectionHeader
                title="Add Company User"
                description="Argon2id passwords require 12–256 characters. Company Admin designation is platform-managed."
                actions={
                  <UserPlus
                    className="h-4 w-4 text-[var(--accent)]"
                    aria-hidden="true"
                  />
                }
              />

              <form
                onSubmit={form.handleSubmit(onSubmit)}
                className="mt-5 space-y-4"
                noValidate
              >
                <div className="space-y-1.5">
                  <Label htmlFor="new-username">Username</Label>
                  <Input
                    id="new-username"
                    placeholder="jane.doe"
                    aria-invalid={!!form.formState.errors.username}
                    aria-describedby={
                      form.formState.errors.username
                        ? "new-username-err"
                        : undefined
                    }
                    {...form.register("username")}
                  />
                  {form.formState.errors.username && (
                    <p
                      id="new-username-err"
                      className="text-[12px] text-[#f87171]"
                    >
                      {form.formState.errors.username.message}
                    </p>
                  )}
                </div>

                <div className="space-y-1.5">
                  <Label htmlFor="new-password">Password</Label>
                  <Input
                    id="new-password"
                    type="password"
                    aria-invalid={!!form.formState.errors.password}
                    aria-describedby={
                      form.formState.errors.password
                        ? "new-password-err"
                        : undefined
                    }
                    {...form.register("password")}
                  />
                  {form.formState.errors.password && (
                    <p
                      id="new-password-err"
                      className="text-[12px] text-[#f87171]"
                    >
                      {form.formState.errors.password.message}
                    </p>
                  )}
                </div>

                <div className="space-y-1.5">
                  <Label htmlFor="new-role">Role</Label>
                  <select
                    id="new-role"
                    {...form.register("role")}
                    className="flex h-9 w-full rounded-[7px] border border-[var(--border-subtle)] bg-[var(--bg-surface-subtle)] px-3 text-[13px] text-[var(--text-primary)] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--accent)]"
                  >
                    <option value="member">member (upload, search, ask)</option>
                    <option value="reader">
                      reader (search &amp; ask only)
                    </option>
                  </select>
                </div>

                <Button
                  type="submit"
                  className="w-full"
                  disabled={form.formState.isSubmitting}
                >
                  {form.formState.isSubmitting ? "Creating…" : "Create User"}
                </Button>
              </form>
            </section>

            {/* Tenant Accounts Table */}
            <section className="flex h-full min-w-0 flex-col rounded-[10px] border border-[var(--border-subtle)] bg-[var(--bg-surface)] lg:col-span-8">
              <div className="border-b border-[var(--border-subtle)] px-5 py-4">
                <SectionHeader
                  title={`Company Accounts (${accounts.length})`}
                  description="Member/Reader roles and revocations apply immediately server-side."
                  actions={
                    <Users
                      className="h-4 w-4 text-[var(--text-muted)]"
                      aria-hidden="true"
                    />
                  }
                />
              </div>

              <div className="p-5">
                {usersQuery.isLoading ? (
                  <LoadingSkeleton rows={4} />
                ) : accounts.length === 0 ? (
                  <EmptyState
                    icon={<Users className="h-4 w-4" />}
                    title="No company accounts provisioned"
                    description="Create a user directly or generate an invite link below."
                  />
                ) : (
                  <div className="overflow-hidden rounded-[8px] border border-[var(--border-subtle)]">
                    <Table className="table-fixed">
                      <TableHeader>
                        <TableRow className="hover:bg-transparent">
                          <TableHead className="w-[32%]">User</TableHead>
                          <TableHead className="w-[30%]">Role</TableHead>
                          <TableHead className="w-[104px]">Status</TableHead>
                          <TableHead className="w-[128px] text-right">
                            Actions
                          </TableHead>
                        </TableRow>
                      </TableHeader>
                      <TableBody>
                        {pagedAccounts.map((acct) => {
                          const isSelf = acct.id === user?.user_id;
                          const isDesignatedAdmin =
                            acct.role === "company_admin";
                          return (
                            <TableRow key={acct.id}>
                              <TableCell className="min-w-0">
                                <div className="flex min-w-0 items-center gap-2.5">
                                  <UserAvatar username={acct.username} />
                                  <div className="min-w-0 flex-1">
                                    <div className="flex items-center gap-1.5 font-medium text-[var(--text-primary)]">
                                      <span
                                        className="truncate"
                                        title={acct.username}
                                      >
                                        {acct.username}
                                      </span>
                                      {isSelf && (
                                        <Badge variant="outline">you</Badge>
                                      )}
                                    </div>
                                    <div className="truncate font-mono text-[11px] text-[var(--text-muted)]">
                                      {acct.id.slice(0, 10)}
                                    </div>
                                  </div>
                                </div>
                              </TableCell>
                              <TableCell>
                                <div className="flex items-center gap-2">
                                  <Badge variant={roleBadgeVariant(acct.role)}>
                                    {acct.role}
                                  </Badge>
                                  {!isDesignatedAdmin && (
                                    <select
                                      aria-label={`Role for ${acct.username}`}
                                      value={acct.role}
                                      onChange={(e) =>
                                        handleRoleChange(
                                          acct.id,
                                          e.target.value as ManageableUserRole,
                                        )
                                      }
                                      className="h-7 rounded-[6px] border border-[var(--border-subtle)] bg-[var(--bg-surface-subtle)] px-2 text-[12px] text-[var(--text-primary)] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--accent)]"
                                    >
                                      <option value="member">member</option>
                                      <option value="reader">reader</option>
                                    </select>
                                  )}
                                </div>
                              </TableCell>
                              <TableCell>
                                <StatusBadge
                                  status={
                                    acct.status === "disabled"
                                      ? "warning"
                                      : acct.status === "pending"
                                        ? "neutral"
                                        : "success"
                                  }
                                  label={
                                    acct.status === "disabled"
                                      ? "Disabled"
                                      : acct.status === "pending"
                                        ? "Pending"
                                        : "Active"
                                  }
                                />
                              </TableCell>
                              <TableCell className="text-right">
                                {isDesignatedAdmin ? (
                                  <span className="text-[11px] text-[var(--text-muted)]">
                                    Platform Managed
                                  </span>
                                ) : (
                                  <div className="inline-flex items-center gap-1">
                                    <Button
                                      type="button"
                                      variant="ghost"
                                      size="sm"
                                      disabled={acct.status !== "active"}
                                      onClick={() =>
                                        handleResetPassword(
                                          acct.id,
                                          acct.username,
                                        )
                                      }
                                      aria-label={`Reset password for ${acct.username}`}
                                      title="Reset Password"
                                    >
                                      <KeyRound
                                        className="h-3.5 w-3.5 text-[var(--accent)]"
                                        aria-hidden="true"
                                      />
                                    </Button>
                                    <Button
                                      type="button"
                                      variant="ghost"
                                      size="sm"
                                      disabled={isSelf}
                                      onClick={() =>
                                        handleToggleUserStatus(
                                          acct.id,
                                          acct.status === "disabled"
                                            ? "disabled"
                                            : "active",
                                          acct.username,
                                        )
                                      }
                                      aria-label={
                                        acct.status === "disabled"
                                          ? `Enable ${acct.username}`
                                          : `Disable ${acct.username}`
                                      }
                                    >
                                      {acct.status === "disabled" ? (
                                        <UserCheck
                                          className="h-3.5 w-3.5 text-[var(--success)]"
                                          aria-hidden="true"
                                        />
                                      ) : (
                                        <ShieldOff
                                          className="h-3.5 w-3.5 text-[var(--warning)]"
                                          aria-hidden="true"
                                        />
                                      )}
                                    </Button>
                                    <Button
                                      type="button"
                                      variant="ghost"
                                      size="sm"
                                      disabled={isSelf}
                                      onClick={() =>
                                        setRevokeTarget({
                                          kind: "user",
                                          id: acct.id,
                                          label: acct.username,
                                        })
                                      }
                                      aria-label={`Revoke ${acct.username}`}
                                    >
                                      <Trash2
                                        className="h-3.5 w-3.5 text-[#f87171]"
                                        aria-hidden="true"
                                      />
                                    </Button>
                                  </div>
                                )}
                              </TableCell>
                            </TableRow>
                          );
                        })}
                      </TableBody>
                    </Table>
                    <Pagination
                      page={safeUsersPage}
                      pageSize={DEFAULT_PAGE_SIZE}
                      totalItems={accounts.length}
                      onPageChange={setUsersPage}
                      itemLabel="accounts"
                    />
                  </div>
                )}
              </div>
            </section>
          </div>

          {/* Workspace Invites */}
          <section className="rounded-[10px] border border-[var(--border-subtle)] bg-[var(--bg-surface)]">
            <div className="flex flex-col justify-between gap-4 border-b border-[var(--border-subtle)] px-5 py-4 sm:flex-row sm:items-center">
              <SectionHeader
                title={`Workspace Invites (${invites.length})`}
                description="Issue expiring single-use invite links so new members can register their own credentials."
              />
              <div className="flex flex-wrap items-center gap-2">
                <select
                  aria-label="Invite role"
                  value={inviteRole}
                  onChange={(e) => setInviteRole(e.target.value as InviteRole)}
                  className="h-8 rounded-[6px] border border-[var(--border-subtle)] bg-[var(--bg-surface-subtle)] px-2.5 text-[12px] text-[var(--text-primary)] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--accent)]"
                >
                  <option value="member">member role</option>
                  <option value="reader">reader role</option>
                </select>
                <select
                  aria-label="Invite expiration"
                  value={inviteHours}
                  onChange={(e) => setInviteHours(Number(e.target.value))}
                  className="h-8 rounded-[6px] border border-[var(--border-subtle)] bg-[var(--bg-surface-subtle)] px-2.5 text-[12px] text-[var(--text-primary)] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--accent)]"
                >
                  <option value={24}>24 hours</option>
                  <option value={72}>72 hours</option>
                  <option value={168}>7 days</option>
                </select>
                <Button
                  type="button"
                  size="sm"
                  onClick={handleGenerateInvite}
                  disabled={creatingInvite}
                >
                  <Link2 className="h-3.5 w-3.5" aria-hidden="true" />
                  {creatingInvite ? "Generating…" : "Generate Invite Link"}
                </Button>
              </div>
            </div>

            <div className="space-y-4 p-5">
              {generatedInvite && (
                <div className="space-y-2.5 rounded-[8px] border border-[var(--accent-border)] bg-[var(--accent-soft)] p-4">
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <span className="text-[12px] font-semibold text-[var(--text-primary)]">
                      Single-use invite generated (role: {generatedInvite.role})
                    </span>
                    <span className="text-[11px] text-[var(--text-secondary)]">
                      Shown once — open the link directly or paste the token
                      under{" "}
                      <span className="font-medium text-[var(--text-primary)]">
                        Accept Invite
                      </span>{" "}
                      on /login.
                    </span>
                  </div>
                  <div className="flex flex-col gap-2 sm:flex-row sm:items-center">
                    <code className="flex-1 truncate rounded-[6px] border border-[var(--border-subtle)] bg-[var(--bg-app)] px-3 py-1.5 text-[12px] text-[var(--text-primary)]">
                      {inviteUrl}
                    </code>
                    <div className="flex items-center gap-2 shrink-0">
                      <Button
                        type="button"
                        variant="outline"
                        size="sm"
                        onClick={() => copyValue("link", inviteUrl)}
                      >
                        {copiedField === "link" ? (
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
                          copyValue("token", generatedInvite.invite_token)
                        }
                      >
                        {copiedField === "token" ? (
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

              {invitesQuery.isLoading ? (
                <LoadingSkeleton rows={3} />
              ) : invites.length === 0 ? (
                <EmptyState
                  icon={<Link2 className="h-4 w-4" />}
                  title="No invites issued yet"
                  description="Generate an invite link above to onboard new workspace users securely."
                />
              ) : (
                <div className="overflow-hidden rounded-[8px] border border-[var(--border-subtle)]">
                  <Table className="table-fixed">
                    <TableHeader>
                      <TableRow className="hover:bg-transparent">
                        <TableHead className="w-[24%]">Invite ID</TableHead>
                        <TableHead className="w-[140px]">
                          Assigned Role
                        </TableHead>
                        <TableHead className="w-[120px]">Status</TableHead>
                        <TableHead>Expires</TableHead>
                        <TableHead className="w-[80px] text-right">
                          Action
                        </TableHead>
                      </TableRow>
                    </TableHeader>
                    <TableBody>
                      {pagedInvites.map((inv) => {
                        const st = inviteState(inv);
                        return (
                          <TableRow key={inv.id}>
                            <TableCell className="font-mono text-[12px] text-[var(--text-secondary)]">
                              {inv.id.slice(0, 12)}…
                            </TableCell>
                            <TableCell>
                              <Badge variant={roleBadgeVariant(inv.role)}>
                                {inv.role}
                              </Badge>
                            </TableCell>
                            <TableCell>
                              <StatusBadge
                                status={st.status}
                                label={st.label}
                              />
                            </TableCell>
                            <TableCell className="text-[12px] text-[var(--text-secondary)]">
                              {new Date(inv.expires * 1000).toLocaleString()}
                            </TableCell>
                            <TableCell className="text-right">
                              <Button
                                type="button"
                                variant="ghost"
                                size="sm"
                                onClick={() =>
                                  setRevokeTarget({
                                    kind: "invite",
                                    id: inv.id,
                                    label: `${inv.role} invite ${inv.id.slice(0, 8)}`,
                                  })
                                }
                                aria-label={`Revoke invite ${inv.id}`}
                              >
                                <Trash2
                                  className="h-3.5 w-3.5 text-[#f87171]"
                                  aria-hidden="true"
                                />
                              </Button>
                            </TableCell>
                          </TableRow>
                        );
                      })}
                    </TableBody>
                  </Table>
                  <Pagination
                    page={safeInvitesPage}
                    pageSize={DEFAULT_PAGE_SIZE}
                    totalItems={invites.length}
                    onPageChange={setInvitesPage}
                    itemLabel="invites"
                  />
                </div>
              )}
            </div>
          </section>

          {/* Recovery Root Key Rotation (rendered only when recovery mode is enabled) */}
          {recoveryEnabled && (
            <section className="rounded-[10px] border border-[var(--border-subtle)] bg-[var(--bg-surface)] p-5">
              <div className="flex flex-col justify-between gap-4 sm:flex-row sm:items-center">
                <SectionHeader
                  title="Tenant Recovery Root Key"
                  description="Rotate the break-glass tenant recovery key. Rotating invalidates the prior key and exchanged recovery sessions immediately."
                  actions={
                    <KeyRound
                      className="h-4 w-4 text-[var(--accent)]"
                      aria-hidden="true"
                    />
                  }
                />
                <Button
                  type="button"
                  variant="outline"
                  size="sm"
                  onClick={handleRotateTenantKey}
                  disabled={rotatingKey}
                >
                  <RotateCw className="h-3.5 w-3.5" aria-hidden="true" />
                  {rotatingKey ? "Rotating…" : "Rotate Tenant Key"}
                </Button>
              </div>
              {rotatedKey && (
                <div className="mt-4 flex flex-col gap-2 rounded-[8px] border border-[var(--accent-border)] bg-[var(--accent-soft)] p-3.5 sm:flex-row sm:items-center">
                  <code className="flex-1 truncate rounded-[6px] border border-[var(--border-subtle)] bg-[var(--bg-app)] px-3 py-1.5 font-mono text-[12px] text-[var(--text-primary)]">
                    {rotatedKey}
                  </code>
                  <Button
                    type="button"
                    variant="secondary"
                    size="sm"
                    onClick={() => copyValue("tenant_key", rotatedKey)}
                  >
                    {copiedField === "tenant_key" ? (
                      <Check className="h-3.5 w-3.5" />
                    ) : (
                      <Copy className="h-3.5 w-3.5" />
                    )}
                    Copy New Key
                  </Button>
                </div>
              )}
            </section>
          )}
        </div>

        <ConfirmDialog
          open={!!revokeTarget}
          onOpenChange={(open) => !open && setRevokeTarget(null)}
          title={
            revokeTarget?.kind === "invite"
              ? "Revoke Workspace Invite"
              : "Revoke Tenant Account"
          }
          description={
            revokeTarget?.kind === "invite" ? (
              <>
                Revoke{" "}
                <span className="font-semibold text-[var(--text-primary)]">
                  {revokeTarget.label}
                </span>
                ? Any unredeemed link using this token will stop working
                immediately.
              </>
            ) : (
              <>
                Are you sure you want to permanently revoke access for{" "}
                <span className="font-semibold text-[var(--text-primary)]">
                  {revokeTarget?.label}
                </span>
                ? Existing sessions will no longer authenticate.
              </>
            )
          }
          confirmLabel={
            revokeTarget?.kind === "invite" ? "Revoke Invite" : "Revoke User"
          }
          destructive
          busy={revoking}
          onConfirm={handleConfirmRevoke}
        />
      </AppShell>
    </ProtectedRoute>
  );
}
