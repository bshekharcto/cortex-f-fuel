"""Comprehensive 24-case test suite for Cortex-F Super Admin, Customer/User IAM, Geo Gate, License Eviction & Activity Tracking."""
from __future__ import annotations

import sys
import time
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parent.parent
DASH = ROOT / "cortex-f-dashboard"
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(DASH) not in sys.path:
    sys.path.insert(0, str(DASH))

from app.main import _MOD as cortex_server, app as vercel_app  # noqa: E402
from core.auth import init_auth_runtime  # noqa: E402
from core.crypto import decrypt_text  # noqa: E402
from core.iam_db import IAMDatabase  # noqa: E402

GEO_NAGPUR = {"lat": 19.9695, "lon": 79.0860, "accuracyM": 18.0}
GEO_SATNA = {"lat": 25.0834, "lon": 80.0057, "accuracyM": 22.0}


@pytest.fixture()
def iam_client(tmp_path, monkeypatch):
    """Isolated SQLite IAM DB + mocked Beta client for fast, deterministic verification of all 24 test cases."""
    db = IAMDatabase(sqlite_path=tmp_path / "test_iam.db", database_url="")
    init_auth_runtime(db, cortex_server.client)
    monkeypatch.setattr(cortex_server, "IAM_DB", db)

    async def fake_beta_login(username: str, password: str, cache: bool = False):
        if password == "BAD_PASS":
            from fastapi import HTTPException
            raise HTTPException(status_code=401, detail="Invalid Beta credentials")
        import base64, json
        h = base64.urlsafe_b64encode(b'{"alg":"HS256"}').decode().rstrip("=")
        p = base64.urlsafe_b64encode(
            json.dumps({"userName": username, "exp": int(time.time()) + 3600}).encode()
        ).decode().rstrip("=")
        return {"token": f"{h}.{p}.betasig", "userName": username, "exp": int(time.time()) + 3600}

    async def fake_beta_request(method: str, path: str, **kwargs):
        if path == "/omnicomm/omnicomm-asset":
            return [{"id": 19068, "name": "HYDRAULIC EXCAVATOR-10233"}]
        return {}

    monkeypatch.setattr(cortex_server.client, "login", AsyncMock(side_effect=fake_beta_login))
    monkeypatch.setattr(cortex_server.client, "request", AsyncMock(side_effect=fake_beta_request))

    tc = TestClient(vercel_app)
    return tc, db


def _super_login(tc: TestClient) -> dict[str, str]:
    r = tc.post("/api/cortex/auth/login", json={"username": "super_user", "password": "A@super_user"})
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["status"] == "OK"
    assert d["user"]["role"] == "SUPER_ADMIN"
    assert d["redirectTo"] == "/admin"
    return {"Authorization": f"Bearer {d['token']}"}


def test_tc01_to_tc06_super_admin_and_customer_management(iam_client):
    tc, db = iam_client

    # TC-01: First boot auto-seeds super_user/super_user and /admin serves 200
    assert tc.get("/admin").status_code == 200
    assert tc.get("/cortex_iam.db").status_code == 404
    su_hdr = _super_login(tc)

    # TC-02: Unauthenticated blocked 401 on admin endpoints
    assert tc.get("/api/cortex/admin/customers").status_code == 401

    # TC-03: Create customer WCL -> password encrypted at rest & NEVER returned in API
    r_wcl = tc.post(
        "/api/cortex/admin/customers",
        headers=su_hdr,
        json={"name": "WCL Mines", "code": "WCL", "betaUsername": "WCLAdmin", "betaPassword": "WclSecret123", "dieselRateInr": 98.38},
    )
    assert r_wcl.status_code == 200
    wcl = r_wcl.json()["customer"]
    assert wcl["code"] == "WCL"
    assert "betaPassword" not in wcl
    assert "beta_password_enc" not in wcl
    raw_row = db.get_customer_internal(wcl["id"])
    assert raw_row["beta_password_enc"] != "WclSecret123"
    assert decrypt_text(raw_row["beta_password_enc"]) == "WclSecret123"

    # TC-06: Duplicate customer code -> 409 Conflict
    r_dup = tc.post(
        "/api/cortex/admin/customers",
        headers=su_hdr,
        json={"name": "WCL Copy", "code": "wcl", "betaUsername": "WCL2", "betaPassword": "Secret2"},
    )
    assert r_dup.status_code == 409

    # TC-04: Test Beta Connection (success + bad password failure)
    r_test = tc.post(f"/api/cortex/admin/customers/{wcl['id']}/test-beta", headers=su_hdr)
    assert r_test.status_code == 200
    assert r_test.json()["connected"] is True
    assert r_test.json()["assetCount"] == 1

    r_bad = tc.post(
        "/api/cortex/admin/customers",
        headers=su_hdr,
        json={"name": "Broken Co", "code": "BRK", "betaUsername": "BadUser", "betaPassword": "BAD_PASS"},
    )
    brk_id = r_bad.json()["customer"]["id"]
    r_test_bad = tc.post(f"/api/cortex/admin/customers/{brk_id}/test-beta", headers=su_hdr)
    assert r_test_bad.status_code == 200
    assert r_test_bad.json()["connected"] is False

    # TC-05: Suspending customer immediately blocks active users of that customer
    u_res = tc.post(
        "/api/cortex/admin/users",
        headers=su_hdr,
        json={"fullName": "Amit Operator", "phone": "9876543210", "customerIds": [wcl["id"]]},
    )
    assert u_res.status_code == 200
    l_res = tc.post("/api/cortex/auth/login", json={"username": "9876543210", "password": "3210", "geo": GEO_NAGPUR})
    assert l_res.status_code == 200
    u_hdr = {"Authorization": f"Bearer {l_res.json()['token']}"}
    # TC-02 (cont): Non-admin calling /admin/* -> 403 Forbidden
    assert tc.get("/api/cortex/admin/customers", headers=u_hdr).status_code == 403

    # Suspend WCL -> active session immediately revoked with CUSTOMER_SUSPENDED
    tc.put(f"/api/cortex/admin/customers/{wcl['id']}", headers=su_hdr, json={"isActive": False})
    r_kicked = tc.get("/api/cortex/auth/me", headers=u_hdr)
    assert r_kicked.status_code == 401
    assert r_kicked.json()["detail"]["code"] == "CUSTOMER_SUSPENDED"


