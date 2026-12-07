"""Isolated Platform Administration (System Owner) authentication, provisioning, and health routes."""
from __future__ import annotations

import json
import os
import secrets
import time
from typing import Literal
from uuid import UUID, uuid4

from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError
from fastapi import Depends, HTTPException, Request, Security
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ConfigDict, Field, SecretStr, model_validator

from app.db import connect, digest
from app.events import event
from app.infrastructure import client as redis_client, client_ip_digest, limit, limit_auth

_platform_hasher = PasswordHasher()
_dummy_platform_hash = _platform_hasher.hash(secrets.token_urlsafe())
_platform_bearer = HTTPBearer(auto_error=False)


class PlatformLogin(BaseModel):
    model_config = ConfigDict(extra="forbid")
    username: str = Field(min_length=1, max_length=120)
    password: SecretStr = Field(min_length=1, max_length=256)


class TenantProvisionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=200)
    admin_username: str = Field(min_length=1, max_length=120)
    expires_in_hours: int = Field(default=72, ge=1, le=168)


class TenantStatusUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    status: Literal["active", "suspended"]


class CompanyAdminReplaceRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    new_username: str | None = Field(default=None, min_length=1, max_length=120)
    promote_user_id: UUID | None = None
    expires_in_hours: int = Field(default=72, ge=1, le=168)

    @model_validator(mode="after")
    def require_target_mode(self):
        has_new = self.new_username is not None and bool(self.new_username.strip())
        has_promote = self.promote_user_id is not None
        if has_new == has_promote:
            raise ValueError("Specify either new_username or promote_user_id, not both")
        return self


def _client_key(request: Request) -> str:
    return client_ip_digest(request)


