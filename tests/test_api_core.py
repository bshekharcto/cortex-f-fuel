"""Offline unit & API contract tests for Cortex-F FastAPI backend (P0–P3 audit guarantees)."""
from __future__ import annotations

import asyncio
import base64
import json
import sys
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parent.parent
DASH = ROOT / "cortex-f-dashboard"
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(DASH) not in sys.path:
    sys.path.insert(0, str(DASH))

from app.main import app as vercel_app  # noqa: E402
from core.cache import BoundedTTLCache  # noqa: E402
from core.storage import TenantGeofenceStore, TenantTripRepoStore  # noqa: E402


def _make_jwt(username: str, exp_offset_sec: int = 3600) -> str:
    hdr = base64.urlsafe_b64encode(json.dumps({"alg": "HS256", "typ": "JWT"}).encode()).decode().rstrip("=")
    payload = base64.urlsafe_b64encode(
        json.dumps({"userName": username, "sub": username, "exp": int(time.time()) + exp_offset_sec}).encode()
    ).decode().rstrip("=")
    return f"{hdr}.{payload}.sig"


def test_vercel_entrypoint_and_health_and_timing_header():
    tc = TestClient(vercel_app)
    r = tc.get("/health")
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "ok"
    assert "cache" in body
    assert "X-Response-Time-Ms" in r.headers


def test_p0_public_wcl_dump_and_backend_files_blocked():
    tc = TestClient(vercel_app)
    for blocked in ("/wcl_live_data.js", "/server.py", "/custom_geofences.json"):
        assert tc.get(blocked).status_code == 404, f"{blocked} must not be publicly served"


@pytest.mark.parametrize(
    "method,path",
    [
        ("GET", "/api/cortex/wcl-fuel?startDate=2026-12-26&endDate=2026-12-26"),
        ("GET", "/api/cortex/asset-curve?assetId=19190&startDate=2026-12-26&endDate=2026-12-26"),
        ("GET", "/api/cortex/raw-packets?assetId=19190&startDate=2026-12-26&endDate=2026-12-26"),
        ("GET", "/api/cortex/tv-monitor"),
        ("GET", "/api/cortex/map-fleet"),
        ("GET", "/api/cortex/map-geofences"),
        ("GET", "/api/cortex/ai-trips/repo"),
    ],
)
def test_p0_unauthenticated_and_expired_requests_rejected_401(method, path):
    tc = TestClient(vercel_app)
    # Missing Authorization header -> 401
    r1 = tc.request(method, path)
    assert r1.status_code == 401

    # Expired JWT -> 401
    expired_tok = _make_jwt("WCLAdmin", exp_offset_sec=-120)
    r2 = tc.request(method, path, headers={"Authorization": f"Bearer {expired_tok}"})
    assert r2.status_code == 401

    # Malformed token -> 401
    r3 = tc.request(method, path, headers={"Authorization": "Bearer not-a-jwt"})
    assert r3.status_code == 401


def test_p2_pydantic_and_date_window_validation():
    tc = TestClient(vercel_app)
    hdr = {"Authorization": f"Bearer {_make_jwt('FortuneStonesAdmin')}"}

    # startDate > endDate -> 422
    r1 = tc.get("/api/cortex/wcl-fuel?startDate=2026-12-26&endDate=2026-12-20", headers=hdr)
    assert r1.status_code == 422

    # > 90 days -> 422
    r2 = tc.get("/api/cortex/wcl-fuel?startDate=2026-01-01&endDate=2026-12-26", headers=hdr)
    assert r2.status_code == 422

    # Invalid circle geofence (missing center) -> 422
    r3 = tc.post("/api/cortex/map-geofences", json={"name": "Bad Zone", "shape": "circle"}, headers=hdr)
    assert r3.status_code == 422

    # Invalid polygon geofence (<3 coords) -> 422
    r4 = tc.post(
        "/api/cortex/map-geofences",
        json={"name": "Bad Poly", "shape": "polygon", "coordinates": [[20.0, 79.0], [20.1, 79.1]]},
        headers=hdr,
    )
    assert r4.status_code == 422

    # Invalid trip feedback verdict -> 422
    r5 = tc.post(
        "/api/cortex/ai-trips/feedback/trip",
        json={"assetId": 70531, "tripNo": 1, "verdict": "maybe"},
        headers=hdr,
    )
    assert r5.status_code == 422


def test_p0_tenant_storage_isolation_and_legacy_migration(tmp_path):
    gf_file = tmp_path / "custom_geofences.json"
    # Seed legacy flat list without tenant field
    gf_file.write_text(json.dumps([{"id": "custom_legacy", "name": "Old WCL Pit"}]), encoding="utf-8")

    gf_store = TenantGeofenceStore(gf_file, legacy_owner="WCLAdmin")
    assert len(gf_store.list_for("WCLAdmin")) == 1
    assert len(gf_store.list_for("FortuneStonesAdmin")) == 0

    # Fortune adds a geofence -> WCL cannot see it, Fortune cannot delete WCL's geofence
    gf_store.add_for("FortuneStonesAdmin", {"id": "custom_fs1", "name": "Kathera Face"})
    assert [g["id"] for g in gf_store.list_for("FortuneStonesAdmin")] == ["custom_fs1"]
    assert [g["id"] for g in gf_store.list_for("WCLAdmin")] == ["custom_legacy"]
    assert gf_store.delete_for("FortuneStonesAdmin", "custom_legacy") is False
    assert gf_store.delete_for("FortuneStonesAdmin", "custom_fs1") is True
    assert gf_store.list_for("FortuneStonesAdmin") == []

    # Same strict isolation for AI Trip Repository
    repo_file = tmp_path / "trip_pattern_repo.json"
    repo_file.write_text(json.dumps({"patterns": [{"id": "pat_old"}], "tripFeedback": []}), encoding="utf-8")
    repo_store = TenantTripRepoStore(repo_file, legacy_owner="WCLAdmin")
    assert len(repo_store.load_for("WCLAdmin")["patterns"]) == 1
    assert len(repo_store.load_for("FortuneStonesAdmin")["patterns"]) == 0


def test_p1_bounded_ttl_cache_lru_and_coalescing():
    cache = BoundedTTLCache(max_entries=8, default_ttl=60.0)
    for i in range(12):
        cache.set(f"k{i}", {"v": i})
    assert cache.stats()["entries"] == 8
    # Oldest 4 evicted (k0..k3), newest 8 kept (k4..k11)
    assert cache.get("k0") is None
    assert cache.get("k11") == {"v": 11}

    # Concurrent coalescing: 5 simultaneous callers must trigger only 1 loader call!
    calls = 0

    async def run_coalesce():
        nonlocal calls

        async def slow_loader():
            nonlocal calls
            calls += 1
            await asyncio.sleep(0.05)
            return {"ok": True, "warnings": []}

        results = await asyncio.gather(
            *[cache.coalesce("shared_key", slow_loader, ttl=30.0) for _ in range(5)]
        )
        return results

    res = asyncio.run(run_coalesce())
    assert calls == 1
    assert all(val["ok"] is True for val, _ in res)

    # Degraded payload (warnings non-empty) must NOT be cached
    async def run_degraded():
        async def degraded_loader():
            return {"ok": True, "warnings": ["fuel-events unavailable"]}

        await cache.coalesce("deg_key", degraded_loader, ttl=30.0, should_cache=lambda p: not p.get("warnings"))
        assert cache.get("deg_key") is None

    asyncio.run(run_degraded())
