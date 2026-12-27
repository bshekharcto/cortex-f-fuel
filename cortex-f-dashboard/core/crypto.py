"""Cryptographic helpers for Cortex-F IAM: passcode hashing, App JWT signing, and Beta credential encryption."""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import time
from typing import Any

from cryptography.fernet import Fernet, InvalidToken

_PBKDF2_ITERS = 200_000


def _master_secret_bytes() -> bytes:
    raw = (
        os.getenv("CORTEX_MASTER_KEY")
        or os.getenv("CORTEX_SESSION_SECRET")
        or "cortex-f-local-dev-master-key-change-in-production"
    )
    return raw.encode("utf-8")


def _fernet() -> Fernet:
    digest = hashlib.sha256(_master_secret_bytes() + b":fernet-v1").digest()
    return Fernet(base64.urlsafe_b64encode(digest))


def _jwt_hmac_key() -> bytes:
    return hashlib.sha256(_master_secret_bytes() + b":jwt-hs256-v1").digest()


def normalize_phone(raw: str) -> str:
    """Normalize phone number to clean digits (strips +91 / 91 prefix for 12-digit Indian mobiles)."""
    s = (raw or "").strip()
    if s.lower() == "super_user":
        return "super_user"
    digits = re.sub(r"\D+", "", s)
    if len(digits) == 12 and digits.startswith("91"):
        digits = digits[2:]
    elif len(digits) == 11 and digits.startswith("0"):
        digits = digits[1:]
    return digits


def default_passcode_from_phone(phone: str) -> str:
    norm = normalize_phone(phone)
    if len(norm) < 4:
        raise ValueError("Phone number must contain at least 4 digits.")
    return norm[-4:]


def hash_secret(secret: str) -> str:
    salt = secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", secret.encode("utf-8"), bytes.fromhex(salt), _PBKDF2_ITERS)
    return f"pbkdf2_sha256${_PBKDF2_ITERS}${salt}${dk.hex()}"


def verify_secret(secret: str, stored_hash: str) -> bool:
    try:
        scheme, iters_s, salt, expected_hex = (stored_hash or "").split("$", 3)
        if scheme != "pbkdf2_sha256":
            return False
        dk = hashlib.pbkdf2_hmac("sha256", secret.encode("utf-8"), bytes.fromhex(salt), int(iters_s))
        return hmac.compare_digest(dk.hex(), expected_hex)
    except Exception:
        return False


def encrypt_text(plaintext: str) -> str:
    if not plaintext:
        return ""
    return _fernet().encrypt(plaintext.encode("utf-8")).decode("ascii")


def decrypt_text(ciphertext: str) -> str:
    if not ciphertext:
        return ""
    try:
        return _fernet().decrypt(ciphertext.encode("ascii")).decode("utf-8")
    except InvalidToken:
        return ""


def _b64u_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def _b64u_decode(s: str) -> bytes:
    pad = "=" * ((4 - len(s) % 4) % 4)
    return base64.urlsafe_b64decode(s + pad)


def sign_app_jwt(claims: dict[str, Any], ttl_sec: int = 86400, token_type: str = "CORTEX_APP") -> str:
    now = int(time.time())
    header = {"alg": "HS256", "typ": "JWT"}
    body = {
        **claims,
        "iss": "cortex-f",
        "tokenType": token_type,
        "iat": now,
        "exp": now + max(30, int(ttl_sec)),
    }
    h_b64 = _b64u_encode(json.dumps(header, separators=(",", ":")).encode("utf-8"))
    p_b64 = _b64u_encode(json.dumps(body, separators=(",", ":")).encode("utf-8"))
    signing_input = f"{h_b64}.{p_b64}".encode("ascii")
    sig = hmac.new(_jwt_hmac_key(), signing_input, hashlib.sha256).digest()
    return f"{h_b64}.{p_b64}.{_b64u_encode(sig)}"


def verify_app_jwt(token: str, expected_type: str = "CORTEX_APP") -> dict[str, Any] | None:
    try:
        parts = (token or "").strip().split(".")
        if len(parts) != 3:
            return None
        h_b64, p_b64, s_b64 = parts
        signing_input = f"{h_b64}.{p_b64}".encode("ascii")
        expected_sig = hmac.new(_jwt_hmac_key(), signing_input, hashlib.sha256).digest()
        got_sig = _b64u_decode(s_b64)
        if not hmac.compare_digest(expected_sig, got_sig):
            return None
        payload = json.loads(_b64u_decode(p_b64).decode("utf-8"))
        if not isinstance(payload, dict):
            return None
        if payload.get("iss") != "cortex-f" or payload.get("tokenType") != expected_type:
            return None
        if float(payload.get("exp") or 0) <= time.time():
            return None
        return payload
    except Exception:
        return None
