"""Authentication & tenant scoping helpers for Cortex-F BFF."""
from __future__ import annotations

import os
import time
from dataclasses import dataclass
from typing import Optional

from fastapi import Header, HTTPException

from app.cognecto_client import decode_jwt_payload


@dataclass(frozen=True)
class AuthContext:
    authorization: Optional[str]
    tenant: str
    is_wcl: bool
    exp: float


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


def require_auth(authorization: Optional[str] = Header(default=None)) -> AuthContext:
    """FastAPI dependency enforcing valid non-expired Bearer JWT on /api/cortex/*."""
    tok = extract_bearer_token(authorization)
    if not tok:
        if _allow_env_fallback():
            return AuthContext(authorization=None, tenant="WCLAdmin", is_wcl=True, exp=0.0)
        raise HTTPException(
            status_code=401,
            detail="Authentication required. Please sign in at /login.",
        )

    claims = decode_jwt_payload(tok)
    if not claims:
        raise HTTPException(status_code=401, detail="Invalid Bearer JWT format.")

    exp = float(claims.get("exp") or 0)
    if exp and exp <= time.time():
        raise HTTPException(status_code=401, detail="Session token expired. Please sign in again.")

    tenant = str(claims.get("userName") or claims.get("sub") or "user").strip()
    auth_header = f"Bearer {tok}"
    return AuthContext(
        authorization=auth_header,
        tenant=tenant,
        is_wcl=("wcl" in tenant.lower()),
        exp=exp,
    )
