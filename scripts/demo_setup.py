"""Create an isolated synthetic multi-tenant environment for client demonstrations."""
from __future__ import annotations

import argparse
from io import BytesIO
import json
import os
from pathlib import Path
from uuid import uuid4

from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from app.auth import hasher
from app.db import bootstrap_platform_owner, connect, create_tenant, database_path, load_project_dotenv, migrate
from app.embeddings import OllamaEncoder
from app.ingestion import Ingestion
from app.retrieval import PgVectorIndex
from app.settings import Settings


def _build_demo_pdf() -> bytes:
    writer = PdfWriter()
    writer.add_metadata({"/Title": "Acme Employee Handbook 2026", "/Author": "People Operations", "/Subject": "HR Policy"})
    pages = [
        "Annual vacation allowance is 20 days. Paid time off requests must be submitted in the HR portal.",
        "Vacation requests require manager approval at least five business days in advance. Probation duration is 90 days.",
    ]
    for content in pages:
        page = writer.add_blank_page(612, 792)
        font = DictionaryObject({
            NameObject("/Type"): NameObject("/Font"),
            NameObject("/Subtype"): NameObject("/Type1"),
            NameObject("/BaseFont"): NameObject("/Helvetica"),
        })
        page[NameObject("/Resources")] = DictionaryObject({NameObject("/Font"): DictionaryObject({NameObject("/F"): font})})
        stream = DecodedStreamObject()
        stream.set_data(f"BT /F 12 Tf 48 720 Td ({content}) Tj ET".encode("latin-1"))
        page[NameObject("/Contents")] = writer._add_object(stream)
    buf = BytesIO()
    writer.write(buf)
    return buf.getvalue()


def seed_demo(
    demo_dir: Path,
    database_url: str | None = None,
    *,
    runtime_url: str | None = None,
    ollama_url: str | None = None,
) -> dict:
    load_project_dotenv()
    demo_dir.mkdir(parents=True, exist_ok=True)
    migrator = database_url or os.getenv("QA_MIGRATOR_DATABASE_URL") or database_path()
    app_url = runtime_url or os.getenv("QA_DATABASE_URL") or migrator
    migrate(migrator)

    acme_key = create_tenant(migrator, "AcmeDemo")
    beta_key = create_tenant(migrator, "BetaDemo")

    with connect(migrator) as db:
        acme_id = db.execute("SELECT id FROM tenants WHERE name=?", ("AcmeDemo",)).fetchone()[0]
        beta_id = db.execute("SELECT id FROM tenants WHERE name=?", ("BetaDemo",)).fetchone()[0]

        accounts = [
            (acme_id, "admin.demo", "DemoAdminPass2026!", "company_admin"),
            (acme_id, "member.demo", "DemoMemberPass2026!", "member"),
            (acme_id, "reader.demo", "DemoReaderPass2026!", "reader"),
            (beta_id, "beta.admin", "BetaAdminPass2026!", "company_admin"),
        ]
        for tid, uname, pw, role in accounts:
            db.execute(
                "INSERT INTO accounts(id, tenant_id, username, password_hash, role, status, must_change_password) VALUES (?,?,?,?,?,'active',0)",
                (str(uuid4()), tid, uname, hasher.hash(pw), role),
            )
        has_owner = db.execute("SELECT 1 FROM platform_accounts").fetchone() is not None
    if not has_owner:
        bootstrap_platform_owner(migrator, "system.owner", hasher.hash("PlatformOwnerPass2026!"))

    settings = Settings(ollama_url=ollama_url) if ollama_url else Settings()
    ing = Ingestion(app_url, OllamaEncoder(settings), settings, PgVectorIndex(settings.dimension))

    handbook_pdf = demo_dir / "acme-employee-handbook.pdf"
    handbook_pdf.write_bytes(_build_demo_pdf())
    ledger_txt = demo_dir / "acme-training-ledger.txt"
    ledger_txt.write_text("Annual training budget is 1200 dollars per employee. Recorded training expenditure is 450 dollars this fiscal year.")

    # Pre-index training ledger in AcmeDemo and a confidential document in BetaDemo for cross-tenant testing.
    ing.upload(acme_id, ledger_txt.name, "text/plain", ledger_txt.read_bytes())
    ing.upload(
        beta_id,
        "beta-confidential.txt",
        "text/plain",
        b"BetaCorp Project Helios acquisition reserve is 80 million dollars. Code HLS-404.",
    )

    return {
        "database": app_url.split("@")[-1],
        "upload_pdf_path": str(handbook_pdf),
        "tenants": {
            "AcmeDemo": {"id": acme_id, "admin_key_preview": acme_key[:8] + "..."},
            "BetaDemo": {"id": beta_id, "admin_key_preview": beta_key[:8] + "..."},
        },
        "demo_users": [
            {"tenant": "AcmeDemo", "username": "admin.demo", "role": "company_admin"},
            {"tenant": "AcmeDemo", "username": "member.demo", "role": "member"},
            {"tenant": "AcmeDemo", "username": "reader.demo", "role": "reader"},
            {"tenant": "BetaDemo", "username": "beta.admin", "role": "company_admin"},
            {"tenant": "platform", "username": "system.owner", "role": "system_owner"},
        ],
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Seed isolated synthetic client demonstration database")
    parser.add_argument("--demo-dir", type=Path, default=Path("data/demo"))
    args = parser.parse_args()
    print(json.dumps(seed_demo(args.demo_dir), indent=2))
