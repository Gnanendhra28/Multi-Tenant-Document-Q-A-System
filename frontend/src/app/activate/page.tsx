"use client";

import React, { Suspense, useEffect, useState } from "react";
import Link from "next/link";
import { useRouter, useSearchParams } from "next/navigation";
import { useForm } from "react-hook-form";
import { zodResolver } from "@hookform/resolvers/zod";
import { z } from "zod";
import { Layers3, ShieldCheck } from "lucide-react";
import { apiClient, ApiClientError } from "@/lib/api-client";
import { useAuth } from "@/lib/auth-context";
import { Alert } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";

const activateSchema = z
  .object({
    activation_token: z
      .string()
      .trim()
      .min(16, "Valid activation token is required")
      .max(256),
    password: z
      .string()
      .min(12, "Password must be at least 12 characters")
      .max(256),
    confirm_password: z.string().min(12, "Confirm your password").max(256),
  })
  .refine((v) => v.password === v.confirm_password, {
    message: "Passwords do not match",
    path: ["confirm_password"],
  });

type ActivateForm = z.infer<typeof activateSchema>;

function ActivateAdminInner() {
  const { setUser } = useAuth();
  const router = useRouter();
  const params = useSearchParams();
  const tokenParam = params.get("token") || "";
  const [error, setError] = useState<string | null>(null);

  const form = useForm<ActivateForm>({
    resolver: zodResolver(activateSchema),
    defaultValues: {
      activation_token: tokenParam,
      password: "",
      confirm_password: "",
    },
  });

  useEffect(() => {
    if (tokenParam) {
      form.setValue("activation_token", tokenParam);
    }
  }, [form, tokenParam]);

  const onSubmit = async (values: ActivateForm) => {
    setError(null);
    try {
      const res = await apiClient.activateCompanyAdmin({
        activation_token: values.activation_token,
        password: values.password,
      });
      setUser(res.user);
      router.replace("/dashboard");
    } catch (err) {
      setError(
        err instanceof ApiClientError
          ? err.detail
          : "Company Admin activation failed",
      );
    }
  };

  return (
    <div className="flex min-h-screen items-center justify-center bg-[var(--bg-app)] px-4 py-8 text-[var(--text-primary)]">
      <div className="w-full max-w-md rounded-[10px] border border-[var(--border-subtle)] bg-[var(--bg-surface)] p-7">
        <div className="mb-6 flex items-center gap-2.5">
          <div className="flex h-8 w-8 items-center justify-center rounded-[7px] border border-[var(--accent-border)] bg-[var(--accent-soft)] text-[var(--accent)]">
            <Layers3 className="h-4 w-4" aria-hidden="true" />
          </div>
          <div>
            <div className="text-[14px] font-semibold text-[var(--text-primary)]">
              Company Admin Activation
            </div>
            <div className="text-[11px] text-[var(--text-muted)]">
              Single-use expiring company admin onboarding
            </div>
          </div>
        </div>

        <div className="mb-5 flex items-start gap-2.5 rounded-[8px] border border-[var(--border-subtle)] bg-[var(--bg-surface-subtle)] p-3 text-[12px] text-[var(--text-secondary)]">
          <ShieldCheck
            className="mt-0.5 h-4 w-4 shrink-0 text-[var(--accent)]"
            aria-hidden="true"
          />
          <span>
            Set your permanent password below to activate your company workspace
            and become its designated Company Admin.
          </span>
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
            <Label htmlFor="activation_token">Activation Token</Label>
            <Input
              id="activation_token"
              type="password"
              autoComplete="off"
              placeholder="Paste single-use activation token"
              {...form.register("activation_token")}
            />
            {form.formState.errors.activation_token && (
              <p className="text-[12px] text-[#f87171]">
                {form.formState.errors.activation_token.message}
              </p>
            )}
          </div>

          <div className="space-y-1.5">
            <Label htmlFor="password">Create Password (min 12 chars)</Label>
            <Input
              id="password"
              type="password"
              autoComplete="new-password"
              {...form.register("password")}
            />
            {form.formState.errors.password && (
              <p className="text-[12px] text-[#f87171]">
                {form.formState.errors.password.message}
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
              ? "Activating…"
              : "Activate Company Admin"}
          </Button>
        </form>

        <div className="mt-5 border-t border-[var(--border-subtle)] pt-4 text-center text-[12px] text-[var(--text-muted)]">
          Already activated?{" "}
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

export default function ActivatePage() {
  return (
    <Suspense fallback={null}>
      <ActivateAdminInner />
    </Suspense>
  );
}
