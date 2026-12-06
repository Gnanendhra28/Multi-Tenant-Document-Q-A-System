"use client";

import React from "react";
import { usePathname } from "next/navigation";
import { ChevronRight, Menu } from "lucide-react";
import { NAV_ITEMS } from "@/components/layout/app-sidebar";
import { Button } from "@/components/ui/button";
import type { SessionUser } from "@/lib/types";

interface AppHeaderProps {
  user: SessionUser | null;
  onOpenMobileMenu: () => void;
  actions?: React.ReactNode;
  statusIndicator?: React.ReactNode;
}

export function AppHeader({
  user,
  onOpenMobileMenu,
  actions,
  statusIndicator,
}: AppHeaderProps) {
  const pathname = usePathname();
  const activeItem = NAV_ITEMS.find((item) => item.href === pathname);
  const groupLabel =
    activeItem?.group === "ADMINISTRATION" ? "Administration" : "Workspace";
  const pageLabel = activeItem?.label || "Overview";

  return (
    <header className="sticky top-0 z-30 flex h-12 shrink-0 items-center justify-between gap-3 border-b border-[var(--border-subtle)] bg-[var(--bg-app)]/95 px-4 backdrop-blur-sm lg:px-8">
      <div className="flex min-w-0 items-center gap-2.5">
        <Button
          type="button"
          variant="ghost"
          size="icon"
          className="lg:hidden"
          onClick={onOpenMobileMenu}
          aria-label="Open navigation menu"
        >
          <Menu className="h-4 w-4" />
        </Button>
        <nav
          aria-label="Breadcrumb"
          className="flex items-center gap-1.5 text-[12px]"
        >
          <span className="hidden text-[var(--text-muted)] sm:inline">
            {groupLabel}
          </span>
          <ChevronRight
            className="hidden h-3.5 w-3.5 text-[var(--text-muted)] sm:inline"
            aria-hidden="true"
          />
          <span className="truncate font-medium text-[var(--text-primary)]">
            {pageLabel}
          </span>
        </nav>
      </div>

      <div className="flex items-center gap-3">
        {actions}
        {statusIndicator}
        {user && (
          <div className="hidden items-center gap-2 rounded-[6px] border border-[var(--border-subtle)] bg-[var(--bg-surface)] px-2.5 py-1 text-[11px] text-[var(--text-secondary)] sm:flex">
            <span className="font-medium text-[var(--text-primary)]">
              {user.tenant_name}
            </span>
            <span className="text-[var(--text-muted)]">/</span>
            <span>{user.username}</span>
          </div>
        )}
      </div>
    </header>
  );
}