def test_tc07_to_tc13_phone_passcode_and_forced_geolocation(iam_client):
    tc, _db = iam_client
    su_hdr = _super_login(tc)
    wcl_id = tc.post(
        "/api/cortex/admin/customers",
        headers=su_hdr,
        json={"name": "WCL", "code": "WCL", "betaUsername": "WCLAdmin", "betaPassword": "WclPassword"},
    ).json()["customer"]["id"]

    # TC-07: Phone normalized (+91 98765-43210 -> 9876543210) & default passcode = last 4 digits (3210)
    u_res = tc.post(
        "/api/cortex/admin/users",
        headers=su_hdr,
        json={"fullName": "Rajesh Sharma", "phone": "+91 98765-43210", "customerIds": [wcl_id]},
    )
    assert u_res.status_code == 200
    assert u_res.json()["user"]["phone"] == "9876543210"
    assert u_res.json()["defaultPasscode"] == "3210"
    uid = u_res.json()["user"]["id"]

    # TC-11: Geo-denied audit logger works
    assert tc.post("/api/cortex/activity/geo-denied", json={"phone": "9876543210", "reason": "user_denied"}).status_code == 200

    # TC-12: Direct API login without geo strictly rejected 400 GEO_REQUIRED
    r_nogeo = tc.post("/api/cortex/auth/login", json={"username": "9876543210", "password": "3210"})
    assert r_nogeo.status_code == 400
    assert r_nogeo.json()["detail"]["code"] == "GEO_REQUIRED"

    # TC-13: Invalid GPS coordinates rejected 422
    r_badgeo = tc.post(
        "/api/cortex/auth/login",
        json={"username": "9876543210", "password": "3210", "geo": {"lat": 999.0, "lon": 0.0}},
    )
    assert r_badgeo.status_code == 422

    # TC-09: Wrong passcode rejected 401 & logged
    r_badpin = tc.post("/api/cortex/auth/login", json={"username": "9876543210", "password": "0000", "geo": GEO_NAGPUR})
    assert r_badpin.status_code == 401

    # TC-08: Correct phone + last-4 passcode + GPS succeeds without exposing Beta creds
    r_ok = tc.post("/api/cortex/auth/login", json={"username": "9876543210", "password": "3210", "geo": GEO_NAGPUR})
    assert r_ok.status_code == 200
    body = r_ok.json()
    assert body["status"] == "OK"
    assert body["customer"]["code"] == "WCL"
    assert "WclPassword" not in str(body)
    u_hdr = {"Authorization": f"Bearer {body['token']}"}
    assert tc.get("/api/cortex/auth/me", headers=u_hdr).status_code == 200

    # TC-10: Disabling user immediately revokes active session & blocks future logins
    tc.put(f"/api/cortex/admin/users/{uid}", headers=su_hdr, json={"isActive": False})
    r_me = tc.get("/api/cortex/auth/me", headers=u_hdr)
    assert r_me.status_code == 401
    assert r_me.json()["detail"]["code"] == "ACCOUNT_DISABLED"
    r_re = tc.post("/api/cortex/auth/login", json={"username": "9876543210", "password": "3210", "geo": GEO_NAGPUR})
    assert r_re.status_code == 401
    assert r_re.json()["detail"]["code"] == "ACCOUNT_DISABLED"


