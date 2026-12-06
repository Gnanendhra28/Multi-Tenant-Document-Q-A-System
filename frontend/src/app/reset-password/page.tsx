"use client";

import React, { Suspense, useEffect, useState } from "react";
import Link from "next/link";
import { useRouter, useSearchParams } from "next/navigation";
import { useForm } from "react-hook-form";
import { zodResolver } from "@hookform/resolvers/zod";
import { z } from "zod";
import { KeyRound } from "lucide-react";
import { apiClient, ApiClientError } from "@/lib/api-client";
import { useAuth } from "@/lib/auth-context";
import { Alert } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";

const resetSchema = z
  .object({
    reset_token: z
      .string()
      .trim()
      .min(16, "Valid reset token is required")
      .max(256),
    new_password: z
      .string()
      .min(12, "Password must be at least 12 characters")
      .max(256),
    confirm_password: z.string().min(12, "Confirm your new password").max(256),
  })
  .refine((v) => v.new_password === v.confirm_password, {
    message: "Passwords do not match",
    path: ["confirm_password"],
  });

type ResetForm = z.infer<typeof resetSchema>;

function ResetPasswordInner() {
  const { setUser } = useAuth();
  const router = useRouter();
  const params = useSearchParams();
  const tokenParam = params.get("token") || "";
  const [error, setError] = useState<string | null>(null);

  const form = useForm<ResetForm>({
    resolver: zodResolver(resetSchema),
    defaultValues: {
      reset_token: tokenParam,
      new_password: "",
      confirm_password: "",
    },
  });

  useEffect(() => {
    if (tokenParam) {
      form.setValue("reset_token", tokenParam);
    }
  }, [form, tokenParam]);

  const onSubmit = async (values: ResetForm) => {
    setError(null);
    try {
      const res = await apiClient.submitPasswordReset({
        reset_token: values.reset_token,
        new_password: values.new_password,
      });
      setUser(res.user);
      router.replace("/dashboard");
    } catch (err) {
      setError(
        err instanceof ApiClientError ? err.detail : "Password reset failed",
      );
    }
  };

  return (
    <div className="flex min-h-screen items-center justify-center bg-[var(--bg-app)] px-4 py-8 text-[var(--text-primary)]">
      <div className="w-full max-w-md rounded-[10px] border border-[var(--border-subtle)] bg-[var(--bg-surface)] p-7">
        <div className="mb-6 flex items-center gap-2.5">
          <div className="flex h-8 w-8 items-center justify-center rounded-[7px] border border-[var(--accent-border)] bg-[var(--accent-soft)] text-[var(--accent)]">
            <KeyRound className="h-4 w-4" aria-hidden="true" />
          </div>
          <div>
            <div className="text-[14px] font-semibold text-[var(--text-primary)]">
              Reset Workspace Password
            </div>
            <div className="text-[11px] text-[var(--text-muted)]">
              Single-use expiring password reset token
            </div>
          </div>
        </div>

        {error && (
          <Alert variant="danger" className="mb-4">
            {error}
          </Alert>
        )}

        <form
          onSubmit={form.handleSubmit(onSubmit)}
          className="space-y-4"
          noValidate
        >
          <div className="space-y-1.5">
            <Label htmlFor="reset_token">Reset Token</Label>
            <Input
              id="reset_token"
              type="password"
              autoComplete="off"
              placeholder="Paste single-use password reset token"
              {...form.register("reset_token")}
            />
            {form.formState.errors.reset_token && (
              <p className="text-[12px] text-[#f87171]">
                {form.formState.errors.reset_token.message}
              </p>
            )}
          </div>

          <div className="space-y-1.5">
            <Label htmlFor="new_password">New Password (min 12 chars)</Label>
            <Input
              id="new_password"
              type="password"
              autoComplete="new-password"
              {...form.register("new_password")}
            />
            {form.formState.errors.new_password && (
              <p className="text-[12px] text-[#f87171]">
                {form.formState.errors.new_password.message}
              </p>
            )}
          </div>

          <div className="space-y-1.5">
            <Label htmlFor="confirm_password">Confirm Password</Label>
            <Input
              id="confirm_password"
              type="password"
              autoComplete="new-password"
              {...form.register("confirm_password")}
            />
            {form.formState.errors.confirm_password && (
              <p className="text-[12px] text-[#f87171]">
                {form.formState.errors.confirm_password.message}
              </p>
            )}
          </div>

          <Button
            type="submit"
            className="w-full"
            disabled={form.formState.isSubmitting}
          >
            {form.formState.isSubmitting
              ? "Updating Password…"
              : "Reset Password & Sign in"}
          </Button>
        </form>

        <div className="mt-5 border-t border-[var(--border-subtle)] pt-4 text-center text-[12px] text-[var(--text-muted)]">
          <Link
            href="/login"
            className="font-medium text-[var(--accent)] hover:underline"
          >
            Return to Sign in
          </Link>
        </div>
      </div>
    </div>
  );
}

export default function ResetPasswordPage() {
  return (
    <Suspense fallback={null}>
      <ResetPasswordInner />
    </Suspense>
  );
}
