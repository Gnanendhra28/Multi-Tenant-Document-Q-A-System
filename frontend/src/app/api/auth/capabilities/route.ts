import { NextResponse } from "next/server";

const BACKEND_URL = process.env.QA_API_URL || "http://127.0.0.1:8000";

export async function GET() {
  try {
    const res = await fetch(`${BACKEND_URL}/v1/auth/capabilities`, {
      cache: "no-store",
    });
    if (!res.ok) {
      return NextResponse.json(
        { tenant_key_recovery_enabled: false },
        { status: 200 },
      );
    }
    const data = await res.json();
    return NextResponse.json(
      {
        tenant_key_recovery_enabled: Boolean(data.tenant_key_recovery_enabled),
      },
      { status: 200, headers: { "Cache-Control": "no-store" } },
    );
  } catch {
    return NextResponse.json(
      { tenant_key_recovery_enabled: false },
      { status: 200 },
    );
  }
}
