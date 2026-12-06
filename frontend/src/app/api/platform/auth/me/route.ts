import { cookies } from "next/headers";
import { NextResponse } from "next/server";
import { QA_PLATFORM_COOKIE_NAME } from "@/lib/bff-security";

const BACKEND_URL = process.env.QA_API_URL || "http://127.0.0.1:8000";

function noStore(res: NextResponse): NextResponse {
  res.headers.set("Cache-Control", "no-store");
  return res;
}

export async function GET() {
  const store = await cookies();
  const token = store.get(QA_PLATFORM_COOKIE_NAME)?.value;
  if (!token) {
    return noStore(NextResponse.json({ owner: null }, { status: 200 }));
  }
  try {
    const res = await fetch(`${BACKEND_URL}/v1/platform/me`, {
      headers: { Authorization: `Bearer ${token}` },
      cache: "no-store",
    });
    if (!res.ok) {
      if (res.status === 401) {
        store.delete(QA_PLATFORM_COOKIE_NAME);
        return noStore(NextResponse.json({ owner: null }, { status: 200 }));
      }
      const err = await res
        .json()
        .catch(() => ({ detail: "Platform session check failed" }));
      return noStore(NextResponse.json(err, { status: res.status }));
    }
    const owner = await res.json();
    return noStore(NextResponse.json({ owner }));
  } catch {
    return noStore(
      NextResponse.json({ detail: "Backend unavailable" }, { status: 503 }),
    );
  }
}
