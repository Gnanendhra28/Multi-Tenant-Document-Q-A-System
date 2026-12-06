import { NextRequest, NextResponse } from "next/server";

export const QA_COOKIE_NAME = "qa_session";
export const QA_PLATFORM_COOKIE_NAME = "qa_platform_session";

export function verifySameOriginCsrf(req: NextRequest): NextResponse | null {
  if (["GET", "HEAD", "OPTIONS"].includes(req.method)) {
    return null;
  }
  const fetchSite = req.headers.get("sec-fetch-site");
  if (fetchSite === "cross-site") {
    return NextResponse.json(
      { detail: "Cross-site request rejected" },
      { status: 403 },
    );
  }
  const sourceHeader = req.headers.get("origin") || req.headers.get("referer");
  if (!sourceHeader) {
    return null;
  }
  const expectedHost =
    (process.env.QA_TRUST_PROXY_HEADERS === "1"
      ? req.headers.get("x-forwarded-host")
      : null) || req.headers.get("host");
  if (!expectedHost) {
    return NextResponse.json(
      { detail: "Host header required" },
      { status: 400 },
    );
  }
  try {
    const sourceHost = new URL(sourceHeader).host;
    if (sourceHost !== expectedHost) {
      return NextResponse.json(
        { detail: "Cross-origin request rejected" },
        { status: 403 },
      );
    }
  } catch {
    return NextResponse.json(
      { detail: "Invalid Origin header" },
      { status: 400 },
    );
  }
  return null;
}

export function hasUnsafePathSegment(segments: string[]): boolean {
  return segments.some(
    (seg) =>
      !seg ||
      seg === "." ||
      seg === ".." ||
      seg.includes("..") ||
      seg.includes("\\") ||
      /[\x00-\x1f\x7f]/.test(seg),
  );
}

export function authCookieOptions(req: NextRequest, maxAge: number) {
  const isProd = process.env.QA_ENV === "production";
  if (isProd && process.env.QA_COOKIE_SECURE !== "1") {
    throw new Error("QA_COOKIE_SECURE=1 is required when QA_ENV=production");
  }
  const isHttps =
    process.env.QA_COOKIE_SECURE === "1" ||
    req.nextUrl.protocol === "https:" ||
    req.headers.get("x-forwarded-proto") === "https";
  return {
    httpOnly: true,
    sameSite: "lax" as const,
    path: "/",
    maxAge,
    secure: isHttps,
  };
}

export function forwardedClientHeaders(
  req: NextRequest,
  extra: Record<string, string> = {},
): Record<string, string> {
  const headers: Record<string, string> = { ...extra };
  const xff =
    req.headers.get("x-forwarded-for") || req.headers.get("x-real-ip");
  if (xff) {
    headers["X-Forwarded-For"] = xff;
  }
  return headers;
}
