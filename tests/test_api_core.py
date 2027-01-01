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
from core.auth import get_iam_db  # noqa: E402
from core.cache import BoundedTTLCache  # noqa: E402
from core.crypto import sign_app_jwt  # noqa: E402
from core.forensics import (  # noqa: E402
    classify_raw_packet_spikes,
    detect_raw_chart_drains,
    evaluate_drain_forensics,
    make_drain_case_key,
    shift_from_clock,
)
from core.storage import TenantDrainCaseStore, TenantGeofenceStore, TenantTripRepoStore  # noqa: E402


def _make_jwt(username: str, exp_offset_sec: int = 3600) -> str:
    hdr = base64.urlsafe_b64encode(json.dumps({"alg": "HS256", "typ": "JWT"}).encode()).decode().rstrip("=")
    payload = base64.urlsafe_b64encode(
        json.dumps({"userName": username, "sub": username, "exp": int(time.time()) + exp_offset_sec}).encode()
    ).decode().rstrip("=")
    return f"{hdr}.{payload}.sig"


def _make_valid_session_hdr(tmp_path) -> dict[str, str]:
    """Create a real signed Cortex App Session in an isolated test DB for 422 validation tests."""
    from app.main import _MOD as cortex_server
    from core.auth import init_auth_runtime
    from core.iam_db import IAMDatabase

    db = IAMDatabase(sqlite_path=tmp_path / "val_iam.db", database_url="")
    init_auth_runtime(db, cortex_server.client)
    cust = db.create_customer(name="Fortune", code="FS", beta_username="FortuneStonesAdmin", beta_password="secret")
    user, _ = db.create_user(full_name="Test User", phone="9000099999", customer_ids=[cust["id"]])
    sid, _ = db.create_session_evicting_prior(
        user_id=user["id"],
        phone=user["phone"],
        full_name=user["fullName"],
        customer_id=cust["id"],
        customer_name=cust["name"],
        beta_jwt=_make_jwt("FortuneStonesAdmin"),
        beta_jwt_exp=time.time() + 3600,
        ip_address="127.0.0.1",
        user_agent="pytest",
        lat=25.08,
        lon=80.00,
        accuracy_m=15.0,
    )
    tok = sign_app_jwt({"sid": sid, "userId": user["id"], "phone": user["phone"], "role": "STANDARD", "customerId": cust["id"]})
    return {"Authorization": f"Bearer {tok}"}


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
    for blocked in ("/wcl_live_data.js", "/server.py", "/custom_geofences.json", "/drain_cases.json"):
        assert tc.get(blocked).status_code == 404, f"{blocked} must not be publicly served"
    assert tc.get("/drain_forensics.js").status_code == 200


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
        ("GET", "/api/cortex/drain-list?startDate=2026-12-01&endDate=2026-12-26"),
        ("GET", "/api/cortex/drain-forensics?assetId=19068&startTime=2026-12-20%2003:01:08"),
        ("GET", "/api/cortex/drain-cases"),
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


def test_p2_pydantic_and_date_window_validation(tmp_path):
    tc = TestClient(vercel_app)
    hdr = _make_valid_session_hdr(tmp_path)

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

    # Invalid drain case verdict status -> 422
    r6 = tc.post(
        "/api/cortex/drain-cases",
        json={"caseKey": "19068|2026-12-20 03:01", "status": "BOGUS_VERDICT"},
        headers=hdr,
    )
    assert r6.status_code == 422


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


def test_drain_forensics_engine_pilferage_vs_slosh_and_tenant_case_store(tmp_path):
    # 1. Classic Night Pilferage: parked, IGN OFF, 24.6L drop in 4.5 min, zero recovery after 30 min, outside geofence
    start_ms = 1_797_735_668_000
    end_ms = start_ms + 270_000  # 4m30s -> ~328 L/hr
    theft_pkts = [
        {"tsMs": start_ms - 180_000, "fuelL": 620.0, "ign": 0, "speedKph": 0.0, "status": "N"},
        {"tsMs": start_ms - 60_000, "fuelL": 619.8, "ign": 0, "speedKph": 0.0, "status": "N"},
        {"tsMs": start_ms + 30_000, "fuelL": 612.0, "ign": 0, "speedKph": 0.0, "status": "N"},
        {"tsMs": start_ms + 150_000, "fuelL": 602.0, "ign": 0, "speedKph": 0.0, "status": "N"},
        {"tsMs": end_ms, "fuelL": 595.2, "ign": 0, "speedKph": 0.0, "status": "N"},
        {"tsMs": end_ms + 300_000, "fuelL": 595.0, "ign": 0, "speedKph": 0.0, "status": "N"},
        {"tsMs": end_ms + 900_000, "fuelL": 595.1, "ign": 0, "speedKph": 0.0, "status": "N"},
        {"tsMs": end_ms + 1_500_000, "fuelL": 595.0, "ign": 0, "speedKph": 0.0, "status": "N"},
    ]
    res_theft = evaluate_drain_forensics(
        packets=theft_pkts,
        start_ms=start_ms,
        end_ms=end_ms,
        reported_volume_l=24.6,
        shift_id=shift_from_clock("2026-12-20 03:01:08")[0],
        inside_geofence=False,
    )
    assert res_theft["verdict"] == "HIGH_CONFIDENCE_PILFERAGE"
    assert res_theft["confidencePct"] >= 75
    assert res_theft["recoveryPct"] is not None and res_theft["recoveryPct"] < 10.0

    # 2. Classic Slope/Slosh False Alarm: moving 18 km/h, IGN ON, daytime S1, recovers +90% within 15 min
    slosh_pkts = [
        {"tsMs": start_ms - 120_000, "fuelL": 450.0, "ign": 1, "speedKph": 16.0, "status": "A"},
        {"tsMs": start_ms - 30_000, "fuelL": 449.5, "ign": 1, "speedKph": 18.0, "status": "A"},
        {"tsMs": start_ms + 60_000, "fuelL": 438.0, "ign": 1, "speedKph": 19.5, "status": "A"},
        {"tsMs": end_ms, "fuelL": 432.0, "ign": 1, "speedKph": 17.0, "status": "A"},
        {"tsMs": end_ms + 420_000, "fuelL": 447.5, "ign": 1, "speedKph": 15.0, "status": "A"},
        {"tsMs": end_ms + 900_000, "fuelL": 448.2, "ign": 1, "speedKph": 14.0, "status": "A"},
    ]
    res_slosh = evaluate_drain_forensics(
        packets=slosh_pkts,
        start_ms=start_ms,
        end_ms=end_ms,
        reported_volume_l=17.5,
        shift_id=shift_from_clock("2026-12-20 11:15:00")[0],
        inside_geofence=True,
        geofence_name="NLOC Pit",
    )
    assert res_slosh["verdict"] == "LIKELY_SLOSH_OR_TILT"
    assert res_slosh["recoveryPct"] is not None and res_slosh["recoveryPct"] >= 80.0

    # 3. TenantDrainCaseStore strict isolation
    case_file = tmp_path / "drain_cases.json"
    store = TenantDrainCaseStore(case_file)
    ck = make_drain_case_key(19068, "HYDRAULIC EXCAVATOR-10233", "2026-12-20 03:01:08", 24.6)
    store.upsert_for("WCLAdmin", ck, {"status": "CONFIRMED_THEFT", "notes": "Broken fuel cap seal", "reviewedBy": "WCLAdmin"})
    assert store.get_for("WCLAdmin", ck)["status"] == "CONFIRMED_THEFT"
    assert store.get_for("FortuneStonesAdmin", ck) is None
    assert store.list_for("FortuneStonesAdmin") == {}


