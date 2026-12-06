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
    let bearerToken: string;
    let maxAge = 3600;

    if (body.mode === "token") {
      if (!body.token || typeof body.token !== "string" || !body.token.trim()) {
        return noStore(
          NextResponse.json(
            { detail: "Tenant key is required" },
            { status: 422 },
          ),
        );
      }
      const keyRes = await fetch(`${BACKEND_URL}/v1/auth/tenant-key`, {
        method: "POST",
        headers: forwardedClientHeaders(req, {
          "Content-Type": "application/json",
        }),
        body: JSON.stringify({ tenant_key: body.token.trim() }),
      });
      if (!keyRes.ok) {
        const err = await keyRes
          .json()
          .catch(() => ({ detail: "Invalid tenant credential" }));
        return noStore(NextResponse.json(err, { status: keyRes.status }));
      }
      const exchangeData = await keyRes.json();
      bearerToken = exchangeData.access_token;
      maxAge = Number(exchangeData.expires_in || 3600);
    } else {
      const loginRes = await fetch(`${BACKEND_URL}/v1/login`, {
        method: "POST",
        headers: forwardedClientHeaders(req, {
          "Content-Type": "application/json",
        }),
        body: JSON.stringify({
          tenant: body.tenant,
          username: body.username,
          password: body.password,
        }),
      });
      if (!loginRes.ok) {
        const err = await loginRes
          .json()
          .catch(() => ({ detail: "Invalid credentials" }));
        return noStore(NextResponse.json(err, { status: loginRes.status }));
      }
      const loginData = await loginRes.json();
      bearerToken = loginData.access_token;
      maxAge = Number(loginData.expires_in || 3600);
    }

    const meRes = await fetch(`${BACKEND_URL}/v1/me`, {
      headers: forwardedClientHeaders(req, {
        Authorization: `Bearer ${bearerToken}`,
      }),
      cache: "no-store",
    });
    if (!meRes.ok) {
      const err = await meRes
        .json()
        .catch(() => ({ detail: "Invalid credential" }));
      return noStore(NextResponse.json(err, { status: meRes.status }));
    }
    const user = await meRes.json();
    const store = await cookies();
    store.set(QA_COOKIE_NAME, bearerToken, authCookieOptions(req, maxAge));
    return noStore(NextResponse.json({ user }, { status: 200 }));
  } catch {
    return noStore(
      NextResponse.json(
        { detail: "Authentication service unavailable" },
        { status: 503 },
      ),
    );
  }
}
