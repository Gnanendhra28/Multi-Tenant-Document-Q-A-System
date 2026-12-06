import { cookies } from "next/headers";
import { NextRequest, NextResponse } from "next/server";
import {
  QA_PLATFORM_COOKIE_NAME,
  authCookieOptions,
  verifySameOriginCsrf,
} from "@/lib/bff-security";

const BACKEND_URL = process.env.QA_API_URL || "http://127.0.0.1:8000";

export async function POST(req: NextRequest) {
  const csrfBlocked = verifySameOriginCsrf(req);
  if (csrfBlocked) {
    csrfBlocked.headers.set("Cache-Control", "no-store");
    return csrfBlocked;
  }
  const store = await cookies();
  const token = store.get(QA_PLATFORM_COOKIE_NAME)?.value;
  if (token) {
    await fetch(`${BACKEND_URL}/v1/platform/logout`, {
      method: "POST",
      headers: { Authorization: `Bearer ${token}` },
    }).catch(() => null);
  }
  store.set(QA_PLATFORM_COOKIE_NAME, "", authCookieOptions(req, 0));
  const res = NextResponse.json({ status: "ok" });
  res.headers.set("Cache-Control", "no-store");
  return res;
}
