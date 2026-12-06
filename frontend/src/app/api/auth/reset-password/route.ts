import { cookies } from "next/headers";
import { NextRequest, NextResponse } from "next/server";
import {
  QA_COOKIE_NAME,
  authCookieOptions,
  forwardedClientHeaders,
  verifySameOriginCsrf,
} from "@/lib/bff-security";

const BACKEND_URL = process.env.QA_API_URL || "http://127.0.0.1:8000";

function noStore(res: NextResponse): NextResponse {
  res.headers.set("Cache-Control", "no-store");
  return res;
}

export async function POST(req: NextRequest) {
  const csrfBlocked = verifySameOriginCsrf(req);
  if (csrfBlocked) return noStore(csrfBlocked);

  try {
    const body = await req.json();
    const resetRes = await fetch(`${BACKEND_URL}/v1/auth/reset-password`, {
      method: "POST",
      headers: forwardedClientHeaders(req, {
        "Content-Type": "application/json",
      }),
      body: JSON.stringify({
        reset_token: body.reset_token,
        new_password: body.new_password,
      }),
    });
    if (!resetRes.ok) {
      const err = await resetRes
        .json()
        .catch(() => ({ detail: "Password reset failed" }));
      return noStore(NextResponse.json(err, { status: resetRes.status }));
    }
    const resetData = await resetRes.json();
    const bearerToken: string = resetData.access_token;
    const maxAge = Number(resetData.expires_in || 3600);

    const meRes = await fetch(`${BACKEND_URL}/v1/me`, {
      headers: forwardedClientHeaders(req, {
        Authorization: `Bearer ${bearerToken}`,
      }),
      cache: "no-store",
    });
    if (!meRes.ok) {
      const err = await meRes
        .json()
        .catch(() => ({ detail: "Failed to verify session" }));
      return noStore(NextResponse.json(err, { status: meRes.status }));
    }
    const user = await meRes.json();
    const store = await cookies();
    store.set(QA_COOKIE_NAME, bearerToken, authCookieOptions(req, maxAge));
    return noStore(NextResponse.json({ user }, { status: 200 }));
  } catch {
    return noStore(
      NextResponse.json(
        { detail: "Password reset service unavailable" },
        { status: 503 },
      ),
    );
  }
}
