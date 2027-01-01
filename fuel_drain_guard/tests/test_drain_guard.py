"""Unit & lifecycle tests covering Layers 1, 2, 3, 4A, and 4B of fuel-drain-guard."""
from datetime import datetime, timedelta, timezone

from fuel_drain_guard import (
    AlertState,
    DrainCandidate,
    DrainGuardEngine,
    FuelPacket,
    HardwareCapability,
    RejectionReason,
)


def _ts(h: int, m: int, s: int = 0) -> datetime:
    return datetime(2026, 12, 31, h, m, s, tzinfo=timezone.utc)


def test_layer1_instant_in_route_nullification_for_7sec_spike_and_ramp_movement():
    engine = DrainGuardEngine()

    # Case A: 7-second 20.8 L spike (10,697 L/hr) -> NULLIFIED_IN_ROUTE immediately at T+0
    cand_7s = DrainCandidate(
        alert_id="CHGI4-0543",
        asset_id="70906",
        asset_name="HYDRAULIC EXCAVATOR -ZAXIS - CH-GI-4",
        asset_class="excavator",
        start_ts=_ts(5, 43, 28),
        end_ts=_ts(5, 43, 35),
        volume_l=20.8,
    )
    pts_7s = [
        FuelPacket(ts=_ts(5, 40, 0), fuel_l=245.0, lat=25.0822, lon=80.0055, alt_m=209.0),
        FuelPacket(ts=_ts(5, 43, 28), fuel_l=252.0, lat=25.0822, lon=80.0055, alt_m=209.0),
        FuelPacket(ts=_ts(5, 43, 35), fuel_l=231.2, lat=25.0822, lon=80.0055, alt_m=209.0),
    ]
    t1 = engine.on_alert_popped(cand_7s, pts_7s)
    assert t1.state == AlertState.NULLIFIED_IN_ROUTE
    assert RejectionReason.IMPOSSIBLE_DURATION in t1.reasons
    assert not t1.customer_notified

    # Case B: Moving 45m down quarry ramp (Δalt 22m) over 60s -> NULLIFIED_IN_ROUTE immediately at T+0
    cand_ramp = DrainCandidate(
        alert_id="CHGI4-0746",
        asset_id="70906",
        asset_name="HYDRAULIC EXCAVATOR -ZAXIS - CH-GI-4",
        asset_class="excavator",
        start_ts=_ts(7, 45, 55),
        end_ts=_ts(7, 46, 55),
        volume_l=15.8,
    )
    pts_ramp = [
        FuelPacket(ts=_ts(7, 44, 0), fuel_l=234.0, lat=25.08228, lon=80.00556, alt_m=221.0),
        FuelPacket(ts=_ts(7, 45, 55), fuel_l=228.7, lat=25.08224, lon=80.00597, alt_m=208.0),
        FuelPacket(ts=_ts(7, 46, 55), fuel_l=212.9, lat=25.08255, lon=80.00603, alt_m=199.0),
    ]
    t2 = engine.on_alert_popped(cand_ramp, pts_ramp)
    assert t2.state == AlertState.NULLIFIED_IN_ROUTE
    assert RejectionReason.ACTIVE_MOVEMENT_DISPLACEMENT in t2.reasons
    assert RejectionReason.RAMP_ALTITUDE_TILT in t2.reasons


