"""FastAPI APIRouter for Cortex-F Super Admin, Customer Management, Phone Auth, License Control & Activity Tracking."""
from __future__ import annotations

import asyncio
import csv
import io
import time
from typing import Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from fastapi.responses import StreamingResponse

from app.cognecto_client import CognectoClient, decode_jwt_payload
from core.auth import AuthContext, extract_bearer_token, get_iam_db, require_auth, require_super_admin
from core.crypto import normalize_phone, sign_app_jwt, verify_app_jwt
from core.geocoder import reverse_geocode_coords
from core.schemas import (
    CustomerCreateRequest,
    CustomerUpdateRequest,
    GeoDeniedRequest,
    LoginRequest,
    PageEventRequest,
    SelectCustomerRequest,
    UserCreateRequest,
    UserUpdateRequest,
)


def _client_ip(request: Request) -> str:
    fwd = request.headers.get("x-forwarded-for") or request.headers.get("x-real-ip") or ""
    if fwd:
        return fwd.split(",")[0].strip()
    return request.client.host if request.client else ""


def _user_agent(request: Request) -> str:
    return (request.headers.get("user-agent") or "")[:300]


def build_iam_router(beta_client: CognectoClient) -> APIRouter:
    router = APIRouter()

    async def _complete_customer_login(
        *,
        user: dict,
        customer_id: int,
        geo: dict,
        ip: str,
        ua: str,
    ) -> dict:
        db = get_iam_db()
        cust = db.get_customer_internal(int(customer_id))
        if not cust or not cust.get("isActive"):
            raise HTTPException(
                status_code=403,
                detail={"code": "CUSTOMER_SUSPENDED", "message": "Selected customer workspace is inactive or suspended."},
            )

        # Authenticate server-side to Cognecto Beta (credentials NEVER leave the server!)
        try:
            beta_res = await beta_client.login(cust["beta_username"], cust["betaPassword"], cache=False)
        except HTTPException as exc:
            db.log_audit_event(
                event_type="BETA_AUTH_FAILED",
                user_id=user["id"],
                phone=user["phone"],
                full_name=user["full_name"],
                customer_id=cust["id"],
                customer_name=cust["name"],
                sid=None,
                ip_address=ip,
                user_agent=ua,
                lat=geo.get("lat"),
                lon=geo.get("lon"),
                accuracy_m=geo.get("accuracyM"),
                meta={"betaStatus": exc.status_code, "detail": str(exc.detail)[:200]},
            )
            raise HTTPException(
                status_code=502,
                detail={
                    "code": "BETA_AUTH_FAILED",
                    "message": f"Upstream Beta login failed for customer '{cust['name']}'. Please ask Super Admin to verify Beta credentials.",
                },
            ) from exc

        beta_jwt = str(beta_res.get("token") or "")
        b_claims = decode_jwt_payload(beta_jwt) or {}
        beta_exp = float(b_claims.get("exp") or (time.time() + 43200))

        # Resolve human-readable place name (cached by ~110m grid in DB so repeat logins take 0ms)
        loc_label = ""
        if geo.get("lat") is not None and geo.get("lon") is not None:
            try:
                loc_label, _ = await reverse_geocode_coords(float(geo["lat"]), float(geo["lon"]), db=db)
            except Exception:
                loc_label = ""

        # Atomically create session and EVICT any prior active session (Single-User License Policy!)
        sid, evicted_cnt = db.create_session_evicting_prior(
            user_id=user["id"],
            phone=user["phone"],
            full_name=user["full_name"],
            customer_id=cust["id"],
            customer_name=cust["name"],
            beta_jwt=beta_jwt,
            beta_jwt_exp=beta_exp,
            ip_address=ip,
            user_agent=ua,
            lat=geo.get("lat"),
            lon=geo.get("lon"),
            accuracy_m=geo.get("accuracyM"),
            location_label=loc_label,
            evict_prior=True,
        )

        app_jwt = sign_app_jwt(
            {
                "sid": sid,
                "userId": user["id"],
                "phone": user["phone"],
                "fullName": user["full_name"],
                "role": user["role"],
                "customerId": cust["id"],
                "customerName": cust["name"],
                "customerCode": cust["code"],
                "betaTenant": cust["beta_username"],
            },
            ttl_sec=86400,
            token_type="CORTEX_APP",
        )
        return {
            "status": "OK",
            "token": app_jwt,
            "evictedPriorCount": evicted_cnt,
            "redirectTo": "/",
            "user": {
                "id": user["id"],
                "phone": user["phone"],
                "fullName": user["full_name"],
                "role": user["role"],
            },
            "customer": {
                "id": cust["id"],
                "name": cust["name"],
                "code": cust["code"],
                "dieselRateInr": float(cust.get("diesel_rate_inr") or 98.38),
            },
        }

    # ------------------------------------------------------------------
    # Authentication Endpoints (Super Admin + Phone/Passcode + QA Picker)
    # ------------------------------------------------------------------
    @router.post("/api/cortex/auth/login")
    async def cortex_login(body: LoginRequest, request: Request):
        db = get_iam_db()
        ip = _client_ip(request)
        ua = _user_agent(request)
        geo_dict = body.geo.model_dump() if body.geo else None

        user = db.get_user_by_phone(body.username)

        # 1. Super Admin branch (best-effort GPS, never locks admin out)
        if user and user.get("role") == "SUPER_ADMIN":
            if not db.verify_user_passcode(user, body.password):
                db.log_audit_event(
                    event_type="LOGIN_FAILED",
                    user_id=user["id"],
                    phone=user["phone"],
                    full_name=user["full_name"],
                    customer_id=None,
                    customer_name=None,
                    sid=None,
                    ip_address=ip,
                    user_agent=ua,
                    lat=geo_dict["lat"] if geo_dict else None,
                    lon=geo_dict["lon"] if geo_dict else None,
                    accuracy_m=geo_dict.get("accuracyM") if geo_dict else None,
                    meta={"reason": "invalid_super_admin_password"},
                )
                raise HTTPException(
                    status_code=401,
                    detail={"code": "INVALID_CREDENTIALS", "message": "Invalid Super Admin password."},
                )
            sid, _ = db.create_session_evicting_prior(
                user_id=user["id"],
                phone=user["phone"],
                full_name=user["full_name"],
                customer_id=None,
                customer_name="Super Admin Console",
                beta_jwt=None,
                beta_jwt_exp=None,
                ip_address=ip,
                user_agent=ua,
                lat=geo_dict["lat"] if geo_dict else None,
                lon=geo_dict["lon"] if geo_dict else None,
                accuracy_m=geo_dict.get("accuracyM") if geo_dict else None,
                evict_prior=False,
            )
            app_jwt = sign_app_jwt(
                {
                    "sid": sid,
                    "userId": user["id"],
                    "phone": user["phone"],
                    "fullName": user["full_name"],
                    "role": "SUPER_ADMIN",
                },
                ttl_sec=86400,
                token_type="CORTEX_APP",
            )
            return {
                "status": "OK",
                "token": app_jwt,
                "redirectTo": "/admin",
                "user": {
                    "id": user["id"],
                    "phone": user["phone"],
                    "fullName": user["full_name"],
                    "role": "SUPER_ADMIN",
                },
                "customer": None,
            }

        # 2. End-user branch: STRICT SERVER-SIDE GEOLOCATION GATE
        norm_phone = normalize_phone(body.username)
        if geo_dict is None:
            db.log_audit_event(
                event_type="GEO_DENIED",
                user_id=user["id"] if user else None,
                phone=norm_phone or body.username,
                full_name=user["full_name"] if user else "",
                customer_id=None,
                customer_name=None,
                sid=None,
                ip_address=ip,
                user_agent=ua,
                lat=None,
                lon=None,
                accuracy_m=None,
                meta={"reason": "server_geo_missing"},
            )
            raise HTTPException(
                status_code=400,
                detail={
                    "code": "GEO_REQUIRED",
                    "message": "Live GPS location is mandatory to sign in. Please enable Location permission and try again.",
                },
            )

        if not user or not db.verify_user_passcode(user, body.password):
            db.log_audit_event(
                event_type="LOGIN_FAILED",
                user_id=user["id"] if user else None,
                phone=norm_phone or body.username,
                full_name=user["full_name"] if user else "",
                customer_id=None,
                customer_name=None,
                sid=None,
                ip_address=ip,
                user_agent=ua,
                lat=geo_dict["lat"],
                lon=geo_dict["lon"],
                accuracy_m=geo_dict.get("accuracyM"),
                meta={"reason": "invalid_phone_or_passcode"},
            )
            raise HTTPException(
                status_code=401,
                detail={"code": "INVALID_CREDENTIALS", "message": "Invalid phone number or passcode."},
            )

        if not user.get("isActive"):
            db.log_audit_event(
                event_type="LOGIN_FAILED",
                user_id=user["id"],
                phone=user["phone"],
                full_name=user["full_name"],
                customer_id=None,
                customer_name=None,
                sid=None,
                ip_address=ip,
                user_agent=ua,
                lat=geo_dict["lat"],
                lon=geo_dict["lon"],
                accuracy_m=geo_dict.get("accuracyM"),
                meta={"reason": "account_disabled"},
            )
            raise HTTPException(
                status_code=401,
                detail={"code": "ACCOUNT_DISABLED", "message": "This user account has been disabled by the administrator."},
            )

        active_custs = [c for c in (user.get("customers") or []) if c.get("isActive")]
        if not active_custs:
            raise HTTPException(
                status_code=403,
                detail={"code": "NO_ACTIVE_CUSTOMER", "message": "No active customer workspace is assigned to this phone number."},
            )

        # Multi-account QA user: ask which customer to enter BEFORE entering the app!
        if len(active_custs) > 1:
            pre_token = sign_app_jwt(
                {
                    "userId": user["id"],
                    "phone": user["phone"],
                    "geo": geo_dict,
                },
                ttl_sec=180,
                token_type="CORTEX_PREAUTH",
            )
            return {
                "status": "SELECT_CUSTOMER",
                "preAuthToken": pre_token,
                "user": {
                    "id": user["id"],
                    "phone": user["phone"],
                    "fullName": user["full_name"],
                    "role": user["role"],
                },
                "customers": [
                    {
                        "id": c["id"],
                        "name": c["name"],
                        "code": c["code"],
                        "dieselRateInr": c["dieselRateInr"],
                    }
                    for c in active_custs
                ],
            }

        # Single-customer user: complete login immediately
        return await _complete_customer_login(
            user=user,
            customer_id=active_custs[0]["id"],
            geo=geo_dict,
            ip=ip,
            ua=ua,
        )

    @router.post("/api/cortex/auth/select-customer")
    async def cortex_select_customer(body: SelectCustomerRequest, request: Request):
        claims = verify_app_jwt(body.preAuthToken, expected_type="CORTEX_PREAUTH")
        if not claims:
            raise HTTPException(
                status_code=401,
                detail={"code": "PREAUTH_EXPIRED", "message": "Customer selection timed out. Please sign in again."},
            )
        geo_dict = body.geo.model_dump() if body.geo else claims.get("geo")
        if not isinstance(geo_dict, dict) or geo_dict.get("lat") is None or geo_dict.get("lon") is None:
            raise HTTPException(
                status_code=400,
                detail={"code": "GEO_REQUIRED", "message": "Live GPS location is mandatory to sign in."},
            )
        db = get_iam_db()
        user = db.get_user_by_id(int(claims["userId"]))
        if not user or not user.get("isActive"):
            raise HTTPException(
                status_code=401,
                detail={"code": "ACCOUNT_DISABLED", "message": "User account is inactive."},
            )
        allowed_ids = {c["id"] for c in (user.get("customers") or []) if c.get("isActive")}
        if int(body.customerId) not in allowed_ids:
            raise HTTPException(
                status_code=403,
                detail={"code": "CUSTOMER_NOT_ASSIGNED", "message": "You do not have access to this customer workspace."},
            )
        return await _complete_customer_login(
            user=user,
            customer_id=int(body.customerId),
            geo=geo_dict,
            ip=_client_ip(request),
            ua=_user_agent(request),
        )

    @router.post("/api/cortex/auth/logout")
    async def cortex_logout(request: Request, auth: AuthContext = Depends(require_auth)):
        db = get_iam_db()
        if auth.sid:
            db.logout_session(auth.sid, ip_address=_client_ip(request), user_agent=_user_agent(request))
        return {"ok": True}

    @router.get("/api/cortex/auth/me")
    async def cortex_me(auth: AuthContext = Depends(require_auth)):
        return {
            "sid": auth.sid,
            "user": {
                "id": auth.user_id,
                "phone": auth.phone,
                "fullName": auth.full_name,
                "role": auth.role,
            },
            "customer": {
                "id": auth.customer_id,
                "name": auth.customer_name,
                "code": auth.customer_code,
            } if auth.customer_id is not None else None,
        }

    # ------------------------------------------------------------------
    # Activity, Heartbeat & Dwell-Time Tracking Endpoints
    # ------------------------------------------------------------------
    @router.post("/api/cortex/activity/page-enter")
    async def activity_page_enter(body: PageEventRequest, auth: AuthContext = Depends(require_auth)):
        if auth.sid:
            get_iam_db().record_page_enter(
                sid=auth.sid,
                user_id=auth.user_id,
                customer_id=auth.customer_id,
                page=body.page,
                context=body.context,
            )
        return {"ok": True}

    @router.post("/api/cortex/activity/heartbeat")
    async def activity_heartbeat(body: PageEventRequest, auth: AuthContext = Depends(require_auth)):
        if auth.sid:
            get_iam_db().record_heartbeat(
                sid=auth.sid,
                user_id=auth.user_id,
                customer_id=auth.customer_id,
                page=body.page,
                active_delta_sec=body.activeDeltaSec,
                context=body.context,
            )
        return {"ok": True, "sid": auth.sid}

    @router.post("/api/cortex/activity/page-exit")
    async def activity_page_exit(body: PageEventRequest, authorization: Optional[str] = Header(default=None)):
        # Supports navigator.sendBeacon (token inside JSON body) as well as Authorization header
        tok = extract_bearer_token(authorization) or (body.token or "").strip()
        claims = verify_app_jwt(tok, expected_type="CORTEX_APP") if tok else None
        if claims and claims.get("sid"):
            get_iam_db().record_page_exit(sid=str(claims["sid"]), active_delta_sec=body.activeDeltaSec)
        return {"ok": True}

    @router.post("/api/cortex/activity/geo-denied")
    async def activity_geo_denied(body: GeoDeniedRequest, request: Request):
        norm = normalize_phone(body.phone) if body.phone else ""
        db = get_iam_db()
        u = db.get_user_by_phone(norm) if norm else None
        db.log_audit_event(
            event_type="GEO_DENIED",
            user_id=u["id"] if u else None,
            phone=norm or body.phone[:32],
            full_name=u["full_name"] if u else "",
            customer_id=None,
            customer_name=None,
            sid=None,
            ip_address=_client_ip(request),
            user_agent=_user_agent(request),
            lat=None,
            lon=None,
            accuracy_m=None,
            meta={"reason": body.reason},
        )
        return {"ok": True}

    # ------------------------------------------------------------------
    # Super Admin Console APIs (Strictly require_super_admin -> 403 otherwise)
    # ------------------------------------------------------------------
    @router.get("/api/cortex/admin/overview")
    async def admin_overview(auth: AuthContext = Depends(require_super_admin)):
        db = get_iam_db()
        customers = db.list_customers()
        users = db.list_users()
        active_sessions = db.get_active_sessions()
        audits = db.get_audit_events(limit=300)
        return {
            "admin": {"phone": auth.phone, "fullName": auth.full_name},
            "storage": db.storage_info(),
            "kpis": {
                "totalCustomers": len(customers),
                "activeCustomers": sum(1 for c in customers if c["isActive"]),
                "totalUsers": len(users),
                "activeUsers": sum(1 for u in users if u["isActive"]),
                "qaMultiUsers": sum(1 for u in users if len(u["customers"]) > 1),
                "onlineNow": len(active_sessions),
                "licenseConflicts": sum(1 for a in audits if a["eventType"] == "LICENSE_CONFLICT_EVICTED"),
                "geoDenials": sum(1 for a in audits if a["eventType"] == "GEO_DENIED"),
                "failedLogins": sum(1 for a in audits if a["eventType"] == "LOGIN_FAILED"),
            },
        }

    # --- Customers ---
    @router.get("/api/cortex/admin/customers")
    async def admin_list_customers(auth: AuthContext = Depends(require_super_admin)):
        return {"customers": get_iam_db().list_customers()}

    @router.post("/api/cortex/admin/customers")
    async def admin_create_customer(body: CustomerCreateRequest, auth: AuthContext = Depends(require_super_admin)):
        try:
            cust = get_iam_db().create_customer(
                name=body.name,
                code=body.code,
                beta_username=body.betaUsername,
                beta_password=body.betaPassword,
                diesel_rate_inr=body.dieselRateInr,
            )
            return {"customer": cust}
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @router.put("/api/cortex/admin/customers/{customer_id}")
    async def admin_update_customer(
        customer_id: int,
        body: CustomerUpdateRequest,
        auth: AuthContext = Depends(require_super_admin),
    ):
        try:
            cust = get_iam_db().update_customer(
                customer_id,
                name=body.name,
                code=body.code,
                beta_username=body.betaUsername,
                beta_password=body.betaPassword,
                diesel_rate_inr=body.dieselRateInr,
                is_active=body.isActive,
            )
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        if not cust:
            raise HTTPException(status_code=404, detail="Customer not found")
        return {"customer": cust}

    @router.delete("/api/cortex/admin/customers/{customer_id}")
    async def admin_delete_customer(customer_id: int, auth: AuthContext = Depends(require_super_admin)):
        if not get_iam_db().delete_customer(customer_id):
            raise HTTPException(status_code=404, detail="Customer not found")
        return {"deleted": True}

    @router.post("/api/cortex/admin/customers/{customer_id}/test-beta")
    async def admin_test_customer_beta(customer_id: int, auth: AuthContext = Depends(require_super_admin)):
        cust = get_iam_db().get_customer_internal(customer_id)
        if not cust:
            raise HTTPException(status_code=404, detail="Customer not found")
        try:
            res = await beta_client.login(cust["beta_username"], cust["betaPassword"], cache=False)
            tok = str(res.get("token") or "")
            assets = await beta_client.request("GET", "/omnicomm/omnicomm-asset", incoming_auth=f"Bearer {tok}")
            cnt = len(assets) if isinstance(assets, list) else 0
            return {
                "connected": True,
                "customerName": cust["name"],
                "betaUsername": cust["beta_username"],
                "assetCount": cnt,
            }
        except Exception as exc:
            return {
                "connected": False,
                "customerName": cust["name"],
                "betaUsername": cust["beta_username"],
                "assetCount": 0,
                "error": str(exc)[:220],
            }

    # --- Users ---
    @router.get("/api/cortex/admin/users")
    async def admin_list_users(auth: AuthContext = Depends(require_super_admin)):
        return {"users": get_iam_db().list_users()}

    @router.post("/api/cortex/admin/users")
    async def admin_create_user(body: UserCreateRequest, auth: AuthContext = Depends(require_super_admin)):
        try:
            user, actual_pass = get_iam_db().create_user(
                full_name=body.fullName,
                phone=body.phone,
                customer_ids=body.customerIds,
                passcode=body.passcode,
                role=body.role,
            )
            return {"user": user, "defaultPasscode": actual_pass}
        except ValueError as exc:
            status = 409 if "already registered" in str(exc).lower() else 422
            raise HTTPException(status_code=status, detail=str(exc)) from exc

    @router.put("/api/cortex/admin/users/{user_id}")
    async def admin_update_user(
        user_id: int,
        body: UserUpdateRequest,
        auth: AuthContext = Depends(require_super_admin),
    ):
        try:
            user = get_iam_db().update_user(
                user_id,
                full_name=body.fullName,
                phone=body.phone,
                customer_ids=body.customerIds,
                passcode=body.passcode,
                role=body.role,
                is_active=body.isActive,
            )
        except ValueError as exc:
            status = 409 if "already registered" in str(exc).lower() else 422
            raise HTTPException(status_code=status, detail=str(exc)) from exc
        if not user:
            raise HTTPException(status_code=404, detail="User not found")
        return {"user": user}

    @router.post("/api/cortex/admin/users/{user_id}/reset-passcode")
    async def admin_reset_user_passcode(user_id: int, auth: AuthContext = Depends(require_super_admin)):
        ok, new_pass = get_iam_db().reset_user_passcode_to_last4(user_id)
        if not ok:
            raise HTTPException(status_code=404, detail="User not found")
        return {"ok": True, "passcode": new_pass}

    @router.post("/api/cortex/admin/users/{user_id}/force-logout")
    async def admin_force_logout_user(user_id: int, auth: AuthContext = Depends(require_super_admin)):
        revoked = get_iam_db().force_logout_user(user_id, admin_name=auth.phone)
        return {"ok": True, "revokedSessions": revoked}

    # --- Activity, Live Sessions, 20+ User History & Dwell Analytics ---
    async def _backfill_missing_geos(db) -> None:
        try:
            missing = db.get_missing_location_coords(limit=10)
            if not missing:
                return
            resolved = await asyncio.gather(
                *[reverse_geocode_coords(lat, lon, db=db) for lat, lon in missing],
                return_exceptions=True,
            )
            for (lat, lon), res in zip(missing, resolved):
                if isinstance(res, tuple) and res[0]:
                    db.backfill_location_label(lat, lon, res[0])
        except Exception:
            pass

    @router.get("/api/cortex/admin/activity/sessions")
    async def admin_active_sessions(auth: AuthContext = Depends(require_super_admin)):
        db = get_iam_db()
        await _backfill_missing_geos(db)
        return {"sessions": db.get_active_sessions()}

    @router.get("/api/cortex/admin/activity/users-summary")
    async def admin_users_activity_summary(
        days: int = Query(default=30, ge=0, le=365),
        customerId: Optional[int] = Query(default=None),
        status: str = Query(default="ALL"),
        search: Optional[str] = Query(default=None),
        auth: AuthContext = Depends(require_super_admin),
    ):
        db = get_iam_db()
        await _backfill_missing_geos(db)
        return {
            "days": days,
            "users": db.get_users_activity_summary(
                days=days,
                customer_id=customerId,
                status=status,
                search=search,
            ),
        }

    @router.get("/api/cortex/admin/activity/user-detail/{user_id}")
    async def admin_user_activity_detail(
        user_id: int,
        days: int = Query(default=30, ge=0, le=365),
        auth: AuthContext = Depends(require_super_admin),
    ):
        db = get_iam_db()
        await _backfill_missing_geos(db)
        detail = db.get_user_activity_detail(user_id, days=days)
        if not detail:
            raise HTTPException(status_code=404, detail="User not found")
        return {"days": days, **detail}

    @router.get("/api/cortex/admin/activity/audit-log")
    async def admin_audit_log(
        limit: int = Query(default=200, ge=1, le=1000),
        userId: Optional[int] = Query(default=None),
        customerId: Optional[int] = Query(default=None),
        eventType: Optional[str] = Query(default=None),
        search: Optional[str] = Query(default=None),
        auth: AuthContext = Depends(require_super_admin),
    ):
        db = get_iam_db()
        await _backfill_missing_geos(db)
        return {
            "events": db.get_audit_events(
                limit=limit,
                user_id=userId,
                customer_id=customerId,
                event_type=eventType,
                search=search,
            )
        }

    @router.get("/api/cortex/admin/activity/page-dwell")
    async def admin_page_dwell(
        userId: Optional[int] = Query(default=None),
        customerId: Optional[int] = Query(default=None),
        limit: int = Query(default=200, ge=1, le=500),
        auth: AuthContext = Depends(require_super_admin),
    ):
        db = get_iam_db()
        await _backfill_missing_geos(db)
        return db.get_page_dwell_analytics(
            user_id=userId,
            customer_id=customerId,
            limit_visits=limit,
        )

    @router.get("/api/cortex/admin/activity/export-csv")
    async def admin_export_activity_csv(
        kind: str = Query(default="audit", pattern="^(audit|dwell|user)$"),
        userId: Optional[int] = Query(default=None),
        days: int = Query(default=30, ge=0, le=365),
        auth: AuthContext = Depends(require_super_admin),
    ):
        db = get_iam_db()
        buf = io.StringIO()
        w = csv.writer(buf)
        if kind == "user" and userId is not None:
            detail = db.get_user_activity_detail(userId, days=days)
            if not detail:
                raise HTTPException(status_code=404, detail="User not found")
            u = detail["user"]
            w.writerow(["User", "Phone", "Session Login IST", "Session End IST", "Status", "Customer", "Location", "Lat", "Lon", "Device", "IP", "Page", "Context", "Page Entered IST", "Page Stayed (s)"])
            for s in detail["sessions"]:
                trails = s["pageTrail"] or [{"page": "—", "context": "", "enteredAtIst": s["loginAtIst"], "durationSec": s["durationSec"]}]
                for pv in trails:
                    w.writerow([
                        u["fullName"], u["phone"], s["loginAtIst"], s["endedAtIst"] or "ACTIVE",
                        s["revokeReason"] or s["status"], s["customerName"], s["locationLabel"],
                        s["lat"] if s["lat"] is not None else "", s["lon"] if s["lon"] is not None else "",
                        s["device"], s["ipAddress"], pv["page"], pv["context"], pv["enteredAtIst"], pv["durationSec"],
                    ])
            fname = f"cortex_f_user_{u['phone']}_history.csv"
        elif kind == "dwell":
            data = db.get_page_dwell_analytics(limit_visits=500)
            w.writerow(["Entered IST", "Exited IST", "Duration (s)", "User", "Phone", "Customer", "Page", "Context", "Location", "Lat", "Lon", "Device", "IP"])
            for v in data["recentVisits"]:
                w.writerow([
                    v["enteredAtIst"], v["exitedAtIst"] or "ACTIVE", v["durationSec"],
                    v["fullName"], v["phone"], v["customerName"], v["page"], v["context"], v["locationLabel"],
                    v["lat"] if v["lat"] is not None else "", v["lon"] if v["lon"] is not None else "", v["device"], v["ipAddress"],
                ])
            fname = "cortex_f_page_dwell_activity.csv"
        else:
            events = db.get_audit_events(limit=1000)
            w.writerow(["Timestamp IST", "Event", "User", "Phone", "Customer", "Location", "Lat", "Lon", "Accuracy (m)", "Device", "IP", "Session ID", "Meta"])
            for e in events:
                w.writerow([
                    e["createdAtIst"], e["eventType"], e["fullName"], e["phone"], e["customerName"], e["locationLabel"],
                    e["lat"] if e["lat"] is not None else "", e["lon"] if e["lon"] is not None else "",
                    e["accuracyM"] if e["accuracyM"] is not None else "", e["device"], e["ipAddress"], e["sid"], e["meta"],
                ])
            fname = "cortex_f_security_audit_log.csv"

        buf.seek(0)
        return StreamingResponse(
            iter([buf.getvalue()]),
            media_type="text/csv",
            headers={"Content-Disposition": f'attachment; filename="{fname}"'},
        )

    return router
