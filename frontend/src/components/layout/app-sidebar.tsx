"use client";

import React from "react";
import Link from "next/link";
import { usePathname } from "next/navigation";
import {
  Activity,
  BarChart3,
  Building2,
  FileText,
  Layers3,
  LayoutDashboard,
  LogOut,
  MessageSquareText,
  Users,
  X,
} from "lucide-react";
import type { SessionUser } from "@/lib/types";
import { cn } from "@/lib/utils";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { UserAvatar } from "@/components/ui/user-avatar";

export interface NavItem {
  href: string;
  label: string;
  group: "WORKSPACE" | "ADMINISTRATION";
  icon: React.ComponentType<{ className?: string }>;
  adminOnly?: boolean;
}

export const NAV_ITEMS: NavItem[] = [
  {
    href: "/dashboard",
    label: "Overview",
    group: "WORKSPACE",
    icon: LayoutDashboard,
  },
  {
    href: "/documents",
    label: "Documents",
    group: "WORKSPACE",
    icon: FileText,
  },
  { href: "/ask", label: "Ask", group: "WORKSPACE", icon: MessageSquareText },
  {
    href: "/users",
    label: "Users",
    group: "ADMINISTRATION",
    icon: Users,
    adminOnly: true,
  },
  {
    href: "/usage",
    label: "Usage",
    group: "ADMINISTRATION",
    icon: BarChart3,
    adminOnly: true,
  },
  {
    href: "/health",
    label: "System Health",
    group: "ADMINISTRATION",
    icon: Activity,
    adminOnly: true,
  },
];

interface AppSidebarProps {
  user: SessionUser | null;
  onLogout: () => void;
  onNavigate?: () => void;
  showCloseButton?: boolean;
  onClose?: () => void;
}

