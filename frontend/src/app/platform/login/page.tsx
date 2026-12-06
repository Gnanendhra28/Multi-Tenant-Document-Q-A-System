"use client";

import React, { useEffect, useState } from "react";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { useForm } from "react-hook-form";
import { zodResolver } from "@hookform/resolvers/zod";
import { z } from "zod";
import { Shield, LockKeyhole } from "lucide-react";
import { apiClient, ApiClientError } from "@/lib/api-client";
import { Alert } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";

const platformLoginSchema = z.object({
  username: z.string().trim().min(1, "Username is required").max(120),
  password: z.string().min(1, "Password is required").max(256),
});

type PlatformLoginForm = z.infer<typeof platformLoginSchema>;

export default function PlatformLoginPage() {
  const router = useRouter();
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    apiClient
      .platformMe()
      .then((res) => {
        if (res.owner) {
          router.replace("/platform");
        }
      })
      .catch(() => null);
  }, [router]);

  const form = useForm<PlatformLoginForm>({
    resolver: zodResolver(platformLoginSchema),
    defaultValues: { username: "", password: "" },
  });

  const onSubmit = async (values: PlatformLoginForm) => {
    setError(null);
    try {
      await apiClient.platformLogin(values);
      router.replace("/platform");
    } catch (err) {
      setError(
        err instanceof ApiClientError ? err.detail : "Platform sign-in failed",
      );
    }
  };

  return (
    <div className="flex min-h-screen items-center justify-center bg-[var(--bg-app)] px-4 py-8 text-[var(--text-primary)]">
      <div className="w-full max-w-md rounded-[10px] border border-[var(--border-subtle)] bg-[var(--bg-surface)] p-7">
        <div className="mb-6 flex items-center gap-2.5">
          <div className="flex h-8 w-8 items-center justify-center rounded-[7px] border border-[var(--accent-border)] bg-[var(--accent-soft)] text-[var(--accent)]">
            <Shield className="h-4 w-4" aria-hidden="true" />
          </div>
          <div>
            <div className="text-[14px] font-semibold text-[var(--text-primary)]">
              Platform Control Plane
            </div>
            <div className="text-[11px] text-[var(--text-muted)]">
              System Owner governance authentication
            </div>
          </div>
        </div>

        <div className="mb-5 rounded-[8px] border border-[var(--border-subtle)] bg-[var(--bg-surface-subtle)] p-3 text-[12px] text-[var(--text-secondary)]">
          Sign in with the central{" "}
          <span className="font-medium text-[var(--text-primary)]">
            system_owner
          </span>{" "}
          identity provisioned via CLI. Tenant workspace documents remain
          isolated from platform credentials.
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
            <Label htmlFor="platform_username">System Owner Username</Label>
            <Input
              id="platform_username"
              placeholder="root.owner"
              autoComplete="username"
              {...form.register("username")}
            />
            {form.formState.errors.username && (
              <p className="text-[12px] text-[#f87171]">
                {form.formState.errors.username.message}
              </p>
            )}
          </div>

          <div className="space-y-1.5">
            <Label htmlFor="platform_password">Password</Label>
            <Input
              id="platform_password"
              type="password"
              autoComplete="current-password"
              {...form.register("password")}
            />
            {form.formState.errors.password && (
              <p className="text-[12px] text-[#f87171]">
                {form.formState.errors.password.message}
              </p>
            )}
          </div>

          <Button
            type="submit"
            className="w-full"
            disabled={form.formState.isSubmitting}
          >
            <LockKeyhole className="h-3.5 w-3.5" aria-hidden="true" />
            {form.formState.isSubmitting
              ? "Signing in…"
              : "Sign in to Platform"}
          </Button>
        </form>

        <div className="mt-5 border-t border-[var(--border-subtle)] pt-4 text-center text-[12px] text-[var(--text-muted)]">
          Company workspace user?{" "}
          <Link
            href="/login"
            className="font-medium text-[var(--accent)] hover:underline"
          >
            Go to Tenant Sign in
          </Link>
        </div>
      </div>
    </div>
  );
}