def test_tc14_to_tc20_single_session_license_eviction_and_qa_multi_account(iam_client):
    tc, _db = iam_client
    su_hdr = _super_login(tc)
    wcl_id = tc.post(
        "/api/cortex/admin/customers",
        headers=su_hdr,
        json={"name": "WCL", "code": "WCL", "betaUsername": "WCLAdmin", "betaPassword": "WclPassword"},
    ).json()["customer"]["id"]
    fs_id = tc.post(
        "/api/cortex/admin/customers",
        headers=su_hdr,
        json={"name": "Fortune Stones", "code": "FS", "betaUsername": "FortuneStonesAdmin", "betaPassword": "FsPassword"},
    ).json()["customer"]["id"]

    # Create standard single-customer user + QA multi-account user
    u_std = tc.post(
        "/api/cortex/admin/users",
        headers=su_hdr,
        json={"fullName": "Single User", "phone": "9111122222", "customerIds": [wcl_id]},
    ).json()["user"]
    u_qa = tc.post(
        "/api/cortex/admin/users",
        headers=su_hdr,
        json={"fullName": "QA Engineer", "phone": "9999988888", "customerIds": [wcl_id, fs_id]},
    ).json()["user"]
    assert u_qa["role"] == "QA_MULTI"

    # TC-14 & TC-15 & TC-16: Single-session license eviction (Device A kicked when Device B logs in)
    tok_a = tc.post("/api/cortex/auth/login", json={"username": "9111122222", "password": "2222", "geo": GEO_NAGPUR}).json()["token"]
    hdr_a = {"Authorization": f"Bearer {tok_a}"}
    assert tc.post("/api/cortex/activity/heartbeat", headers=hdr_a, json={"page": "overview", "activeDeltaSec": 15}).status_code == 200

    res_b = tc.post("/api/cortex/auth/login", json={"username": "9111122222", "password": "2222", "geo": GEO_SATNA}).json()
    assert res_b["evictedPriorCount"] == 1
    hdr_b = {"Authorization": f"Bearer {res_b['token']}"}

    # Device A immediately receives 401 LICENSE_CONFLICT on heartbeat AND any API call!
    hb_a = tc.post("/api/cortex/activity/heartbeat", headers=hdr_a, json={"page": "overview", "activeDeltaSec": 15})
    assert hb_a.status_code == 401
    assert hb_a.json()["detail"]["code"] == "LICENSE_CONFLICT"

    # Device B continues cleanly
    assert tc.get("/api/cortex/auth/me", headers=hdr_b).status_code == 200

    # TC-17: Super Admin Force Logout kicks Device B immediately
    fl = tc.post(f"/api/cortex/admin/users/{u_std['id']}/force-logout", headers=su_hdr)
    assert fl.status_code == 200 and fl.json()["revokedSessions"] == 1
    r_b_after = tc.get("/api/cortex/auth/me", headers=hdr_b)
    assert r_b_after.status_code == 401
    assert r_b_after.json()["detail"]["code"] == "ADMIN_FORCE_LOGOUT"

    # TC-18 & TC-19: QA Multi-Account user prompted with SELECT_CUSTOMER pre-entry
    qa_step1 = tc.post("/api/cortex/auth/login", json={"username": "9999988888", "password": "8888", "geo": GEO_NAGPUR}).json()
    assert qa_step1["status"] == "SELECT_CUSTOMER"
    assert len(qa_step1["customers"]) == 2
    assert qa_step1["preAuthToken"]

    qa_fs = tc.post(
        "/api/cortex/auth/select-customer",
        json={"preAuthToken": qa_step1["preAuthToken"], "customerId": fs_id, "geo": GEO_NAGPUR},
    ).json()
    assert qa_fs["status"] == "OK"
    assert qa_fs["customer"]["code"] == "FS"
    hdr_qa_fs = {"Authorization": f"Bearer {qa_fs['token']}"}
    assert tc.get("/api/cortex/auth/me", headers=hdr_qa_fs).json()["customer"]["code"] == "FS"

    # TC-20: Same QA user signs in on Device B selecting WCL -> Device A (FS) gets LICENSE_CONFLICT!
    qa_step1_b = tc.post("/api/cortex/auth/login", json={"username": "9999988888", "password": "8888", "geo": GEO_SATNA}).json()
    qa_wcl = tc.post(
        "/api/cortex/auth/select-customer",
        json={"preAuthToken": qa_step1_b["preAuthToken"], "customerId": wcl_id, "geo": GEO_SATNA},
    ).json()
    assert qa_wcl["evictedPriorCount"] == 1
    r_old_qa = tc.get("/api/cortex/auth/me", headers=hdr_qa_fs)
    assert r_old_qa.status_code == 401
    assert r_old_qa.json()["detail"]["code"] == "LICENSE_CONFLICT"