export function AppSidebar({
  user,
  onLogout,
  onNavigate,
  showCloseButton = false,
  onClose,
}: AppSidebarProps) {
  const pathname = usePathname();
  const visibleItems = NAV_ITEMS.filter(
    (item) => !item.adminOnly || user?.role === "company_admin",
  );
  const workspaceItems = visibleItems.filter(
    (item) => item.group === "WORKSPACE",
  );
  const adminItems = visibleItems.filter(
    (item) => item.group === "ADMINISTRATION",
  );

  return (
    <div className="flex h-full flex-col justify-between bg-[var(--bg-sidebar)] px-3 py-4 text-[var(--text-primary)]">
      <div className="space-y-5">
        {/* Brand & Tenant Selector */}
        <div className="space-y-3 px-1">
          <div className="flex items-center justify-between gap-2">
            <Link
              href="/dashboard"
              onClick={onNavigate}
              className="flex items-center gap-2.5 rounded-[7px] py-0.5 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--accent)]"
            >
              <div className="flex h-7 w-7 shrink-0 items-center justify-center rounded-[7px] border border-[var(--accent-border)] bg-[var(--accent-soft)] text-[var(--accent)]">
                <Layers3 className="h-4 w-4" aria-hidden="true" />
              </div>
              <div className="min-w-0">
                <div className="truncate text-[13px] font-semibold tracking-[-0.01em] text-[var(--text-primary)]">
                  Document Intelligence
                </div>
                <div className="truncate text-[11px] text-[var(--text-muted)]">
                  Enterprise RAG Console
                </div>
              </div>
            </Link>
            {showCloseButton && onClose && (
              <button
                type="button"
                onClick={onClose}
                aria-label="Close navigation menu"
                className="rounded-[6px] p-1.5 text-[var(--text-secondary)] hover:bg-[var(--bg-surface-subtle)] hover:text-[var(--text-primary)]"
              >
                <X className="h-4 w-4" />
              </button>
            )}
          </div>

          {user && (
            <div
              aria-label="Active workspace"
              className="flex items-center justify-between gap-2 rounded-[8px] border border-[var(--border-subtle)] bg-[var(--bg-surface)] px-2.5 py-2"
            >
              <div className="flex min-w-0 items-center gap-2">
                <Building2
                  className="h-3.5 w-3.5 shrink-0 text-[var(--accent)]"
                  aria-hidden="true"
                />
                <span className="truncate text-[12px] font-medium text-[var(--text-primary)]">
                  {user.tenant_name || "Tenant"}
                </span>
              </div>
              <span className="shrink-0 rounded-[4px] border border-[var(--border-subtle)] bg-[var(--bg-surface-subtle)] px-1.5 py-0.5 font-mono text-[10px] text-[var(--text-muted)]">
                RLS
              </span>
            </div>
          )}
        </div>

        {/* Navigation Groups */}
        <nav aria-label="Primary navigation" className="space-y-5">
          <div>
            <div className="mb-1.5 px-2.5 text-[10px] font-semibold uppercase tracking-[0.08em] text-[var(--text-muted)]">
              WORKSPACE
            </div>
            <div className="space-y-0.5">
              {workspaceItems.map((item) => {
                const Icon = item.icon;
                const active = pathname === item.href;
                return (
                  <Link
                    key={item.href}
                    href={item.href}
                    onClick={onNavigate}
                    aria-current={active ? "page" : undefined}
                    className={cn(
                      "flex items-center gap-2.5 rounded-[7px] px-2.5 py-1.5 text-[13px] font-medium transition-colors duration-150",
                      active
                        ? "bg-[var(--bg-surface-elevated)] text-[var(--text-primary)] border border-[var(--border-strong)]"
                        : "border border-transparent text-[var(--text-secondary)] hover:bg-[var(--bg-surface-subtle)] hover:text-[var(--text-primary)]",
                    )}
                  >
                    <Icon
                      aria-hidden="true"
                      className={cn(
                        "h-4 w-4 shrink-0",
                        active
                          ? "text-[var(--accent)]"
                          : "text-[var(--text-muted)]",
                      )}
                    />
                    <span className="truncate">{item.label}</span>
                  </Link>
                );
              })}
            </div>
          </div>

          {adminItems.length > 0 && (
            <div>
              <div className="mb-1.5 px-2.5 text-[10px] font-semibold uppercase tracking-[0.08em] text-[var(--text-muted)]">
                ADMINISTRATION
              </div>
              <div className="space-y-0.5">
                {adminItems.map((item) => {
                  const Icon = item.icon;
                  const active = pathname === item.href;
                  return (
                    <Link
                      key={item.href}
                      href={item.href}
                      onClick={onNavigate}
                      aria-current={active ? "page" : undefined}
                      className={cn(
                        "flex items-center gap-2.5 rounded-[7px] px-2.5 py-1.5 text-[13px] font-medium transition-colors duration-150",
                        active
                          ? "bg-[var(--bg-surface-elevated)] text-[var(--text-primary)] border border-[var(--border-strong)]"
                          : "border border-transparent text-[var(--text-secondary)] hover:bg-[var(--bg-surface-subtle)] hover:text-[var(--text-primary)]",
                      )}
                    >
                      <Icon
                        aria-hidden="true"
                        className={cn(
                          "h-4 w-4 shrink-0",
                          active
                            ? "text-[var(--accent)]"
                            : "text-[var(--text-muted)]",
                        )}
                      />
                      <span className="truncate">{item.label}</span>
                    </Link>
                  );
                })}
              </div>
            </div>
          )}
        </nav>
      </div>

      {/* Authenticated User Footer */}
      {user && (
        <div className="space-y-2.5 border-t border-[var(--border-subtle)] pt-3.5 px-1">
          <div className="flex items-center gap-2.5 rounded-[8px] border border-[var(--border-subtle)] bg-[var(--bg-surface)] px-2.5 py-2">
            <UserAvatar username={user.username} />
            <div className="min-w-0 flex-1">
              <div className="truncate text-[12px] font-medium text-[var(--text-primary)]">
                {user.username}
              </div>
              <div className="mt-0.5 flex items-center gap-1.5">
                <Badge
                  variant={
                    user.role === "company_admin" ? "default" : "secondary"
                  }
                >
                  {user.role}
                </Badge>
              </div>
            </div>
          </div>
          <Button
            type="button"
            variant="ghost"
            size="sm"
            onClick={onLogout}
            aria-label="Sign out"
            className="w-full justify-start text-[var(--text-secondary)] hover:text-[var(--text-primary)]"
          >
            <LogOut className="h-3.5 w-3.5" aria-hidden="true" />
            <span>Sign out</span>
          </Button>
        </div>
      )}
    </div>
  );
}
