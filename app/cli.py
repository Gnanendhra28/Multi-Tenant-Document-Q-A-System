import argparse
import getpass
import json
import os
import re
import sys

import psycopg
from psycopg import sql
from psycopg.errors import UniqueViolation

from app.auth import hasher
from app.db import (
    bootstrap_platform_owner,
    connect,
    create_tenant,
    database_path,
    load_project_dotenv,
    migrate,
    migration_reconciliation_report,
)


def main(argv: list[str] | None = None):
    load_project_dotenv()
    parser = argparse.ArgumentParser(description="Multi-Tenant Document Q&A administrative CLI")
    subparsers = parser.add_subparsers(dest="command")

    boot_p = subparsers.add_parser("bootstrap-owner", help="Bootstrap the single central system_owner account")
    boot_p.add_argument("--username", required=True, help="System Owner username")
    boot_p.add_argument(
        "--password-stdin",
        action="store_true",
        help="Read password from stdin instead of interactive prompt",
    )

    subparsers.add_parser("migration-check", help="Inspect tenant admin counts prior to 0008 migration")

    ct_p = subparsers.add_parser("create-tenant", help="Create a legacy/recovery tenant record via CLI")
    ct_p.add_argument("name")

    role_p = subparsers.add_parser(
        "ensure-runtime-role",
        help="Idempotently provision the restricted non-superuser PostgreSQL runtime login role",
    )
    role_p.add_argument("--role", default=None, help="Runtime PostgreSQL login role (defaults to QA_DB_USER or qa_app)")
    role_p.add_argument(
        "--password-stdin",
        action="store_true",
        help="Read runtime role password from stdin instead of QA_DB_PASSWORD",
    )

    reembed_p = subparsers.add_parser(
        "reindex-embeddings",
        help="Safely re-embed existing indexed documents using Ollama nomic-embed-text and pgvector",
    )
    reembed_p.add_argument("--tenant-id", default=None, help="Optional tenant UUID to limit re-embedding")
    reembed_p.add_argument(
        "--force",
        action="store_true",
        help="Re-embed documents even if ingestion.model already matches the active provider identity",
    )

    subparsers.add_parser(
        "verify-embeddings",
        help="Verify Ollama embedding connectivity and confirm returned dimension matches QA_DIMENSION",
    )

    args = parser.parse_args(argv)
    if not args.command:
        parser.print_help()
        parser.exit(2)

    if args.command == "verify-embeddings":
        from app.embeddings import create_embedding_provider, verify_embedding_dimension
        from app.settings import Settings

        settings = Settings.environment()
        provider = create_embedding_provider(settings)
        dim = verify_embedding_dimension(provider, settings)
        print(json.dumps({"status": "ok", "identity": provider.identity, "model": settings.model, "dimension": dim}))
        return

    path = database_path()

    if args.command == "bootstrap-owner":
        username = args.username.strip()
        if not username:
            parser.error("Supply a non-empty username")
        if args.password_stdin:
            raw_pw = sys.stdin.readline().rstrip("\r\n")
        else:
            raw_pw = getpass.getpass("System Owner password (min 12 chars): ")
            confirm_pw = getpass.getpass("Confirm System Owner password: ")
            if raw_pw != confirm_pw:
                parser.exit(1, "Passwords do not match\n")
        if len(raw_pw) < 12 or len(raw_pw) > 256:
            parser.exit(1, "Password must be between 12 and 256 characters\n")
        migrate(path)
        pw_hash = hasher.hash(raw_pw)
        try:
            result = bootstrap_platform_owner(path, username, pw_hash)
        except RuntimeError as exc:
            parser.exit(1, f"{exc}\n")
        print(json.dumps({"status": "bootstrapped", "id": result["id"], "username": result["username"]}))
        return

    if args.command == "migration-check":
        report = migration_reconciliation_report(path)
        print(json.dumps(report, indent=2))
        if report["multi_admin_tenants"]:
            parser.exit(1)
        return

    if args.command == "create-tenant":
        if not args.name.strip():
            parser.error("Supply a tenant name")
        migrate(path)
        try:
            print(create_tenant(path, args.name))
        except UniqueViolation:
            parser.exit(1, "Tenant already exists\n")
        return

    if args.command == "ensure-runtime-role":
        role_name = (args.role or os.getenv("QA_DB_USER") or "qa_app").strip()
        if args.password_stdin:
            role_pw = sys.stdin.readline().rstrip("\r\n")
        else:
            role_pw = os.getenv("QA_DB_PASSWORD", "")
        try:
            result = ensure_pg_runtime_role(path, role_name, role_pw)
        except Exception as exc:
            parser.exit(1, f"{exc}\n")
        print(json.dumps(result))
        return

    if args.command == "reindex-embeddings":
        from app.embeddings import create_embedding_provider, verify_embedding_dimension
        from app.ingestion import Ingestion
        from app.retrieval import create_vector_index
        from app.settings import Settings

        migrate(path)
        settings = Settings.environment()
        provider = create_embedding_provider(settings)
        verify_embedding_dimension(provider, settings)
        ingestion = Ingestion(path, provider, settings, create_vector_index(path, settings))

        tenant_ids: list[str]
        if args.tenant_id:
            tenant_ids = [args.tenant_id.strip()]
        else:
            with connect(path) as db:
                rows = db.execute("SELECT id FROM tenants ORDER BY name").fetchall()
                tenant_ids = [str(r["id"]) for r in rows]
            if not tenant_ids:
                parser.exit(
                    1,
                    "No tenants visible under current PostgreSQL role; supply --tenant-id <uuid> or use migration/owner credentials.\n",
                )

        summary = {
            "provider": settings.provider,
            "model": settings.model,
            "dimension": settings.dimension,
            "identity": provider.identity,
            "tenants_processed": len(tenant_ids),
            "reembedded": 0,
            "skipped": 0,
            "chunks_reembedded": 0,
            "documents": [],
        }
        try:
            for tid in tenant_ids:
                with connect(path, tenant_id=tid) as db:
                    doc_rows = db.execute(
                        """
                        SELECT d.id AS document_id
                        FROM documents d
                        JOIN ingestion i ON i.tenant_id = d.tenant_id AND i.document_id = d.id
                        WHERE d.tenant_id = ?
                        ORDER BY d.created_at, d.id
                        """,
                        (tid,),
                    ).fetchall()
                for row in doc_rows:
                    res = ingestion.reembed_document(tid, str(row["document_id"]), force=args.force)
                    summary["documents"].append({"tenant_id": tid, **res})
                    if res["status"] == "reembedded":
                        summary["reembedded"] += 1
                        summary["chunks_reembedded"] += int(res["chunks"])
                    else:
                        summary["skipped"] += 1
        except Exception as exc:
            parser.exit(1, f"Embedding migration stopped safely after {summary['reembedded']} document(s): {exc}\n")
        print(json.dumps(summary, indent=2))
        return


