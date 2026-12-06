"use client";

import React, { useEffect, useState } from "react";
import { useRouter } from "next/navigation";
import { KeyRound, ShieldAlert } from "lucide-react";
import { apiClient, ApiClientError } from "@/lib/api-client";
import { useAuth } from "@/lib/auth-context";
import type { UserRole } from "@/lib/types";
import { Alert } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Skeleton } from "@/components/ui/skeleton";

export function ProtectedRoute({
  children,
  allowedRoles,
}: {
  children: React.ReactNode;
  allowedRoles?: UserRole[];
}) {
  const { user, loading, refreshSession, logout } = useAuth();
  const router = useRouter();
  const [currentPassword, setCurrentPassword] = useState("");
  const [newPassword, setNewPassword] = useState("");
  const [confirmPassword, setConfirmPassword] = useState("");
  const [pwError, setPwError] = useState<string | null>(null);
  const [savingPw, setSavingPw] = useState(false);

  useEffect(() => {
    if (!loading && !user) {
      router.replace("/login");
    }
  }, [loading, router, user]);

  if (loading || !user) {
    return (
      <div className="flex min-h-screen items-center justify-center bg-[var(--bg-app)] p-6">
        <div className="w-full max-w-sm space-y-3 rounded-[10px] border border-[var(--border-subtle)] bg-[var(--bg-surface)] p-5">
          <Skeleton className="h-5 w-36" />
          <Skeleton className="h-24 w-full" />
        </div>
      </div>
    );
  }

  if (user.must_change_password) {
    const handleForcePasswordChange = async (e: React.FormEvent) => {
      e.preventDefault();
      setPwError(null);
      if (newPassword.length < 12) {
        setPwError("New password must be at least 12 characters.");
        return;
      }
      if (newPassword !== confirmPassword) {
        setPwError("Passwords do not match.");
        return;
      }
      setSavingPw(true);
      try {
        await apiClient.changeOwnPassword({
          current_password: currentPassword,
          new_password: newPassword,
        });
        setCurrentPassword("");
        setNewPassword("");
        setConfirmPassword("");
        await refreshSession();
      } catch (err) {
        setPwError(
          err instanceof ApiClientError ? err.detail : "Password update failed",
        );
      } finally {
        setSavingPw(false);
      }
    };

    return (
      <div className="flex min-h-screen items-center justify-center bg-[var(--bg-app)] p-6 text-[var(--text-primary)]">
        <div className="w-full max-w-md rounded-[10px] border border-[var(--border-subtle)] bg-[var(--bg-surface)] p-6">
          <div className="flex items-center gap-2.5">
            <KeyRound
              className="h-5 w-5 text-[var(--accent)]"
              aria-hidden="true"
            />
            <h1 className="text-[16px] font-semibold">
              Password Update Required
            </h1>
          </div>
          <p className="mt-2 text-[13px] text-[var(--text-secondary)]">
            Your account requires a password update before accessing the
            workspace.
          </p>
          {pwError && (
            <Alert variant="danger" className="mt-4">
              {pwError}
            </Alert>
          )}
          <form
            onSubmit={handleForcePasswordChange}
            className="mt-4 space-y-3.5"
          >
            <div className="space-y-1.5">
              <Label htmlFor="force-cur-pw">Current Password</Label>
              <Input
                id="force-cur-pw"
                type="password"
                value={currentPassword}
                onChange={(e) => setCurrentPassword(e.target.value)}
              />
            </div>
            <div className="space-y-1.5">
              <Label htmlFor="force-new-pw">New Password (min 12 chars)</Label>
              <Input
                id="force-new-pw"
                type="password"
                value={newPassword}
                onChange={(e) => setNewPassword(e.target.value)}
              />
            </div>
            <div className="space-y-1.5">
              <Label htmlFor="force-conf-pw">Confirm New Password</Label>
              <Input
                id="force-conf-pw"
                type="password"
                value={confirmPassword}
                onChange={(e) => setConfirmPassword(e.target.value)}
              />
            </div>
            <div className="flex gap-2 pt-1">
              <Button type="button" variant="outline" onClick={() => logout()}>
                Sign out
              </Button>
              <Button type="submit" className="flex-1" disabled={savingPw}>
                {savingPw ? "Updating…" : "Update Password & Continue"}
              </Button>
            </div>
          </form>
        </div>
      </div>
    );
  }

  if (allowedRoles && !allowedRoles.includes(user.role)) {
    return (
      <div className="flex min-h-[70vh] items-center justify-center bg-[var(--bg-app)] p-6">
        <div className="w-full max-w-md rounded-[10px] border border-[var(--danger-border)] bg-[var(--bg-surface)] p-6">
          <div className="flex items-center gap-2.5 text-[var(--danger)]">
            <ShieldAlert className="h-5 w-5 shrink-0" aria-hidden="true" />
            <h1 className="text-[16px] font-semibold tracking-[-0.01em] text-[var(--text-primary)]">
              Access Restricted (403)
            </h1>
          </div>
          <p className="mt-3 text-[13px] leading-relaxed text-[var(--text-secondary)]">
            Your current role (
            <span className="font-semibold text-[var(--text-primary)]">
              {user.role}
            </span>
            ) does not permit access to this administrative route. Authorization
            is enforced server-side.
          </p>
          <div className="mt-5">
            <Button
              variant="outline"
              size="sm"
              onClick={() => router.push("/dashboard")}
            >
              Return to Overview
            </Button>
          </div>
        </div>
      </div>
    );
  }

  return <>{children}</>;
}
