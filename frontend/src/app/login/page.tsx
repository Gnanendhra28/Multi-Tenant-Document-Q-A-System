"use client";

import React, { Suspense, useEffect, useState } from "react";
import Link from "next/link";
import { useRouter, useSearchParams } from "next/navigation";
import { useForm } from "react-hook-form";
import { zodResolver } from "@hookform/resolvers/zod";
import { z } from "zod";
import {
  Database,
  Eye,
  EyeOff,
  KeyRound,
  Layers3,
  LockKeyhole,
  Shield,
  ShieldCheck,
  UserPlus,
} from "lucide-react";
import { apiClient, ApiClientError } from "@/lib/api-client";
import { useAuth } from "@/lib/auth-context";
import { Alert } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";

const accountSchema = z.object({
  tenant: z.string().trim().min(1, "Tenant name is required").max(200),
  username: z.string().trim().min(1, "Username is required").max(120),
  password: z.string().min(1, "Password is required").max(256),
});

const tokenSchema = z.object({
  token: z.string().trim().min(16, "Valid tenant bearer key required"),
});

const inviteSchema = z.object({
  invite_token: z
    .string()
    .trim()
    .min(16, "Valid invite token is required")
    .max(256),
  username: z.string().trim().min(1, "Username is required").max(120),
  password: z
    .string()
    .min(12, "Password must be at least 12 characters")
    .max(256),
});

type AccountForm = z.infer<typeof accountSchema>;
type TokenForm = z.infer<typeof tokenSchema>;
type InviteForm = z.infer<typeof inviteSchema>;

function SecretToggleButton({
  shown,
  onToggle,
  label,
}: {
  shown: boolean;
  onToggle: () => void;
  label: string;
}) {
  return (
    <button
      type="button"
      onClick={onToggle}
      aria-label={shown ? `Hide ${label}` : `Show ${label}`}
      aria-pressed={shown}
      className="absolute inset-y-0 right-0 flex items-center px-2.5 text-[var(--text-muted)] hover:text-[var(--text-primary)] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--accent)]"
    >
      {shown ? (
        <EyeOff className="h-4 w-4" aria-hidden="true" />
      ) : (
        <Eye className="h-4 w-4" aria-hidden="true" />
      )}
    </button>
  );
}