def test_raw_packet_slosh_recovery_classifier():
    base_ms = 1_798_298_400_000
    pkts = [
        {"tsMs": base_ms, "fuelL": 541.1, "deltaL": 0.0, "tag": "Steady"},
        {"tsMs": base_ms + 30_000, "fuelL": 523.8, "deltaL": -17.3, "tag": "Sustained Drop"},
        {"tsMs": base_ms + 270_000, "fuelL": 545.6, "deltaL": 21.8, "tag": "Refuel"},
        # Later: real sustained drop (-25L) that stays down for 15+ min
        {"tsMs": base_ms + 2_000_000, "fuelL": 545.0, "deltaL": -0.6, "tag": "Burn"},
        {"tsMs": base_ms + 2_030_000, "fuelL": 520.0, "deltaL": -25.0, "tag": "Sustained Drop"},
        {"tsMs": base_ms + 2_600_000, "fuelL": 519.5, "deltaL": -0.5, "tag": "Burn"},
        # Later: real refuel (+120L above recent max)
        {"tsMs": base_ms + 4_000_000, "fuelL": 640.0, "deltaL": 120.5, "tag": "Refuel"},
    ]
    refuels, drops, slosh = classify_raw_packet_spikes(pkts)
    assert pkts[1]["tag"] == "Slosh Dip (Recovered)"
    assert pkts[2]["tag"] == "Slosh Rebound"
    assert pkts[4]["tag"] == "Sustained Drop"
    assert pkts[6]["tag"] == "Refuel"
    assert (refuels, drops, slosh) == (1, 1, 2)


def test_realtime_raw_chart_drain_detector_catches_sustained_and_ignores_slosh():
    # Real sustained -24.5L withdrawal in 60s (modeled on Fortune 2026-12-27 11:45:15)
    t0 = 1_798_371_915_000  # 2026-12-27 11:45:15 UTC-encoded IST
    chart_map = {
        "HYDRAULIC EXCAVATOR -Zaxis 370GI-6": {
            "canData": [
                [t0 - 120_000, 507.3],
                [t0 - 60_000, 507.3],
                [t0, 507.3],
                [t0 + 30_000, 486.9],
                [t0 + 60_000, 482.7],
                [t0 + 240_000, 482.4],
                [t0 + 480_000, 482.6],
                [t0 + 720_000, 483.0],
            ]
        },
        "SLOSH EXCAVATOR": {
            "canData": [
                [t0 - 60_000, 541.0],
                [t0, 541.0],
                [t0 + 30_000, 520.0],
                [t0 + 180_000, 545.0],
                [t0 + 360_000, 546.0],
                [t0 + 540_000, 544.0],
            ]
        },
        "ACTIVE HAUL DUMPER": {
            "canData": [
                [t0 - 300_000, 415.0],
                [t0 - 180_000, 408.0],
                [t0 - 60_000, 400.0],
                [t0, 396.0],
                [t0 + 60_000, 378.0],
                [t0 + 240_000, 375.0],
                [t0 + 480_000, 369.0],
                [t0 + 720_000, 362.0],
            ]
        },
    }
    found = detect_raw_chart_drains(chart_map, [], start_date="2026-12-27", end_date="2026-12-27")
    assert len(found) == 1
    assert found[0]["vehicle"] == "HYDRAULIC EXCAVATOR -Zaxis 370GI-6"
    assert found[0]["volume"] >= 24.0
    assert found[0]["source"] == "cortex_live_lls"

    # Deduplicates cleanly when Beta /omnicomm/fuel-events already reported it
    dup = detect_raw_chart_drains(
        chart_map,
        [{"vehicle": "HYDRAULIC EXCAVATOR -Zaxis 370GI-6", "event": "Draining", "startTime": found[0]["startTime"], "volume": 24.5}],
    )
    assert dup == []