_ROLE_IDENT_RE = re.compile(r"^[a-z_][a-z0-9_]*$")
_DISALLOWED_RUNTIME_ROLES = frozenset({"postgres", "root", "superuser", "qa", "qa_migrator", "qa_runtime_role"})


def ensure_pg_runtime_role(database_url: str, role_name: str, password: str) -> dict:
    """Idempotently provision a restricted non-superuser PostgreSQL login role inheriting qa_runtime_role."""
    clean_role = role_name.strip()
    if not _ROLE_IDENT_RE.fullmatch(clean_role) or clean_role in _DISALLOWED_RUNTIME_ROLES:
        raise ValueError(f"Invalid or privileged runtime role name: {clean_role!r}")
    if not password:
        raise ValueError("Runtime database password is required via QA_DB_PASSWORD or --password-stdin")
    conn_str = database_url.replace("postgresql+psycopg://", "postgresql://", 1)
    with psycopg.connect(conn_str) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT 1 FROM pg_roles WHERE rolname = 'qa_runtime_role'")
            if not cur.fetchone():
                raise RuntimeError("qa_runtime_role does not exist; run alembic upgrade head first")
            cur.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (clean_role,))
            exists = cur.fetchone() is not None
            role_ident = sql.Identifier(clean_role)
            pw_lit = sql.Literal(password)
            if not exists:
                cur.execute(
                    sql.SQL(
                        "CREATE ROLE {} WITH LOGIN PASSWORD {} "
                        "NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS INHERIT IN ROLE qa_runtime_role"
                    ).format(role_ident, pw_lit)
                )
            else:
                cur.execute(
                    sql.SQL(
                        "ALTER ROLE {} WITH LOGIN PASSWORD {} "
                        "NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS INHERIT"
                    ).format(role_ident, pw_lit)
                )
                cur.execute(sql.SQL("GRANT qa_runtime_role TO {}").format(role_ident))
            cur.execute(
                """
                SELECT rolsuper, rolbypassrls, rolcreatedb, rolcreaterole,
                       pg_has_role(rolname, 'qa_runtime_role', 'MEMBER')
                FROM pg_roles WHERE rolname = %s
                """,
                (clean_role,),
            )
            info = cur.fetchone()
            if not info or info[0] or info[1] or info[2] or info[3] or not info[4]:
                raise RuntimeError("Runtime role failed restricted privilege verification")
        conn.commit()
    return {
        "status": "ensured",
        "role": clean_role,
        "superuser": False,
        "bypassrls": False,
        "member_of_runtime_role": True,
    }


if __name__ == "__main__":
    main()
