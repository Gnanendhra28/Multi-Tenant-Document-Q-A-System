import { cookies } from "next/headers";
import { NextRequest, NextResponse } from "next/server";
import { hasUnsafePathSegment, verifySameOriginCsrf } from "@/lib/bff-security";

const BACKEND_URL = process.env.QA_API_URL || "http://127.0.0.1:8000";
const COOKIE_NAME = "qa_session";

const ALLOWED_PREFIXES = [
  "health",
  "v1/me",
  "v1/documents",
  "v1/uploads",
  "v1/search",
  "v1/ask",
  "v1/jobs",
  "v1/usage",
  "v1/users",
  "v1/invites",
  "v1/tenant-key",
  "v1/system",
];

async function handleProxy(
  req: NextRequest,
  context: { params: Promise<{ path: string[] }> },
) {
  const csrfBlocked = verifySameOriginCsrf(req);
  if (csrfBlocked) return csrfBlocked;

  const { path } = await context.params;
  if (hasUnsafePathSegment(path)) {
    return NextResponse.json(
      { detail: "Invalid path segment" },
      { status: 400 },
    );
  }
  const joined = path.join("/");
  if (
    !ALLOWED_PREFIXES.some(
      (prefix) => joined === prefix || joined.startsWith(`${prefix}/`),
    )
  ) {
    return NextResponse.json({ detail: "Unsupported route" }, { status: 404 });
  }

  const store = await cookies();
  const token = store.get(COOKIE_NAME)?.value;
  if (!token && joined !== "health") {
    return NextResponse.json(
      { detail: "Authentication required" },
      { status: 401 },
    );
  }

  const targetUrl = new URL(`${BACKEND_URL}/${joined}`);
  req.nextUrl.searchParams.forEach((val, key) =>
    targetUrl.searchParams.append(key, val),
  );

  const headers = new Headers();
  if (token) headers.set("Authorization", `Bearer ${token}`);
  const contentType = req.headers.get("content-type");
  if (contentType) headers.set("Content-Type", contentType);
  const xFilename = req.headers.get("x-filename");
  if (xFilename) headers.set("X-Filename", xFilename);

  const hasBody = !["GET", "HEAD"].includes(req.method);
  const body = hasBody ? await req.arrayBuffer() : undefined;

  try {
    const upstream = await fetch(targetUrl.toString(), {
      method: req.method,
      headers,
      body,
      cache: "no-store",
      signal: req.signal,
    });
    const resHeaders = new Headers();
    const reqId = upstream.headers.get("x-request-id");
    if (reqId) resHeaders.set("x-request-id", reqId);
    const upstreamType = upstream.headers.get("content-type");
    if (upstreamType) resHeaders.set("Content-Type", upstreamType);

    if (upstream.status === 401 && joined !== "health") {
      store.delete(COOKIE_NAME);
    }

    const payload = await upstream.arrayBuffer();
    return new NextResponse(payload, {
      status: upstream.status,
      headers: resHeaders,
    });
  } catch {
    return NextResponse.json(
      { detail: "Backend service unavailable" },
      { status: 503 },
    );
  }
}

export const GET = handleProxy;
export const POST = handleProxy;
export const PATCH = handleProxy;
export const DELETE = handleProxy;