def test_tc21_to_tc24_page_dwell_tracking_csv_and_downstream_compat(iam_client):
    tc, _db = iam_client
    su_hdr = _super_login(tc)
    wcl_id = tc.post(
        "/api/cortex/admin/customers",
        headers=su_hdr,
        json={"name": "WCL", "code": "WCL", "betaUsername": "WCLAdmin", "betaPassword": "WclPassword"},
    ).json()["customer"]["id"]
    tc.post(
        "/api/cortex/admin/users",
        headers=su_hdr,
        json={"fullName": "Site Manager", "phone": "9000011111", "customerIds": [wcl_id]},
    )

    login = tc.post("/api/cortex/auth/login", json={"username": "9000011111", "password": "1111", "geo": GEO_NAGPUR}).json()
    tok = login["token"]
    u_hdr = {"Authorization": f"Bearer {tok}"}

    # TC-21 & TC-22: Track overview (20s) -> drains (45s) -> map (30s) + sendBeacon page-exit
    tc.post("/api/cortex/activity/page-enter", headers=u_hdr, json={"page": "overview"})
    tc.post("/api/cortex/activity/heartbeat", headers=u_hdr, json={"page": "overview", "activeDeltaSec": 20})
    tc.post("/api/cortex/activity/page-enter", headers=u_hdr, json={"page": "drains", "context": "DRN-19068"})
    tc.post("/api/cortex/activity/heartbeat", headers=u_hdr, json={"page": "drains", "activeDeltaSec": 45})
    tc.post("/api/cortex/activity/page-enter", headers=u_hdr, json={"page": "map"})
    # Simulate sendBeacon exit (no Authorization header, token in body!)
    tc.post("/api/cortex/activity/page-exit", json={"page": "map", "activeDeltaSec": 30, "token": tok})

    # TC-23: Admin views active session, page dwell summary, audit log, and exports CSV
    sess = tc.get("/api/cortex/admin/activity/sessions", headers=su_hdr).json()["sessions"]
    assert len(sess) == 1
    assert sess[0]["lat"] == pytest.approx(GEO_NAGPUR["lat"], abs=1e-4)

    dwell = tc.get("/api/cortex/admin/activity/page-dwell", headers=su_hdr).json()
    by_page = {r["page"]: r["totalSec"] for r in dwell["byPage"]}
    assert by_page["overview"] >= 20.0
    assert by_page["drains"] >= 45.0
    assert by_page["map"] >= 30.0

    csv_audit = tc.get("/api/cortex/admin/activity/export-csv?kind=audit", headers=su_hdr)
    assert csv_audit.status_code == 200 and "LOGIN_SUCCESS" in csv_audit.text
    csv_dwell = tc.get("/api/cortex/admin/activity/export-csv?kind=dwell", headers=su_hdr)
    assert csv_dwell.status_code == 200 and "drains" in csv_dwell.text

    # TC-24: Existing Cortex-F protected endpoints accept the new Cortex App Session JWT transparently
    assert tc.get("/api/cortex/drain-cases", headers=u_hdr).status_code == 200
    assert tc.get("/api/cortex/map-geofences", headers=u_hdr).status_code == 200
    assert tc.get("/api/cortex/ai-trips/repo", headers=u_hdr).status_code == 200

    # New 20+ User Activity Master-Detail endpoints + per-user CSV export
    usum = tc.get("/api/cortex/admin/activity/users-summary?days=30", headers=su_hdr)
    assert usum.status_code == 200
    ulist = usum.json()["users"]
    assert len(ulist) == 1
    uid = ulist[0]["userId"]
    assert ulist[0]["totalTimeSec"] >= 95.0
    assert ulist[0]["topPage"] == "drains"
    assert ulist[0]["pageBreakdown"]["drains"] >= 45.0

    udet = tc.get(f"/api/cortex/admin/activity/user-detail/{uid}?days=30", headers=su_hdr)
    assert udet.status_code == 200
    dj = udet.json()
    assert dj["kpis"]["totalSessions"] == 1
    assert len(dj["sessions"][0]["pageTrail"]) == 3
    assert dj["byPage"][0]["page"] == "drains"

    ucsv = tc.get(f"/api/cortex/admin/activity/export-csv?kind=user&userId={uid}&days=30", headers=su_hdr)
    assert ucsv.status_code == 200 and "DRN-19068" in ucsv.text

    # Clean logout ends active session
    assert tc.post("/api/cortex/auth/logout", headers=u_hdr).status_code == 200
    assert tc.get("/api/cortex/auth/me", headers=u_hdr).status_code == 401