def test_asset_class_profiles_differentiate_tipper_dozer_excavator_drill_crane():
    from core.class_profiles import build_fleet_class_stats, resolve_asset_class_profile

    tipper = resolve_asset_class_profile("Tipper truck", "BEML-DUMPER-60714", 650.0)
    dozer = resolve_asset_class_profile("Dozer", "BEML-DOZER-13932", 520.0)
    exc_std = resolve_asset_class_profile("Excavator general", "HYDRAULIC EXCAVATOR -Zaxis 370GI-6", 600.0)
    exc_hvy = resolve_asset_class_profile("Excavator medium", "HYDRAULIC EXCAVATOR-10199", 1100.0)
    drill = resolve_asset_class_profile("Drill machine", "DRILL REL-6021811", 510.0)
    crane = resolve_asset_class_profile("Crane", "CRANE-40T", 120.0)

    # Distinct drain volume/velocity triggers & dwell/move distances per class
    assert tipper["drainMinVolumeL"] == 20.0 and tipper["dwellRadiusM"] == 45.0 and tipper["activeMoveDistM"] == 250.0
    assert dozer["drainMinVolumeL"] == 20.0 and dozer["dwellRadiusM"] == 35.0 and dozer["activeMoveDistM"] == 60.0
    assert exc_std["drainMinVolumeL"] == 15.0 and exc_std["dwellRadiusM"] == 25.0 and exc_std["maxPhysicalBurnLhr"] == 40.0
    assert exc_hvy["classKey"] == "excavator_heavy" and exc_hvy["maxPhysicalBurnLhr"] == 60.0 and exc_hvy["drainMinRateLhr"] == 240.0
    assert drill["dwellRadiusM"] == 20.0 and drill["stationarySpeedKph"] == 1.0
    assert crane["drainMinVolumeL"] == 10.0 and crane["maxPhysicalBurnLhr"] == 15.0

    # Dynamic fleet calibration from live history
    fleet_assets = [
        {"name": "DUMPER-1", "assetClass": "Tipper truck", "capacity": 650, "avgHourlyConsumption": 42.0, "engineOnSec": 36000, "totalFuelConsumption": 400},
        {"name": "DUMPER-2", "assetClass": "Tipper truck", "capacity": 680, "avgHourlyConsumption": 50.0, "engineOnSec": 36000, "totalFuelConsumption": 500},
        {"name": "DUMPER-3", "assetClass": "Tipper truck", "capacity": 620, "avgHourlyConsumption": 28.0, "engineOnSec": 36000, "totalFuelConsumption": 280},
    ]
    stats = build_fleet_class_stats(fleet_assets)
    cal_tipper = resolve_asset_class_profile("Tipper truck", "DUMPER-1", 650.0, stats)
    assert cal_tipper["calibrationMode"] == "Fleet-Calibrated"
    assert cal_tipper["fleetStats"]["assetCount"] == 3
    assert cal_tipper["maxPhysicalBurnLhr"] >= 55.0

    # Class-aware raw chart detector: 17 L drop at 510 L/hr (in 120s) -> caught on Excavator (>=15L) & Crane (>=10L),
    # ignored on Tipper (>=20L)!
    t0 = 1_798_371_915_000
    pts_17l = [
        [t0 - 180_000, 500.0],
        [t0 - 60_000, 500.0],
        [t0, 500.0],
        [t0 + 60_000, 490.0],
        [t0 + 120_000, 483.0],
        [t0 + 300_000, 483.0],
        [t0 + 540_000, 482.8],
        [t0 + 780_000, 483.1],
    ]
    res_cls = detect_raw_chart_drains(
        {"BEML-DUMPER-TEST": {"canData": pts_17l}, "ZAXIS-EXC-TEST": {"canData": pts_17l}},
        [],
        asset_meta_by_name={
            "BEML-DUMPER-TEST": {"assetClass": "Tipper truck", "capacity": 650},
            "ZAXIS-EXC-TEST": {"assetClass": "Excavator general", "capacity": 600},
        },
    )
    assert [r["vehicle"] for r in res_cls] == ["ZAXIS-EXC-TEST"]
    assert res_cls[0]["classProfileKey"] == "excavator"

    # Class-aware forensic evaluation cites class ceiling & returns classProfile
    foren = evaluate_drain_forensics(
        packets=[
            {"tsMs": t0 - 60_000, "fuelL": 110.0, "ign": 0, "speedKph": 0.0, "status": "N"},
            {"tsMs": t0 + 180_000, "fuelL": 98.0, "ign": 0, "speedKph": 0.0, "status": "N"},
            {"tsMs": t0 + 900_000, "fuelL": 98.0, "ign": 0, "speedKph": 0.0, "status": "N"},
        ],
        start_ms=t0,
        end_ms=t0 + 180_000,
        reported_volume_l=12.0,
        shift_id="S3",
        class_profile=crane,
    )
    assert foren["classProfile"]["classKey"] == "crane"
    assert foren["maxClassBurnLhr"] == 15.0
    assert any("Crane" in r for r in foren["reasons"])


def test_map_trips_strictly_tipper_only_never_runs_for_dozer_or_excavator(tmp_path, monkeypatch):
    from app.main import _MOD as cortex_server

    # Verify _is_tipper_asset classification
    assert cortex_server._is_tipper_asset("Tipper truck", "BEML-DUMPER-60714") is True
    assert cortex_server._is_tipper_asset("Dump truck", "CAT-DUMPER-1213") is True
    assert cortex_server._is_tipper_asset("Dozer", "BEML-DOZER-13932") is False
    assert cortex_server._is_tipper_asset("Excavator general", "HYDRAULIC EXCAVATOR -Zaxis 370GI-6") is False
    assert cortex_server._is_tipper_asset("Excavator medium", "HYDRAULIC EXCAVATOR-10199") is False
    assert cortex_server._is_tipper_asset("Drill machine", "DRILL REL-6021811") is False
    assert cortex_server._is_tipper_asset("Motor grader", "GRADER-1") is False
    assert cortex_server._is_tipper_asset("Water tanker", "WATER TANKER-1") is False
    assert cortex_server._is_tipper_asset("Crane", "CRANE-40T") is False

    # End-to-end /api/cortex/map-trips for a Dozer moving back and forth >500m must return 0 trips & non-tipper mode
    async def fake_assets_sites(_auth=None):
        return (
            [{"id": 555, "name": "BEML-DOZER-13932", "assetClassName": "Dozer", "siteName": "GOC WCL", "siteId": 10}],
            [{"id": 10, "name": "GOC WCL"}],
        )

    async def fake_playback(_aid, _ds, _auth=None):
        # Back-and-forth GPS track between two points 600m apart (would look like trips if trip engine ran!)
        base_ts = [
            ("2026-12-27T01:00:00Z", 20.0000, 79.0000),
            ("2026-12-27T01:03:00Z", 20.0000, 79.0000),
            ("2026-12-27T01:10:00Z", 20.0055, 79.0000),
            ("2026-12-27T01:14:00Z", 20.0055, 79.0000),
            ("2026-12-27T01:22:00Z", 20.0000, 79.0000),
            ("2026-12-27T01:26:00Z", 20.0000, 79.0000),
            ("2026-12-27T01:34:00Z", 20.0055, 79.0000),
            ("2026-12-27T01:38:00Z", 20.0055, 79.0000),
        ]
        return [{"timestamp": ts, "latitude": la, "longitude": lo, "vehicleStatus": "A"} for ts, la, lo in base_ts]

    async def fake_gfs(_sids, _auth=None):
        return []

    async def fake_req(method, path, **kwargs):
        return [] if "events" in path else {}

    hdrs = _make_valid_session_hdr(tmp_path)
    monkeypatch.setattr(cortex_server, "_get_all_assets_and_sites", fake_assets_sites)
    monkeypatch.setattr(cortex_server, "_get_raw_playback", fake_playback)
    monkeypatch.setattr(cortex_server, "_get_beta_geofences", fake_gfs)
    monkeypatch.setattr(cortex_server.client, "request", fake_req)

    tc = TestClient(vercel_app)
    r = tc.post(
        "/api/cortex/map-trips",
        json={"assetId": 555, "shift": "ALL_DAY", "date": "2026-12-27"},
        headers=hdrs,
    )
    assert r.status_code == 200
    body = r.json()
    assert body["asset"]["isTipper"] is False
    assert body["config"]["tripMode"] == "non-tipper"
    assert body["trips"] == []
    assert body["autoZones"] == []
    assert body["aiDiscovery"]["status"] == "non-tipper"
    assert body["summary"]["tripCount"] == 0