def test_layer3_scheduled_bounce_back_nullification_at_45m_and_retraction_callback():
    notified: list[str] = []
    retracted: list[tuple[str, str]] = []
    engine = DrainGuardEngine(
        checkpoints_min=(15, 30, 45, 90),
        on_notify_customer=lambda a: notified.append(a.candidate.alert_id),
        on_retract_alert=lambda a, c: retracted.append((a.candidate.alert_id, c.checkpoint_label)),
    )

    cand = DrainCandidate(
        alert_id="BOUNCE-45M",
        asset_id="70531",
        asset_name="HYDRAULIC EXCAVATOR -Zaxis 370GI-6",
        asset_class="excavator",
        start_ts=_ts(6, 0, 0),
        end_ts=_ts(6, 3, 0),
        volume_l=20.0,
    )

    # Stationary parked drop at 06:00-06:03 (500 -> 480 L), stays at 480 L through 06:35, then bounces back to 498 L at 06:42!
    pts: list[FuelPacket] = []
    for m in range(40, 60):
        pts.append(FuelPacket(ts=_ts(5, m), fuel_l=500.0, ignition=0, lat=25.083, lon=80.005, alt_m=220.0))
    pts.append(FuelPacket(ts=_ts(6, 0), fuel_l=500.0, ignition=0, lat=25.083, lon=80.005, alt_m=220.0))
    pts.append(FuelPacket(ts=_ts(6, 3), fuel_l=480.0, ignition=0, lat=25.083, lon=80.005, alt_m=220.0))
    for m in range(5, 36, 3):
        pts.append(FuelPacket(ts=_ts(6, m), fuel_l=480.0, ignition=0, lat=25.083, lon=80.005, alt_m=220.0))
    # Bounces back at T+40m..T+45m (machine returns to level ground)
    for m in range(41, 50, 2):
        pts.append(FuelPacket(ts=_ts(6, m), fuel_l=498.0, ignition=1, lat=25.083, lon=80.005, alt_m=220.0))

    tracked = engine.evaluate_full_lifecycle(cand, pts)
    assert "BOUNCE-45M" in notified  # High-confidence parked drop triggered provisional alert
    assert tracked.state == AlertState.NULLIFIED_BOUNCE_BACK
    assert RejectionReason.BOUNCE_BACK_RECOVERY in tracked.reasons
    assert retracted == [("BOUNCE-45M", "T+45m")]


def test_real_theft_survives_all_checkpoints_and_eod_even_if_refueled_later():
    engine = DrainGuardEngine()
    cand = DrainCandidate(
        alert_id="REAL-THEFT-20L",
        asset_id="70531",
        asset_name="HYDRAULIC EXCAVATOR -Zaxis 370GI-6",
        asset_class="excavator",
        start_ts=_ts(11, 42, 0),
        end_ts=_ts(11, 46, 0),
        volume_l=20.4,
    )

    pts: list[FuelPacket] = []
    # Steady 507.3 L before drain
    for m in range(20, 42, 2):
        pts.append(FuelPacket(ts=_ts(11, m), fuel_l=507.3, ignition=0, lat=25.083, lon=80.005, alt_m=220.0))
    pts.append(FuelPacket(ts=_ts(11, 43), fuel_l=501.0, ignition=0, lat=25.083, lon=80.005, alt_m=220.0))
    pts.append(FuelPacket(ts=_ts(11, 45), fuel_l=492.0, ignition=0, lat=25.083, lon=80.005, alt_m=220.0))
    pts.append(FuelPacket(ts=_ts(11, 46), fuel_l=486.9, ignition=0, lat=25.083, lon=80.005, alt_m=220.0))
    # Stays low (slowly burning down) for 2 hours
    for step in range(1, 25):
        t = _ts(11, 46) + timedelta(minutes=step * 5)
        pts.append(FuelPacket(ts=t, fuel_l=round(486.9 - step * 0.4, 1), ignition=1, lat=25.083, lon=80.005, alt_m=220.0))
    # Explicit +60 L refuel at 14:00 (must NOT trick rebound detector into nullifying the earlier real theft!)
    for step in range(1, 10):
        t = _ts(14, 0) + timedelta(minutes=step * 2)
        pts.append(FuelPacket(ts=t, fuel_l=540.0, ignition=0, lat=25.083, lon=80.005, alt_m=220.0))

    tracked = engine.evaluate_full_lifecycle(cand, pts, eod_ts=_ts(23, 55))
    assert tracked.state == AlertState.CONFIRMED_FINAL
    assert tracked.eod_verified is True
    assert tracked.latest_metrics.refuel_detected_after is True
    assert not tracked.is_nullified


