"use client";

import React, {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useState,
} from "react";
import { useRouter } from "next/navigation";
import { useQueryClient } from "@tanstack/react-query";
import { apiClient, setUnauthorizedHandler } from "./api-client";
import type { SessionUser } from "./types";

interface AuthContextValue {
  user: SessionUser | null;
  loading: boolean;
  sessionExpired: boolean;
  setUser: (user: SessionUser | null) => void;
  refreshSession: () => Promise<void>;
  logout: () => Promise<void>;
}

const AuthContext = createContext<AuthContextValue>({
  user: null,
  loading: true,
  sessionExpired: false,
  setUser: () => {},
  refreshSession: async () => {},
  logout: async () => {},
});

export function AuthProvider({ children }: { children: React.ReactNode }) {
  const [user, setUser] = useState<SessionUser | null>(null);
  const [loading, setLoading] = useState(true);
  const [sessionExpired, setSessionExpired] = useState(false);
  const router = useRouter();
  const queryClient = useQueryClient();

  const applyUser = useCallback(
    (nextUser: SessionUser | null) => {
      queryClient.clear();
      setUser(nextUser);
    },
    [queryClient],
  );

  const refreshSession = useCallback(async () => {
    const controller = new AbortController();
    try {
      const data = await apiClient.me(controller.signal);
      setUser(data.user);
      setSessionExpired(false);
    } catch {
      setUser(null);
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    refreshSession();
  }, [refreshSession]);

  useEffect(() => {
    setUnauthorizedHandler(() => {
      setUser(null);
      setSessionExpired(true);
      queryClient.clear();
      router.replace("/login?expired=1");
    });
    return () => setUnauthorizedHandler(null);
  }, [queryClient, router]);

  const logout = useCallback(async () => {
    await apiClient.logout().catch(() => null);
    setUser(null);
    setSessionExpired(false);
    queryClient.clear();
    router.replace("/login");
  }, [queryClient, router]);

  return (
    <AuthContext.Provider
      value={{
        user,
        loading,
        sessionExpired,
        setUser: applyUser,
        refreshSession,
        logout,
      }}
    >
      {children}
    </AuthContext.Provider>
  );
}

export function useAuth() {
  return useContext(AuthContext);
}