def test_cogn_speed_sanitizer_and_true_gps_haversine_speed():
    from app.main import _MOD as cortex_server
    from core.class_profiles import sanitize_device_speed_kph

    # COGN 10x single-digit bug (1..9 -> 10..90) normalized cleanly while real 2-digit speeds stay untouched
    assert sanitize_device_speed_kph(70.0, max_physical_kph=8.0, is_cogn_terminal=True) == (7.0, "cogn_normalized")
    assert sanitize_device_speed_kph(90.0, max_physical_kph=55.0, is_cogn_terminal=True) == (9.0, "cogn_normalized")
    assert sanitize_device_speed_kph(40.0, max_physical_kph=15.0, is_cogn_terminal=True) == (4.0, "cogn_normalized")
    assert sanitize_device_speed_kph(23.0, max_physical_kph=55.0, is_cogn_terminal=True) == (23.0, "device")
    assert sanitize_device_speed_kph(32.0, max_physical_kph=55.0, is_cogn_terminal=True) == (32.0, "device")

    # Exact playback coordinates from CAT HYDRAULIC EXCAVATOR -336D2L-4 around 2026-12-28T06:08:02Z (where COGN sent 70.0)
    exc_pb = [
        {"timestamp": "2026-12-28T06:07:32Z", "latitude": 25.083060, "longitude": 80.006758},
        {"timestamp": "2026-12-28T06:08:01Z", "latitude": 25.083070, "longitude": 80.006617},
        {"timestamp": "2026-12-28T06:08:02Z", "latitude": 25.083065, "longitude": 80.006603},
    ]
    ref_ep = cortex_server._parse_iso_utc("2026-12-28T06:08:02Z").timestamp()
    true_exc_spd = cortex_server._compute_latest_gps_speed_from_playback(
        exc_pb, ref_epoch=ref_ep, max_physical_kph=8.0
    )
    assert true_exc_spd is not None and 1.0 <= true_exc_spd <= 3.0

    # Real hauling tipper (~19.2 km/h) stays accurate
    tip_pb = [
        {"timestamp": "2026-12-28T06:22:57Z", "latitude": 20.010320, "longitude": 79.062541},
        {"timestamp": "2026-12-28T06:23:27Z", "latitude": 20.011763, "longitude": 79.062541},
    ]
    ref_tip = cortex_server._parse_iso_utc("2026-12-28T06:23:27Z").timestamp()
    true_tip_spd = cortex_server._compute_latest_gps_speed_from_playback(
        tip_pb, ref_epoch=ref_tip, max_physical_kph=55.0
    )
    assert true_tip_spd is not None and 17.0 <= true_tip_spd <= 22.0


def test_prolonged_tilt_reboot_snapback_rejected_and_persistent_live_drain_store(tmp_path):
    from app.main import _MOD as cortex_server
    from core.iam_db import IAMDatabase

    # 1. Exact Fortune ID 70531 2026-12-27 13:38..15:30 false alarm (customer confirmed NO 50L removal):
    #    Pre-drop rise 489.7 -> 507.2 L, drop to 439.5 L, flat for 100 min, then 1-packet reboot snapback to 505.6 L -> MUST BE REJECTED!
    t0 = 1_798_378_695_000  # 2026-12-27 13:38:15 UTC-encoded IST
    tilt_reboot_pts = [
        [t0, 489.7],
        [t0 + 60_000, 489.7],
        [t0 + 180_000, 489.9],
        [t0 + 300_000, 498.6],
        [t0 + 420_000, 507.2],
        [t0 + 480_000, 502.4],
        [t0 + 510_000, 470.8],
        [t0 + 540_000, 447.5],
        [t0 + 600_000, 439.5],
        [t0 + 960_000, 439.6],
        [t0 + 1_320_000, 439.5],
        [t0 + 6_500_000, 438.6],
        [t0 + 6_592_000, 503.3],  # Single-packet reboot snapback back to ~505 L!
        [t0 + 6_622_000, 505.6],
    ]
    assert detect_raw_chart_drains(
        {"HYDRAULIC EXCAVATOR -Zaxis 370GI-6": {"canData": tilt_reboot_pts}},
        [],
        start_date="2026-12-27",
        end_date="2026-12-27",
        asset_meta_by_name={"HYDRAULIC EXCAVATOR -Zaxis 370GI-6": {"assetClass": "Excavator general", "capacity": 600}},
    ) == []

    # 2. Even with a flat pre-shelf, a single-packet reboot snapback within 3h back to pre_base is rejected!
    flat_then_reboot = [
        [t0, 505.0],
        [t0 + 60_000, 505.0],
        [t0 + 120_000, 505.0],
        [t0 + 150_000, 460.0],
        [t0 + 180_000, 450.0],
        [t0 + 420_000, 450.0],
        [t0 + 660_000, 450.1],
        [t0 + 900_000, 450.0],
        [t0 + 4_000_000, 450.0],
        [t0 + 4_060_000, 504.2],  # Single-packet snapback back to pre_base!
    ]
    assert detect_raw_chart_drains(
        {"HYDRAULIC EXCAVATOR -Zaxis 370GI-6": {"canData": flat_then_reboot}},
        [],
        start_date="2026-12-27",
        end_date="2026-12-27",
        asset_meta_by_name={"HYDRAULIC EXCAVATOR -Zaxis 370GI-6": {"assetClass": "Excavator general", "capacity": 600}},
    ) == []

    # 3. Persistent live_detected_drains in IAMDatabase (tenant-isolated + dedups against Beta events)
    real_drain = [{
        "vehicle": "HYDRAULIC EXCAVATOR -Zaxis 370GI-6",
        "event": "Draining (Live Sensor)",
        "startTime": "2026-12-27 11:45:15",
        "endTime": "2026-12-27 11:47:15",
        "volume": 24.5,
        "address": "Live LLS Sensor Detection",
        "classProfileKey": "excavator",
        "classLabel": "Hydraulic Excavator",
    }]
    db = IAMDatabase(tmp_path / "drains_test.db")
    assert db.save_live_drains("FortuneStonesAdmin", real_drain) == 1
    listed = db.list_live_drains("FortuneStonesAdmin", "2026-12-23", "2026-12-29")
    assert len(listed) == 1
    assert db.list_live_drains("WCLAdmin", "2026-12-23", "2026-12-29") == []

    # Deduplicates cleanly when Beta later backfills the same event within +/-20 min
    beta_backfill = [{"vehicle": "HYDRAULIC EXCAVATOR -Zaxis 370GI-6", "event": "Draining", "startTime": "2026-12-27 11:45:15", "volume": 24.5}]
    assert cortex_server._dedup_merge_drains(beta_backfill, listed) == []