def test_layer4a_adaptive_slosh_floor_suppresses_engine_on_noise_but_keeps_parked_theft_strict():
    engine = DrainGuardEngine()
    # Build 14-day noisy working history (~18 L digging slosh swings while Engine ON)
    hist: list[FuelPacket] = []
    t0 = datetime(2026, 12, 20, 8, 0, tzinfo=timezone.utc)
    for idx in range(120):
        val = 300.0 - (18.0 if idx % 4 == 2 else 0.0)
        hist.append(FuelPacket(ts=t0 + timedelta(minutes=idx * 2), fuel_l=val, ignition=1))

    prof = engine.calibrate_machine("70906", "excavator", hist)
    assert prof.working_p95_slosh_l >= 17.0
    assert prof.adaptive_engine_on_min_l >= 22.0
    assert prof.parked_engine_off_min_l == 12.0  # Still strict when parked!

    # A 19 L Engine-ON drop -> blocked by Layer 4A adaptive working slosh floor!
    cand_on = DrainCandidate(
        alert_id="ON-SLOSH",
        asset_id="70906",
        asset_name="CH-GI-4",
        asset_class="excavator",
        start_ts=_ts(10, 0),
        end_ts=_ts(10, 3),
        volume_l=19.0,
    )
    pts_on = [
        FuelPacket(ts=_ts(9, 55), fuel_l=300.0, ignition=1, lat=25.08, lon=80.00),
        FuelPacket(ts=_ts(10, 0), fuel_l=300.0, ignition=1, lat=25.08, lon=80.00),
        FuelPacket(ts=_ts(10, 3), fuel_l=281.0, ignition=1, lat=25.08, lon=80.00),
    ]
    res_on = engine.on_alert_popped(cand_on, pts_on)
    assert res_on.state == AlertState.NULLIFIED_IN_ROUTE
    assert RejectionReason.BELOW_ADAPTIVE_SLOSH_FLOOR in res_on.reasons

    # A 16 L parked Engine-OFF theft on the SAME machine -> STILL CAUGHT!
    cand_off = DrainCandidate(
        alert_id="OFF-THEFT",
        asset_id="70906",
        asset_name="CH-GI-4",
        asset_class="excavator",
        start_ts=_ts(2, 0),
        end_ts=_ts(2, 4),
        volume_l=16.0,
    )
    pts_off = [
        FuelPacket(ts=_ts(1, 50), fuel_l=300.0, ignition=0, lat=25.08, lon=80.00),
        FuelPacket(ts=_ts(2, 0), fuel_l=300.0, ignition=0, lat=25.08, lon=80.00),
        FuelPacket(ts=_ts(2, 4), fuel_l=284.0, ignition=0, lat=25.08, lon=80.00),
        FuelPacket(ts=_ts(2, 10), fuel_l=284.0, ignition=0, lat=25.08, lon=80.00),
    ]
    res_off = engine.on_alert_popped(cand_off, pts_off)
    assert res_off.state == AlertState.CONFIRMED_PROVISIONAL


def test_layer4b_dual_lls_and_imu_tilt_veto():
    engine = DrainGuardEngine()
    engine.register_hardware(
        "70906",
        HardwareCapability(has_dual_lls=True, has_imu_tilt=True, max_safe_tilt_deg=8.0, max_dual_probe_divergence_l=15.0),
    )

    cand = DrainCandidate(
        alert_id="TILT-BENCH",
        asset_id="70906",
        asset_name="CH-GI-4",
        asset_class="excavator",
        start_ts=_ts(8, 0),
        end_ts=_ts(8, 3),
        volume_l=22.0,
    )
    # Machine sits parked on a 12.5 deg slope: Probe 1 drops -22 L while opposite Probe 2 rises +21 L (fused net drop = 0.5 L!)
    pts = [
        FuelPacket(ts=_ts(7, 55), fuel_l=300.0, ignition=0, lat=25.08, lon=80.00, probe1_l=300.0, probe2_l=300.0, pitch_deg=1.0, roll_deg=0.5),
        FuelPacket(ts=_ts(8, 0), fuel_l=300.0, ignition=0, lat=25.08, lon=80.00, probe1_l=300.0, probe2_l=300.0, pitch_deg=12.5, roll_deg=2.0),
        FuelPacket(ts=_ts(8, 3), fuel_l=278.0, ignition=0, lat=25.08, lon=80.00, probe1_l=278.0, probe2_l=321.0, pitch_deg=12.5, roll_deg=2.0),
        FuelPacket(ts=_ts(8, 6), fuel_l=278.0, ignition=0, lat=25.08, lon=80.00, probe1_l=278.0, probe2_l=321.0, pitch_deg=12.5, roll_deg=2.0),
    ]
    res = engine.on_alert_popped(cand, pts)
    assert res.state == AlertState.NULLIFIED_IN_ROUTE
    assert RejectionReason.HARDWARE_IMU_TILT_VETO in res.reasons
    assert RejectionReason.HARDWARE_DUAL_LLS_DIVERGENCE in res.reasons


