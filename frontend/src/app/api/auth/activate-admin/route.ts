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
    const actRes = await fetch(`${BACKEND_URL}/v1/auth/activate-admin`, {
      method: "POST",
      headers: forwardedClientHeaders(req, {
        "Content-Type": "application/json",
      }),
      body: JSON.stringify({
        activation_token: body.activation_token,
        password: body.password,
      }),
    });
    if (!actRes.ok) {
      const err = await actRes
        .json()
        .catch(() => ({ detail: "Activation failed" }));
      return noStore(NextResponse.json(err, { status: actRes.status }));
    }
    const actData = await actRes.json();
    const bearerToken: string = actData.access_token;
    const maxAge = Number(actData.expires_in || 3600);

    const meRes = await fetch(`${BACKEND_URL}/v1/me`, {
      headers: forwardedClientHeaders(req, {
        Authorization: `Bearer ${bearerToken}`,
      }),
      cache: "no-store",
    });
    if (!meRes.ok) {
      const err = await meRes
        .json()
        .catch(() => ({ detail: "Failed to verify activated session" }));
      return noStore(NextResponse.json(err, { status: meRes.status }));
    }
    const user = await meRes.json();
    const store = await cookies();
    store.set(QA_COOKIE_NAME, bearerToken, authCookieOptions(req, maxAge));
    return noStore(NextResponse.json({ user }, { status: 200 }));
  } catch {
    return noStore(
      NextResponse.json(
        { detail: "Activation service unavailable" },
        { status: 503 },
      ),
    );
  }
}