def test_live_telemetry_packets_and_gps_health_non_wcl_tenant(tmp_path, monkeypatch):
    """Non-WCL tenants (no static WCL Timestream CSVs) must get live packet count, activeDays, flips/d, speed & Status A."""
    from datetime import datetime, timezone
    from app.main import _MOD as cortex_server

    tc = TestClient(vercel_app)
    hdr = _make_valid_session_hdr(tmp_path)

    # Clear cache so mocked upstream calls run deterministically
    cortex_server._CACHE._store.clear()

    today_s = datetime.now(cortex_server.IST_TZ).date().isoformat()
    base_ms = int(datetime.strptime(f"{today_s} 08:00:00", "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc).timestamp() * 1000)

    async def fake_request(method, path, params=None, json_body=None, incoming_auth=None):
        if path == "/omnicomm/omnicomm-asset":
            return [{
                "id": 70531,
                "name": "HYDRAULIC EXCAVATOR -Zaxis 370GI-6",
                "siteName": "Kathera",
                "assetClassName": "Excavator general",
                "assetCapacity": 600,
                "isFuelSensorInstalled": True,
                "imeiNumber": "1204009999",
            }]
        if path == "/omnicomm/dashboard-summary":
            return [{
                "assetName": "HYDRAULIC EXCAVATOR -Zaxis 370GI-6",
                "initialFuelLevel": 520.0,
                "currentFuelLevel": 490.0,
                "netChange": -30.0,
                "totalFuelConsumption": 30.0,
                "avgHourlyConsumption": 15.0,
                "engineOnTime": 7200,
                "engineIdleTime": 600,
                "engineOffTime": 78600,
            }]
        if path in ("/omnicomm/daily-consumption-breakdown", "/omnicomm/fuel-mileage-chart", "/omnicomm/fuel-events"):
            return []
        if path == "/omnicomm/fuel-consumption-report":
            return {
                "HYDRAULIC EXCAVATOR -Zaxis 370GI-6": [
                    {"date": today_s, "initialVolume": 520.0, "finalVolume": 490.0, "actualConsumption": 30.0, "engineOperationTime": "00:02:00:00"}
                ]
            }
        if path == "/omnicomm/chartData":
            return {
                "HYDRAULIC EXCAVATOR -Zaxis 370GI-6": {
                    "canData": [
                        [base_ms, 520.0],
                        [base_ms + 30_000, 519.5],
                        [base_ms + 60_000, 519.0],
                        [base_ms + 3_600_000, 490.0],
                    ],
                    "ignitionData": [
                        [base_ms, 0],
                        [base_ms + 30_000, 1],
                        [base_ms + 1_800_000, 0],
                        [base_ms + 3_600_000, 1],
                    ],
                }
            }
        if path == "/map/asset-locations":
            return {
                "70531": {
                    "timestamp": f"{today_s} 03:30:00.000000000",
                    "latitude": 25.0834,
                    "longitude": 80.0050,
                    "vehicleStatus": "ACTIVE",
                    "latestSpeed": 4.2,
                }
            }
        if path == "/map/playback-route":
            # 4 GPS points (2 parked Status N, 2 moving Status A) in UTC (IST - 5h30m)
            return [
                {"timestamp": f"{today_s}T02:30:00Z", "latitude": 25.083000, "longitude": 80.005000, "altitude": 220, "vehicleStatus": "N", "latestSpeed": None},
                {"timestamp": f"{today_s}T02:30:30Z", "latitude": 25.083001, "longitude": 80.005001, "altitude": 220, "vehicleStatus": "N", "latestSpeed": None},
                {"timestamp": f"{today_s}T02:31:00Z", "latitude": 25.083400, "longitude": 80.005000, "altitude": 221, "vehicleStatus": "A", "latestSpeed": None},
                {"timestamp": f"{today_s}T02:31:30Z", "latitude": 25.083800, "longitude": 80.005000, "altitude": 221, "vehicleStatus": "A", "latestSpeed": None},
            ]
        return []

    monkeypatch.setattr(cortex_server.client, "request", fake_request)

    r_fuel = tc.get(f"/api/cortex/wcl-fuel?startDate={today_s}&endDate={today_s}&refresh=1", headers=hdr)
    assert r_fuel.status_code == 200
    a0 = r_fuel.json()["assets"][0]
    assert a0["imei"] == "1204009999"
    assert a0["lastSeen"].startswith(today_s)
    t0 = a0["telemetry"]
    assert t0["packetSource"] == "live_api"
    assert t0["rows7d"] == 4
    assert t0["activeDays7d"] == 1
    assert t0["spanHours"] == 1.0
    assert t0["flipsPerDay"] == 3.0
    assert t0["liveStatus"] == "A"
    assert t0["liveSpeedKph"] == 4.2

    r_pkts = tc.get(f"/api/cortex/raw-packets?assetId=70531&startDate={today_s}&endDate={today_s}&refresh=1", headers=hdr)
    assert r_pkts.status_code == 200
    sm = r_pkts.json()["summary"]
    assert sm["totalPackets"] == 4
    assert sm["activeDays"] == 1
    assert sm["spanHours"] == 1.0
    assert sm["flipsPerDay"] == 3.0
    assert sm["maxSpeedKph"] is not None and 3.0 <= sm["maxSpeedKph"] <= 10.0
    assert sm["pctStatusA"] == 50.0
    assert sm["statusAAtMovPct"] == 100.0
    assert sm["statusAAtParkPct"] == 0.0
    assert sm["movPts"] == 2 and sm["parkPts"] == 2
    assert sm["spdGt1Cnt"] == 2


def test_probe_ceiling_clip_detection_and_no_false_positive_on_parked_asset():
    """Brim-fill hitting N=4095 calibration ceiling (e.g. 600.0 L) must flag ceilingClipped; normal parking/fills must not."""
    from datetime import datetime, timezone
    from app.main import _MOD as cortex_server

    t0 = int(datetime(2026, 12, 30, 5, 30, 0, tzinfo=timezone.utc).timestamp() * 1000)
    fill_end = t0 + 410_000  # 05:36:50
    # 1. Real CAT 336D2L-4 brim-fill hitting 600.0 L ceiling and staying flat for 15 min
    clipped_can = [
        (t0, 543.2),
        (t0 + 180_000, 543.2),
        (t0 + 240_000, 565.9),
        (t0 + 360_000, 599.2),
        (fill_end, 600.0),
    ] + [(fill_end + 60_000 * i, 600.0) for i in range(1, 20)]

    pc, clipped_ends = cortex_server._analyze_probe_ceiling(
        clipped_can, clipped_can, [fill_end], engine_on_sec=18000, total_consumed_l=-1.0
    )
    assert pc is not None
    assert pc["ceilingL"] == 600.0
    assert pc["isPinnedNow"] is True
    assert pc["clippedRefuelCount"] == 1
    assert fill_end in clipped_ends
    assert "N=4095" in pc["note"]

    # 2. Normal overnight parking at 543.2 L (no refuel, engine off) -> must NOT trigger ceiling alert
    parked_can = [(t0 + 60_000 * i, 543.2) for i in range(30)]
    pc_park, ends_park = cortex_server._analyze_probe_ceiling(
        parked_can, parked_can, [], engine_on_sec=0, total_consumed_l=0.0
    )
    assert pc_park is None
    assert ends_park == set()

    # 3. Normal non-clipped refuel peaking at 610.5 L and immediately burning down -> must NOT trigger
    normal_fill = [
        (t0, 440.0),
        (t0 + 180_000, 550.0),
        (fill_end, 610.5),
        (fill_end + 60_000, 609.1),
        (fill_end + 120_000, 607.4),
        (fill_end + 180_000, 605.8),
        (fill_end + 240_000, 604.2),
        (fill_end + 300_000, 602.5),
    ]
    pc_norm, ends_norm = cortex_server._analyze_probe_ceiling(
        normal_fill, normal_fill, [fill_end], engine_on_sec=7200, total_consumed_l=25.0
    )
    assert pc_norm is None
    assert ends_norm == set()


def test_live_fuel_hmr_engine_burn_refuel_drain_cutoff_and_rollforward():
    """TC-02..TC-05 & TC-07: Live-Fuel HMR computes real burn hours, ignores refuels/drains/parking, and rolls forward Base HMR."""
    from datetime import datetime, timezone
    from core.hmr import compute_live_fuel_hmr, roll_forward_machine_hmr

    t0 = int(datetime(2026, 12, 30, 6, 0, 0, tzinfo=timezone.utc).timestamp() * 1000)
    # 1. 3.0 hours active burn at 20 L/hr (540 -> 480 L), then 2.0 hours flat parked at 480 L,
    #    plus a +120 L refuel jump and a -25 L sudden drain spike (5 min -> 300 L/hr > cap)
    pts = []
    # 36 five-min intervals = 3.0 hrs burn (1.67 L drop per 5 min = 20 L/hr)
    cur_f = 540.0
    for i in range(37):
        pts.append((t0 + i * 300_000, round(cur_f, 2)))
        cur_f -= 1.67
    # 24 five-min intervals = 2.0 hrs flat parked at 480 L
    t_park = t0 + 37 * 300_000
    for i in range(24):
        pts.append((t_park + i * 300_000, 480.0))
    # Sudden refuel +120 L -> 600 L, then sudden drain -25 L in 5 min (300 L/hr > max cap)
    t_ev = t_park + 24 * 300_000
    pts.append((t_ev, 600.0))
    pts.append((t_ev + 300_000, 575.0))

    res = compute_live_fuel_hmr(
        pts,
        max_physical_burn_lhr=40.0,
        min_active_burn_lhr=3.0,
        engine_on_sec=10 * 3600,  # Ignition stuck ON for 10h!
        total_consumed_l=60.0,
        win_start_date="2026-12-30",
        win_end_date="2026-12-30",
    )
    assert 2.85 <= res["periodFuelHmrHrs"] <= 3.15
    assert 19.0 <= res["fuelBurnRateLhr"] <= 21.5
    assert res["alignmentStatus"] == "IGN_OVERCOUNT"
    assert res["hmrVarianceHrs"] > 6.5

    # 2. GPS-only / no LLS asset (ZAXIS 370GI-5 pattern) -> 0.0 hrs, NO_LLS_DATA, zero crashes
    res_nolls = compute_live_fuel_hmr([], engine_on_sec=17 * 3600, total_consumed_l=0.0)
    assert res_nolls["periodFuelHmrHrs"] == 0.0
    assert res_nolls["alignmentStatus"] == "NO_LLS_DATA"

    # 3. Cumulative Base HMR roll-forward (Base 4520.0 on Dec 26 + 5.0h Dec 26 + 6.5h Dec 27 -> Opening 4531.5 on Dec 28)
    rolled = roll_forward_machine_hmr(
        {"baseHmr": 4520.0, "baseDate": "2026-12-26", "notes": "Cab verified"},
        {"2026-12-26": 5.0, "2026-12-27": 6.5, "2026-12-28": 4.2},
        start_s="2026-12-28",
        end_s="2026-12-28",
        period_fuel_hrs=4.2,
    )
    assert rolled["hasBaseline"] is True
    assert rolled["openingHmr"] == 4531.5
    assert rolled["closingHmr"] == 4535.7


def test_hmr_baselines_diesel_rate_and_export_reports_csv_xlsx(tmp_path, monkeypatch):
    """TC-01, TC-06, TC-08..TC-11: Chhatarpur rate API, tenant-isolated Base HMR DB, and CSV + 3-sheet XLSX exports."""
    import io
    from datetime import datetime, timezone
    from openpyxl import load_workbook
    from app.main import _MOD as cortex_server

    tc = TestClient(vercel_app)
    hdr = _make_valid_session_hdr(tmp_path)
    monkeypatch.setattr(cortex_server, "IAM_DB", get_iam_db())
    cortex_server._CACHE._store.clear()

    # Auth guard checks (401 without token)
    assert tc.get("/api/cortex/diesel-rate?city=chhatarpur").status_code == 401
    assert tc.get("/api/cortex/hmr-baselines").status_code == 401
    assert tc.get("/api/cortex/export-report?reportType=all&format=xlsx&startDate=2026-12-30&endDate=2026-12-30").status_code == 401

    # Validation checks (422)
    assert tc.post("/api/cortex/hmr-baselines", json={"assetId": 70533, "assetName": "CAT 336D2L-4", "baseHmr": -5, "baseDate": "2026-12-26"}, headers=hdr).status_code == 422
    assert tc.get("/api/cortex/export-report?reportType=invalid&format=csv&startDate=2026-12-30&endDate=2026-12-30", headers=hdr).status_code == 422

    # Save Base HMR for FortuneStonesAdmin -> persisted and isolated from WCLAdmin
    today_s = datetime.now(cortex_server.IST_TZ).date().isoformat()
    r_save = tc.post(
        "/api/cortex/hmr-baselines",
        json={"assetId": 70533, "assetName": "CAT HYDRAULIC EXCAVATOR -336D2L-4", "baseHmr": 4520.5, "baseDate": today_s, "notes": "Cab gauge"},
        headers=hdr,
    )
    assert r_save.status_code == 200
    assert r_save.json()["baseline"]["baseHmr"] == 4520.5
    assert cortex_server.IAM_DB.list_hmr_baselines("WCLAdmin") == {}

    # Mock upstream responses for deterministic export verification (includes leading-space CAT 336D2L-4!)
    base_ms = int(datetime.strptime(f"{today_s} 05:30:00", "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc).timestamp() * 1000)

    async def fake_request(method, path, params=None, json_body=None, incoming_auth=None):
        if path == "/omnicomm/omnicomm-asset":
            return [{
                "id": 70533,
                "name": " CAT HYDRAULIC EXCAVATOR -336D2L-4",
                "siteName": "Kathera",
                "assetClassName": "Excavator general",
                "assetCapacity": 10.0,
                "isFuelSensorInstalled": True,
                "imeiNumber": None,
            }]
        if path == "/asset":
            return [{"id": 70533, "name": " CAT HYDRAULIC EXCAVATOR -336D2L-4", "imeiNumber": "1204006855"}]
        if path == "/site/":
            return [{"id": 7615, "name": "Kathera"}]
        if path == "/omnicomm/dashboard-summary":
            return [{
                "assetName": " CAT HYDRAULIC EXCAVATOR -336D2L-4",
                "initialFuelLevel": 542.0,
                "currentFuelLevel": 600.0,
                "netChange": 57.0,
                "totalFuelConsumption": 40.0,
                "avgHourlyConsumption": 4.0,
                "refuelingCount": 1,
                "refuelingTotal": 57.0,
                "engineOnTime": 36000,
                "engineIdleTime": 0,
                "engineOffTime": 50400,
            }]
        if path == "/omnicomm/fuel-events":
            return [{
                "vehicle": " CAT HYDRAULIC EXCAVATOR -336D2L-4",
                "startTime": f"{today_s} 05:33:21",
                "endTime": f"{today_s} 05:36:51",
                "event": "Refueling",
                "volume": 56.8,
                "address": "MD1605, Ranipura, Kathara, Chhatarpur, MP",
            }]
        if path == "/omnicomm/fuel-consumption-report":
            return {
                " CAT HYDRAULIC EXCAVATOR -336D2L-4": [
                    {"date": today_s, "initialVolume": 542.8, "refuelingVolume": 57.0, "drainingVolume": 0.0, "actualConsumption": 40.0, "finalVolume": 600.0, "engineOperationTime": "00:10:00:00"}
                ]
            }
        if path == "/omnicomm/chartData":
            pts = [
                [base_ms, 543.2],
                [base_ms + 180_000, 565.0],
                [base_ms + 360_000, 599.2],
                [base_ms + 410_000, 600.0],
            ] + [[base_ms + 410_000 + 60_000 * i, 600.0] for i in range(1, 15)]
            # Plus 1 hour of active burn (600 -> 580 L over 12 five-min buckets)
            t_b = base_ms + 410_000 + 15 * 60_000
            for j in range(1, 13):
                pts.append([t_b + j * 300_000, round(600.0 - j * 1.67, 2)])
            return {" CAT HYDRAULIC EXCAVATOR -336D2L-4": {"canData": pts, "ignitionData": [[base_ms, 1]]}}
        if path == "/map/asset-locations":
            return {"70533": {"timestamp": f"{today_s} 05:30:00", "vehicleStatus": "ACTIVE", "latestSpeed": 0.0}}
        return []

    monkeypatch.setattr(cortex_server.client, "request", fake_request)

    # 1. Refuel CSV export (must include trimmed name & Max Cap 600 L note, NO Asset ID / IMEI!)
    r_ref = tc.get(f"/api/cortex/export-report?reportType=refuel&format=csv&startDate={today_s}&endDate={today_s}&dieselRate=100.97&rateLabel=Chhatarpur%20(MP)", headers=hdr)
    assert r_ref.status_code == 200
    assert "text/csv" in r_ref.headers["content-type"]
    ref_txt = r_ref.content.decode("utf-8-sig")
    assert "CAT HYDRAULIC EXCAVATOR -336D2L-4" in ref_txt
    assert "Max Cap 600 L" in ref_txt
    assert "56.8" in ref_txt
    assert "Asset ID" not in ref_txt and "IMEI" not in ref_txt and "1204006855" not in ref_txt

    # 2. Consumption CSV export (must include daily breakdown, NO Asset ID / IMEI!)
    r_con = tc.get(f"/api/cortex/export-report?reportType=consumption&format=csv&startDate={today_s}&endDate={today_s}&dieselRate=100.97&rateLabel=Chhatarpur%20(MP)", headers=hdr)
    assert r_con.status_code == 200
    con_txt = r_con.content.decode("utf-8-sig")
    assert "Daily Per-Equipment Breakdown" in con_txt
    assert "Asset ID" not in con_txt and "IMEI" not in con_txt and "1204006855" not in con_txt

    # 3. Machine HMR CSV export (must show Base HMR 4520.5 -> Closing HMR ~4521.5, NO Asset ID / IMEI!)
    r_hmr = tc.get(f"/api/cortex/export-report?reportType=hmr&format=csv&startDate={today_s}&endDate={today_s}&dieselRate=100.97&rateLabel=Chhatarpur%20(MP)", headers=hdr)
    assert r_hmr.status_code == 200
    hmr_txt = r_hmr.content.decode("utf-8-sig")
    assert "4520.5" in hmr_txt
    assert "4521." in hmr_txt
    assert "Asset ID" not in hmr_txt and "IMEI" not in hmr_txt and "1204006855" not in hmr_txt

    # 4. Complete 3-Sheet Excel Workbook (.xlsx) — verify NO Asset ID or IMEI header on any sheet
    r_xl = tc.get(f"/api/cortex/export-report?reportType=all&format=xlsx&startDate={today_s}&endDate={today_s}&dieselRate=100.97&rateLabel=Chhatarpur%20(MP)", headers=hdr)
    assert r_xl.status_code == 200
    assert "spreadsheetml.sheet" in r_xl.headers["content-type"]
    wb = load_workbook(io.BytesIO(r_xl.content))
    assert wb.sheetnames == ["Consumption Report", "Refuel Report", "Machine HMR"]
    for sn in wb.sheetnames:
        hdr_vals = [c.value for c in wb[sn][4]]
        assert "Asset ID" not in hdr_vals and "IMEI" not in hdr_vals
    assert wb["Refuel Report"].max_row >= 6
    assert wb["Machine HMR"].max_row >= 6

    # 5. Live Diesel Rate API endpoint (Chhatarpur) returns valid INR rate
    r_rate = tc.get("/api/cortex/diesel-rate?city=chhatarpur", headers=hdr)
    assert r_rate.status_code == 200
    rj = r_rate.json()
    assert rj["city"] == "chhatarpur"
    assert rj["label"] == "Chhatarpur (MP)"
    assert 70.0 <= float(rj["rateInr"]) <= 140.0


def test_cortex_f_drain_guard_integration_nullifies_false_and_keeps_real_drain(monkeypatch):
    """Verify Cortex-F `_apply_drain_guard_to_events` integrates fuel-drain-guard L1-L4 end-to-end:
    - 7s impossible duration spike -> nullified in-route (IMPOSSIBLE_DURATION)
    - 60s quarry bounce-back that recovers >100% within 45m -> nullified (BOUNCE_BACK_RECOVERY)
    - 3-min stationary real theft with <5% rebound through EOD -> kept (CONFIRMED_FINAL)
    - Refueling event -> passes through untouched
    """
    from datetime import datetime, timedelta, timezone
    from app.main import _MOD as cortex_server

    async def _fake_req(method, path, **kwargs):
        return []

    monkeypatch.setattr(cortex_server.client, "request", _fake_req)

    # Synthetic historical day (2026-12-27) so elapsed_min >= 90 -> full lifecycle through EOD
    base_dt = datetime(2026, 12, 27, 0, 0, 0, tzinfo=timezone.utc)
    def _ms(h, m, s=0):
        return int((base_dt + timedelta(hours=h, minutes=m, seconds=s)).timestamp() * 1000)

    # Asset 70531 canData:
    #   05:40-05:45 steady 480 L (7s spike event at 05:43:28-05:43:35 -> L1 kills before recovery check)
    #   06:00-06:04 steady 478 L -> 06:04:00-06:05:00 drops to 461.9 L -> by 06:35 bounces back to 480 L (L3 kills)
    #   11:40-11:44 steady 490 L -> 11:44:00-11:47:00 drops to 469.6 L (-20.4 L) -> stays ~469 L through 18:00 (real!)
    can_pts = [
        [_ms(5, 30), 480.0], [_ms(5, 42), 480.0], [_ms(5, 43, 35), 459.2], [_ms(5, 50), 480.0],
        [_ms(5, 58), 478.0], [_ms(6, 0), 478.0], [_ms(6, 3), 478.0],
        [_ms(6, 4), 478.0], [_ms(6, 5), 461.9], [_ms(6, 10), 463.0],
        [_ms(6, 20), 471.0], [_ms(6, 35), 480.0], [_ms(7, 0), 479.5],
        [_ms(11, 35), 490.0], [_ms(11, 40), 490.0], [_ms(11, 43), 490.0],
        [_ms(11, 44), 490.0], [_ms(11, 45), 481.0], [_ms(11, 46), 474.0], [_ms(11, 47), 469.6],
        [_ms(12, 2), 469.5], [_ms(12, 17), 469.4], [_ms(12, 32), 469.2],
        [_ms(13, 17), 469.0], [_ms(16, 0), 468.5], [_ms(22, 0), 468.2],
    ]
    live_cd = {
        "HYDRAULIC EXCAVATOR -Zaxis 370GI-6": {
            "assetId": 70531,
            "assetName": "HYDRAULIC EXCAVATOR -Zaxis 370GI-6",
            "canData": can_pts,
        }
    }
    asset_meta = {
        "HYDRAULIC EXCAVATOR -ZAXIS 370GI-6": {
            "id": 70531,
            "name": "HYDRAULIC EXCAVATOR -Zaxis 370GI-6",
            "assetClass": "Excavator general",
        }
    }
    events = [
        # 1. Impossible 7s spike (ISO Z wall-clock format like Cognecto Beta)
        {
            "vehicle": "HYDRAULIC EXCAVATOR -Zaxis 370GI-6",
            "event": "Draining",
            "startTime": "2026-12-27T05:43:28Z",
            "endTime": "2026-12-27T05:43:35Z",
            "volume": 20.8,
        },
        # 2. 60s quarry bounce-back (recovers >100% by T+30m)
        {
            "vehicle": "HYDRAULIC EXCAVATOR -Zaxis 370GI-6",
            "event": "Draining",
            "startTime": "2026-12-27T06:04:00Z",
            "endTime": "2026-12-27T06:05:00Z",
            "volume": 16.1,
        },
        # 3. Genuine 3-minute stationary theft (-20.4 L, stays down all day)
        {
            "vehicle": "HYDRAULIC EXCAVATOR -Zaxis 370GI-6",
            "event": "Draining",
            "startTime": "2026-12-27 11:44:00",
            "endTime": "2026-12-27 11:47:00",
            "volume": 20.4,
        },
        # 4. Refueling event (must pass through untouched)
        {
            "vehicle": "HYDRAULIC EXCAVATOR -Zaxis 370GI-6",
            "event": "Refueling",
            "startTime": "2026-12-27 08:00:00",
            "endTime": "2026-12-27 08:04:00",
            "volume": 95.0,
        },
    ]

    filtered, suppressed = asyncio.run(
        cortex_server._apply_drain_guard_to_events(
            scope="test-guard-tenant",
            authorization="Bearer dummy",
            fuel_events=events,
            asset_meta_by_name=asset_meta,
            live_cd=live_cd,
        )
    )

    drains_kept = [e for e in filtered if str(e.get("event", "")).lower().startswith("drain")]
    refuels_kept = [e for e in filtered if str(e.get("event", "")).lower().startswith("refuel")]

    assert len(refuels_kept) == 1
    assert len(drains_kept) == 1
    assert drains_kept[0]["startTime"] == "2026-12-27 11:44:00"
    assert drains_kept[0]["guardState"] == "CONFIRMED_FINAL"
    assert len(suppressed) == 2
    sup_reasons = {r for s in suppressed for r in s["reasons"]}
    assert "IMPOSSIBLE_DURATION" in sup_reasons
    assert "BOUNCE_BACK_RECOVERY" in sup_reasons
