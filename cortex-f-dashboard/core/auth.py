"""Authentication, Single-Session License Guard & Role dependencies for Cortex-F BFF."""
from __future__ import annotations

import os
import time
from dataclasses import dataclass
from typing import Optional

from fastapi import Header, HTTPException

from app.cognecto_client import CognectoClient, decode_jwt_payload
from core.crypto import verify_app_jwt
from core.iam_db import IAMDatabase, _fmt_ist

# Shared IAM DB singleton (can be swapped cleanly in unit tests via set_iam_db)
_IAM_DB: IAMDatabase | None = None
_BETA_CLIENT: CognectoClient | None = None


def init_auth_runtime(iam_db: IAMDatabase, beta_client: CognectoClient) -> None:
    global _IAM_DB, _BETA_CLIENT
    _IAM_DB = iam_db
    _BETA_CLIENT = beta_client


def get_iam_db() -> IAMDatabase:
    global _IAM_DB
    if _IAM_DB is None:
        _IAM_DB = IAMDatabase()
    return _IAM_DB


@dataclass(frozen=True)
class AuthContext:
    authorization: Optional[str]
    tenant: str
    is_wcl: bool
    exp: float
    sid: str = ""
    user_id: int = 0
    phone: str = ""
    full_name: str = ""
    role: str = "STANDARD"
    customer_id: Optional[int] = None
    customer_name: str = ""
    customer_code: str = ""


def _allow_env_fallback() -> bool:
    """Explicit opt-in only for local CLI dev; strictly disabled on Vercel."""
    if os.getenv("VERCEL"):
        return False
    return os.getenv("ALLOW_ENV_AUTH_FALLBACK", "").strip().lower() in ("1", "true", "yes")


def extract_bearer_token(authorization: Optional[str]) -> str:
    if not authorization:
        return ""
    s = authorization.strip()
    if s.lower().startswith("bearer "):
        return s.split(" ", 1)[1].strip()
    return s


def _auth_error(code: str, message: str, extra: dict | None = None, status_code: int = 401) -> HTTPException:
    detail: dict = {"code": code, "message": message}
    if extra:
        detail.update(extra)
    return HTTPException(status_code=status_code, detail=detail)


def _validate_session_sync(tok: str) -> tuple[dict, dict]:
    """Verify HMAC-signed Cortex App JWT and verify live session state in IAMDatabase."""
    claims = verify_app_jwt(tok, expected_type="CORTEX_APP")
    if not claims:
        raise _auth_error("INVALID_TOKEN", "Invalid or expired session token. Please sign in at /login.")

    sid = str(claims.get("sid") or "")
    if not sid:
        raise _auth_error("INVALID_TOKEN", "Missing session ID. Please sign in again.")

    db = get_iam_db()
    sess = db.get_session(sid)
    if not sess:
        # On Vercel without Postgres (DATABASE_URL unset), parallel requests hit separate ephemeral /tmp
        # serverless instances. Allow verified HMAC-signed SUPER_ADMIN JWT so /admin never bounces out
        # while the operator attaches a persistent DATABASE_URL.
        if claims.get("role") == "SUPER_ADMIN" and not db.is_postgres and os.getenv("VERCEL"):
            return claims, {
                "sid": sid,
                "user_id": int(claims.get("userId") or 1),
                "phone": str(claims.get("phone") or "super_user"),
                "full_name": str(claims.get("fullName") or "Super Administrator"),
                "role": "SUPER_ADMIN",
                "status": "ACTIVE",
                "user_active": 1,
                "customer_id": None,
                "customer_name": "Super Admin Console",
                "customer_code": "ADMIN",
                "customer_active": 1,
                "beta_username": "",
                "beta_jwt": "",
                "beta_jwt_exp": 0.0,
            }
        raise _auth_error("SESSION_NOT_FOUND", "Session not found. Please sign in again.")

    status = str(sess.get("status") or "")
    if status == "REVOKED":
        reason = str(sess.get("revoke_reason") or "SESSION_REVOKED")
        if reason == "LICENSE_CONFLICT":
            raise _auth_error(
                "LICENSE_CONFLICT",
                "License Error: Your phone number signed in on another device. Only 1 active session is permitted per user.",
                extra={"evictedAtIst": _fmt_ist(sess.get("ended_at"))},
            )
        if reason == "ACCOUNT_DISABLED":
            raise _auth_error("ACCOUNT_DISABLED", "Your user account has been disabled by the administrator.")
        if reason == "CUSTOMER_SUSPENDED":
            raise _auth_error("CUSTOMER_SUSPENDED", "This customer workspace has been suspended by the administrator.")
        if reason == "ADMIN_FORCE_LOGOUT":
            raise _auth_error("ADMIN_FORCE_LOGOUT", "Your session was ended by the Super Administrator.")
        raise _auth_error(reason, "Your session has been revoked. Please sign in again.")

    if status != "ACTIVE":
        raise _auth_error("SESSION_ENDED", "Session has ended. Please sign in again.")

    if not sess.get("user_active"):
        raise _auth_error("ACCOUNT_DISABLED", "Your user account has been disabled by the administrator.")

    if sess.get("role") != "SUPER_ADMIN" and sess.get("customer_id") is not None and not sess.get("customer_active"):
        raise _auth_error("CUSTOMER_SUSPENDED", "This customer workspace is currently suspended.")

    return claims, sess


