import json
import os
import secrets
import time
from typing import Literal
from uuid import uuid4

from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError
from fastapi import Depends, HTTPException, Request, Security
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ConfigDict, Field, SecretStr, model_validator

from app.db import connect, digest
from app.events import event
from app.infrastructure import client_ip_digest, limit, limit_auth

hasher = PasswordHasher()
dummy = hasher.hash(secrets.token_urlsafe())
bearer = HTTPBearer(auto_error=False)


def tenant_key_recovery_enabled() -> bool:
    return os.getenv("QA_ALLOW_TENANT_KEY_RECOVERY", "0").strip() == "1"


class Account(BaseModel):
    model_config = ConfigDict(extra="forbid")
    username: str = Field(min_length=1, max_length=120)
    password: SecretStr = Field(min_length=12, max_length=256)
    role: Literal["member", "reader"]


class Login(BaseModel):
    model_config = ConfigDict(extra="forbid")
    tenant: str = Field(min_length=1, max_length=200)
    username: str = Field(min_length=1, max_length=120)
    password: SecretStr = Field(min_length=1, max_length=256)


class TenantKeyExchange(BaseModel):
    model_config = ConfigDict(extra="forbid")
    tenant_key: SecretStr = Field(min_length=16, max_length=256)


class InviteCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    role: Literal["member", "reader"] = "member"
    expires_in_hours: int = Field(default=72, ge=1, le=168)


class InviteAccept(BaseModel):
    model_config = ConfigDict(extra="forbid")
    invite_token: str = Field(min_length=16, max_length=256)
    username: str = Field(min_length=1, max_length=120)
    password: SecretStr = Field(min_length=12, max_length=256)


class AdminActivate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    activation_token: str = Field(min_length=16, max_length=256)
    password: SecretStr = Field(min_length=12, max_length=256)


class PasswordResetRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expires_in_hours: int = Field(default=24, ge=1, le=168)


