import base64
import json
import os
import time
from typing import Any, Optional

import httpx
from dotenv import load_dotenv
from fastapi import HTTPException

load_dotenv()


def decode_jwt_payload(token: str) -> dict[str, Any]:
    """Decode JWT payload without signature verification (for exp/claims inspection)."""
    try:
        parts = token.split(".")
        if len(parts) < 2:
            return {}
        padded = parts[1] + "=" * (-len(parts[1]) % 4)
        return json.loads(base64.urlsafe_b64decode(padded).decode("utf-8"))
    except Exception:
        return {}


class CognectoClient:
    """Async REST client for the beta.cognecto.com backend (https://api.cognecto.com/api)."""

    def __init__(self) -> None:
        self.base_url = os.getenv("COGNECTO_API_BASE_URL", "https://api.cognecto.com/api").rstrip("/")
        self.username = os.getenv("COGNECTO_USERNAME", "").strip()
        self.password = os.getenv("COGNECTO_PASSWORD", "").strip()
        self.timeout = float(os.getenv("UPSTREAM_TIMEOUT_SECONDS", "60"))

        self._cached_token: Optional[str] = os.getenv("COGNECTO_TOKEN", "").strip() or None
        self._token_exp: float = 0.0
        self._http: Optional[httpx.AsyncClient] = None
        if self._cached_token:
            payload = decode_jwt_payload(self._cached_token)
            self._token_exp = float(payload.get("exp", 0))

    def _get_http(self) -> httpx.AsyncClient:
        if self._http is None or self._http.is_closed:
            self._http = httpx.AsyncClient(
                timeout=self.timeout,
                limits=httpx.Limits(
                    max_connections=40,
                    max_keepalive_connections=20,
                    keepalive_expiry=30.0,
                ),
            )
        return self._http

    async def aclose(self) -> None:
        if self._http is not None and not self._http.is_closed:
            await self._http.aclose()
        self._http = None

    @property
    def auth_configured(self) -> str:
        if self.username and self.password:
            return "env_credentials"
        if self._cached_token:
            return "cached_or_env_token"
        return "per_request_header_only"

    async def login(self, username: str, password: str, cache: bool = True) -> dict[str, Any]:
        """Authenticate against POST /api/auth/login and return token + decoded claims."""
        url = f"{self.base_url}/auth/login"
        http = self._get_http()
        try:
            res = await http.post(
                url,
                json={"username": username, "password": password},
                headers={"Content-Type": "application/json", "Accept": "application/json"},
            )
        except httpx.RequestError as exc:
            raise HTTPException(status_code=502, detail=f"Upstream login unreachable: {exc}") from exc

        if res.status_code != 200:
            detail = self._parse_response(res)
            raise HTTPException(status_code=res.status_code, detail={"upstream_error": detail})

        data = res.json()
        token = data.get("token")
        if not token:
            raise HTTPException(status_code=502, detail="Upstream login succeeded but returned no token")

        payload = decode_jwt_payload(token)
        if cache:
            self._cached_token = token
            self._token_exp = float(payload.get("exp", 0))

        return {
            "token": token,
            "userName": payload.get("userName", username),
            "roles": payload.get("Roles"),
            "sub": payload.get("sub"),
            "exp": payload.get("exp"),
        }

    async def _resolve_token(self, incoming_auth: Optional[str]) -> str:
        # 1. Caller-supplied Authorization header takes precedence
        if incoming_auth:
            return incoming_auth if incoming_auth.lower().startswith("bearer ") else f"Bearer {incoming_auth}"

        # 2. Reuse cached token if valid (with 60s buffer)
        now = time.time()
        if self._cached_token and (self._token_exp == 0 or self._token_exp - 60 > now):
            return f"Bearer {self._cached_token}"

        # 3. Auto-login using .env credentials
        if self.username and self.password:
            auth = await self.login(self.username, self.password, cache=True)
            return f"Bearer {auth['token']}"

        raise HTTPException(
            status_code=401,
            detail=(
                "No Cognecto token available. Pass 'Authorization: Bearer <jwt>', "
                "call POST /api/v1/auth/login first, or set COGNECTO_USERNAME & COGNECTO_PASSWORD in .env."
            ),
        )

    @staticmethod
    def _parse_response(res: httpx.Response) -> Any:
        if res.status_code == 204 or not res.content:
            return None
        ctype = res.headers.get("content-type", "")
        if "application/json" in ctype:
            try:
                return res.json()
            except ValueError:
                return res.text
        return res.text

    async def request(
        self,
        method: str,
        path: str,
        *,
        params: Optional[dict[str, Any]] = None,
        json_body: Optional[Any] = None,
        incoming_auth: Optional[str] = None,
    ) -> Any:
        """Send an authenticated request to Cognecto API with automatic 401 token refresh."""
        clean_path = "/" + path.lstrip("/")
        url = f"{self.base_url}{clean_path}"
        auth_header = await self._resolve_token(incoming_auth)

        # Strip None query params
        clean_params = {k: v for k, v in (params or {}).items() if v is not None}

        http = self._get_http()
        res = await self._send(http, method, url, auth_header, clean_params, json_body)

        # Retry once with a fresh login if using server-side .env credentials
        if res.status_code == 401 and not incoming_auth and self.username and self.password:
            self._cached_token = None
            auth_header = await self._resolve_token(None)
            res = await self._send(http, method, url, auth_header, clean_params, json_body)

        parsed = self._parse_response(res)
        if res.status_code >= 400:
            raise HTTPException(
                status_code=res.status_code,
                detail={"upstream_path": clean_path, "upstream_status": res.status_code, "response": parsed},
            )
        return parsed

    @staticmethod
    async def _send(
        client: httpx.AsyncClient,
        method: str,
        url: str,
        auth_header: str,
        params: dict[str, Any],
        json_body: Optional[Any],
    ) -> httpx.Response:
        headers = {
            "Authorization": auth_header,
            "Accept": "application/json, text/plain, */*",
            "Content-Type": "application/json",
        }
        try:
            return await client.request(
                method=method.upper(),
                url=url,
                params=params or None,
                json=json_body,
                headers=headers,
            )
        except httpx.TimeoutException as exc:
            raise HTTPException(status_code=504, detail=f"Upstream request timed out: {url}") from exc
        except httpx.RequestError as exc:
            raise HTTPException(status_code=502, detail=f"Upstream request failed: {exc}") from exc