def test_sqlite_store_persistence_across_restarts_and_adapters(tmp_path):
    from fuel_drain_guard import SQLiteStore, from_cognecto_event, from_omnicomm_chart_and_gps

    db_file = tmp_path / "guard_state.db"

    # Process 1: T+0 alert pops and gets saved to SQLite
    eng1 = DrainGuardEngine(store=SQLiteStore(db_file))
    cand = from_cognecto_event(
        {
            "vehicle": "HYDRAULIC EXCAVATOR -Zaxis 370GI-6",
            "startTime": "2026-12-31T06:00:00Z",
            "endTime": "2026-12-31T06:03:00Z",
            "volume": 19.5,
        },
        asset_id="70531",
        asset_class="excavator",
        alert_id="SQLITE-PERSIST-1",
    )
    can_t0 = [
        [int(_ts(5, 50).timestamp() * 1000), 500.0],
        [int(_ts(6, 0).timestamp() * 1000), 500.0],
        [int(_ts(6, 3).timestamp() * 1000), 480.5],
        [int(_ts(6, 5).timestamp() * 1000), 480.5],
    ]
    gps_t0 = [
        {"timestamp": "2026-12-31T06:00:00Z", "latitude": 25.083, "longitude": 80.005, "altitude": "220.0", "ignition": 0},
        {"timestamp": "2026-12-31T06:03:00Z", "latitude": 25.083, "longitude": 80.005, "altitude": "220.0", "ignition": 0},
    ]
    t0_pkts = from_omnicomm_chart_and_gps(can_t0, gps_t0)
    r0 = eng1.on_alert_popped(cand, t0_pkts)
    assert r0.state == AlertState.CONFIRMED_PROVISIONAL

    # Process 2 (fresh engine after restart!): T+15m check sees bounce-back and nullifies!
    eng2 = DrainGuardEngine(store=SQLiteStore(db_file))
    can_t15 = can_t0 + [
        [int(_ts(6, 12).timestamp() * 1000), 497.0],
        [int(_ts(6, 15).timestamp() * 1000), 498.5],
    ]
    t15_pkts = from_omnicomm_chart_and_gps(can_t15, gps_t0)
    due = eng2.recheck_due(lambda _aid: t15_pkts, now=_ts(6, 18))
    assert len(due) == 1
    assert due[0].state == AlertState.NULLIFIED_BOUNCE_BACK
    assert eng2.active_customer_alerts() == []


def test_http_sidecar_microservice_endpoints(tmp_path):
    import json
    import threading
    from urllib.request import Request, urlopen
    from fuel_drain_guard import create_server

    srv = create_server("127.0.0.1", 0, db_path=str(tmp_path / "http.db"))
    port = srv.server_address[1]
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        base = f"http://127.0.0.1:{port}"
        with urlopen(f"{base}/health") as r:
            h = json.loads(r.read().decode())
            assert h["status"] == "ok"

        # Intercept an impossible 7-second drop over HTTP
        payload = json.dumps(
            {
                "alert": {
                    "alert_id": "HTTP-7S",
                    "asset_id": "70906",
                    "vehicle": "CH-GI-4",
                    "asset_class": "excavator",
                    "startTime": "2026-12-31T05:43:28Z",
                    "endTime": "2026-12-31T05:43:35Z",
                    "volume": 20.8,
                },
                "packets": [
                    {"ts": "2026-12-31T05:43:28Z", "fuel_l": 252.0},
                    {"ts": "2026-12-31T05:43:35Z", "fuel_l": 231.2},
                ],
            }
        ).encode()
        req = Request(f"{base}/v1/alerts/intercept", data=payload, headers={"Content-Type": "application/json"}, method="POST")
        with urlopen(req) as r:
            res = json.loads(r.read().decode())
            assert res["state"] == "NULLIFIED_IN_ROUTE"
            assert "IMPOSSIBLE_DURATION" in res["reasons"]
    finally:
        srv.shutdown()
        srv.server_close()