class PasswordResetSubmit(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reset_token: str = Field(min_length=16, max_length=256)
    new_password: SecretStr = Field(min_length=12, max_length=256)


class SelfPasswordChange(BaseModel):
    model_config = ConfigDict(extra="forbid")
    current_password: SecretStr = Field(min_length=1, max_length=256)
    new_password: SecretStr = Field(min_length=12, max_length=256)


class UserUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    role: Literal["member", "reader"] | None = None
    status: Literal["active", "disabled"] | None = None

    @model_validator(mode="after")
    def require_field(self):
        if self.role is None and self.status is None:
            raise ValueError("Supply role or status to update")
        return self


def _is_pg(path) -> bool:
    return isinstance(path, str) and path.startswith("postgresql+psycopg://")


def _client_key(request: Request) -> str:
    return client_ip_digest(request)


def _record_recovery_audit(db, is_pg: bool, action: str, tenant_id: str, metadata: dict, now: int) -> None:
    audit_id = str(uuid4())
    payload = json.dumps(metadata)
    if is_pg:
        db.execute("SELECT qa_record_recovery_audit(?, ?, ?, ?, ?)", (audit_id, action, tenant_id, payload, now))
    else:
        db.execute(
            """
            INSERT INTO platform_audit_logs(id, actor_id, action, target_tenant_id, target_account_id, metadata, created_at)
            VALUES (?, NULL, ?, ?, NULL, ?, ?)
            """,
            (audit_id, action, tenant_id, payload, now),
        )


def install_auth(api, path):
    def tenant(request: Request, credentials: HTTPAuthorizationCredentials | None = Security(bearer)):
        if credentials:
            now = int(time.time())
            token = digest(credentials.credentials)
            recovery_allowed = tenant_key_recovery_enabled()
            row = None
            with connect(path) as db:
                if _is_pg(path):
                    row = db.execute(
                        "SELECT tenant_id, role, actor, auth_kind, must_change_password FROM qa_auth_session(?, ?)",
                        (token, now),
                    ).fetchone()
                    if row and row["auth_kind"] == "tenant_key" and not recovery_allowed:
                        row = None
                    if not row and recovery_allowed:
                        rec = db.execute(
                            "SELECT tenant_id, role, actor FROM qa_auth_recovery_key(?, ?, ?)",
                            (token, str(uuid4()), now),
                        ).fetchone()
                        if rec:
                            row = {
                                "tenant_id": rec["tenant_id"],
                                "role": rec["role"],
                                "actor": rec["actor"],
                                "auth_kind": "tenant_key_raw",
                                "must_change_password": 0,
                            }
                            _record_recovery_audit(
                                db, True, "tenant_key_raw_auth", rec["tenant_id"], {"route": request.url.path}, now
                            )
                else:
                    row = db.execute(
                        """SELECT a.tenant_id, a.role, a.id AS actor, 'account' AS auth_kind, a.must_change_password
                           FROM sessions s
                           JOIN accounts a ON a.tenant_id=s.tenant_id AND a.id=s.account_id
                           JOIN tenants t ON t.id=a.tenant_id
                           WHERE s.digest=? AND s.expires>? AND a.status='active' AND t.status='active'""",
                        (token, now),
                    ).fetchone()
                    if not row and recovery_allowed:
                        row = db.execute(
                            """SELECT tks.tenant_id, 'company_admin' AS role, tks.tenant_id AS actor,
                                      'tenant_key' AS auth_kind, 0 AS must_change_password
                               FROM tenant_key_sessions tks
                               JOIN tenants t ON t.id=tks.tenant_id
                               WHERE tks.digest=? AND tks.expires>? AND t.status='active'""",
                            (token, now),
                        ).fetchone()
                        if not row:
                            rec = db.execute(
                                """SELECT id AS tenant_id, 'company_admin' AS role, id AS actor,
                                          'tenant_key_raw' AS auth_kind, 0 AS must_change_password
                                   FROM tenants WHERE key_hash=? AND status='active'""",
                                (token,),
                            ).fetchone()
                            if rec:
                                row = rec
                                _record_recovery_audit(
                                    db, False, "tenant_key_raw_auth", rec["tenant_id"], {"route": request.url.path}, now
                                )
            if row:
                limit(row["tenant_id"], row["actor"])
                must_change = bool(row["must_change_password"])
                request.state.actor_id = row["actor"]
                request.state.actor_role = row["role"]
                request.state.auth_kind = row["auth_kind"]
                request.state.must_change_password = must_change
                route = request.scope["route"].path
                if route in {
                    "/v1/users",
                    "/v1/users/{user_id}",
                    "/v1/users/{user_id}/reset-password",
                    "/v1/invites",
                    "/v1/invites/{invite_id}",
                    "/v1/tenant-key/rotate",
                    "/v1/usage",
                    "/v1/usage/llm",
                    "/v1/system/health",
                } and row["role"] != "company_admin":
                    raise HTTPException(403, "Company admin role required")
                if must_change and route not in {"/v1/me", "/v1/me/password", "/v1/logout"}:
                    raise HTTPException(403, "Password change required before accessing workspace")
                if (
                    request.method != "GET"
                    and route not in {"/v1/ask", "/query", "/v1/search", "/v1/logout", "/v1/me/password"}
                    and row["role"] == "reader"
                ):
                    raise HTTPException(403, "Write permission required")
                return row["tenant_id"]
            limit_auth("bearer_invalid", _client_key(request))
        raise HTTPException(401, "Valid tenant credential required", headers={"WWW-Authenticate": "Bearer"})

    @api.get("/v1/auth/capabilities")
    def auth_capabilities():
        return {"tenant_key_recovery_enabled": tenant_key_recovery_enabled()}

    @api.get("/v1/me")
    def me(request: Request, tenant_id: str = Depends(tenant)):
        actor_id = getattr(request.state, "actor_id", tenant_id)
        role = getattr(request.state, "actor_role", "company_admin")
        must_change = bool(getattr(request.state, "must_change_password", False))
        with connect(path, tenant_id=tenant_id) as db:
            t_row = db.execute("SELECT name FROM tenants WHERE id=?", (tenant_id,)).fetchone()
            tenant_name = t_row["name"] if t_row else ""
            if actor_id == tenant_id:
                username = "tenant-recovery"
            else:
                u_row = db.execute("SELECT username FROM accounts WHERE tenant_id=? AND id=?", (tenant_id, actor_id)).fetchone()
                username = u_row["username"] if u_row else "user"
        return {
            "tenant_id": tenant_id,
            "tenant_name": tenant_name,
            "user_id": actor_id,
            "username": username,
            "role": role,
            "must_change_password": must_change,
        }

    @api.post("/v1/me/password")
    def change_own_password(body: SelfPasswordChange, request: Request, tenant_id: str = Depends(tenant)):
        actor_id = getattr(request.state, "actor_id", None)
        if not actor_id or actor_id == tenant_id:
            raise HTTPException(400, "Account session required to change password")
        cur_pw = body.current_password.get_secret_value()
        new_pw = body.new_password.get_secret_value()
        if cur_pw == new_pw:
            raise HTTPException(422, "New password must differ from current password")

        now = int(time.time())
        with connect(path, tenant_id=tenant_id) as db:
            row = db.execute(
                "SELECT password_hash, status FROM accounts WHERE tenant_id=? AND id=?",
                (tenant_id, actor_id),
            ).fetchone()
            if not row or row["status"] != "active":
                raise HTTPException(401, "Invalid credentials")
            try:
                hasher.verify(row["password_hash"], cur_pw)
            except VerifyMismatchError:
                raise HTTPException(401, "Invalid current password") from None
            db.execute(
                """
                UPDATE accounts
                SET password_hash=?, must_change_password=0, password_changed_at=?
                WHERE tenant_id=? AND id=?
                """,
                (hasher.hash(new_pw), now, tenant_id, actor_id),
            )
        event("account_password_changed", tenant_id=tenant_id, actor_id=actor_id)
        return {"status": "ok"}

    @api.get("/v1/users")
    def list_users(tenant_id: str = Depends(tenant)):
        with connect(path, tenant_id=tenant_id) as db:
            rows = db.execute(
                """
                SELECT id, username, role, status, must_change_password
                FROM accounts
                WHERE tenant_id=?
                ORDER BY CASE WHEN role='company_admin' THEN 0 ELSE 1 END, username
                """,
                (tenant_id,),
            ).fetchall()
        return [
            {
                "id": r["id"],
                "username": r["username"],
                "role": r["role"],
                "status": r["status"],
                "must_change_password": bool(r["must_change_password"]),
            }
            for r in rows
        ]

    @api.post("/v1/users", status_code=201)
    def provision(body: Account, tenant_id: str = Depends(tenant)):
        username = body.username.strip()
        if not username:
            raise HTTPException(422, "Username is required")
        uid = str(uuid4())
        now = int(time.time())
        password_hash = hasher.hash(body.password.get_secret_value())
        with connect(path, tenant_id=tenant_id) as db:
            result = db.execute(
                """
                INSERT INTO accounts(id, tenant_id, username, password_hash, role, status, must_change_password, password_changed_at)
                VALUES (?,?,?,?,?,'active',0,?)
                ON CONFLICT(tenant_id,username) DO NOTHING
                """,
                (uid, tenant_id, username, password_hash, body.role, now),
            )
            if not result.rowcount:
                raise HTTPException(409, "Username already exists")
        return {"id": uid, "role": body.role, "status": "active"}

    @api.patch("/v1/users/{user_id}")
    def update_user_role(user_id: str, body: UserUpdate, request: Request, tenant_id: str = Depends(tenant)):
        with connect(path, tenant_id=tenant_id) as db:
            row = db.execute("SELECT role, status FROM accounts WHERE tenant_id=? AND id=?", (tenant_id, user_id)).fetchone()
            if not row:
                raise HTTPException(404, "User not found")
            if row["role"] == "company_admin":
                raise HTTPException(403, "Designated company admin cannot be modified via tenant user management")
            if body.status == "disabled" and getattr(request.state, "actor_id", None) == user_id:
                raise HTTPException(400, "Cannot disable active session user")
            new_role = body.role if body.role is not None else row["role"]
            new_status = body.status if body.status is not None else row["status"]
            db.execute(
                "UPDATE accounts SET role=?, status=? WHERE tenant_id=? AND id=?",
                (new_role, new_status, tenant_id, user_id),
            )
            if new_status == "disabled":
                db.execute("DELETE FROM sessions WHERE tenant_id=? AND account_id=?", (tenant_id, user_id))
        return {"id": user_id, "role": new_role, "status": new_status}

    @api.delete("/v1/users/{user_id}")
    def revoke_user(user_id: str, request: Request, tenant_id: str = Depends(tenant)):
        with connect(path, tenant_id=tenant_id) as db:
            row = db.execute("SELECT role FROM accounts WHERE tenant_id=? AND id=?", (tenant_id, user_id)).fetchone()
            if not row:
                raise HTTPException(404, "User not found")
            if row["role"] == "company_admin":
                raise HTTPException(403, "Designated company admin cannot be deleted via tenant user management")
            if getattr(request.state, "actor_id", None) == user_id:
                raise HTTPException(400, "Cannot revoke active session user")
            db.execute("DELETE FROM accounts WHERE tenant_id=? AND id=?", (tenant_id, user_id))
        return {"status": "revoked", "id": user_id}

    @api.post("/v1/users/{user_id}/reset-password", status_code=201)
    def initiate_user_password_reset(
        user_id: str,
        request: Request,
        body: PasswordResetRequest | None = None,
        tenant_id: str = Depends(tenant),
    ):
        opts = body or PasswordResetRequest()
        now = int(time.time())
        expires = now + opts.expires_in_hours * 3600
        reset_token = secrets.token_urlsafe(32)
        tok_id = str(uuid4())
        actor = getattr(request.state, "actor_id", tenant_id)
        with connect(path, tenant_id=tenant_id) as db:
            row = db.execute("SELECT role, status FROM accounts WHERE tenant_id=? AND id=?", (tenant_id, user_id)).fetchone()
            if not row:
                raise HTTPException(404, "User not found")
            if row["role"] == "company_admin":
                raise HTTPException(403, "Designated company admin cannot be reset via tenant user management")
            if row["status"] != "active":
                raise HTTPException(400, "User account must be active to issue a password reset")
            db.execute("DELETE FROM sessions WHERE tenant_id=? AND account_id=?", (tenant_id, user_id))
            db.execute(
                "UPDATE account_tokens SET used_at=? WHERE tenant_id=? AND account_id=? AND purpose='password_reset' AND used_at IS NULL",
                (now, tenant_id, user_id),
            )
            db.execute(
                """
                UPDATE accounts SET must_change_password=1 WHERE tenant_id=? AND id=?
                """,
                (tenant_id, user_id),
            )
            db.execute(
                """
                INSERT INTO account_tokens(digest, id, tenant_id, account_id, purpose, created_by, created_at, expires, used_at)
                VALUES (?, ?, ?, ?, 'password_reset', ?, ?, ?, NULL)
                """,
                (digest(reset_token), tok_id, tenant_id, user_id, actor, now, expires),
            )
        event("user_password_reset_initiated", tenant_id=tenant_id, target_user_id=user_id, actor_id=actor)
        return {"id": tok_id, "user_id": user_id, "reset_token": reset_token, "expires": expires}

    @api.post("/v1/login")
    def login(body: Login, request: Request):
        ckey = _client_key(request)
        tenant_name = body.tenant.strip()
        username = body.username.strip()
        limit_auth("login_ip", ckey)
        limit_auth("login_acct", digest(f"{tenant_name.casefold()}:{username.casefold()}"))
        with connect(path) as db:
            if _is_pg(path):
                row = db.execute(
                    "SELECT id, tenant_id, username, password_hash, role, status, must_change_password FROM qa_auth_login(?, ?)",
                    (tenant_name, username),
                ).fetchone()
            else:
                row = db.execute(
                    """SELECT a.id, a.tenant_id, a.username, a.password_hash, a.role, a.status, a.must_change_password
                       FROM accounts a JOIN tenants t ON t.id=a.tenant_id
                       WHERE t.name=? AND a.username=? AND t.status='active'""",
                    (tenant_name, username),
                ).fetchone()
        try:
            hasher.verify(row["password_hash"] if row else dummy, body.password.get_secret_value())
        except VerifyMismatchError:
            raise HTTPException(401, "Invalid credentials") from None
        if not row or row["status"] != "active":
            raise HTTPException(401, "Invalid credentials")
        token = secrets.token_urlsafe(32)
        with connect(path, tenant_id=row["tenant_id"]) as db:
            db.execute(
                "INSERT INTO sessions(digest, tenant_id, account_id, expires) VALUES (?,?,?,?)",
                (digest(token), row["tenant_id"], row["id"], int(time.time()) + 3600),
            )
        return {
            "access_token": token,
            "token_type": "bearer",
            "expires_in": 3600,
            "must_change_password": bool(row["must_change_password"]),
        }

    def _redeem_account_token(token_value: str, purpose: str, new_password: str) -> dict:
        tok_digest = digest(token_value.strip())
        now = int(time.time())
        session_expires = now + 3600
        pw_hash = hasher.hash(new_password)
        session_token = secrets.token_urlsafe(32)
        session_digest = digest(session_token)
        audit_id = str(uuid4())

        if _is_pg(path):
            with connect(path) as db:
                row = db.execute(
                    """
                    SELECT out_status AS status, out_tenant_id AS tenant_id, out_tenant_name AS tenant_name,
                           out_role AS role, out_actor_id AS actor_id, out_username AS username
                    FROM qa_redeem_account_token(?, ?, ?, ?, ?, ?, ?)
                    """,
                    (tok_digest, purpose, pw_hash, session_digest, now, session_expires, audit_id),
                ).fetchone()
            if not row or row["status"] != "ok":
                raise HTTPException(400, "Token is invalid, expired, or already used")
            return {
                "access_token": session_token,
                "token_type": "bearer",
                "expires_in": 3600,
                "tenant_name": row["tenant_name"],
                "role": row["role"],
                "username": row["username"],
            }

        with connect(path, isolation_level="IMMEDIATE") as db:
            rec = db.execute(
                """
                SELECT atok.id, atok.tenant_id, atok.account_id, atok.expires, atok.used_at,
                       a.role, a.status AS account_status, a.username, t.name AS tenant_name, t.status AS tenant_status
                FROM account_tokens atok
                JOIN accounts a ON a.tenant_id=atok.tenant_id AND a.id=atok.account_id
                JOIN tenants t ON t.id=atok.tenant_id
                WHERE atok.digest=? AND atok.purpose=?
                """,
                (tok_digest, purpose),
            ).fetchone()
            if not rec or rec["used_at"] is not None or rec["expires"] <= now or rec["tenant_status"] != "active":
                raise HTTPException(400, "Token is invalid, expired, or already used")
            if purpose == "company_admin_activation" and (rec["role"] != "company_admin" or rec["account_status"] == "disabled"):
                raise HTTPException(400, "Token is invalid, expired, or already used")
            if purpose == "password_reset" and rec["account_status"] != "active":
                raise HTTPException(400, "Token is invalid, expired, or already used")

            upd = db.execute(
                """
                UPDATE account_tokens SET used_at=? WHERE digest=? AND purpose=? AND used_at IS NULL AND expires>?
                """,
                (now, tok_digest, purpose, now),
            )
            if not upd.rowcount:
                raise HTTPException(400, "Token is invalid, expired, or already used")

            db.execute(
                """
                UPDATE accounts
                SET password_hash=?, status='active', must_change_password=0, password_changed_at=?
                WHERE tenant_id=? AND id=?
                """,
                (pw_hash, now, rec["tenant_id"], rec["account_id"]),
            )
            db.execute(
                """
                UPDATE account_tokens
                SET used_at=?
                WHERE tenant_id=? AND account_id=? AND purpose=? AND used_at IS NULL
                """,
                (now, rec["tenant_id"], rec["account_id"], purpose),
            )
            if purpose == "password_reset":
                db.execute("DELETE FROM sessions WHERE tenant_id=? AND account_id=?", (rec["tenant_id"], rec["account_id"]))
            db.execute(
                "INSERT INTO sessions(digest, tenant_id, account_id, expires) VALUES (?,?,?,?)",
                (session_digest, rec["tenant_id"], rec["account_id"], session_expires),
            )
            if purpose == "company_admin_activation":
                db.execute(
                    """
                    INSERT INTO platform_audit_logs(id, actor_id, action, target_tenant_id, target_account_id, metadata, created_at)
                    VALUES (?, NULL, 'company_admin_activated', ?, ?, '{"via":"activation_token"}', ?)
                    """,
                    (audit_id, rec["tenant_id"], rec["account_id"], now),
                )
        return {
            "access_token": session_token,
            "token_type": "bearer",
            "expires_in": 3600,
            "tenant_name": rec["tenant_name"],
            "role": rec["role"],
            "username": rec["username"],
        }

    @api.post("/v1/auth/activate-admin", status_code=200)
    def activate_company_admin(body: AdminActivate, request: Request):
        limit_auth("admin_activate_ip", _client_key(request))
        result = _redeem_account_token(
            body.activation_token,
            "company_admin_activation",
            body.password.get_secret_value(),
        )
        event("company_admin_activated", tenant_name=result["tenant_name"])
        return result

    @api.post("/v1/auth/reset-password", status_code=200)
    def complete_password_reset(body: PasswordResetSubmit, request: Request):
        limit_auth("password_reset_ip", _client_key(request))
        result = _redeem_account_token(
            body.reset_token,
            "password_reset",
            body.new_password.get_secret_value(),
        )
        event("account_password_reset_completed", tenant_name=result["tenant_name"])
        return result

    @api.post("/v1/auth/tenant-key")
    def exchange_tenant_key(body: TenantKeyExchange, request: Request):
        limit_auth("tenant_key_ip", _client_key(request))
        if not tenant_key_recovery_enabled():
            raise HTTPException(403, "Tenant root key authentication is disabled")
        raw_key = body.tenant_key.get_secret_value().strip()
        if not raw_key:
            raise HTTPException(401, "Invalid tenant credential")
        key_digest = digest(raw_key)
        session_token = secrets.token_urlsafe(32)
        session_digest = digest(session_token)
        now = int(time.time())
        expires = now + 3600

        if _is_pg(path):
            with connect(path) as db:
                row = db.execute(
                    "SELECT out_tenant_id AS tenant_id, out_tenant_name AS tenant_name FROM qa_exchange_tenant_key(?, ?, ?)",
                    (key_digest, session_digest, expires),
                ).fetchone()
                if not row:
                    raise HTTPException(401, "Invalid tenant credential")
                _record_recovery_audit(db, True, "tenant_key_recovery_exchange", row["tenant_id"], {}, now)
            return {
                "access_token": session_token,
                "token_type": "bearer",
                "expires_in": 3600,
                "tenant_name": row["tenant_name"],
                "role": "company_admin",
            }

        with connect(path) as db:
            t_row = db.execute("SELECT id, name FROM tenants WHERE key_hash=? AND status='active'", (key_digest,)).fetchone()
            if not t_row:
                raise HTTPException(401, "Invalid tenant credential")
            db.execute(
                "INSERT INTO tenant_key_sessions(digest, tenant_id, expires) VALUES (?,?,?)",
                (session_digest, t_row["id"], expires),
            )
            _record_recovery_audit(db, False, "tenant_key_recovery_exchange", t_row["id"], {}, now)
        return {
            "access_token": session_token,
            "token_type": "bearer",
            "expires_in": 3600,
            "tenant_name": t_row["name"],
            "role": "company_admin",
        }

    @api.post("/v1/tenant-key/rotate")
    def rotate_tenant_key(tenant_id: str = Depends(tenant)):
        if not tenant_key_recovery_enabled():
            raise HTTPException(403, "Tenant root key recovery is disabled")
        new_key = secrets.token_urlsafe(32)
        new_digest = digest(new_key)
        now = int(time.time())
        if _is_pg(path):
            with connect(path, tenant_id=tenant_id) as db:
                ok = db.execute("SELECT qa_rotate_tenant_key(?, ?)", (tenant_id, new_digest)).fetchone()[0]
                if not ok:
                    raise HTTPException(404, "Tenant not found")
                _record_recovery_audit(db, True, "tenant_key_rotated", tenant_id, {}, now)
        else:
            with connect(path, tenant_id=tenant_id) as db:
                res = db.execute("UPDATE tenants SET key_hash=? WHERE id=?", (new_digest, tenant_id))
                if not res.rowcount:
                    raise HTTPException(404, "Tenant not found")
                db.execute("DELETE FROM tenant_key_sessions WHERE tenant_id=?", (tenant_id,))
                _record_recovery_audit(db, False, "tenant_key_rotated", tenant_id, {}, now)
        return {"tenant_key": new_key, "rotated_at": now}

    @api.post("/v1/logout")
    def logout(tenant_id: str = Depends(tenant), credentials=Security(bearer)):
        tok_digest = digest(credentials.credentials)
        with connect(path, tenant_id=tenant_id) as db:
            db.execute("DELETE FROM sessions WHERE tenant_id=? AND digest=?", (tenant_id, tok_digest))
            db.execute("DELETE FROM tenant_key_sessions WHERE tenant_id=? AND digest=?", (tenant_id, tok_digest))
        return {"status": "ok"}

    @api.get("/v1/invites")
    def list_invites(tenant_id: str = Depends(tenant)):
        with connect(path, tenant_id=tenant_id) as db:
            rows = db.execute(
                """SELECT id, role, created_by, created_at, expires, used_at, used_by
                   FROM invites WHERE tenant_id=? ORDER BY created_at DESC""",
                (tenant_id,),
            ).fetchall()
        return [dict(r) for r in rows]

    @api.post("/v1/invites", status_code=201)
    def create_invite(body: InviteCreate, request: Request, tenant_id: str = Depends(tenant)):
        now = int(time.time())
        expires = now + body.expires_in_hours * 3600
        invite_id = str(uuid4())
        token = secrets.token_urlsafe(32)
        actor = getattr(request.state, "actor_id", tenant_id)
        with connect(path, tenant_id=tenant_id) as db:
            db.execute(
                "INSERT INTO invites(digest, id, tenant_id, role, created_by, created_at, expires, used_at, used_by) VALUES (?,?,?,?,?,?,?,?,?)",
                (digest(token), invite_id, tenant_id, body.role, actor, now, expires, None, None),
            )
        return {
            "id": invite_id,
            "invite_token": token,
            "role": body.role,
            "created_at": now,
            "expires": expires,
        }

    @api.delete("/v1/invites/{invite_id}")
    def revoke_invite(invite_id: str, tenant_id: str = Depends(tenant)):
        with connect(path, tenant_id=tenant_id) as db:
            res = db.execute("DELETE FROM invites WHERE tenant_id=? AND id=?", (tenant_id, invite_id))
            if not res.rowcount:
                raise HTTPException(404, "Invite not found")
        return {"status": "revoked", "id": invite_id}

    @api.post("/v1/invites/accept", status_code=201)
    def accept_invite(body: InviteAccept, request: Request):
        limit_auth("invite_accept_ip", _client_key(request))
        username = body.username.strip()
        if not username:
            raise HTTPException(422, "Username is required")
        inv_digest = digest(body.invite_token.strip())
        now = int(time.time())
        session_expires = now + 3600
        uid = str(uuid4())
        password_hash = hasher.hash(body.password.get_secret_value())
        session_token = secrets.token_urlsafe(32)
        session_digest = digest(session_token)

        if _is_pg(path):
            with connect(path) as db:
                row = db.execute(
                    "SELECT out_status AS status, out_tenant_id AS tenant_id, out_tenant_name AS tenant_name, out_role AS role, out_actor_id AS actor_id FROM qa_accept_invite(?, ?, ?, ?, ?, ?, ?)",
                    (inv_digest, uid, username, password_hash, session_digest, now, session_expires),
                ).fetchone()
            if not row or row["status"] == "invalid":
                raise HTTPException(400, "Invite token is invalid, expired, or already used")
            if row["status"] == "conflict":
                raise HTTPException(409, "Username already exists")
            return {
                "access_token": session_token,
                "token_type": "bearer",
                "expires_in": 3600,
                "tenant_name": row["tenant_name"],
                "role": row["role"],
            }

        with connect(path, isolation_level="IMMEDIATE") as db:
            inv = db.execute(
                """
                SELECT i.id, i.tenant_id, i.role, i.expires, i.used_at, t.name AS tenant_name, t.status AS tenant_status
                FROM invites i
                JOIN tenants t ON t.id=i.tenant_id
                WHERE i.digest=?
                """,
                (inv_digest,),
            ).fetchone()
            if not inv or inv["used_at"] is not None or inv["expires"] <= now or inv["tenant_status"] != "active":
                raise HTTPException(400, "Invite token is invalid, expired, or already used")
            acc = db.execute(
                """
                INSERT INTO accounts(id, tenant_id, username, password_hash, role, status, must_change_password, password_changed_at)
                VALUES (?,?,?,?,?,'active',0,?)
                ON CONFLICT(tenant_id,username) DO NOTHING
                """,
                (uid, inv["tenant_id"], username, password_hash, inv["role"], now),
            )
            if not acc.rowcount:
                raise HTTPException(409, "Username already exists")
            upd = db.execute(
                "UPDATE invites SET used_at=?, used_by=? WHERE digest=? AND used_at IS NULL AND expires>?",
                (now, uid, inv_digest, now),
            )
            if not upd.rowcount:
                raise HTTPException(400, "Invite token is invalid, expired, or already used")
            db.execute(
                "INSERT INTO sessions(digest, tenant_id, account_id, expires) VALUES (?,?,?,?)",
                (session_digest, inv["tenant_id"], uid, session_expires),
            )
        return {
            "access_token": session_token,
            "token_type": "bearer",
            "expires_in": 3600,
            "tenant_name": inv["tenant_name"] if inv else "",
            "role": inv["role"],
        }

    return tenant
