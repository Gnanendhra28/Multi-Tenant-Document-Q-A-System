"use client";

import React, { useState } from "react";
import { useAuth } from "@/lib/auth-context";
import { AppHeader } from "@/components/layout/app-header";
import { AppSidebar } from "@/components/layout/app-sidebar";

export function AppShell({
  children,
  headerActions,
  statusIndicator,
}: {
  children: React.ReactNode;
  headerActions?: React.ReactNode;
  statusIndicator?: React.ReactNode;
}) {
  const { user, logout } = useAuth();
  const [mobileOpen, setMobileOpen] = useState(false);

  return (
    <div className="flex min-h-screen bg-[var(--bg-app)] text-[var(--text-primary)]">
      {/* Desktop sidebar */}
      <aside className="hidden w-60 shrink-0 border-r border-[var(--border-subtle)] bg-[var(--bg-sidebar)] lg:block">
        <div className="sticky top-0 h-screen overflow-y-auto">
          <AppSidebar user={user} onLogout={logout} />
        </div>
      </aside>

      {/* Mobile drawer */}
      {mobileOpen && (
        <div
          className="fixed inset-0 z-50 flex lg:hidden"
          role="dialog"
          aria-modal="true"
          aria-label="Navigation menu"
        >
          <div
            className="fixed inset-0 bg-black/70"
            onClick={() => setMobileOpen(false)}
            aria-hidden="true"
          />
          <div className="relative z-10 h-full w-64 border-r border-[var(--border-subtle)] bg-[var(--bg-sidebar)] shadow-[var(--shadow-md)]">
            <AppSidebar
              user={user}
              onLogout={logout}
              onNavigate={() => setMobileOpen(false)}
              showCloseButton
              onClose={() => setMobileOpen(false)}
            />
          </div>
        </div>
      )}

      {/* Main content area */}
      <div className="flex min-w-0 flex-1 flex-col">
        <AppHeader
          user={user}
          onOpenMobileMenu={() => setMobileOpen(true)}
          actions={headerActions}
          statusIndicator={statusIndicator}
        />
        <main className="flex-1 px-4 py-6 sm:px-6 lg:px-8 lg:py-8">
          <div className="mx-auto w-full max-w-7xl">{children}</div>
        </main>
      </div>
    </div>
  );
}