async def require_auth(authorization: Optional[str] = Header(default=None)) -> AuthContext:
    """FastAPI dependency enforcing valid Cortex App JWT + Single-Session License + server-side Beta JWT."""
    tok = extract_bearer_token(authorization)
    if not tok:
        if _allow_env_fallback():
            return AuthContext(authorization=None, tenant="WCLAdmin", is_wcl=True, exp=0.0)
        raise _auth_error("AUTH_REQUIRED", "Authentication required. Please sign in at /login.")

    claims, sess = _validate_session_sync(tok)
    role = str(sess.get("role") or "STANDARD")
    beta_jwt = sess.get("beta_jwt") or ""
    beta_exp = float(sess.get("beta_jwt_exp") or 0.0)

    # Auto-refresh server-side Beta JWT transparently if close to expiry (end-user never sees Beta creds!)
    if role != "SUPER_ADMIN" and sess.get("customer_id") is not None:
        if (not beta_jwt or (beta_exp and beta_exp <= time.time() + 180)) and _BETA_CLIENT is not None:
            db = get_iam_db()
            cust = db.get_customer_internal(int(sess["customer_id"]))
            if cust and cust.get("beta_username") and cust.get("betaPassword"):
                try:
                    res = await _BETA_CLIENT.login(cust["beta_username"], cust["betaPassword"], cache=False)
                    new_tok = str(res.get("token") or "")
                    if new_tok:
                        beta_jwt = new_tok
                        b_claims = decode_jwt_payload(new_tok) or {}
                        beta_exp = float(b_claims.get("exp") or (time.time() + 43200))
                        db.update_session_beta_token(sess["sid"], beta_jwt, beta_exp)
                except Exception:
                    pass

    beta_tenant = str(sess.get("beta_username") or sess.get("customer_code") or sess.get("phone") or "user").strip()
    return AuthContext(
        authorization=(f"Bearer {beta_jwt}" if beta_jwt else None),
        tenant=beta_tenant,
        is_wcl=("wcl" in beta_tenant.lower() or "wcl" in str(sess.get("customer_code") or "").lower()),
        exp=float(claims.get("exp") or 0.0),
        sid=str(sess["sid"]),
        user_id=int(sess["user_id"]),
        phone=str(sess.get("phone") or ""),
        full_name=str(sess.get("full_name") or ""),
        role=role,
        customer_id=int(sess["customer_id"]) if sess.get("customer_id") is not None else None,
        customer_name=str(sess.get("customer_name") or ""),
        customer_code=str(sess.get("customer_code") or ""),
    )


async def require_super_admin(authorization: Optional[str] = Header(default=None)) -> AuthContext:
    """FastAPI dependency strictly allowing only authenticated SUPER_ADMIN sessions."""
    ctx = await require_auth(authorization)
    if ctx.role != "SUPER_ADMIN":
        raise _auth_error("FORBIDDEN", "Super Administrator privileges are required.", status_code=403)
    return ctx