def install_platform_auth(api, path):
    def platform_owner(
        request: Request,
        credentials: HTTPAuthorizationCredentials | None = Security(_platform_bearer),
    ) -> dict[str, str]:
        if credentials:
            now = int(time.time())
            tok_digest = digest(credentials.credentials)
            with connect(path) as db:
                row = db.execute(
                    "SELECT actor_id, username FROM qa_platform_auth_session(?, ?)",
                    (tok_digest, now),
                ).fetchone()
            if row:
                actor_id = row["actor_id"]
                limit("platform", actor_id)
                request.state.platform_actor_id = actor_id
                request.state.platform_username = row["username"]
                return {"actor_id": actor_id, "username": row["username"], "role": "system_owner"}
            limit_auth("platform_bearer_invalid", _client_key(request))
        raise HTTPException(
            401,
            "Valid platform owner credential required",
            headers={"WWW-Authenticate": "Bearer"},
        )

    @api.post("/v1/platform/login")
    def platform_login(body: PlatformLogin, request: Request):
        username = body.username.strip()
        if not username:
            raise HTTPException(422, "Username is required")
        limit_auth("platform_login_ip", _client_key(request))
        limit_auth("platform_login_acct", digest(username.casefold()))

        with connect(path) as db:
            row = db.execute(
                "SELECT id, username, password_hash, status FROM qa_platform_auth_login(?)",
                (username,),
            ).fetchone()
        try:
            _platform_hasher.verify(
                row["password_hash"] if row else _dummy_platform_hash,
                body.password.get_secret_value(),
            )
        except VerifyMismatchError:
            raise HTTPException(401, "Invalid credentials") from None
        if not row or row["status"] != "active":
            raise HTTPException(401, "Invalid credentials")

        token = secrets.token_urlsafe(32)
        now = int(time.time())
        with connect(path, platform_actor_id=row["id"]) as db:
            db.execute(
                "INSERT INTO platform_sessions(digest, account_id, expires) VALUES (?, ?, ?)",
                (digest(token), row["id"], now + 3600),
            )
        event("platform_login_succeeded", actor_id=row["id"])
        return {"access_token": token, "token_type": "bearer", "expires_in": 3600}

    @api.get("/v1/platform/me")
    def platform_me(principal: dict[str, str] = Depends(platform_owner)):
        return {
            "user_id": principal["actor_id"],
            "username": principal["username"],
            "role": "system_owner",
        }

    @api.post("/v1/platform/logout")
    def platform_logout(
        principal: dict[str, str] = Depends(platform_owner),
        credentials: HTTPAuthorizationCredentials = Security(_platform_bearer),
    ):
        tok_digest = digest(credentials.credentials)
        with connect(path, platform_actor_id=principal["actor_id"]) as db:
            db.execute(
                "DELETE FROM platform_sessions WHERE account_id = ? AND digest = ?",
                (principal["actor_id"], tok_digest),
            )
        return {"status": "ok"}

    @api.get("/v1/platform/tenants")
    def list_tenants(principal: dict[str, str] = Depends(platform_owner)):
        actor_id = principal["actor_id"]
        with connect(path, platform_actor_id=actor_id) as db:
            rows = db.execute("SELECT * FROM qa_platform_list_tenants(?)", (actor_id,)).fetchall()
        return [dict(r) for r in rows]

    @api.post("/v1/platform/tenants", status_code=201)
    def create_company(body: TenantProvisionRequest, principal: dict[str, str] = Depends(platform_owner)):
        tenant_name = body.name.strip()
        admin_username = body.admin_username.strip()
        if not tenant_name or not admin_username:
            raise HTTPException(422, "Tenant name and initial admin username are required")

        actor_id = principal["actor_id"]
        now = int(time.time())
        expires = now + body.expires_in_hours * 3600
        tenant_id = str(uuid4())
        key_hash = digest(secrets.token_urlsafe(32))
        admin_id = str(uuid4())
        # Pending account receives an unguessable random Argon2id placeholder until user activates.
        admin_pw_hash = _platform_hasher.hash(secrets.token_urlsafe(48))
        activation_token = secrets.token_urlsafe(32)
        token_digest = digest(activation_token)
        token_id = str(uuid4())
        audit_id = str(uuid4())

        with connect(path, platform_actor_id=actor_id) as db:
            status = db.execute(
                "SELECT qa_platform_create_tenant(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    actor_id,
                    tenant_id,
                    tenant_name,
                    key_hash,
                    admin_id,
                    admin_username,
                    admin_pw_hash,
                    token_digest,
                    token_id,
                    now,
                    expires,
                    audit_id,
                ),
            ).fetchone()[0]
        if status == "conflict_tenant":
            raise HTTPException(409, "Company name already exists")

        event("platform_tenant_provisioned", tenant_id=tenant_id, admin_id=admin_id)
        return {
            "tenant": {"id": tenant_id, "name": tenant_name, "status": "active", "created_at": now},
            "company_admin": {
                "id": admin_id,
                "username": admin_username,
                "role": "company_admin",
                "status": "pending",
            },
            "activation_token": activation_token,
            "expires": expires,
        }

    @api.patch("/v1/platform/tenants/{tenant_id}/status")
    def update_company_status(
        tenant_id: UUID,
        body: TenantStatusUpdate,
        principal: dict[str, str] = Depends(platform_owner),
    ):
        actor_id = principal["actor_id"]
        tid = str(tenant_id)
        now = int(time.time())
        audit_id = str(uuid4())

        with connect(path, platform_actor_id=actor_id) as db:
            ok = db.execute(
                "SELECT qa_platform_set_tenant_status(?, ?, ?, ?, ?)",
                (actor_id, tid, body.status, now, audit_id),
            ).fetchone()[0]
        if not ok:
            raise HTTPException(404, "Company not found")

        event("platform_tenant_status_updated", tenant_id=tid, status=body.status)
        return {"id": tid, "status": body.status}

    @api.delete("/v1/platform/tenants/{tenant_id}")
    def delete_company(tenant_id: UUID, principal: dict[str, str] = Depends(platform_owner)):
        actor_id = principal["actor_id"]
        tid = str(tenant_id)
        now = int(time.time())
        audit_id = str(uuid4())

        with connect(path, platform_actor_id=actor_id) as db:
            ok = db.execute(
                "SELECT qa_platform_delete_tenant(?, ?, ?, ?)",
                (actor_id, tid, now, audit_id),
            ).fetchone()[0]
        if not ok:
            raise HTTPException(404, "Company not found")

        event("platform_tenant_deleted", tenant_id=tid)
        return {"status": "deleted", "id": tid}

    @api.get("/v1/platform/tenants/{tenant_id}/users")
    def list_company_users_metadata(tenant_id: UUID, principal: dict[str, str] = Depends(platform_owner)):
        actor_id = principal["actor_id"]
        tid = str(tenant_id)
        with connect(path, platform_actor_id=actor_id) as db:
            rows = db.execute("SELECT * FROM qa_platform_list_tenant_users(?, ?)", (actor_id, tid)).fetchall()
        return [dict(r) for r in rows]

    @api.post("/v1/platform/tenants/{tenant_id}/company-admin/replace")
    def replace_company_admin(
        tenant_id: UUID,
        body: CompanyAdminReplaceRequest,
        principal: dict[str, str] = Depends(platform_owner),
    ):
        actor_id = principal["actor_id"]
        tid = str(tenant_id)
        now = int(time.time())
        expires = now + body.expires_in_hours * 3600
        new_id = str(uuid4())
        new_username = body.new_username.strip() if body.new_username else ""
        promote_id = str(body.promote_user_id) if body.promote_user_id else None
        new_pw_hash = _platform_hasher.hash(secrets.token_urlsafe(48))
        activation_token = secrets.token_urlsafe(32)
        token_digest = digest(activation_token)
        token_id = str(uuid4())
        audit_id = str(uuid4())

        with connect(path, platform_actor_id=actor_id) as db:
            row = db.execute(
                "SELECT out_status, out_account_id, out_username FROM qa_platform_replace_company_admin(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    actor_id,
                    tid,
                    new_id,
                    new_username,
                    new_pw_hash,
                    token_digest,
                    token_id,
                    now,
                    expires,
                    audit_id,
                    promote_id,
                ),
            ).fetchone()
        status = row["out_status"]
        target_id = row["out_account_id"]
        target_username = row["out_username"]

        if status == "not_found":
            raise HTTPException(404, "Company not found")
        if status == "target_not_found":
            raise HTTPException(404, "Target user not found in company")
        if status == "already_admin":
            raise HTTPException(409, "User is already designated company_admin")
        if status == "conflict_username":
            raise HTTPException(409, "Username already exists in company")

        event("platform_company_admin_replaced", tenant_id=tid, new_admin_id=target_id)
        return {
            "tenant_id": tid,
            "company_admin": {
                "id": target_id,
                "username": target_username,
                "role": "company_admin",
                "status": "pending",
            },
            "activation_token": activation_token,
            "expires": expires,
        }

    @api.get("/v1/platform/audit")
    def list_audit_logs(limit_rows: int = 50, principal: dict[str, str] = Depends(platform_owner)):
        actor_id = principal["actor_id"]
        safe_limit = max(1, min(limit_rows, 200))
        with connect(path, platform_actor_id=actor_id) as db:
            rows = db.execute("SELECT * FROM qa_platform_list_audit_logs(?, ?)", (actor_id, safe_limit)).fetchall()
        out = []
        for r in rows:
            item = dict(r)
            try:
                item["metadata"] = json.loads(item["metadata"] or "{}")
            except (ValueError, TypeError):
                item["metadata"] = {}
            out.append(item)
        return out

    @api.get("/v1/platform/llm/health")
    def platform_llm_health(principal: dict[str, str] = Depends(platform_owner)):
        from app.llm_reliability import DEFAULT_BREAKER, DEFAULT_HEALTH

        return DEFAULT_HEALTH.snapshot(DEFAULT_BREAKER)

    @api.get("/v1/platform/health")
    def platform_health(principal: dict[str, str] = Depends(platform_owner)):
        from app.llm_reliability import DEFAULT_BREAKER, DEFAULT_HEALTH
        from redis import RedisError

        actor_id = principal["actor_id"]
        now = int(time.time())
        db_status = "healthy"
        agg = {
            "total_tenants": 0,
            "active_tenants": 0,
            "suspended_tenants": 0,
            "total_users": 0,
            "total_documents": 0,
            "total_llm_requests": 0,
            "pending_jobs": 0,
            "processing_jobs": 0,
            "completed_jobs": 0,
            "failed_jobs": 0,
            "stale_jobs": 0,
        }
        try:
            with connect(path, platform_actor_id=actor_id) as db:
                row = db.execute("SELECT * FROM qa_platform_health_stats(?, ?)", (actor_id, now)).fetchone()
                if row:
                    agg = {k: int(row[k]) for k in agg}
        except Exception:
            db_status = "unavailable"

        redis_status = "not_configured"
        worker_heartbeat_age_s: int | None = None
        try:
            if store := redis_client():
                store.ping()
                redis_status = "healthy"
                raw_hb = store.get("qa:worker:heartbeat")
                if raw_hb is not None:
                    worker_heartbeat_age_s = max(0, now - int(raw_hb))
        except (RedisError, ValueError, TypeError):
            redis_status = "unavailable"

        stale_hb_limit = max(15, int(os.getenv("QA_WORKER_HEARTBEAT_STALE_SECONDS", "30")))
        heartbeat_stale = (
            redis_status == "healthy"
            and (
                (worker_heartbeat_age_s is not None and worker_heartbeat_age_s > stale_hb_limit)
                or (worker_heartbeat_age_s is None and (agg["pending_jobs"] > 0 or agg["processing_jobs"] > 0))
            )
        )
        worker_status = "degraded" if (agg["stale_jobs"] > 0 or heartbeat_stale) else "healthy"
        providers = DEFAULT_HEALTH.snapshot(DEFAULT_BREAKER)
        any_open = any(v.get("circuit_state") == "open" for v in providers.values())
        llm_status = "degraded" if any_open else "healthy"
        overall = (
            "unavailable"
            if db_status == "unavailable" or redis_status == "unavailable"
            else ("degraded" if worker_status == "degraded" or llm_status == "degraded" else "healthy")
        )
        return {
            "status": overall,
            "api": "healthy",
            "database": db_status,
            "redis": redis_status,
            "worker": worker_status,
            "worker_heartbeat_age_s": worker_heartbeat_age_s,
            "stale_jobs": agg["stale_jobs"],
            "llm_status": llm_status,
            "llm_providers": providers,
            "jobs": {
                "pending": agg["pending_jobs"],
                "processing": agg["processing_jobs"],
                "completed": agg["completed_jobs"],
                "failed": agg["failed_jobs"],
            },
            "metrics": {
                "total_tenants": agg["total_tenants"],
                "active_tenants": agg["active_tenants"],
                "suspended_tenants": agg["suspended_tenants"],
                "total_users": agg["total_users"],
                "total_documents": agg["total_documents"],
                "total_llm_requests": agg["total_llm_requests"],
            },
        }

    return platform_owner