function LoginFormInner() {
  const { user, setUser } = useAuth();
  const router = useRouter();
  const params = useSearchParams();
  const expired = params.get("expired") === "1";
  const inviteParam = params.get("invite") || "";
  const [activeTab, setActiveTab] = useState<string>(
    inviteParam ? "invite" : "account",
  );
  const [error, setError] = useState<string | null>(null);
  const [showAccountPassword, setShowAccountPassword] = useState(false);
  const [showInviteToken, setShowInviteToken] = useState(false);
  const [showInvitePassword, setShowInvitePassword] = useState(false);
  const [showTenantKey, setShowTenantKey] = useState(false);
  const [recoveryEnabled, setRecoveryEnabled] = useState(false);
  const [showRecoveryForm, setShowRecoveryForm] = useState(false);

  useEffect(() => {
    if (user) {
      router.replace("/dashboard");
    }
  }, [router, user]);

  useEffect(() => {
    apiClient
      .getAuthCapabilities()
      .then((cap) =>
        setRecoveryEnabled(Boolean(cap.tenant_key_recovery_enabled)),
      )
      .catch(() => setRecoveryEnabled(false));
  }, []);

  const accountForm = useForm<AccountForm>({
    resolver: zodResolver(accountSchema),
    defaultValues: { tenant: "", username: "", password: "" },
  });

  const tokenForm = useForm<TokenForm>({
    resolver: zodResolver(tokenSchema),
    defaultValues: { token: "" },
  });

  const inviteForm = useForm<InviteForm>({
    resolver: zodResolver(inviteSchema),
    defaultValues: { invite_token: inviteParam, username: "", password: "" },
  });

  useEffect(() => {
    if (inviteParam) {
      setActiveTab("invite");
      inviteForm.setValue("invite_token", inviteParam);
    }
  }, [inviteForm, inviteParam]);

  const onAccountSubmit = async (values: AccountForm) => {
    setError(null);
    try {
      const res = await apiClient.loginAccount(values);
      setUser(res.user);
      router.replace("/dashboard");
    } catch (err) {
      setError(err instanceof ApiClientError ? err.detail : "Sign-in failed");
    }
  };

  const onTokenSubmit = async (values: TokenForm) => {
    setError(null);
    try {
      const res = await apiClient.loginToken(values.token);
      setUser(res.user);
      router.replace("/dashboard");
    } catch (err) {
      setError(
        err instanceof ApiClientError
          ? err.detail
          : "Recovery key validation failed",
      );
    }
  };

  const onInviteSubmit = async (values: InviteForm) => {
    setError(null);
    try {
      const res = await apiClient.acceptInvite(values);
      setUser(res.user);
      router.replace("/dashboard");
    } catch (err) {
      setError(
        err instanceof ApiClientError ? err.detail : "Invite activation failed",
      );
    }
  };

  return (
    <div className="flex min-h-screen items-center justify-center bg-[var(--bg-app)] px-4 py-8 text-[var(--text-primary)]">
      <div className="grid w-full max-w-4xl overflow-hidden rounded-[10px] border border-[var(--border-subtle)] bg-[var(--bg-surface)] md:grid-cols-12">
        {/* Left Architecture Summary Column */}
        <div className="flex flex-col justify-between border-b border-[var(--border-subtle)] bg-[var(--bg-sidebar)] p-7 md:col-span-5 md:border-b-0 md:border-r md:p-8">
          <div className="space-y-6">
            <div className="flex items-center gap-2.5">
              <div className="flex h-8 w-8 items-center justify-center rounded-[7px] border border-[var(--accent-border)] bg-[var(--accent-soft)] text-[var(--accent)]">
                <Layers3 className="h-4 w-4" aria-hidden="true" />
              </div>
              <div>
                <div className="text-[14px] font-semibold tracking-[-0.01em] text-[var(--text-primary)]">
                  Document Intelligence
                </div>
                <div className="text-[11px] text-[var(--text-muted)]">
                  Multi-Tenant Q&amp;A Platform
                </div>
              </div>
            </div>

            <div className="space-y-2">
              <h1 className="text-[22px] font-semibold leading-snug tracking-[-0.02em] text-[var(--text-primary)]">
                Grounded enterprise search &amp; verification.
              </h1>
              <p className="text-[13px] leading-relaxed text-[var(--text-secondary)]">
                Tenant-isolated ingestion, hybrid vector and BM25 retrieval,
                verifiable page citations, and audited LLM governance.
              </p>
            </div>

            <div className="space-y-3 border-t border-[var(--border-subtle)] pt-5 text-[12px]">
              <div className="flex items-start gap-2.5">
                <Database
                  className="mt-0.5 h-3.5 w-3.5 shrink-0 text-[var(--accent)]"
                  aria-hidden="true"
                />
                <div>
                  <div className="font-medium text-[var(--text-primary)]">
                    Database Tenant Isolation
                  </div>
                  <div className="text-[var(--text-muted)]">
                    Transaction-local PostgreSQL RLS and RBAC
                  </div>
                </div>
              </div>
              <div className="flex items-start gap-2.5">
                <ShieldCheck
                  className="mt-0.5 h-3.5 w-3.5 shrink-0 text-[var(--accent)]"
                  aria-hidden="true"
                />
                <div>
                  <div className="font-medium text-[var(--text-primary)]">
                    Invite-Gated Onboarding
                  </div>
                  <div className="text-[var(--text-muted)]">
                    Single-use member invites and company admin activation
                  </div>
                </div>
              </div>
            </div>
          </div>

          <div className="mt-8 space-y-2 border-t border-[var(--border-subtle)] pt-4 text-[11px] text-[var(--text-muted)]">
            <div>
              Session transport uses HttpOnly cookies with zero browser token
              storage.
            </div>
            <div className="flex flex-wrap items-center gap-3 pt-1">
              <Link
                href="/activate"
                className="text-[var(--accent)] hover:underline"
              >
                Activate Company Admin
              </Link>
              <span>·</span>
              <Link
                href="/reset-password"
                className="text-[var(--accent)] hover:underline"
              >
                Reset Password
              </Link>
              <span>·</span>
              <Link
                href="/platform/login"
                className="inline-flex items-center gap-1 text-[var(--text-secondary)] hover:text-[var(--text-primary)]"
              >
                <Shield className="h-3 w-3" aria-hidden="true" />
                Platform Console
              </Link>
            </div>
          </div>
        </div>

        {/* Right Authentication & Invite Column */}
        <div className="p-7 md:col-span-7 md:p-8">
          <div className="mb-5 space-y-1">
            <h2 className="text-[18px] font-semibold tracking-[-0.015em] text-[var(--text-primary)]">
              Access your workspace
            </h2>
            <p className="text-[13px] text-[var(--text-secondary)]">
              Sign in with company account credentials or redeem a workspace
              invite.
            </p>
          </div>

          <div className="space-y-4">
            {expired && (
              <Alert variant="warning">
                Your session expired or was revoked. Please sign in again.
              </Alert>
            )}
            {error && <Alert variant="danger">{error}</Alert>}

            <Tabs
              value={activeTab}
              onValueChange={(nextTab) => {
                setActiveTab(nextTab);
                setError(null);
              }}
            >
              <TabsList className="w-full">
                <TabsTrigger value="account" className="flex-1 gap-1.5">
                  <LockKeyhole className="h-3.5 w-3.5" aria-hidden="true" />
                  Account
                </TabsTrigger>
                <TabsTrigger value="invite" className="flex-1 gap-1.5">
                  <UserPlus className="h-3.5 w-3.5" aria-hidden="true" />
                  Accept Invite
                </TabsTrigger>
              </TabsList>

              <TabsContent value="account">
                <form
                  onSubmit={accountForm.handleSubmit(onAccountSubmit)}
                  className="space-y-4"
                  noValidate
                >
                  <div className="space-y-1.5">
                    <Label htmlFor="tenant">Tenant Name</Label>
                    <Input
                      id="tenant"
                      placeholder="AcmeDemo"
                      autoComplete="organization"
                      aria-invalid={!!accountForm.formState.errors.tenant}
                      aria-describedby={
                        accountForm.formState.errors.tenant
                          ? "tenant-error"
                          : undefined
                      }
                      {...accountForm.register("tenant")}
                    />
                    {accountForm.formState.errors.tenant && (
                      <p
                        id="tenant-error"
                        className="text-[12px] text-[#f87171]"
                      >
                        {accountForm.formState.errors.tenant.message}
                      </p>
                    )}
                  </div>
                  <div className="space-y-1.5">
                    <Label htmlFor="username">Username</Label>
                    <Input
                      id="username"
                      placeholder="alice"
                      autoComplete="username"
                      aria-invalid={!!accountForm.formState.errors.username}
                      aria-describedby={
                        accountForm.formState.errors.username
                          ? "username-error"
                          : undefined
                      }
                      {...accountForm.register("username")}
                    />
                    {accountForm.formState.errors.username && (
                      <p
                        id="username-error"
                        className="text-[12px] text-[#f87171]"
                      >
                        {accountForm.formState.errors.username.message}
                      </p>
                    )}
                  </div>
                  <div className="space-y-1.5">
                    <Label htmlFor="password">Password</Label>
                    <div className="relative">
                      <Input
                        id="password"
                        type={showAccountPassword ? "text" : "password"}
                        autoComplete="current-password"
                        className="pr-9"
                        aria-invalid={!!accountForm.formState.errors.password}
                        aria-describedby={
                          accountForm.formState.errors.password
                            ? "password-error"
                            : undefined
                        }
                        {...accountForm.register("password")}
                      />
                      <SecretToggleButton
                        shown={showAccountPassword}
                        onToggle={() => setShowAccountPassword((v) => !v)}
                        label="password"
                      />
                    </div>
                    {accountForm.formState.errors.password && (
                      <p
                        id="password-error"
                        className="text-[12px] text-[#f87171]"
                      >
                        {accountForm.formState.errors.password.message}
                      </p>
                    )}
                  </div>
                  <Button
                    type="submit"
                    className="w-full"
                    disabled={accountForm.formState.isSubmitting}
                  >
                    {accountForm.formState.isSubmitting
                      ? "Signing in…"
                      : "Sign in"}
                  </Button>
                </form>
              </TabsContent>

              <TabsContent value="invite">
                <form
                  onSubmit={inviteForm.handleSubmit(onInviteSubmit)}
                  className="space-y-4"
                  noValidate
                >
                  <div className="space-y-1.5">
                    <Label htmlFor="invite-token">Invite Token</Label>
                    <div className="relative">
                      <Input
                        id="invite-token"
                        type={showInviteToken ? "text" : "password"}
                        autoComplete="off"
                        className="pr-9"
                        placeholder="Paste single-use workspace invite token"
                        aria-invalid={
                          !!inviteForm.formState.errors.invite_token
                        }
                        aria-describedby={
                          inviteForm.formState.errors.invite_token
                            ? "invite-token-error"
                            : undefined
                        }
                        {...inviteForm.register("invite_token")}
                      />
                      <SecretToggleButton
                        shown={showInviteToken}
                        onToggle={() => setShowInviteToken((v) => !v)}
                        label="invite token"
                      />
                    </div>
                    {inviteForm.formState.errors.invite_token && (
                      <p
                        id="invite-token-error"
                        className="text-[12px] text-[#f87171]"
                      >
                        {inviteForm.formState.errors.invite_token.message}
                      </p>
                    )}
                  </div>
                  <div className="space-y-1.5">
                    <Label htmlFor="invite-username">Choose Username</Label>
                    <Input
                      id="invite-username"
                      placeholder="jane.doe"
                      autoComplete="username"
                      aria-invalid={!!inviteForm.formState.errors.username}
                      aria-describedby={
                        inviteForm.formState.errors.username
                          ? "invite-username-error"
                          : undefined
                      }
                      {...inviteForm.register("username")}
                    />
                    {inviteForm.formState.errors.username && (
                      <p
                        id="invite-username-error"
                        className="text-[12px] text-[#f87171]"
                      >
                        {inviteForm.formState.errors.username.message}
                      </p>
                    )}
                  </div>
                  <div className="space-y-1.5">
                    <Label htmlFor="invite-password">
                      Create Password (min 12 chars)
                    </Label>
                    <div className="relative">
                      <Input
                        id="invite-password"
                        type={showInvitePassword ? "text" : "password"}
                        autoComplete="new-password"
                        className="pr-9"
                        aria-invalid={!!inviteForm.formState.errors.password}
                        aria-describedby={
                          inviteForm.formState.errors.password
                            ? "invite-password-error"
                            : undefined
                        }
                        {...inviteForm.register("password")}
                      />
                      <SecretToggleButton
                        shown={showInvitePassword}
                        onToggle={() => setShowInvitePassword((v) => !v)}
                        label="invite password"
                      />
                    </div>
                    {inviteForm.formState.errors.password && (
                      <p
                        id="invite-password-error"
                        className="text-[12px] text-[#f87171]"
                      >
                        {inviteForm.formState.errors.password.message}
                      </p>
                    )}
                  </div>
                  <Button
                    type="submit"
                    className="w-full"
                    disabled={inviteForm.formState.isSubmitting}
                  >
                    {inviteForm.formState.isSubmitting
                      ? "Creating account…"
                      : "Activate Account & Sign in"}
                  </Button>
                </form>
              </TabsContent>
            </Tabs>

            {recoveryEnabled && (
              <div className="border-t border-[var(--border-subtle)] pt-3">
                <button
                  type="button"
                  onClick={() => setShowRecoveryForm((v) => !v)}
                  className="inline-flex items-center gap-1.5 text-[12px] text-[var(--text-muted)] hover:text-[var(--text-primary)]"
                >
                  <KeyRound className="h-3.5 w-3.5" aria-hidden="true" />
                  {showRecoveryForm
                    ? "Hide Emergency Recovery"
                    : "Break-Glass Tenant Root Key Recovery"}
                </button>
                {showRecoveryForm && (
                  <form
                    onSubmit={tokenForm.handleSubmit(onTokenSubmit)}
                    className="mt-3 space-y-3"
                    noValidate
                  >
                    <div className="space-y-1.5">
                      <Label htmlFor="token">Tenant Recovery Root Key</Label>
                      <div className="relative">
                        <Input
                          id="token"
                          type={showTenantKey ? "text" : "password"}
                          autoComplete="off"
                          className="pr-9"
                          placeholder="Paste break-glass tenant key"
                          {...tokenForm.register("token")}
                        />
                        <SecretToggleButton
                          shown={showTenantKey}
                          onToggle={() => setShowTenantKey((v) => !v)}
                          label="tenant key"
                        />
                      </div>
                      {tokenForm.formState.errors.token && (
                        <p className="text-[12px] text-[#f87171]">
                          {tokenForm.formState.errors.token.message}
                        </p>
                      )}
                    </div>
                    <Button
                      type="submit"
                      variant="outline"
                      className="w-full"
                      disabled={tokenForm.formState.isSubmitting}
                    >
                      {tokenForm.formState.isSubmitting
                        ? "Verifying…"
                        : "Exchange Recovery Key"}
                    </Button>
                  </form>
                )}
              </div>
            )}
          </div>
        </div>
      </div>
    </div>
  );
}

export default function LoginPage() {
  return (
    <Suspense fallback={null}>
      <LoginFormInner />
    </Suspense>
  );
}
