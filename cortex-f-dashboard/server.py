"""Cortex-F | Fuel & Fleet Intelligence — FastAPI Backend & Static Host."""
import asyncio
import csv
import json
import logging
import math
import os
import re
import sys
import time
import uuid
from bisect import bisect_left
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import httpx
from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, Response

ROOT_DIR = Path(__file__).resolve().parent.parent
DASH_DIR = Path(__file__).resolve().parent
GUARD_PKG_DIR = ROOT_DIR / "fuel_drain_guard"
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))
if str(DASH_DIR) not in sys.path:
    sys.path.insert(0, str(DASH_DIR))
if GUARD_PKG_DIR.exists() and str(GUARD_PKG_DIR) not in sys.path:
    sys.path.insert(0, str(GUARD_PKG_DIR))

from app.cognecto_client import CognectoClient, decode_jwt_payload  # noqa: E402
from fuel_drain_guard import (  # noqa: E402
    AlertState as DrainGuardState,
    DrainGuardEngine,
    from_cognecto_event,
    from_omnicomm_chart_and_gps,
    parse_timestamp as dg_parse_ts,
)
from core.auth import AuthContext, init_auth_runtime, require_auth  # noqa: E402
from core.cache import BoundedTTLCache  # noqa: E402
from core.class_profiles import (  # noqa: E402
    build_class_profile_catalog,
    build_fleet_class_stats,
    resolve_asset_class_profile,
    sanitize_device_speed_kph,
)
from core.iam_db import IAMDatabase  # noqa: E402
from core.iam_routes import build_iam_router  # noqa: E402
from core.exporter import (  # noqa: E402
    build_consumption_rows,
    build_hmr_rows,
    build_refuel_rows,
    render_csv_bytes,
    render_xlsx_bytes,
)
from core.forensics import (  # noqa: E402
    classify_raw_packet_spikes,
    detect_raw_chart_drains,
    evaluate_drain_forensics,
    make_case_display_id,
    make_drain_case_key,
    shift_from_clock,
)
from core.hmr import compute_live_fuel_hmr, roll_forward_machine_hmr  # noqa: E402
from core.schemas import (  # noqa: E402
    DrainCaseReviewRequest,
    GeofenceCreate,
    HmrBaselineUpsertRequest,
    LoginRequest,
    MapTripsRequest,
    PatternFeedbackRequest,
    TripFeedbackRequest,
    validate_date_window,
)
from core.storage import TenantDrainCaseStore, TenantGeofenceStore, TenantTripRepoStore  # noqa: E402

logger = logging.getLogger("cortex_f")

client = CognectoClient()
IAM_DB = IAMDatabase()
init_auth_runtime(IAM_DB, client)


@asynccontextmanager
async def _lifespan(_app: FastAPI):
    try:
        yield
    finally:
        await client.aclose()


app = FastAPI(title="Cortex-F | Fuel & Fleet Intelligence API", lifespan=_lifespan)

# Env-configurable CORS (avoids wildcard '*' in production while keeping local dev frictionless)
_raw_origins = os.getenv("ALLOWED_ORIGINS", "").strip()
_allowed_origins = (
    [o.strip() for o in _raw_origins.split(",") if o.strip()]
    if _raw_origins
    else ["http://127.0.0.1:8099", "http://localhost:8099"]
)
app.add_middleware(
    CORSMiddleware,
    allow_origins=_allowed_origins,
    allow_methods=["GET", "POST", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "Accept"],
)
# Compress large JSON telemetry payloads (~80-88% wire size reduction)
app.add_middleware(GZipMiddleware, minimum_size=1024)


@app.middleware("http")
async def _timing_middleware(request: Request, call_next):
    t0 = time.perf_counter()
    response = await call_next(request)
    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 1)
    response.headers["X-Response-Time-Ms"] = str(elapsed_ms)
    if request.url.path.startswith("/api/cortex/"):
        logger.info("%s %s -> %s (%.1f ms)", request.method, request.url.path, response.status_code, elapsed_ms)
    return response


# Bounded LRU+TTL cache (128 entries max) with concurrent in-flight request coalescing
_CACHE = BoundedTTLCache(max_entries=128, default_ttl=600.0)


def _cache_get(key: str):
    return _CACHE.get(key)


def _cache_set(key: str, val: dict, ttl: float | None = None):
    _CACHE.set(key, val, ttl=ttl)


def _load_csv_map(filename: str, key_col: str) -> dict[str, dict]:
    p = DASH_DIR / "data" / filename
    if not p.exists():
        p = ROOT_DIR / filename
    out: dict[str, dict] = {}
    if p.exists():
        with p.open("r", encoding="utf-8-sig") as f:
            for r in csv.DictReader(f):
                k = (r.get(key_col) or "").strip().upper()
                if k:
                    out[k] = r
    return out


# Load static WCL MySQL/Timestream voltage & cutoff audit maps once on startup
CUTOFF_MAP = _load_csv_map("wcl_final_cutoff_voltages_all_79.csv", "Equipment")
M10 = _load_csv_map("wcl_imei_by_imei_cutoff_audit_10d.csv", "name")
M7V = _load_csv_map("wcl_live_voltage_7d_audit.csv", "name")
M7S = _load_csv_map("wcl_all_active_7d_summary.csv", "name")
M365 = _load_csv_map("wcl_offline_365d_historical_audit.csv", "name")


def smart_downsample(pts: list, max_pts: int = 240) -> list:
    if not pts or len(pts) <= max_pts:
        return pts
    keep = {0, len(pts) - 1}
    for i in range(1, len(pts)):
        try:
            if abs(float(pts[i][1]) - float(pts[i - 1][1])) >= 15.0:
                keep.add(i - 1)
                keep.add(i)
        except Exception:
            pass
    step = max(1, len(pts) // max_pts)
    for i in range(0, len(pts), step):
        keep.add(i)
    return [pts[i] for i in sorted(keep)]


def _analyze_probe_ceiling(
    all_can_pts: list[tuple[int, float]],
    win_can_pts: list[tuple[int, float]],
    refuel_end_ms_list: list[int],
    engine_on_sec: float = 0.0,
    total_consumed_l: float = 0.0,
) -> tuple[dict | None, set[int]]:
    """
    Detect top-of-probe / calibration-table ceiling saturation (N=4095 hard cap, e.g., 600.0 L
    on CAT 336D2L-4) without false-triggering on normal overnight parking or non-clipped fills.
    Returns (probe_ceiling_summary_or_None, set_of_clipped_refuel_end_ms).
    """
    if len(all_can_pts) < 6 or not win_can_pts:
        return None, set()

    max_l = max(v for _, v in all_can_pts)
    if max_l < 80.0:
        return None, set()

    is_round_cap = abs(max_l - round(max_l)) <= 0.2

    def _longest_flat_at_cap(pts: list[tuple[int, float]]) -> tuple[int, float]:
        best_n, best_m = 0, 0.0
        st_ms, cnt = None, 0
        for ts_ms, val in pts:
            if val >= max_l - 0.2:
                if st_ms is None:
                    st_ms = ts_ms
                    cnt = 1
                else:
                    cnt += 1
                dur = (ts_ms - st_ms) / 60_000.0
                if cnt > best_n or (cnt == best_n and dur > best_m):
                    best_n, best_m = cnt, dur
            else:
                st_ms, cnt = None, 0
        return best_n, best_m

    # 1. Check each Refuel event in the active window: did it drive fuel into max_l and flatline?
    clipped_ends: set[int] = set()
    for end_ms in refuel_end_ms_list:
        post_pts = [
            (ts, v) for ts, v in all_can_pts
            if (end_ms - 120_000) <= ts <= (end_ms + 30 * 60_000)
        ]
        if not post_pts:
            continue
        post_max = max(v for _, v in post_pts)
        if post_max < max_l - 0.5:
            continue
        flat_n, flat_m = _longest_flat_at_cap(post_pts)
        # Either >=3 consecutive packets (>=1.5m) flat at a whole-litre calibration cap, or >=15m flat plateau
        if (flat_n >= 3 and flat_m >= 1.5 and is_round_cap) or (flat_n >= 6 and flat_m >= 15.0):
            clipped_ends.add(end_ms)

    # 2. Check whether the tank is STILL pinned flat at max_l at the tail of the active window
    tail_pts = 0
    tail_start_ms = None
    tail_end_ms = win_can_pts[-1][0]
    for ts_ms, val in reversed(win_can_pts):
        if val >= max_l - 0.2:
            tail_pts += 1
            tail_start_ms = ts_ms
        else:
            break
    tail_min = ((tail_end_ms - tail_start_ms) / 60_000.0) if (tail_start_ms is not None and tail_pts >= 2) else 0.0
    # Guard against flagging normal overnight parking: require either a clipped refuel OR >=30m Engine ON with <=1 L burn
    zero_burn_while_on = (engine_on_sec >= 1800 and total_consumed_l <= 1.0 and is_round_cap)
    is_pinned_now = bool(tail_pts >= 6 and tail_min >= 10.0 and (clipped_ends or zero_burn_while_on))

    if not clipped_ends and not is_pinned_now:
        return None, set()

    ceil_r = round(max_l, 1)
    cap_txt = f"{ceil_r:.0f} L" if abs(ceil_r - round(ceil_r)) < 0.05 else f"{ceil_r:.1f} L"
    note = (
        f"Tank reached its calibrated sensor ceiling ({cap_txt} / N=4095). "
        f"Diesel filled above {cap_txt} sits in the upper tank dome / filler neck above the probe, "
        f"so bowser receipts for brim fills can read ~10–20 L higher and burn reads 0 L until level drops below {cap_txt}. "
        f"Operational control: stop refueling ~15–20 L below brim (or fill below 80% tank) for exact single-fill matching."
    )
    return {
        "ceilingL": ceil_r,
        "ceilingLabel": cap_txt,
        "isPinnedNow": is_pinned_now,
        "pinnedMinutes": round(tail_min, 1) if is_pinned_now else 0.0,
        "clippedRefuelCount": len(clipped_ends),
        "note": note,
    }, clipped_ends


def extract_ign_transitions(ign_pts: list) -> list:
    if not ign_pts:
        return []
    out = []
    prev = None
    for p in ign_pts:
        if not isinstance(p, (list, tuple)) or len(p) < 2:
            continue
        state = int(float(p[1]) > 0)
        if prev is None or state != prev:
            out.append([p[0], state])
            prev = state
    return out


def _auth_scope(authorization: str | None) -> str:
    if not authorization:
        return "default"
    tok = authorization.split(" ", 1)[1].strip() if " " in authorization else authorization.strip()
    claims = decode_jwt_payload(tok)
    return str(claims.get("userName") or claims.get("sub") or "user").strip()


# Mount Super Admin, Customer, Phone Auth, License & Activity Tracking Router
app.include_router(build_iam_router(client))


async def _get_omnicomm_assets(authorization: str | None = None, force_refresh: bool = False) -> list[dict]:
    scope = _auth_scope(authorization)
    ck = f"omnicomm_assets:{scope}"

    async def _load():
        assets = await client.request("GET", "/omnicomm/omnicomm-asset", incoming_auth=authorization)
        return {"items": assets if isinstance(assets, list) else []}

    res, _ = await _CACHE.coalesce(ck, _load, ttl=600.0, refresh=force_refresh)
    return res["items"]


def _dedup_merge_drains(base_events: list[dict], extra_drains: list[dict]) -> list[dict]:
    """Return subset of extra_drains not already covered within +/-20 min on same vehicle in base_events."""
    existing: list[tuple[str, int]] = []
    for ev in base_events:
        if not isinstance(ev, dict):
            continue
        if not str(ev.get("event") or "").strip().lower().startswith("drain"):
            continue
        vk = str(ev.get("vehicle") or "").strip().upper()
        st = str(ev.get("startTime") or ev.get("endTime") or "").strip().replace("T", " ").rstrip("Z")[:19]
        try:
            ms = int(datetime.strptime(st, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc).timestamp() * 1000)
            existing.append((vk, ms))
        except Exception:
            pass
    kept = []
    for d in extra_drains:
        vk = str(d.get("vehicle") or "").strip().upper()
        st = str(d.get("startTime") or "").strip().replace("T", " ").rstrip("Z")[:19]
        try:
            ms = int(datetime.strptime(st, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc).timestamp() * 1000)
        except Exception:
            continue
        if any(ev_k == vk and abs(ev_ms - ms) <= 20 * 60_000 for ev_k, ev_ms in existing):
            continue
        existing.append((vk, ms))
        kept.append(d)
    return kept


async def _supplement_and_persist_live_drains(
    *,
    scope: str,
    authorization: str | None,
    asset_ids: list[int],
    asset_meta_by_name: dict[str, dict],
    fuel_events: list[dict],
    start_s: str,
    end_s: str,
    fleet_class_stats: dict | None = None,
) -> dict:
    """
    1. Merge previously persisted live-detected drains (Neon Postgres / SQLite) for [start_s, end_s].
    2. Scan live /omnicomm/chartData across up to 14 days for small fleets (<=15 assets like Fortune)
       or up to 3 days for large fleets (>15 assets like WCL), persist any newly detected drains,
       and merge into fuel_events with +/-20 min deduplication against Beta events.
    3. Return the fetched live_cd dict so callers can derive live packet counts, active days, and
       ignition flips/day without making duplicate upstream calls.
    """
    try:
        persisted = IAM_DB.list_live_drains(scope, start_s, end_s)
        if persisted:
            fuel_events.extend(_dedup_merge_drains(fuel_events, persisted))
    except Exception:
        pass

    if not asset_ids:
        return {}

    today_ist = datetime.now(IST_TZ).date()
    today_ist_s = today_ist.isoformat()
    lookback_days = 13 if len(asset_ids) <= 15 else 2
    scan_floor_s = (today_ist - timedelta(days=lookback_days)).isoformat()
    if end_s < scan_floor_s:
        return {}

    live_d_start = max(start_s, scan_floor_s)
    live_d_end = min(end_s, today_ist_s)
    if live_d_start > live_d_end:
        return {}

    live_q_start = (
        datetime.strptime(f"{live_d_start} 00:00:00", "%Y-%m-%d %H:%M:%S") - timedelta(hours=5, minutes=30)
    ).strftime("%Y-%m-%d %H:%M:%S")
    try:
        live_cd = await client.request(
            "POST",
            "/omnicomm/chartData",
            json_body={
                "parameter": "Fuel Tank (in ltr)",
                "status": "Normal",
                "startDateTime": live_q_start,
                "endDateTime": f"{live_d_end} 23:59:59",
                "assetIds": asset_ids[:80],
            },
            incoming_auth=authorization,
        )
        if isinstance(live_cd, dict):
            live_drains = detect_raw_chart_drains(
                live_cd,
                fuel_events,
                start_date=start_s,
                end_date=end_s,
                asset_meta_by_name=asset_meta_by_name,
                fleet_class_stats=fleet_class_stats,
            )
            if live_drains:
                try:
                    IAM_DB.save_live_drains(scope, live_drains)
                except Exception:
                    pass
                fuel_events.extend(live_drains)
            return live_cd
    except Exception:
        pass
    return {}


_DRAIN_GUARD_ENGINES: dict[str, DrainGuardEngine] = {}


def _get_drain_guard_engine(scope: str) -> DrainGuardEngine:
    eng = _DRAIN_GUARD_ENGINES.get(scope)
    if eng is None:
        eng = DrainGuardEngine(checkpoints_min=(15, 30, 45, 90), promote_held_at_min=30)
        _DRAIN_GUARD_ENGINES[scope] = eng
    return eng


def _norm_wall_ts(ts_raw: str) -> str:
    """Normalize ISO '2026-12-31T05:43:28Z' or space-delimited timestamps to 'YYYY-MM-DD HH:MM:SS'."""
    s = (ts_raw or "").strip().replace("T", " ")
    if s.endswith("Z"):
        s = s[:-1]
    if "+" in s[10:]:
        s = s[: s.find("+", 10)]
    return s[:19]


async def _apply_drain_guard_to_events(
    *,
    scope: str,
    authorization: str | None,
    fuel_events: list[dict],
    asset_meta_by_name: dict[str, dict],
    live_cd: dict | None = None,
) -> tuple[list[dict], list[dict]]:
    """
    Run the standalone `fuel-drain-guard` (Layers 1 + 2 + 3 + 4A + 4B) across EVERY drain alert
    (upstream Cognecto Beta + live chart drains), nullifying:
      - Impossible durations (<45s) or hydraulic rates (>2,500 L/hr) in-route at T+0
      - Active GPS displacement (>30m excavator / >45m tipper) & quarry ramp Δalt >= 5m
      - Bounce-back recoveries (>=60% within T+15m, T+30m, T+45m, T+90m, or EOD)
      - Engine-ON drops below this machine's self-calibrated 14-day p95 slosh floor
    Returns (filtered_events, suppressed_summaries).
    """
    if not fuel_events:
        return [], []

    eng = _get_drain_guard_engine(scope)
    now_utc = datetime.now(timezone.utc)

    # Index available live_cd canData by upper asset name & assetId
    can_by_key: dict[str, list] = {}
    if isinstance(live_cd, dict):
        for k, entry in live_cd.items():
            if not isinstance(entry, dict):
                continue
            can = entry.get("canData") or []
            if not can:
                continue
            k_up = str(k or "").strip().upper()
            if k_up:
                can_by_key[k_up] = can
            nm_up = str(entry.get("assetName") or "").strip().upper()
            if nm_up:
                can_by_key[nm_up] = can
            if entry.get("assetId"):
                can_by_key[str(entry["assetId"])] = can

    # Identify drain candidates and pre-screen fast Layer-1 duration/hydraulics before fetching GPS
    drain_items: list[tuple[int, dict, object, int | None, str, str]] = []
    gps_needed: set[tuple[int, str]] = set()
    chart_missing_days: dict[int, set[str]] = {}

    for idx, ev in enumerate(fuel_events):
        if not isinstance(ev, dict):
            continue
        if not str(ev.get("event") or "").strip().lower().startswith("drain"):
            continue
        veh = str(ev.get("vehicle") or "").strip()
        vk = veh.upper()
        st_clean = _norm_wall_ts(str(ev.get("startTime") or ev.get("endTime") or ""))
        en_clean = _norm_wall_ts(str(ev.get("endTime") or st_clean))
        if not st_clean:
            continue
        am = asset_meta_by_name.get(vk, {})
        aid_raw = am.get("id") or ev.get("assetId")
        aid = int(aid_raw) if aid_raw and str(aid_raw).isdigit() else None
        acls = str(am.get("assetClass") or am.get("assetClassName") or "excavator")
        cand = from_cognecto_event(
            {**ev, "startTime": st_clean, "endTime": en_clean},
            asset_id=str(aid or vk),
            asset_class=acls,
            alert_id=f"{scope}:{aid or vk}:{st_clean}:{round(abs(float(ev.get('volume') or 0)), 1)}",
        )
        drain_items.append((idx, ev, cand, aid, vk, st_clean[:10]))

        # Only fetch GPS/missing-chart for candidates that aren't already instantly dead on duration/rate
        dur_s = cand.duration_sec
        rate = (cand.volume_l / (dur_s / 3600.0)) if dur_s > 0 else 999999.0
        if aid and dur_s >= eng.gate.physics_cfg.min_duration_sec and rate <= eng.gate.physics_cfg.max_hydraulic_rate_lhr:
            if len(gps_needed) < 16:
                gps_needed.add((aid, st_clean[:10]))
            can_existing = can_by_key.get(vk) or can_by_key.get(str(aid)) or []
            # Check if existing canData actually covers this alert's timestamp window (±15 min)
            has_window = False
            if can_existing:
                ev_ms = int(cand.start_ts.timestamp() * 1000)
                for pt in can_existing:
                    if isinstance(pt, (list, tuple)) and len(pt) >= 2:
                        t_ms = int(pt[0]) if pt[0] > 1e12 else int(pt[0] * 1000)
                        if abs(t_ms - ev_ms) <= 15 * 60_000:
                            has_window = True
                            break
            if not has_window and len(chart_missing_days) < 8:
                chart_missing_days.setdefault(aid, set()).add(st_clean[:10])

    if not drain_items:
        return list(fuel_events), []

    # Parallel cached fetches for GPS playback-route (only for surviving candidates) + any missing older chartData
    pb_by_key: dict[tuple[int, str], list] = {}

    async def _fetch_pb(aid: int, d_str: str) -> tuple[tuple[int, str], list]:
        ck = f"dg_pb:{scope}:{aid}:{d_str}"
        async def _go():
            res = await client.request(
                "GET",
                "/map/playback-route",
                params={"assetId": aid, "playbackDate": d_str},
                incoming_auth=authorization,
            )
            if isinstance(res, list):
                return res
            if isinstance(res, dict):
                return res.get("data") or res.get("route") or res.get("playback") or []
            return []
        try:
            pts, _ = await asyncio.wait_for(_CACHE.coalesce(ck, _go, ttl=600.0), timeout=6.0)
            return (aid, d_str), (pts if isinstance(pts, list) else [])
        except Exception:
            return (aid, d_str), []

    async def _fetch_missing_chart(aid: int, d_min: str, d_max: str) -> tuple[int, list]:
        ck = f"dg_cd:{scope}:{aid}:{d_min}:{d_max}"
        q_st = (datetime.strptime(f"{d_min} 00:00:00", "%Y-%m-%d %H:%M:%S") - timedelta(hours=5, minutes=30)).strftime("%Y-%m-%d %H:%M:%S")
        async def _go():
            res = await client.request(
                "POST",
                "/omnicomm/chartData",
                json_body={
                    "parameter": "Fuel Tank (in ltr)",
                    "status": "Normal",
                    "startDateTime": q_st,
                    "endDateTime": f"{d_max} 23:59:59",
                    "assetIds": [aid],
                },
                incoming_auth=authorization,
            )
            if isinstance(res, dict):
                for entry in res.values():
                    if isinstance(entry, dict) and entry.get("canData"):
                        return entry["canData"]
            return []
        try:
            can_pts, _ = await asyncio.wait_for(_CACHE.coalesce(ck, _go, ttl=600.0), timeout=6.0)
            return aid, (can_pts if isinstance(can_pts, list) else [])
        except Exception:
            return aid, []

    tasks = [_fetch_pb(aid, ds) for aid, ds in gps_needed]
    for aid, dset in chart_missing_days.items():
        tasks.append(_fetch_missing_chart(aid, min(dset), max(dset)))

    missing_can_by_aid: dict[int, list] = {}
    if tasks:
        done = await asyncio.gather(*tasks, return_exceptions=True)
        for item in done:
            if isinstance(item, Exception) or not isinstance(item, tuple) or len(item) != 2:
                continue
            k_res, v_res = item
            if isinstance(k_res, tuple):
                pb_by_key[k_res] = v_res
            elif isinstance(k_res, int) and v_res:
                missing_can_by_aid[k_res] = list(missing_can_by_aid.get(k_res) or []) + list(v_res)

    # Calibrate Layer 4A per-machine noise floor from available history once per asset in this batch
    calibrated_assets: set[str] = set()
    decision_by_idx: dict[int, tuple[bool, dict]] = {}
    suppressed: list[dict] = []

    for idx, ev, cand, aid, vk, d_str in drain_items:
        base_can = can_by_key.get(vk) or (can_by_key.get(str(aid)) if aid else None) or []
        extra_can = missing_can_by_aid.get(aid, []) if aid else []
        can_raw = list(base_can) + list(extra_can) if extra_can else base_can
        pb_raw = pb_by_key.get((aid, d_str), []) if aid else []
        pkts = from_omnicomm_chart_and_gps(can_raw, pb_raw)

        if pkts and cand.asset_id not in calibrated_assets:
            calibrated_assets.add(cand.asset_id)
            eng.calibrate_machine(cand.asset_id, cand.asset_class, pkts, now=now_utc)

        # Evaluate up to elapsed wall-clock horizon (T+0 -> T+15/30/45/90m -> EOD)
        # Use an isolated ephemeral evaluator seeded with the tenant's calibrated profile & hardware
        eval_eng = DrainGuardEngine(checkpoints_min=(15, 30, 45, 90), promote_held_at_min=30)
        eval_eng.calibrator._profiles[cand.asset_id] = eng.calibrator.get_profile(cand.asset_id, cand.asset_class)
        hw = eng.get_hardware(cand.asset_id)
        if hw is not None:
            eval_eng.register_hardware(cand.asset_id, hw)

        elapsed_min = max(0.0, (now_utc - cand.end_ts).total_seconds() / 60.0)
        if not pkts:
            # No chartData available (e.g. unit test mock or historical archive): run Layer-1 instant physics only
            tracked = eval_eng.on_alert_popped(cand, [], now=cand.end_ts)
            keep = not tracked.is_nullified
        elif elapsed_min >= 90.0:
            eod_ts = min(now_utc, datetime.strptime(f"{d_str} 23:59:59", "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc))
            tracked = eval_eng.evaluate_full_lifecycle(cand, pkts, eod_ts=eod_ts)
            keep = tracked.is_active_for_customer
        else:
            # Recent live alert (<90m old): run T+0 + any elapsed 15/30/45m checkpoints up to now
            t0_pts = [p for p in pkts if p.ts <= cand.end_ts + timedelta(minutes=2)]
            tracked = eval_eng.on_alert_popped(cand, t0_pts, now=cand.end_ts)
            for m in (15, 30, 45):
                if tracked.is_nullified or elapsed_min < m:
                    break
                ckpt_ts = cand.end_ts + timedelta(minutes=m)
                tracked = eval_eng.recheck_alert(cand.alert_id, [p for p in pkts if p.ts <= ckpt_ts], now=ckpt_ts)
            keep = tracked.is_active_for_customer

        if keep:
            ev_enriched = {
                **ev,
                "startTime": _norm_wall_ts(str(ev.get("startTime") or ev.get("endTime") or "")),
                "endTime": _norm_wall_ts(str(ev.get("endTime") or ev.get("startTime") or "")),
                "guardState": tracked.state.value,
                "guardScore": tracked.confidence_score,
                "guardExplanation": tracked.latest_explanation,
            }
            decision_by_idx[idx] = (True, ev_enriched)
        else:
            decision_by_idx[idx] = (False, ev)
            suppressed.append({
                "assetId": aid,
                "vehicle": cand.asset_name,
                "startTime": _norm_wall_ts(str(ev.get("startTime") or "")),
                "volumeL": round(cand.volume_l, 1),
                "state": tracked.state.value,
                "reasons": [r.value for r in tracked.reasons],
                "explanation": tracked.latest_explanation,
            })

    filtered_events: list[dict] = []
    for idx, ev in enumerate(fuel_events):
        if idx in decision_by_idx:
            keep, ev_out = decision_by_idx[idx]
            if keep:
                filtered_events.append(ev_out)
        else:
            filtered_events.append(ev)

    return filtered_events, suppressed


@app.get("/api/cortex/wcl-fuel")
async def get_wcl_fuel(
    startDate: date = Query(..., description="YYYY-MM-DD"),
    endDate: date = Query(..., description="YYYY-MM-DD"),
    refresh: bool = Query(default=False, description="Bypass 60s cache and fetch fresh upstream data"),
    auth: AuthContext = Depends(require_auth),
):
    start_s, end_s = validate_date_window(startDate, endDate)
    scope = auth.tenant
    authorization = auth.authorization
    cache_key = f"wcl_fuel:{scope}:{start_s}:{end_s}"

    async def _compute():
        assets = await _get_omnicomm_assets(authorization, force_refresh=refresh)
        asset_ids = [a["id"] for a in assets if a.get("id")]

        async def fetch_mileage():
            rows = []
            chunks = [asset_ids[i : i + 50] for i in range(0, len(asset_ids), 50)]
            results = await asyncio.gather(
                *[
                    client.request(
                        "POST",
                        "/omnicomm/fuel-mileage-chart",
                        json_body={"startDate": start_s, "endDate": end_s, "assetIds": ch},
                        incoming_auth=authorization,
                    )
                    for ch in chunks
                ],
                return_exceptions=True,
            )
            for r in results:
                if isinstance(r, HTTPException) and r.status_code == 401:
                    raise r
                if isinstance(r, list):
                    rows.extend(r)
            return rows

        summary_res, daily_res, mileage_res, events_res, report_res, locs_res = await asyncio.gather(
            client.request(
                "POST",
                "/omnicomm/dashboard-summary",
                json_body={"startDate": start_s, "endDate": end_s, "assetIds": asset_ids},
                incoming_auth=authorization,
            ),
            client.request(
                "POST",
                "/omnicomm/daily-consumption-breakdown",
                json_body={"startDate": start_s, "endDate": end_s, "assetIds": asset_ids, "view": "DAILY"},
                incoming_auth=authorization,
            ),
            fetch_mileage(),
            client.request(
                "GET",
                "/omnicomm/fuel-events",
                params={"startDate": start_s, "endDate": end_s},
                incoming_auth=authorization,
            ),
            client.request(
                "POST",
                "/omnicomm/fuel-consumption-report",
                json_body={"startDate": start_s, "endDate": end_s},
                incoming_auth=authorization,
            ),
            client.request(
                "GET",
                "/map/asset-locations",
                incoming_auth=authorization,
            ),
            return_exceptions=True,
        )

        # Propagate 401 immediately; record other partial sub-call failures as warnings (and skip caching)
        warnings: list[str] = []
        for label, res_obj in (
            ("dashboard-summary", summary_res),
            ("daily-consumption-breakdown", daily_res),
            ("fuel-mileage-chart", mileage_res),
            ("fuel-events", events_res),
            ("fuel-consumption-report", report_res),
        ):
            if isinstance(res_obj, HTTPException) and res_obj.status_code == 401:
                raise res_obj
            if isinstance(res_obj, Exception):
                warnings.append(f"{label} unavailable")
        if isinstance(locs_res, HTTPException) and locs_res.status_code == 401:
            raise locs_res

        summary_rows = summary_res if isinstance(summary_res, list) else []
        daily_rows = daily_res if isinstance(daily_res, list) else []
        mileage_rows_raw = mileage_res if isinstance(mileage_res, list) else []
        fuel_events_raw = events_res if isinstance(events_res, list) else []
        consumption_report_raw = report_res if isinstance(report_res, dict) else {}
        asset_locations_map = locs_res if isinstance(locs_res, dict) else {}

        # Strictly enforce [start_s, end_s] across every series so 1D stays 1 day and 7D stays 7 days
        def _in_range_date(d_str: str) -> bool:
            s = (d_str or "").strip()[:10]
            return len(s) == 10 and start_s <= s <= end_s

        mileage_rows = []
        for mr in mileage_rows_raw:
            if not isinstance(mr, dict):
                continue
            ts_val = mr.get("timestamp")
            if ts_val is not None:
                try:
                    ts_num = float(ts_val)
                    if ts_num > 1e12:
                        ts_num /= 1000.0
                    d_iso = datetime.fromtimestamp(ts_num, tz=timezone.utc).strftime("%Y-%m-%d")
                    if not _in_range_date(d_iso):
                        continue
                except Exception:
                    pass
            mileage_rows.append(mr)

        fuel_events = []
        for ev in fuel_events_raw:
            if not isinstance(ev, dict):
                continue
            ts_ev = (ev.get("startTime") or ev.get("endTime") or "").strip()
            if ts_ev and not _in_range_date(ts_ev):
                continue
            if ev.get("vehicle") is not None:
                ev = {**ev, "vehicle": str(ev.get("vehicle") or "").strip()}
            fuel_events.append(ev)

        sum_by_name = {(s.get("assetName") or "").strip(): s for s in summary_rows if s.get("assetName")}
        pre_assets_meta = {}
        pre_assets_for_stats = []
        for a in assets:
            nm = (a.get("name") or "").strip()
            s = sum_by_name.get(nm, {})
            entry_m = {
                "id": a.get("id"),
                "name": nm,
                "assetClass": (a.get("assetClassName") or "Other").strip(),
                "capacity": a.get("assetCapacity") or 0,
                "initialFuelLevel": float(s.get("initialFuelLevel") or 0),
                "currentFuelLevel": float(s.get("currentFuelLevel") or 0),
                "totalFuelConsumption": float(s.get("totalFuelConsumption") or 0),
                "avgHourlyConsumption": float(s.get("avgHourlyConsumption") or 0),
                "engineOnSec": float(s.get("engineOnTime") or 0),
            }
            if nm:
                pre_assets_meta[nm.upper()] = entry_m
            pre_assets_for_stats.append(entry_m)
        fleet_class_stats = build_fleet_class_stats(pre_assets_for_stats, mileage_rows, fuel_events)

        # Real-time raw LLS drain supplement + persistent Neon/SQLite merge (never loses unsynced drains!)
        live_cd = await _supplement_and_persist_live_drains(
            scope=scope,
            authorization=authorization,
            asset_ids=asset_ids,
            asset_meta_by_name=pre_assets_meta,
            fuel_events=fuel_events,
            start_s=start_s,
            end_s=end_s,
            fleet_class_stats=fleet_class_stats,
        )

        # Unified 4-Layer Drain Guardrail (Layers 1 + 2 + 3 + 4A + 4B) — nullifies false tilt/slosh/rebound alerts
        fuel_events, guard_suppressed = await _apply_drain_guard_to_events(
            scope=scope,
            authorization=authorization,
            fuel_events=fuel_events,
            asset_meta_by_name=pre_assets_meta,
            live_cd=live_cd,
        )

        # Derive live per-asset packet health (packet count, active days, span, ignition flips/day, last seen)
        win_start_ms = int(datetime.strptime(f"{start_s} 00:00:00", "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc).timestamp() * 1000)
        win_end_ms = int(datetime.strptime(f"{end_s} 23:59:59", "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc).timestamp() * 1000)
        live_telem_by_key: dict[str, dict] = {}
        live_all_can_by_key: dict[str, list[tuple[int, float]]] = {}
        live_win_can_by_key: dict[str, list[tuple[int, float]]] = {}
        live_all_ign_by_key: dict[str, list[tuple[int, int]]] = {}
        if isinstance(live_cd, dict):
            for cd_name, cd_entry in live_cd.items():
                if not isinstance(cd_entry, dict):
                    continue
                ck_up = str(cd_name or "").strip().upper()
                if not ck_up:
                    continue
                all_can = sorted(
                    [
                        (int(float(p[0])), float(p[1]))
                        for p in (cd_entry.get("canData") or [])
                        if isinstance(p, (list, tuple)) and len(p) >= 2 and float(p[1]) > 0.0
                    ],
                    key=lambda x: x[0],
                )
                can_pts = [p for p in all_can if win_start_ms <= p[0] <= win_end_ms]
                live_all_can_by_key[ck_up] = all_can
                live_win_can_by_key[ck_up] = can_pts
                all_ign = sorted(
                    [
                        (int(float(p[0])), int(float(p[1]) > 0))
                        for p in (cd_entry.get("ignitionData") or [])
                        if isinstance(p, (list, tuple)) and len(p) >= 2
                    ],
                    key=lambda x: x[0],
                )
                live_all_ign_by_key[ck_up] = all_ign
                ign_pts = [p for p in all_ign if win_start_ms <= p[0] <= win_end_ms]
                day_set = {
                    datetime.fromtimestamp(ts / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d")
                    for ts, _ in can_pts
                }
                span_hrs = round((can_pts[-1][0] - can_pts[0][0]) / 3_600_000.0, 1) if len(can_pts) >= 2 else 0.0
                last_ts_str = (
                    datetime.fromtimestamp(can_pts[-1][0] / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d %H:%M IST")
                    if can_pts
                    else ""
                )
                ign_flips = max(0, len(extract_ign_transitions([[p[0], p[1]] for p in ign_pts])) - 1)
                act_d = len(day_set)
                live_telem_by_key[ck_up] = {
                    "rows": len(can_pts),
                    "activeDays": act_d,
                    "spanHours": span_hrs,
                    "ignFlips": ign_flips,
                    "flipsPerDay": round(ign_flips / max(1, act_d), 1) if can_pts else None,
                    "lastSeen": last_ts_str,
                }

        # Pre-index refuel event end timestamps (IST wall-clock ms) per asset for probe-ceiling detection
        refuel_end_ms_by_key: dict[str, list[int]] = {}
        for ev in fuel_events:
            if not str(ev.get("event") or "").strip().lower().startswith("refuel"):
                continue
            vk_e = str(ev.get("vehicle") or "").strip().upper()
            ts_e = (ev.get("endTime") or ev.get("startTime") or "").strip()[:19]
            if vk_e and ts_e:
                try:
                    ms_e = int(datetime.strptime(ts_e, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc).timestamp() * 1000)
                    refuel_end_ms_by_key.setdefault(vk_e, []).append(ms_e)
                except Exception:
                    pass

        consumption_report = {}
        for asset_k, rows in consumption_report_raw.items():
            if not isinstance(rows, list):
                continue
            clean_k = str(asset_k or "").strip()
            if not clean_k:
                continue
            kept = []
            for r in rows:
                if not isinstance(r, dict):
                    continue
                if r.get("recordType") == "TOTAL" or not r.get("date") or _in_range_date(str(r.get("date"))):
                    kept.append(r)
            if clean_k in consumption_report:
                consumption_report[clean_k].extend(kept)
            else:
                consumption_report[clean_k] = kept

        probe_ceiling_by_key: dict[str, dict] = {}
        clipped_refuel_ends_by_key: dict[str, set[int]] = {}

        # Load saved per-machine physical Base HMR baselines + cached historical daily live-fuel HMR
        try:
            hmr_baselines_by_id = IAM_DB.list_hmr_baselines(scope)
            persisted_daily_hmr_by_id = IAM_DB.list_daily_fuel_hmr(scope)
        except Exception:
            hmr_baselines_by_id = {}
            persisted_daily_hmr_by_id = {}
        # Optional cached /asset join so real IMEIs (e.g. 1204006847) show consistently in Command Center & Exports
        imei_by_asset_id: dict[int, str] = {}
        try:
            all_assets_meta, _ = await _get_all_assets_and_sites(authorization)
            for am_item in all_assets_meta:
                if isinstance(am_item, dict) and am_item.get("id") and am_item.get("imeiNumber"):
                    imei_by_asset_id[int(am_item["id"])] = str(am_item["imeiNumber"]).strip()
        except Exception:
            pass
        daily_hmr_to_persist: list[tuple[int, str, float]] = []

        merged_assets = []
        for a in assets:
            nm = (a.get("name") or "").strip()
            k = nm.upper()
            s = sum_by_name.get(nm, {})
            # Only enrich with WCL static cutoff/audit CSVs when signed in as a WCL tenant!
            cm = CUTOFF_MAP.get(k, {}) if auth.is_wcl else {}
            r10 = M10.get(k, {}) if auth.is_wcl else {}
            r7v = M7V.get(k, {}) if auth.is_wcl else {}
            r7s = M7S.get(k, {}) if auth.is_wcl else {}
            r365 = M365.get(k, {}) if auth.is_wcl else {}
            lt = live_telem_by_key.get(k, {})
            rep_asset_rows = [
                rr for rr in (consumption_report.get(nm) or [])
                if isinstance(rr, dict) and rr.get("recordType") != "TOTAL" and rr.get("date")
            ]
            rep_active_days = len({
                str(rr.get("date"))[:10]
                for rr in rep_asset_rows
                if (
                    float(rr.get("actualConsumption") or 0) > 0
                    or float(rr.get("refuelingVolume") or 0) > 0
                    or float(rr.get("finalVolume") or 0) > 0
                    or str(rr.get("engineOperationTime") or "00:00:00:00") != "00:00:00:00"
                )
            })
            live_rows = int(lt.get("rows") or 0)
            live_act_days = max(int(lt.get("activeDays") or 0), rep_active_days)
            audit_rows = r7s.get("rows_7d") or r7v.get("pts_7d") or r10.get("records") or r365.get("records") or ""
            audit_act_days = r7s.get("active_days_7d") or ""
            audit_flips = r10.get("flips_per_day") or ""
            audit_span = r10.get("span_hours") or ""
            has_live_pkts = live_rows > 0
            pkt_source = "live_api" if has_live_pkts else ("timestream_audit" if audit_rows else ("report_only" if rep_active_days > 0 else "none"))
            cls_name = (a.get("assetClassName") or "Other").strip()
            tank_est = max(
                float(a.get("assetCapacity") or 0),
                float(s.get("initialFuelLevel") or 0),
                float(s.get("currentFuelLevel") or 0),
            )
            drain_prof = resolve_asset_class_profile(cls_name, nm, tank_est, fleet_class_stats)
            p_ceil, clipped_ends = _analyze_probe_ceiling(
                live_all_can_by_key.get(k, []),
                live_win_can_by_key.get(k, []),
                refuel_end_ms_by_key.get(k, []),
                engine_on_sec=float(s.get("engineOnTime") or 0),
                total_consumed_l=float(s.get("totalFuelConsumption") or 0),
            )
            if p_ceil:
                probe_ceiling_by_key[k] = p_ceil
            if clipped_ends:
                clipped_refuel_ends_by_key[k] = clipped_ends

            # Compute Live-Fuel Machine HMR + cumulative roll-forward against physical Base HMR
            aid_int = int(a.get("id") or 0)
            min_active_burn = 1.5 if float(drain_prof.get("maxPhysicalBurnLhr") or 40.0) <= 25.0 else 3.0
            hmr_live = compute_live_fuel_hmr(
                live_all_can_by_key.get(k, []),
                ign_pts=live_all_ign_by_key.get(k, []),
                max_physical_burn_lhr=float(drain_prof.get("maxPhysicalBurnLhr") or 45.0),
                min_active_burn_lhr=min_active_burn,
                engine_on_sec=float(s.get("engineOnTime") or 0),
                total_consumed_l=float(s.get("totalFuelConsumption") or 0),
                probe_ceiling=p_ceil,
                win_start_date=start_s,
                win_end_date=end_s,
            )
            # Merge live-computed daily fuel HMR with persisted Neon/SQLite history for multi-week roll-forward
            merged_daily_hmr = dict(persisted_daily_hmr_by_id.get(aid_int, {}))
            for d_iso, hrs_v in (hmr_live.get("dailyFuelHmr") or {}).items():
                if hrs_v > 0:
                    merged_daily_hmr[d_iso] = max(float(merged_daily_hmr.get(d_iso, 0.0)), float(hrs_v))
                    if aid_int > 0:
                        daily_hmr_to_persist.append((aid_int, d_iso, float(merged_daily_hmr[d_iso])))
            # Re-aggregate period hours across merged daily map if selected window extends past live_cd lookback
            merged_period_hrs = round(
                sum(hrs for d_iso, hrs in merged_daily_hmr.items() if start_s <= d_iso <= end_s),
                2,
            )
            if merged_period_hrs > float(hmr_live.get("periodFuelHmrHrs") or 0.0):
                hmr_live["periodFuelHmrHrs"] = merged_period_hrs
                hmr_live["dailyFuelHmr"] = {d: v for d, v in sorted(merged_daily_hmr.items()) if start_s <= d <= end_s}
                cons_pos = max(0.0, float(s.get("totalFuelConsumption") or 0.0))
                if merged_period_hrs >= 0.25 and cons_pos > 0:
                    hmr_live["fuelBurnRateLhr"] = round(cons_pos / merged_period_hrs, 2)
                hmr_live["hmrVarianceHrs"] = round(float(hmr_live["ignitionHrs"]) - merged_period_hrs, 2)

            hmr_roll = roll_forward_machine_hmr(
                hmr_baselines_by_id.get(aid_int),
                merged_daily_hmr,
                start_s=start_s,
                end_s=end_s,
                period_fuel_hrs=float(hmr_live.get("periodFuelHmrHrs") or 0.0),
            )
            hmr_obj = {**hmr_live, **hmr_roll}
            resolved_imei = cm.get("IMEI") or str(a.get("imeiNumber") or "").strip() or imei_by_asset_id.get(aid_int, "")
            is_cogn_imei = resolved_imei.isdigit() and len(resolved_imei) == 10 and resolved_imei.startswith("1204")
            loc_entry = asset_locations_map.get(str(a.get("id") or ""))
            if not isinstance(loc_entry, dict):
                loc_entry = {}
            raw_loc_status = str(loc_entry.get("vehicleStatus") or "").strip().upper()
            live_status_code = (
                "A" if raw_loc_status in ("A", "ACTIVE", "MOVING", "RUNNING", "ONLINE")
                else ("N" if raw_loc_status in ("N", "INACTIVE", "PARKED", "STOPPED", "IDLE", "OFFLINE") else "")
            )
            live_spd_kph = None
            if loc_entry.get("latestSpeed") is not None:
                try:
                    live_spd_kph, _ = sanitize_device_speed_kph(
                        float(loc_entry.get("latestSpeed")),
                        max_physical_kph=float(drain_prof.get("maxPhysicalSpeedKph") or 55.0),
                    )
                except Exception:
                    live_spd_kph = None
            loc_last_seen = ""
            if loc_entry.get("timestamp"):
                dt_loc_u = _parse_iso_utc(str(loc_entry.get("timestamp")))
                if dt_loc_u is not None:
                    loc_last_seen = dt_loc_u.astimezone(IST_TZ).strftime("%Y-%m-%d %H:%M IST")
            merged_assets.append({
                "id": a.get("id"),
                "name": nm,
                "site": (a.get("siteName") or "Unassigned").strip(),
                "assetClass": cls_name,
                "capacity": a.get("assetCapacity") or 0,
                "drainProfile": drain_prof,
                "probeCeiling": p_ceil,
                "hmr": hmr_obj,
                "isFuelSensorInstalled": bool(a.get("isFuelSensorInstalled")),
                "initialFuelLevel": round(float(s.get("initialFuelLevel") or 0), 1),
                "currentFuelLevel": round(float(s.get("currentFuelLevel") or 0), 1),
                "netChange": round(float(s.get("netChange") or 0), 1),
                "totalFuelConsumption": round(float(s.get("totalFuelConsumption") or 0), 1),
                "avgHourlyConsumption": round(float(s.get("avgHourlyConsumption") or 0), 2),
                "refuelingCount": int(s.get("refuelingCount") or 0),
                "refuelingTotal": round(float(s.get("refuelingTotal") or 0), 1),
                "drainingCount": int(s.get("drainingCount") or 0),
                "drainingTotal": round(float(s.get("drainingTotal") or 0), 1),
                "engineOnSec": int(float(s.get("engineOnTime") or 0)),
                "engineIdleSec": int(float(s.get("engineIdleTime") or 0)),
                "engineOffSec": int(float(s.get("engineOffTime") or 0)),
                "fuelMileage": round(float(s.get("fuelMileage") or 0), 2),
                "imei": resolved_imei,
                "systemVoltage": cm.get("System", "24V"),
                "whereToSet": cm.get("Where to Set", ""),
                "voltageSetup": cm.get("Current Setup (Inferred)", ""),
                "recommendedCutoff": cm.get("Set Cutoff To", ""),
                "lastSeen": lt.get("lastSeen") or loc_last_seen or cm.get("Last Seen", ""),
                "telemetry": {
                    "vendor": r10.get("vendor") or r7s.get("vendor") or r365.get("vendor") or ("COGN" if is_cogn_imei else "Omnicomm"),
                    "packetSource": pkt_source,
                    "rows7d": live_rows if has_live_pkts else audit_rows,
                    "activeDays7d": live_act_days if live_act_days > 0 else audit_act_days,
                    "spanHours": lt.get("spanHours") if (has_live_pkts and lt.get("spanHours")) else audit_span,
                    "ignFlips": lt.get("ignFlips") if has_live_pkts else None,
                    "flipsPerDay": lt.get("flipsPerDay") if (has_live_pkts and lt.get("flipsPerDay") is not None) else audit_flips,
                    "auditRows7d": audit_rows,
                    "auditActiveDays7d": audit_act_days,
                    "auditFlipsPerDay": audit_flips,
                    "liveStatus": live_status_code,
                    "liveSpeedKph": live_spd_kph,
                    "minV": r7s.get("min_v") or "",
                    "maxV": r7s.get("max_v") or "",
                    "restVBand": r7v.get("resting_v_p10_p95") or r10.get("rest_v_p10_p95") or r365.get("rest_v") or "",
                    "movVBand": r7v.get("moving_v_p10_p90") or r10.get("mov_v_p10_p90") or r365.get("mov_v") or "",
                    "pctStatusA7d": r7s.get("pct_status_A_7d") or "",
                    "statusAAtMov": r7v.get("status_A_at_mov_pct") or r10.get("status_A_at_mov_pct") or r365.get("A_at_mov") or "",
                    "statusAAtPark": r7v.get("status_A_at_park_pct") or r10.get("status_A_at_park_pct") or r365.get("A_at_park") or "",
                    "pctStatusNWhenMov": r7s.get("pct_status_N_when_spd_gt1") or "",
                    "movPts": r7v.get("mov_pts_7d") or r10.get("mov_pts") or r365.get("mov_pts") or "",
                    "parkPts": r10.get("park_pts") or r365.get("park_pts") or "",
                    "spdGt1Cnt": r7s.get("spd_gt1_cnt") or "",
                    "maxSpd": r7s.get("max_spd") or "",
                    "verdict": r10.get("verdict") or r365.get("verdict") or "",
                    "reason": r10.get("reason") or r365.get("cutoff_action") or "",
                },
            })

        # Persist freshly computed daily live-fuel HMR rows in background-safe manner for multi-week roll-forward
        if daily_hmr_to_persist:
            try:
                IAM_DB.save_daily_fuel_hmr_batch(scope, daily_hmr_to_persist)
            except Exception:
                pass

        # Build enriched Refueling Progress & Dispense Log (handles trimmed names & live events missing startTime)
        asset_by_key = {a["name"].strip().upper(): a for a in merged_assets if a.get("name")}
        refuel_log = []
        shift_refuels = {
            "S1": {"label": "Shift 1 (06:00–14:00)", "fills": 0, "liters": 0.0, "assets": set()},
            "S2": {"label": "Shift 2 (14:00–22:00)", "fills": 0, "liters": 0.0, "assets": set()},
            "S3": {"label": "Shift 3 (22:00–06:00)", "fills": 0, "liters": 0.0, "assets": set()},
        }
        refueled_asset_keys = set()

        for ev in fuel_events:
            ev_type = str(ev.get("event") or "").strip()
            if not ev_type.lower().startswith("refuel"):
                continue
            veh = (ev.get("vehicle") or "").strip()
            vk = veh.upper()
            st_s = (ev.get("startTime") or "").strip()
            en_s = (ev.get("endTime") or "").strip()
            ts_primary = st_s or en_s
            vol = round(float(ev.get("volume") or 0.0), 1)
            if vol <= 0:
                continue

            hr_val = None
            dur_min = None
            try:
                if ts_primary:
                    dt_p = datetime.strptime(ts_primary[:19], "%Y-%m-%d %H:%M:%S")
                    hr_val = dt_p.hour
                if st_s and en_s:
                    dt0 = datetime.strptime(st_s[:19], "%Y-%m-%d %H:%M:%S")
                    dt1 = datetime.strptime(en_s[:19], "%Y-%m-%d %H:%M:%S")
                    dur_min = max(0.5, round((dt1 - dt0).total_seconds() / 60.0, 1))
            except Exception:
                pass

            sid = "S1" if (hr_val is not None and 6 <= hr_val < 14) else ("S2" if (hr_val is not None and 14 <= hr_val < 22) else "S3")
            shift_refuels[sid]["fills"] += 1
            shift_refuels[sid]["liters"] += vol
            if vk:
                shift_refuels[sid]["assets"].add(vk)
                refueled_asset_keys.add(vk)

            am = asset_by_key.get(vk, {})
            addr_raw = (ev.get("address") or "").strip()
            addr_parts = [p.strip() for p in addr_raw.split(",") if p.strip() and not p.strip().isdigit() and p.strip().lower() != "india"]
            short_loc = ", ".join(addr_parts[:3]) if addr_parts else (am.get("site") or "Site")

            # Check if this refuel hit the asset's sensor calibration ceiling (e.g., 600.0 L / N=4095)
            ev_end_ms = None
            ts_end_str = (en_s or st_s)[:19]
            if ts_end_str:
                try:
                    ev_end_ms = int(datetime.strptime(ts_end_str, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc).timestamp() * 1000)
                except Exception:
                    ev_end_ms = None
            pc_info = probe_ceiling_by_key.get(vk)
            is_clipped = bool(ev_end_ms is not None and ev_end_ms in clipped_refuel_ends_by_key.get(vk, set()))
            ceil_l = pc_info["ceilingL"] if (is_clipped and pc_info) else None
            ceil_lbl = pc_info["ceilingLabel"] if (is_clipped and pc_info) else ""
            ceil_short_note = (
                f"Reached sensor max ({ceil_lbl} / N=4095) — brim fuel above {ceil_lbl} sits in upper neck (bowser fill may read ~10–20 L higher; burn reads 0 L until tank drops below {ceil_lbl})."
                if is_clipped and ceil_lbl
                else ""
            )
            if is_clipped:
                ev["ceilingClipped"] = True
                ev["ceilingL"] = ceil_l
                ev["ceilingLabel"] = ceil_lbl
                ev["ceilingNote"] = ceil_short_note

            refuel_log.append({
                "assetId": am.get("id"),
                "vehicle": am.get("name") or veh,
                "site": am.get("site") or "Unassigned",
                "assetClass": am.get("assetClass") or "Equipment",
                "startTime": st_s or en_s,
                "endTime": en_s or st_s,
                "timeClock": ts_primary[11:16] if len(ts_primary) >= 16 else "—",
                "endClock": en_s[11:16] if len(en_s) >= 16 else "",
                "date": ts_primary[:10] if len(ts_primary) >= 10 else start_s,
                "shift": sid,
                "durationMin": dur_min,
                "volumeL": vol,
                "currentFuelL": am.get("currentFuelLevel", 0),
                "initialFuelL": am.get("initialFuelLevel", 0),
                "consumedL": am.get("totalFuelConsumption", 0),
                "address": addr_raw,
                "shortLocation": short_loc,
                "ceilingClipped": is_clipped,
                "ceilingL": ceil_l,
                "ceilingLabel": ceil_lbl,
                "ceilingNote": ceil_short_note,
            })

        refuel_log.sort(key=lambda x: x["startTime"], reverse=True)
        # Include any asset with summary refuelingCount > 0 even if event feed missed it
        for a in merged_assets:
            if (a.get("refuelingCount") or 0) > 0 or (a.get("refuelingTotal") or 0) > 0:
                refueled_asset_keys.add(a["name"].strip().upper())

        active_fleet_cnt = sum(
            1 for a in merged_assets
            if (a.get("totalFuelConsumption") or 0) > 0 or (a.get("refuelingTotal") or 0) > 0 or (a.get("engineOnSec") or 0) > 0
        )

        refuel_progress = {
            "refueledAssetCount": len(refueled_asset_keys),
            "activeAssetCount": active_fleet_cnt,
            "totalFleetCount": len(merged_assets),
            "totalFills": len(refuel_log),
            "totalRefueledL": round(sum(r["volumeL"] for r in refuel_log), 1),
            "coveragePct": round((len(refueled_asset_keys) / max(1, active_fleet_cnt)) * 100.0, 1) if active_fleet_cnt else 0.0,
            "latestFillTime": refuel_log[0]["startTime"] if refuel_log else "",
            "byShift": [
                {
                    "id": sid,
                    "label": shift_refuels[sid]["label"],
                    "fills": shift_refuels[sid]["fills"],
                    "liters": round(shift_refuels[sid]["liters"], 1),
                    "assetsCount": len(shift_refuels[sid]["assets"]),
                }
                for sid in ("S1", "S2", "S3")
            ],
        }

        return {
            "generatedAtUtc": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
            "dateRange": {"start": start_s, "end": end_s, "eventsStart": start_s},
            "tenant": scope if scope != "default" else "Cognecto Fleet",
            "source": "Live Cognecto Beta API (api.cognecto.com)",
            "assets": merged_assets,
            "classProfiles": build_class_profile_catalog(fleet_class_stats),
            "refuelLog": refuel_log,
            "refuelProgress": refuel_progress,
            "dailyBreakdown": [
                d_row
                for d_row in (
                    {
                        "date": datetime.fromtimestamp(r[0], tz=timezone.utc).strftime("%Y-%m-%d"),
                        "consumption": round(float(r[1] or 0), 1),
                        "engineHours": round(float(r[2] or 0) / 100.0, 2),
                        "avgHourlyConsumption": round(float(r[3] or 0) / 100.0, 2),
                    }
                    for r in daily_rows
                    if isinstance(r, list) and len(r) >= 4 and r[0]
                )
                if _in_range_date(d_row["date"])
            ],
            "mileageScatter": mileage_rows,
            "fuelEvents": fuel_events,
            "drainGuard": {
                "suppressedCount": len(guard_suppressed),
                "suppressed": guard_suppressed[:30],
            },
            "consumptionReport": consumption_report,
            "chartSeries": {},
            "warnings": warnings,
            "fromCache": False,
        }

    try:
        payload, from_cache = await _CACHE.coalesce(
            cache_key,
            _compute,
            ttl=60.0,
            refresh=refresh,
            should_cache=lambda p: not p.get("warnings"),
        )
        return {**payload, "fromCache": from_cache}
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Upstream Cognecto API error: {exc}") from exc


_DIESEL_CITY_CATALOG: dict[str, dict] = {
    "chhatarpur": {"label": "Chhatarpur (MP)", "slug": "chhatarpur", "fallback": 100.97},
    "nagpur": {"label": "Nagpur (MH)", "slug": "nagpur", "fallback": 98.38},
    "chhindwara": {"label": "Chhindwara (MP)", "slug": "chhindwara", "fallback": 93.92},
    "mumbai": {"label": "Mumbai (MH)", "slug": "mumbai", "fallback": 92.15},
    "bhubaneswar": {"label": "Bhubaneswar (OD)", "slug": "bhubaneswar", "fallback": 92.55},
    "new-delhi": {"label": "New Delhi", "slug": "new-delhi", "fallback": 87.67},
}


@app.get("/api/cortex/diesel-rate")
async def get_live_diesel_rate(
    city: str = Query(default="chhatarpur", description="City key e.g. chhatarpur, nagpur, chhindwara, mumbai, bhubaneswar, new-delhi"),
    refresh: bool = Query(default=False),
    auth: AuthContext = Depends(require_auth),
):
    """Fetch live daily India diesel benchmark (INR/L) for a city via server-side API (no browser CORS issues)."""
    ck_city = re.sub(r"[^a-z0-9-]+", "-", (city or "chhatarpur").strip().lower()).strip("-") or "chhatarpur"
    meta = _DIESEL_CITY_CATALOG.get(ck_city, {"label": ck_city.replace("-", " ").title(), "slug": ck_city, "fallback": 98.38})
    cache_key = f"diesel_rate:{ck_city}"

    async def _fetch_live():
        slug = meta["slug"]
        hdrs = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"}
        sources = [
            ("Goodreturns IOCL", f"https://www.goodreturns.in/diesel-price-in-{slug}.html"),
            ("DriveSpark IOCL", f"https://www.drivespark.com/diesel-price-in-{slug}/"),
        ]
        found_rate = None
        found_src = "IOCL Cached Benchmark"
        async with httpx.AsyncClient(timeout=4.5, follow_redirects=True, headers=hdrs) as hc:
            for src_name, url in sources:
                try:
                    r = await hc.get(url)
                    if r.status_code == 200 and r.text:
                        m = re.search(r"(?:₹|Rs\.?|INR)\s*([789][0-9]\.\d{2}|1[0-3][0-9]\.\d{2})", r.text)
                        if m:
                            val = float(m.group(1))
                            if 70.0 <= val <= 140.0:
                                found_rate = round(val, 2)
                                found_src = src_name
                                break
                except Exception:
                    continue
        return {
            "city": ck_city,
            "label": meta["label"],
            "rateInr": found_rate if found_rate is not None else meta["fallback"],
            "liveFetched": found_rate is not None,
            "source": found_src,
            "updatedIst": datetime.now(IST_TZ).strftime("%Y-%m-%d %H:%M IST"),
            "cities": [
                {"city": k, "label": v["label"], "fallback": v["fallback"]}
                for k, v in _DIESEL_CITY_CATALOG.items()
            ],
        }

    payload, from_cache = await _CACHE.coalesce(cache_key, _fetch_live, ttl=21600.0, refresh=refresh)
    return {**payload, "fromCache": from_cache}


@app.get("/api/cortex/hmr-baselines")
async def list_hmr_baselines(auth: AuthContext = Depends(require_auth)):
    """List saved physical machine Base HMR readings for the authenticated customer tenant."""
    return {
        "tenant": auth.tenant,
        "baselines": list(IAM_DB.list_hmr_baselines(auth.tenant).values()),
    }


@app.post("/api/cortex/hmr-baselines")
async def upsert_hmr_baseline(
    body: HmrBaselineUpsertRequest,
    auth: AuthContext = Depends(require_auth),
):
    """Save or update a machine's physical Base HMR reading (persisted in Neon Postgres / SQLite)."""
    saved = IAM_DB.upsert_hmr_baseline(
        tenant=auth.tenant,
        asset_id=body.assetId,
        asset_name=body.assetName,
        base_hmr=body.baseHmr,
        base_date=body.baseDate.isoformat(),
        notes=body.notes,
        updated_by=auth.full_name or auth.phone or auth.tenant,
    )
    # Invalidate cached wcl-fuel snapshots for this tenant so roll-forward reflects immediately
    prefix = f"wcl_fuel:{auth.tenant}:"
    for k in [k for k in list(_CACHE._store.keys()) if str(k).startswith(prefix)]:
        _CACHE._store.pop(k, None)
    return {"ok": True, "baseline": saved}


@app.get("/api/cortex/export-report")
async def export_cortex_report(
    reportType: str = Query(default="all", description="all | refuel | consumption | hmr"),
    format: str = Query(default="xlsx", description="xlsx | csv"),
    startDate: date = Query(..., description="YYYY-MM-DD"),
    endDate: date = Query(..., description="YYYY-MM-DD"),
    dieselRate: float = Query(default=98.38, gt=10.0, le=500.0),
    rateLabel: str = Query(default="Benchmark", max_length=64),
    site: str = Query(default="", max_length=120),
    assetClass: str = Query(default="", max_length=120),
    auth: AuthContext = Depends(require_auth),
):
    """Download formatted Refuel, Consumption, or Machine HMR reports (CSV or 3-sheet Excel .xlsx)."""
    rt = (reportType or "all").strip().lower()
    fmt = (format or "xlsx").strip().lower()
    if rt not in ("all", "refuel", "consumption", "hmr"):
        raise HTTPException(status_code=422, detail="reportType must be one of: all, refuel, consumption, hmr")
    if fmt not in ("xlsx", "csv"):
        raise HTTPException(status_code=422, detail="format must be xlsx or csv")
    if rt == "all" and fmt == "csv":
        fmt = "xlsx"

    start_s, end_s = validate_date_window(startDate, endDate)
    payload = await get_wcl_fuel(startDate=startDate, endDate=endDate, refresh=False, auth=auth)
    tenant_lbl = auth.customer_name or auth.tenant or "CortexF"
    safe_tenant = re.sub(r"[^A-Za-z0-9_-]+", "_", tenant_lbl).strip("_") or "Fleet"
    date_tag = start_s if start_s == end_s else f"{start_s}_to_{end_s}"

    if fmt == "xlsx":
        data_bytes = render_xlsx_bytes(
            report_type=rt,
            payload=payload,
            tenant_label=tenant_lbl,
            start_s=start_s,
            end_s=end_s,
            diesel_rate=dieselRate,
            rate_label=rateLabel,
            site=site,
            asset_class=assetClass,
        )
        fname = f"CortexF_{safe_tenant}_{rt}_report_{date_tag}.xlsx"
        return Response(
            content=data_bytes,
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": f'attachment; filename="{fname}"'},
        )

    gen_ist = datetime.now(IST_TZ).strftime("%Y-%m-%d %H:%M IST")
    meta = [
        [f"Cortex-F {rt.title()} Report", f"Tenant: {tenant_lbl}", f"Window: {start_s} to {end_s}", f"Diesel Rate: INR {dieselRate:.2f}/L ({rateLabel})", f"Generated: {gen_ist}"]
    ]
    if rt == "refuel":
        h, r = build_refuel_rows(payload, diesel_rate=dieselRate, site=site, asset_class=assetClass)
        csv_bytes = render_csv_bytes(h, r, meta_lines=meta)
    elif rt == "consumption":
        sh, sr, dh, dr = build_consumption_rows(payload, diesel_rate=dieselRate, site=site, asset_class=assetClass)
        csv_bytes = render_csv_bytes(sh, sr, meta_lines=meta, secondary_title="Daily Per-Equipment Breakdown", secondary_headers=dh, secondary_rows=dr)
    else:
        hh, hr, hdh, hdr = build_hmr_rows(payload, diesel_rate=dieselRate, site=site, asset_class=assetClass)
        csv_bytes = render_csv_bytes(hh, hr, meta_lines=meta, secondary_title="Daily Live-Fuel HMR Breakdown", secondary_headers=hdh, secondary_rows=hdr)

    fname = f"CortexF_{safe_tenant}_{rt}_report_{date_tag}.csv"
    return Response(
        content=csv_bytes,
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{fname}"'},
    )


@app.get("/api/cortex/asset-curve")
async def get_asset_curve(
    assetId: int = Query(..., gt=0),
    startDate: date = Query(...),
    endDate: date = Query(...),
    auth: AuthContext = Depends(require_auth),
):
    start_s, end_s = validate_date_window(startDate, endDate)
    scope = auth.tenant
    authorization = auth.authorization
    cache_key = f"curve:{scope}:{assetId}:{start_s}:{end_s}"

    async def _compute():
        q_start_dt = datetime.strptime(f"{start_s} 00:00:00", "%Y-%m-%d %H:%M:%S") - timedelta(hours=5, minutes=30)
        q_start_str = q_start_dt.strftime("%Y-%m-%d %H:%M:%S")

        res = await client.request(
            "POST",
            "/omnicomm/chartData",
            json_body={
                "parameter": "Fuel Tank (in ltr)",
                "status": "Normal",
                "startDateTime": q_start_str,
                "endDateTime": f"{end_s} 23:59:59",
                "assetIds": [assetId],
            },
            incoming_auth=authorization,
        )
        entry = None
        if isinstance(res, dict) and res:
            entry = res if "canData" in res else next(iter(res.values()))
        if not isinstance(entry, dict) or not entry.get("canData"):
            return {"canData": [], "ignitionTransitions": [], "rawPointCount": 0, "startDate": start_s, "endDate": end_s}

        raw_can_in = entry.get("canData") or []
        raw_ign_in = entry.get("ignitionData") or []

        win_start_ms = int(datetime.strptime(f"{start_s} 00:00:00", "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc).timestamp() * 1000)
        win_end_ms = int(datetime.strptime(f"{end_s} 23:59:59", "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc).timestamp() * 1000)

        raw_can = sorted(
            [p for p in raw_can_in if isinstance(p, (list, tuple)) and len(p) >= 2 and win_start_ms <= float(p[0]) <= win_end_ms],
            key=lambda p: float(p[0]),
        )
        raw_ign = sorted(
            [p for p in raw_ign_in if isinstance(p, (list, tuple)) and len(p) >= 2 and win_start_ms <= float(p[0]) <= win_end_ms],
            key=lambda p: float(p[0]),
        )
        ign_tr = extract_ign_transitions(raw_ign)
        if len(ign_tr) > 240:
            step = max(1, len(ign_tr) // 240)
            ign_tr_out = ign_tr[::step][:240]
        else:
            ign_tr_out = ign_tr

        vals = [float(p[1]) for p in raw_can] if raw_can else []
        return {
            "canData": smart_downsample(raw_can, max_pts=240),
            "ignitionTransitions": ign_tr_out,
            "minValue": round(min(vals), 2) if vals else entry.get("minValue"),
            "maxValue": round(max(vals), 2) if vals else entry.get("maxValue"),
            "averageValue": round(sum(vals) / len(vals), 2) if vals else entry.get("averageValue"),
            "totalSum": entry.get("totalSum"),
            "updatedDate": entry.get("updatedDate"),
            "rawPointCount": len(raw_can),
            "rawIgnCount": len(ign_tr),
            "startDate": start_s,
            "endDate": end_s,
        }

    try:
        out, _ = await _CACHE.coalesce(cache_key, _compute, ttl=600.0)
        return out
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"chartData error: {exc}") from exc


@app.get("/api/cortex/raw-packets")
async def get_raw_packets(
    assetId: int = Query(..., gt=0),
    startDate: date = Query(..., description="YYYY-MM-DD"),
    endDate: date = Query(..., description="YYYY-MM-DD"),
    includeGps: bool = Query(default=True, description="Merge nearest GPS/Status/Speed telemetry packet"),
    limit: int = Query(default=5000, ge=100, le=20000),
    refresh: bool = Query(default=False),
    auth: AuthContext = Depends(require_auth),
):
    """Un-downsampled raw LLS fuel records enriched with Ignition, GPS, Status (A/N), Speed & Gaps."""
    start_s, end_s = validate_date_window(startDate, endDate)
    scope = auth.tenant
    authorization = auth.authorization
    cache_key = f"raw_pkts:{scope}:{assetId}:{start_s}:{end_s}:{int(includeGps)}:{limit}"

    async def _compute():
        d0, d1 = startDate, endDate
        total_days = (d1 - d0).days + 1
        gps_start = d1 - timedelta(days=min(total_days - 1, 6))
        gps_dates = [(gps_start + timedelta(days=i)).isoformat() for i in range((d1 - gps_start).days + 1)]

        async def fetch_gps_days():
            if not includeGps:
                return []
            results = await asyncio.gather(
                *[
                    client.request(
                        "GET",
                        "/map/playback-route",
                        params={"assetId": assetId, "playbackDate": ds},
                        incoming_auth=authorization,
                    )
                    for ds in gps_dates
                ],
                return_exceptions=True,
            )
            merged = []
            for r in results:
                if isinstance(r, HTTPException) and r.status_code == 401:
                    raise r
                if isinstance(r, list):
                    merged.extend(r)
            return merged

        q_start_str = (datetime(d0.year, d0.month, d0.day, 0, 0, 0) - timedelta(hours=5, minutes=30)).strftime("%Y-%m-%d %H:%M:%S")

        chart_res, gps_raw = await asyncio.gather(
            client.request(
                "POST",
                "/omnicomm/chartData",
                json_body={
                    "parameter": "Fuel Tank (in ltr)",
                    "status": "Normal",
                    "startDateTime": q_start_str,
                    "endDateTime": f"{end_s} 23:59:59",
                    "assetIds": [assetId],
                },
                incoming_auth=authorization,
            ),
            fetch_gps_days(),
            return_exceptions=True,
        )

        warnings: list[str] = []
        for lbl, r_obj in (("chartData", chart_res), ("playback-route", gps_raw)):
            if isinstance(r_obj, HTTPException) and r_obj.status_code == 401:
                raise r_obj
            if isinstance(r_obj, Exception):
                warnings.append(f"{lbl} unavailable")

        entry = None
        if isinstance(chart_res, dict) and chart_res:
            entry = chart_res if "canData" in chart_res else next(iter(chart_res.values()))

        win_start_ms = int(datetime.strptime(f"{start_s} 00:00:00", "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc).timestamp() * 1000)
        win_end_ms = int(datetime.strptime(f"{end_s} 23:59:59", "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc).timestamp() * 1000)

        raw_can_in = (entry.get("canData") or []) if isinstance(entry, dict) else []
        raw_ign_in = (entry.get("ignitionData") or []) if isinstance(entry, dict) else []

        raw_can = sorted(
            [
                (int(float(p[0])), float(p[1]))
                for p in raw_can_in
                if isinstance(p, (list, tuple)) and len(p) >= 2 and win_start_ms <= float(p[0]) <= win_end_ms
            ],
            key=lambda p: p[0],
        )
        raw_ign = sorted(
            [
                (int(float(p[0])), int(float(p[1]) > 0))
                for p in raw_ign_in
                if isinstance(p, (list, tuple)) and len(p) >= 2 and win_start_ms <= float(p[0]) <= win_end_ms
            ],
            key=lambda p: p[0],
        )
        ign_ts = [p[0] for p in raw_ign]

        # Normalize GPS packets onto the same IST-wall-clock-as-UTC-ms timeline as chartData
        gps_pts = []
        if isinstance(gps_raw, list):
            seen_g = set()
            for g in gps_raw:
                if not isinstance(g, dict):
                    continue
                dt_u = _parse_iso_utc(g.get("timestamp") or "")
                if dt_u is None:
                    continue
                # Convert UTC epoch -> IST wall-clock encoded as UTC ms (+5h30m)
                g_ms = int((dt_u.timestamp() + 19800.0) * 1000.0)
                if g_ms < win_start_ms or g_ms > win_end_ms or g_ms in seen_g:
                    continue
                seen_g.add(g_ms)
                lat = g.get("latitude")
                lon = g.get("longitude")
                try:
                    lat_f = round(float(lat), 6) if lat is not None else None
                    lon_f = round(float(lon), 6) if lon is not None else None
                except Exception:
                    lat_f, lon_f = None, None
                try:
                    alt_f = round(float(g.get("altitude")), 1) if g.get("altitude") is not None else None
                except Exception:
                    alt_f = None
                try:
                    spd_raw = float(g["latestSpeed"]) if g.get("latestSpeed") is not None else None
                except Exception:
                    spd_raw = None
                gps_pts.append({
                    "ms": g_ms,
                    "lat": lat_f,
                    "lon": lon_f,
                    "alt": alt_f,
                    "status": (g.get("vehicleStatus") or "").strip().upper() or None,
                    "speed": spd_raw,
                })
            gps_pts.sort(key=lambda x: x["ms"])
            # Resolve equipment class speed ceiling so 1s quarry GPS multipath glitches never masquerade as impossible speeds
            raw_cls_prof_pre = resolve_asset_class_profile()
            try:
                all_om_pre = await _get_omnicomm_assets(authorization)
                am_pre = next((x for x in all_om_pre if x.get("id") == assetId), None)
                if am_pre:
                    raw_cls_prof_pre = resolve_asset_class_profile(
                        str(am_pre.get("assetClassName") or ""),
                        str(am_pre.get("name") or ""),
                        float(am_pre.get("assetCapacity") or 0.0),
                    )
            except Exception:
                pass
            pkt_max_phys_kph = float(raw_cls_prof_pre.get("maxPhysicalSpeedKph") or 55.0)
            pkt_glitch_cap = max(12.0, pkt_max_phys_kph * 1.45)

            # Compute true speed (km/h) from consecutive GPS coordinates (distance / dt) using >=5s baseline to smooth 1s jitter
            for i in range(len(gps_pts)):
                if gps_pts[i]["speed"] is not None:
                    gps_pts[i]["speed"], _ = sanitize_device_speed_kph(
                        gps_pts[i]["speed"],
                        max_physical_kph=pkt_max_phys_kph,
                    )
                    continue
                if i == 0:
                    gps_pts[i]["speed"] = 0.0
                    continue
                cur = gps_pts[i]
                if cur["lat"] is None or cur["lon"] is None:
                    gps_pts[i]["speed"] = 0.0
                    continue
                # Walk back to first point >= 5s earlier (up to 300s) to damp 1s multipath jitter
                prev = None
                for j in range(i - 1, max(-1, i - 25), -1):
                    cand = gps_pts[j]
                    if cand["lat"] is None or cand["lon"] is None:
                        continue
                    dt_c = (cur["ms"] - cand["ms"]) / 1000.0
                    if dt_c > 300.0:
                        break
                    if dt_c >= 5.0:
                        prev = cand
                        break
                    if prev is None and dt_c >= 2.0:
                        prev = cand
                if prev is not None:
                    dt_s = (cur["ms"] - prev["ms"]) / 1000.0
                    dist_m = _haversine_m(prev["lat"], prev["lon"], cur["lat"], cur["lon"])
                    kph = (dist_m / dt_s) * 3.6
                    if (dist_m < 3.5 and kph < 1.8) or kph > pkt_glitch_cap:
                        gps_pts[i]["speed"] = 0.0
                    else:
                        gps_pts[i]["speed"] = round(kph, 1)
                else:
                    gps_pts[i]["speed"] = 0.0

        gps_ts = [g["ms"] for g in gps_pts]

        def match_ign(ts_ms: int):
            if not ign_ts:
                return None
            idx = bisect_left(ign_ts, ts_ms)
            if idx < len(ign_ts) and ign_ts[idx] == ts_ms:
                return raw_ign[idx][1]
            if idx > 0:
                return raw_ign[idx - 1][1]
            return None

        def match_gps(ts_ms: int):
            if not gps_ts:
                return None, None
            idx = bisect_left(gps_ts, ts_ms)
            best = None
            best_diff = 120001  # max 120 seconds match window
            for cand in (idx - 1, idx):
                if 0 <= cand < len(gps_ts):
                    diff = abs(gps_ts[cand] - ts_ms)
                    if diff < best_diff:
                        best_diff = diff
                        best = gps_pts[cand]
            if best is None:
                return None, None
            return best, round(best_diff / 1000.0, 1)

        packets = []
        stream_type = "fuel_lls"
        matched_gps_cnt = 0
        refuel_spikes = 0
        drop_spikes = 0
        gaps_5m = 0
        intervals = []
        max_gap_sec = 0.0

        if raw_can:
            prev_ms = None
            prev_fuel = None
            for seq_i, (ts_ms, fuel_val) in enumerate(raw_can, 1):
                fuel_r = round(fuel_val, 2)
                delta_l = round(fuel_r - prev_fuel, 2) if prev_fuel is not None else 0.0
                dt_sec = round((ts_ms - prev_ms) / 1000.0, 1) if prev_ms is not None else 0.0
                if prev_ms is not None and dt_sec >= 0:
                    intervals.append(dt_sec)
                    if dt_sec > max_gap_sec:
                        max_gap_sec = dt_sec
                    if dt_sec >= 300.0:
                        gaps_5m += 1

                rate_lhr = None
                if dt_sec >= 15.0 and delta_l < -0.1:
                    r_calc = (-delta_l / (dt_sec / 3600.0))
                    if r_calc <= 250.0:
                        rate_lhr = round(r_calc, 1)

                if delta_l >= 10.0:
                    tag = "Refuel"
                elif delta_l <= -10.0:
                    tag = "Sustained Drop"
                elif delta_l < -0.2:
                    tag = "Burn"
                elif delta_l > 0.2:
                    tag = "Slosh / Rise"
                else:
                    tag = "Steady"

                g_pkt, g_lag = match_gps(ts_ms)
                if g_pkt is not None:
                    matched_gps_cnt += 1

                ts_str = datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
                packets.append({
                    "seq": seq_i,
                    "tsMs": ts_ms,
                    "ts": ts_str,
                    "fuelL": fuel_r,
                    "deltaL": delta_l,
                    "dtSec": dt_sec,
                    "rateLhr": rate_lhr,
                    "ign": match_ign(ts_ms),
                    "status": g_pkt["status"] if g_pkt else None,
                    "speedKph": g_pkt["speed"] if g_pkt else None,
                    "lat": g_pkt["lat"] if g_pkt else None,
                    "lon": g_pkt["lon"] if g_pkt else None,
                    "alt": g_pkt["alt"] if g_pkt else None,
                    "gpsLagSec": g_lag,
                    "tag": tag,
                    "isGap": dt_sec >= 300.0,
                })
                prev_ms = ts_ms
                prev_fuel = fuel_r
        elif gps_pts:
            # GPS-only equipment (e.g., FortuneStones without LLS installed yet) still gets full packet inspection!
            stream_type = "gps_only"
            prev_ms = None
            for seq_i, g in enumerate(gps_pts, 1):
                ts_ms = g["ms"]
                dt_sec = round((ts_ms - prev_ms) / 1000.0, 1) if prev_ms is not None else 0.0
                if prev_ms is not None and dt_sec >= 0:
                    intervals.append(dt_sec)
                    if dt_sec > max_gap_sec:
                        max_gap_sec = dt_sec
                    if dt_sec >= 300.0:
                        gaps_5m += 1
                ts_str = datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
                spd = g["speed"] or 0.0
                packets.append({
                    "seq": seq_i,
                    "tsMs": ts_ms,
                    "ts": ts_str,
                    "fuelL": None,
                    "deltaL": None,
                    "dtSec": dt_sec,
                    "rateLhr": None,
                    "ign": 1 if g["status"] == "A" else (0 if g["status"] == "N" else None),
                    "status": g["status"],
                    "speedKph": spd,
                    "lat": g["lat"],
                    "lon": g["lon"],
                    "alt": g["alt"],
                    "gpsLagSec": 0.0,
                    "tag": "Moving" if spd >= 2.0 else ("Active" if g["status"] == "A" else "Parked"),
                    "isGap": dt_sec >= 300.0,
                })
                prev_ms = ts_ms
            matched_gps_cnt = len(packets)

        slosh_spikes = 0
        raw_cls_prof = resolve_asset_class_profile()
        try:
            all_om_assets = await _get_omnicomm_assets(authorization)
            a_match = next((x for x in all_om_assets if x.get("id") == assetId), None)
            if a_match:
                max_f = max((p["fuelL"] for p in packets if p.get("fuelL") is not None), default=0.0)
                raw_cls_prof = resolve_asset_class_profile(
                    str(a_match.get("assetClassName") or ""),
                    str(a_match.get("name") or ""),
                    max(float(a_match.get("assetCapacity") or 0.0), float(max_f or 0.0)),
                )
        except Exception:
            pass
        if stream_type == "fuel_lls" and packets:
            refuel_spikes, drop_spikes, slosh_spikes = classify_raw_packet_spikes(
                packets,
                spike_threshold_l=float(raw_cls_prof.get("packetSpikeThresholdL") or 10.0),
                recovery_slosh_pct=float(raw_cls_prof.get("sloshRecoveryPct") or 60.0),
            )

        total_pkts = len(packets)
        truncated = total_pkts > limit
        out_packets = packets[-limit:] if truncated else packets

        fuel_vals = [p["fuelL"] for p in packets if p["fuelL"] is not None]
        intervals_sorted = sorted(intervals)
        median_int = round(intervals_sorted[len(intervals_sorted) // 2], 1) if intervals_sorted else 0.0

        # Live packet, active-day, ignition-flip, GPS motion, and Status A/N health metrics
        active_days_set = {p["ts"][:10] for p in packets if p.get("ts")}
        active_days_cnt = len(active_days_set)
        span_hours = round((packets[-1]["tsMs"] - packets[0]["tsMs"]) / 3_600_000.0, 1) if len(packets) >= 2 else 0.0

        ign_tr_cnt = max(0, len(extract_ign_transitions([[p[0], p[1]] for p in raw_ign])) - 1)
        ign_flips_source = "omnicomm_ign"
        if not raw_ign and gps_pts:
            # Fallback to GPS Status A <-> N transitions when ignitionData series is absent
            st_seq = [[g["ms"], 1 if g.get("status") == "A" else 0] for g in gps_pts if g.get("status") in ("A", "N")]
            if st_seq:
                ign_tr_cnt = max(0, len(extract_ign_transitions(st_seq)) - 1)
                ign_flips_source = "gps_status"
        flips_per_day = round(ign_tr_cnt / max(1, active_days_cnt), 1) if total_pkts else 0.0

        spd_gt1_cnt = sum(1 for g in gps_pts if (g.get("speed") or 0.0) > 1.0)
        mov_pts_cnt = sum(1 for g in gps_pts if (g.get("speed") or 0.0) >= 2.0)
        park_pts_cnt = len(gps_pts) - mov_pts_cnt
        max_spd_kph = (
            round(max((float(g["speed"]) for g in gps_pts if g.get("speed") is not None), default=0.0), 1)
            if gps_pts
            else None
        )
        status_pts = [g for g in gps_pts if g.get("status") in ("A", "N")]
        pct_status_a = (
            round(100.0 * sum(1 for g in status_pts if g["status"] == "A") / len(status_pts), 1)
            if status_pts
            else None
        )
        mov_status_pts = [g for g in status_pts if (g.get("speed") or 0.0) > 1.0]
        park_status_pts = [g for g in status_pts if (g.get("speed") or 0.0) <= 1.0]
        status_a_mov_pct = (
            round(100.0 * sum(1 for g in mov_status_pts if g["status"] == "A") / len(mov_status_pts), 1)
            if mov_status_pts
            else None
        )
        status_a_park_pct = (
            round(100.0 * sum(1 for g in park_status_pts if g["status"] == "A") / len(park_status_pts), 1)
            if park_status_pts
            else None
        )
        pct_status_n_when_mov = (
            round(100.0 * sum(1 for g in mov_status_pts if g["status"] == "N") / len(mov_status_pts), 1)
            if mov_status_pts
            else None
        )

        summary = {
            "streamType": stream_type,
            "totalFuelPackets": len(raw_can),
            "totalGpsPackets": len(gps_pts),
            "totalPackets": total_pkts,
            "returnedCount": len(out_packets),
            "truncated": truncated,
            "activeDays": active_days_cnt,
            "spanHours": span_hours,
            "gpsMatchedPct": round((matched_gps_cnt / max(1, total_pkts)) * 100.0, 1) if total_pkts else 0.0,
            "ignTransitions": ign_tr_cnt,
            "ignFlipsSource": ign_flips_source,
            "flipsPerDay": flips_per_day,
            "movPts": mov_pts_cnt if gps_pts else None,
            "parkPts": park_pts_cnt if gps_pts else None,
            "spdGt1Cnt": spd_gt1_cnt if gps_pts else None,
            "maxSpeedKph": max_spd_kph,
            "pctStatusA": pct_status_a,
            "statusAAtMovPct": status_a_mov_pct,
            "statusAAtParkPct": status_a_park_pct,
            "pctStatusNWhenMov": pct_status_n_when_mov,
            "minFuelL": round(min(fuel_vals), 1) if fuel_vals else None,
            "maxFuelL": round(max(fuel_vals), 1) if fuel_vals else None,
            "openFuelL": round(fuel_vals[0], 1) if fuel_vals else None,
            "closeFuelL": round(fuel_vals[-1], 1) if fuel_vals else None,
            "netDeltaL": round(fuel_vals[-1] - fuel_vals[0], 1) if len(fuel_vals) >= 2 else 0.0,
            "medianIntervalSec": median_int,
            "maxGapSec": round(max_gap_sec, 1),
            "gaps5mCount": gaps_5m,
            "refuelSpikes": refuel_spikes,
            "dropSpikes": drop_spikes,
            "sloshSpikes": slosh_spikes,
            "classProfile": raw_cls_prof,
            "firstTs": packets[0]["ts"] if packets else None,
            "lastTs": packets[-1]["ts"] if packets else None,
            "startDate": start_s,
            "endDate": end_s,
        }

        return {
            "assetId": assetId,
            "summary": summary,
            "packets": out_packets,
            "warnings": warnings,
            "fromCache": False,
        }

    try:
        payload, from_cache = await _CACHE.coalesce(
            cache_key,
            _compute,
            ttl=60.0,
            refresh=refresh,
            should_cache=lambda p: not p.get("warnings"),
        )
        return {**payload, "fromCache": from_cache}
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"raw-packets error: {exc}") from exc


@app.get("/api/cortex/tv-monitor")
async def get_tv_monitor(
    refresh: bool = Query(default=False, description="Bypass 60s cache and fetch fresh upstream data"),
    auth: AuthContext = Depends(require_auth),
):
    """Live 3-Shift Office TV Wallboard feed (cached 60s unless refresh=1)."""
    scope = auth.tenant
    authorization = auth.authorization
    cache_key = f"tv_monitor_live:{scope}"

    async def _compute():
        ist = timezone(timedelta(hours=5, minutes=30))
        now_ist = datetime.now(ist)
        today_str = now_ist.strftime("%Y-%m-%d")
        yest_str = (now_ist - timedelta(days=1)).strftime("%Y-%m-%d")
        start_3d = (now_ist - timedelta(days=2)).strftime("%Y-%m-%d")
        chart_start_utc_str = (
            datetime.strptime(f"{yest_str} 00:00:00", "%Y-%m-%d %H:%M:%S") - timedelta(hours=5, minutes=30)
        ).strftime("%Y-%m-%d %H:%M:%S")

        def _chart_ms_to_ist(ts_ms: int) -> datetime:
            """Cognecto /omnicomm/chartData encodes IST wall-clock as UTC epoch ms."""
            return datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc).replace(tzinfo=ist)

        assets = await _get_omnicomm_assets(authorization, force_refresh=refresh)
        asset_ids = [a["id"] for a in assets if a.get("id")]
        asset_meta = {(a.get("name") or "").strip(): a for a in assets}

        # Parallel live calls: status-count, 3-day summary (for reliable L/hr burn rate), today+yest events, and 48h high-res chartData
        status_res, sum3_res, ev_res, chart_res = await asyncio.gather(
            client.request("GET", "/asset/status-count", params={"siteIds": ""}, incoming_auth=authorization),
            client.request(
                "POST",
                "/omnicomm/dashboard-summary",
                json_body={"startDate": start_3d, "endDate": today_str, "assetIds": asset_ids},
                incoming_auth=authorization,
            ),
            client.request(
                "GET",
                "/omnicomm/fuel-events",
                params={"startDate": yest_str, "endDate": today_str},
                incoming_auth=authorization,
            ),
            client.request(
                "POST",
                "/omnicomm/chartData",
                json_body={
                    "parameter": "Fuel Tank (in ltr)",
                    "status": "Normal",
                    "startDateTime": chart_start_utc_str,
                    "endDateTime": f"{today_str} 23:59:59",
                    "assetIds": asset_ids,
                },
                incoming_auth=authorization,
            ),
            return_exceptions=True,
        )

        warnings: list[str] = []
        for lbl, r_obj in (("status-count", status_res), ("dashboard-summary", sum3_res), ("fuel-events", ev_res), ("chartData", chart_res)):
            if isinstance(r_obj, HTTPException) and r_obj.status_code == 401:
                raise r_obj
            if isinstance(r_obj, Exception):
                warnings.append(f"{lbl} unavailable")

        status_counts = status_res if isinstance(status_res, dict) else {}
        sum3_rows = sum3_res if isinstance(sum3_res, list) else []
        fuel_events = ev_res if isinstance(ev_res, list) else []
        chart_map = chart_res if isinstance(chart_res, dict) else {}
        if chart_map:
            live_tv_drains = detect_raw_chart_drains(
                chart_map,
                fuel_events,
                start_date=yest_str,
                end_date=today_str,
                asset_meta_by_name=asset_meta,
            )
            if live_tv_drains:
                try:
                    IAM_DB.save_live_drains(scope, live_tv_drains)
                except Exception:
                    pass
                fuel_events = list(fuel_events) + live_tv_drains
            fuel_events, _ = await _apply_drain_guard_to_events(
                scope=scope,
                authorization=authorization,
                fuel_events=fuel_events,
                asset_meta_by_name=asset_meta,
                live_cd=chart_map,
            )

        # Determine latest telemetry timestamp (IST wall-clock) & active operational day
        all_ts_ms = []
        for entry in chart_map.values():
            if isinstance(entry, dict) and entry.get("canData"):
                for p in entry["canData"][:5]:
                    if isinstance(p, (list, tuple)) and len(p) >= 2:
                        all_ts_ms.append(int(p[0]))
        if all_ts_ms:
            latest_dt_ist = min(_chart_ms_to_ist(max(all_ts_ms)), now_ist)
        else:
            latest_dt_ist = now_ist

        # India Mining Operational Day runs 06:00 IST -> 06:00 IST next morning:
        # Shift 1 (Morning): 06:00 - 14:00 | Shift 2 (Evening): 14:00 - 22:00 | Shift 3 (Night): 22:00 - 06:00
        if now_ist.hour >= 6:
            today_op_start = datetime(now_ist.year, now_ist.month, now_ist.day, 6, 0, 0, tzinfo=ist)
        else:
            y_now = now_ist - timedelta(days=1)
            today_op_start = datetime(y_now.year, y_now.month, y_now.day, 6, 0, 0, tzinfo=ist)

        # Always use the real India wall-clock shift whenever the tenant has live data today (or no stale archive)
        ref_dt_ist = now_ist if (not all_ts_ms or latest_dt_ist >= (today_op_start - timedelta(hours=8))) else latest_dt_ist
        if ref_dt_ist.hour >= 6:
            op_day_start = datetime(ref_dt_ist.year, ref_dt_ist.month, ref_dt_ist.day, 6, 0, 0, tzinfo=ist)
        else:
            yest_dt = ref_dt_ist - timedelta(days=1)
            op_day_start = datetime(yest_dt.year, yest_dt.month, yest_dt.day, 6, 0, 0, tzinfo=ist)
        op_day_str = op_day_start.strftime("%Y-%m-%d")
        prev_day_start = op_day_start - timedelta(days=1)

        shift_defs = [
            {"id": "S1", "name": "Shift 1 (Morning)", "short": "S1 · 06–14", "startHr": 6, "endHr": 14},
            {"id": "S2", "name": "Shift 2 (Evening)", "short": "S2 · 14–22", "startHr": 14, "endHr": 22},
            {"id": "S3", "name": "Shift 3 (Night)", "short": "S3 · 22–06", "startHr": 22, "endHr": 6},
        ]

        def hr_to_shift(hr: int) -> str:
            if 6 <= hr < 14:
                return "S1"
            if 14 <= hr < 22:
                return "S2"
            return "S3"

        def dt_to_op_slot(dt_obj: datetime) -> int:
            """0..23 offset from 06:00 IST operational day start."""
            return (dt_obj.hour - 6) % 24

        cur_hr = ref_dt_ist.hour
        cur_slot = dt_to_op_slot(ref_dt_ist)
        current_shift_id = hr_to_shift(cur_hr)
        shift_order = ["S1", "S2", "S3"]
        cur_idx = shift_order.index(current_shift_id)
        prev_shift_id = shift_order[(cur_idx - 1) % 3]
        prev_shift_is_yesterday = (cur_idx == 0)

        # Initialize 24 operational-day hourly slots + 8-hour per-shift pace arrays (today & yesterday)
        hourly_burn = [0.0] * 24
        hourly_refuel = [0.0] * 24
        hourly_hrs = [0.0] * 24
        shift_hr_burn_today = {s["id"]: [0.0] * 8 for s in shift_defs}
        shift_hr_burn_yest = {s["id"]: [0.0] * 8 for s in shift_defs}
        shift_hr_hrs_today = {s["id"]: [0.0] * 8 for s in shift_defs}
        shift_hr_hrs_yest = {s["id"]: [0.0] * 8 for s in shift_defs}

        def dt_to_shift_hr_idx(dt_obj: datetime, sid: str) -> int:
            start_h = 6 if sid == "S1" else (14 if sid == "S2" else 22)
            return (dt_obj.hour - start_h) % 8

        def new_shift_agg():
            return {"consumed": 0.0, "refueled": 0.0, "refuelCount": 0, "engineHrs": 0.0, "alerts": 0, "drainsL": 0.0, "activeAssets": set()}

        shifts_today = {s["id"]: new_shift_agg() for s in shift_defs}
        shifts_yest = {s["id"]: new_shift_agg() for s in shift_defs}

        # Real-time running count & latest tank levels from chart_map
        running_fuel_assets = 0
        reporting_fuel_assets = 0
        latest_level_map: dict[str, tuple[float, float, int]] = {}  # name -> (currL, maxL, ignState)
        latest_cutoff_ms = max(all_ts_ms) - (45 * 60 * 1000) if all_ts_ms else 0

        for raw_name, entry in chart_map.items():
            if not isinstance(entry, dict):
                continue
            nm = raw_name.strip()
            can_pts = entry.get("canData") or []
            ign_pts = entry.get("ignitionData") or []
            if not can_pts:
                continue

            # Sort chronologically ascending
            pts = sorted([(int(p[0]), float(p[1])) for p in can_pts if len(p) >= 2], key=lambda x: x[0])
            igns = sorted([(int(p[0]), int(float(p[1]) > 0)) for p in ign_pts if len(p) >= 2], key=lambda x: x[0])

            reporting_fuel_assets += 1
            curr_ts, curr_l = pts[-1]
            max_l = float(entry.get("maxValue") or max(p[1] for p in pts))
            curr_ign = igns[-1][1] if igns else 0
            if curr_ign == 1 and curr_ts >= latest_cutoff_ms:
                running_fuel_assets += 1
            latest_level_map[nm] = (curr_l, max_l, curr_ign)

            # Anti-slosh true fuel consumption: downsample each machine to 30-minute median buckets,
            # then compute net drop between smoothed buckets (eliminates dumper tank-slosh oscillation)
            buckets_30m: dict[int, list[float]] = {}
            for ts_ms, val in pts:
                bkey = ts_ms // (30 * 60 * 1000)
                buckets_30m.setdefault(bkey, []).append(val)
            smooth_pts = []
            for bkey in sorted(buckets_30m):
                vals = sorted(buckets_30m[bkey])
                med = vals[len(vals) // 2]
                smooth_pts.append((bkey * 30 * 60 * 1000 + 15 * 60 * 1000, med))

            am_tv = asset_meta.get(nm, {})
            tv_prof = resolve_asset_class_profile(
                str(am_tv.get("assetClassName") or ""),
                nm,
                max(float(am_tv.get("assetCapacity") or 0.0), max_l),
            )
            tv_burn_cap = float(tv_prof.get("maxPhysicalBurnLhr") or 45.0)

            for i in range(1, len(smooth_pts)):
                t0, v0 = smooth_pts[i - 1]
                t1, v1 = smooth_pts[i]
                dt_hr = (t1 - t0) / 3600000.0
                if dt_hr <= 0 or dt_hr > 4.0:
                    continue
                delta = v0 - v1  # positive = true fuel consumed (negative = refuel rise, ignored here)
                # Cap physical burn at class-specific ceiling to reject calibration glitches/drains
                if 0.2 < delta <= (tv_burn_cap * dt_hr):
                    dt_ist = _chart_ms_to_ist(t1)
                    sid = hr_to_shift(dt_ist.hour)
                    sh_idx = dt_to_shift_hr_idx(dt_ist, sid)
                    if dt_ist >= op_day_start:
                        hourly_burn[dt_to_op_slot(dt_ist)] += delta
                        shift_hr_burn_today[sid][sh_idx] += delta
                        shifts_today[sid]["consumed"] += delta
                        shifts_today[sid]["activeAssets"].add(nm)
                    elif dt_ist >= prev_day_start:
                        shift_hr_burn_yest[sid][sh_idx] += delta
                        shifts_yest[sid]["consumed"] += delta
                        shifts_yest[sid]["activeAssets"].add(nm)

            # Accumulate exact engine-on hours per hour & shift from ignitionData
            for i in range(1, len(igns)):
                t0, st0 = igns[i - 1]
                t1, _ = igns[i]
                dt_hr = (t1 - t0) / 3600000.0
                if st0 == 1 and 0 < dt_hr <= 2.0:
                    dt_ist = _chart_ms_to_ist(t1)
                    sid = hr_to_shift(dt_ist.hour)
                    sh_idx = dt_to_shift_hr_idx(dt_ist, sid)
                    if dt_ist >= op_day_start:
                        hourly_hrs[dt_to_op_slot(dt_ist)] += dt_hr
                        shift_hr_hrs_today[sid][sh_idx] += dt_hr
                        shifts_today[sid]["engineHrs"] += dt_hr
                        shifts_today[sid]["activeAssets"].add(nm)
                    elif dt_ist >= prev_day_start:
                        shift_hr_hrs_yest[sid][sh_idx] += dt_hr
                        shifts_yest[sid]["engineHrs"] += dt_hr
                        shifts_yest[sid]["activeAssets"].add(nm)

        # Parse live fuel events into shifts (Refueling & Draining alerts)
        recent_events = []
        for ev in fuel_events:
            st_str = ev.get("startTime") or ""
            ev_type = str(ev.get("event") or "")
            vol = float(ev.get("volume") or 0)
            try:
                # Omnicomm startTime is UTC or IST string 'YYYY-MM-DD HH:MM:SS'
                dt_ev = datetime.strptime(st_str[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=ist)
            except Exception:
                continue
            sid = hr_to_shift(dt_ev.hour)
            is_drain = ev_type.lower().startswith("drain")
            is_refuel = ev_type.lower().startswith("refuel")
            target_bucket = shifts_today[sid] if dt_ev >= op_day_start else (shifts_yest[sid] if dt_ev >= prev_day_start else None)
            if target_bucket is not None:
                if is_refuel:
                    target_bucket["refueled"] += vol
                    target_bucket["refuelCount"] += 1
                    if dt_ev >= op_day_start:
                        hourly_refuel[dt_to_op_slot(dt_ev)] += vol
                elif is_drain:
                    target_bucket["alerts"] += 1
                    target_bucket["drainsL"] += vol
            recent_events.append({
                "vehicle": ev.get("vehicle") or "",
                "event": ev_type,
                "volume": round(vol, 1),
                "startTime": st_str,
                "shift": sid,
                "address": ev.get("address") or "",
                "isDrain": is_drain,
            })

        recent_events.sort(key=lambda x: (0 if x["isDrain"] else 1, x["startTime"]), reverse=False)
        drains_only = [e for e in recent_events if e["isDrain"]]
        refuels_only = sorted([e for e in recent_events if not e["isDrain"]], key=lambda x: x["startTime"], reverse=True)
        recent_feed = drains_only + refuels_only[:30]

        # Build Refill Return ETA Queue ("When are they expected to come back for refill?")
        sum3_map = {(s.get("assetName") or "").strip(): s for s in sum3_rows if s.get("assetName")}
        refill_queue = []
        low_fuel_alerts = 0
        for nm, (curr_l, max_l, curr_ign) in latest_level_map.items():
            s3 = sum3_map.get(nm, {})
            meta = asset_meta.get(nm, {})
            rate = float(s3.get("avgHourlyConsumption") or 0)
            tot3 = float(s3.get("totalFuelConsumption") or 0)
            # Filter out corrupted ignition-hour spikes (>65 L/hr); fallback to 3d daily/12h estimate
            if rate <= 0 or rate > 65:
                rate = round(tot3 / 36.0, 1) if tot3 > 50 else 0.0
            if rate <= 0 or curr_l <= 0:
                continue
            hrs_left = curr_l / rate
            pct_rem = round((curr_l / max(max_l, curr_l, 1.0)) * 100)
            eta_dt = latest_dt_ist + timedelta(hours=hrs_left)
            if hrs_left < 4.0:
                low_fuel_alerts += 1
                urgency = "CRITICAL"
            elif hrs_left < 8.0:
                urgency = "SOON"
            else:
                urgency = "OK"
            refill_queue.append({
                "name": nm,
                "site": (meta.get("siteName") or "Site").strip(),
                "assetClass": (meta.get("assetClassName") or "Equipment").strip(),
                "currentL": round(curr_l, 1),
                "maxL": round(max(max_l, curr_l), 1),
                "pctRem": pct_rem,
                "burnRate": round(rate, 1),
                "hrsLeft": round(hrs_left, 1),
                "etaClock": eta_dt.strftime("%H:%M IST") if hrs_left < 24 else eta_dt.strftime("%d %b %H:%M"),
                "runningNow": curr_ign == 1,
                "urgency": urgency,
            })

        refill_queue.sort(key=lambda x: x["hrsLeft"])

        # Add low-fuel alerts count to current shift alerts
        shifts_today[current_shift_id]["alerts"] += low_fuel_alerts

        # Format shift cards output
        shift_cards = []
        cum_l = 0.0
        for sd in shift_defs:
            sid = sd["id"]
            st = shifts_today[sid]
            cum_l += st["consumed"]
            status = "LIVE" if sid == current_shift_id else ("DONE" if shift_order.index(sid) < cur_idx else "UPCOMING")
            shift_cards.append({
                "id": sid,
                "name": sd["name"],
                "short": sd["short"],
                "status": status,
                "isCurrent": sid == current_shift_id,
                "isPrevious": (sid == prev_shift_id and not prev_shift_is_yesterday),
                "consumedL": round(st["consumed"], 1),
                "cumulativeL": round(cum_l, 1),
                "refueledL": round(st["refueled"], 1),
                "refuelCount": st["refuelCount"],
                "engineHrs": round(st["engineHrs"], 1),
                "alerts": st["alerts"],
                "drainsL": round(st["drainsL"], 1),
                "activeMachines": len(st["activeAssets"]),
            })

        cur_s = shifts_today[current_shift_id]
        prv_s = shifts_yest[prev_shift_id] if prev_shift_is_yesterday else shifts_today[prev_shift_id]

        # Build fair 8-hour Head-to-Head Shift Pace Race (Current Shift Hr 1..N vs Previous Shift Hr 1..8)
        elapsed_shift_hrs = dt_to_shift_hr_idx(ref_dt_ist, current_shift_id) + 1  # 1..8
        cur_hr_burns = shift_hr_burn_today[current_shift_id]
        prv_hr_burns = shift_hr_burn_yest[prev_shift_id] if prev_shift_is_yesterday else shift_hr_burn_today[prev_shift_id]
        cur_hr_eng = shift_hr_hrs_today[current_shift_id]
        prv_hr_eng = shift_hr_hrs_yest[prev_shift_id] if prev_shift_is_yesterday else shift_hr_hrs_today[prev_shift_id]

        shift_race = []
        c_cum, p_cum = 0.0, 0.0
        for i in range(8):
            p_cum += prv_hr_burns[i]
            if i < elapsed_shift_hrs:
                c_cum += cur_hr_burns[i]
            shift_race.append({
                "label": f"Hr {i + 1}",
                "curBurn": round(cur_hr_burns[i], 1) if i < elapsed_shift_hrs else None,
                "prvBurn": round(prv_hr_burns[i], 1),
                "curCum": round(c_cum, 1) if i < elapsed_shift_hrs else None,
                "prvCum": round(p_cum, 1),
            })

        prv_same_hr_burn = round(sum(prv_hr_burns[:elapsed_shift_hrs]), 1)
        cur_same_hr_burn = round(sum(cur_hr_burns[:elapsed_shift_hrs]), 1)
        prv_same_hr_eng = round(sum(prv_hr_eng[:elapsed_shift_hrs]), 1)
        cur_same_hr_eng = round(sum(cur_hr_eng[:elapsed_shift_hrs]), 1)

        # Build 24h cumulative series in natural India operational-day order (06:00 -> 05:00 IST)
        cum_series = []
        running_cum = 0.0
        for slot in range(24):
            real_hr = (6 + slot) % 24
            running_cum += hourly_burn[slot]
            cum_series.append({
                "hour": f"{real_hr:02d}:00",
                "shift": hr_to_shift(real_hr),
                "burnL": round(hourly_burn[slot], 1),
                "refuelL": round(hourly_refuel[slot], 1),
                "engineHrs": round(hourly_hrs[slot], 2),
                "cumL": round(running_cum, 1) if slot <= cur_slot else None,
            })

        day_consumed = round(sum(s["consumedL"] for s in shift_cards), 1)
        day_refueled = round(sum(s["refueledL"] for s in shift_cards), 1)
        day_refuel_cnt = sum(s["refuelCount"] for s in shift_cards)
        day_hrs = round(sum(s["engineHrs"] for s in shift_cards), 1)
        day_alerts = sum(s["alerts"] for s in shift_cards)

        return {
            "generatedAtIst": now_ist.strftime("%d %b %Y · %H:%M:%S IST"),
            "operationalDate": op_day_str,
            "latestTelemetryIst": latest_dt_ist.strftime("%d %b %H:%M IST"),
            "currentShiftId": current_shift_id,
            "previousShiftId": prev_shift_id,
            "previousShiftLabel": f"{prev_shift_id} ({'Yesterday' if prev_shift_is_yesterday else 'Today'})",
            "liveFleet": {
                "runningNow": int(status_counts.get("ACTIVE") or running_fuel_assets),
                "runningFuelSensors": running_fuel_assets,
                "reportingFuelSensors": reporting_fuel_assets,
                "totalFuelFleet": len(assets),
                "parked": int(status_counts.get("INACTIVE") or max(0, reporting_fuel_assets - running_fuel_assets)),
                "notReporting": int(status_counts.get("NOT_REPORTING") or max(0, len(assets) - reporting_fuel_assets)),
            },
            "dayTotals": {
                "consumedL": day_consumed,
                "refueledL": day_refueled,
                "refuelCount": day_refuel_cnt,
                "engineHrs": day_hrs,
                "alertsPushed": day_alerts,
                "lowFuelUnder4h": low_fuel_alerts,
            },
            "shiftComparison": {
                "elapsedHours": elapsed_shift_hrs,
                "current": {
                    "id": current_shift_id,
                    "consumedL": round(cur_s["consumed"], 1),
                    "sameHrConsumedL": cur_same_hr_burn,
                    "refueledL": round(cur_s["refueled"], 1),
                    "engineHrs": round(cur_s["engineHrs"], 1),
                    "sameHrEngineHrs": cur_same_hr_eng,
                    "alerts": cur_s["alerts"],
                },
                "previous": {
                    "id": prev_shift_id,
                    "consumedL": round(prv_s["consumed"], 1),
                    "sameHrConsumedL": prv_same_hr_burn,
                    "refueledL": round(prv_s["refueled"], 1),
                    "engineHrs": round(prv_s["engineHrs"], 1),
                    "sameHrEngineHrs": prv_same_hr_eng,
                    "alerts": prv_s["alerts"],
                },
                "race8h": shift_race,
            },
            "shifts": shift_cards,
            "hourlySeries": cum_series,
            "refillQueue": refill_queue,
            "recentEvents": recent_feed,
            "warnings": warnings,
            "fromCache": False,
        }

    try:
        payload, from_cache = await _CACHE.coalesce(
            cache_key,
            _compute,
            ttl=60.0,
            refresh=refresh,
            should_cache=lambda p: not p.get("warnings"),
        )
        return {**payload, "fromCache": from_cache}
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"TV monitor feed error: {exc}") from exc


# ---------------------------------------------------------------------------
# Fleet Map, Custom Geofences & Tipper Shift Trip Analytics (100% Live Beta APIs)
# ---------------------------------------------------------------------------

IST_TZ = timezone(timedelta(hours=5, minutes=30))
RUNTIME_DIR = Path("/tmp") if os.getenv("VERCEL") else DASH_DIR
CUSTOM_GF_FILE = RUNTIME_DIR / "custom_geofences.json"
TRIP_REPO_FILE = RUNTIME_DIR / "trip_pattern_repo.json"
DRAIN_CASES_FILE = RUNTIME_DIR / "drain_cases.json"

GF_STORE = TenantGeofenceStore(CUSTOM_GF_FILE, legacy_owner="WCLAdmin")
TRIP_REPO_STORE = TenantTripRepoStore(TRIP_REPO_FILE, legacy_owner="WCLAdmin")
DRAIN_CASE_STORE = TenantDrainCaseStore(DRAIN_CASES_FILE)


def _load_trip_repo(tenant: str) -> dict:
    return TRIP_REPO_STORE.load_for(tenant)


def _save_trip_repo(tenant: str, repo: dict) -> None:
    TRIP_REPO_STORE.save_for(tenant, repo)


def _angle_diff_deg(a: float, b: float) -> float:
    d = abs((a - b) % 360.0)
    return 360.0 - d if d > 180.0 else d


def _corridor_matches(c1_a: list[float], c1_b: list[float], c2_a: list[float], c2_b: list[float], tol_m: float = 220.0) -> bool:
    """Check if two haul corridors (A<->B) match in either orientation within tol_m."""
    if len(c1_a) < 2 or len(c1_b) < 2 or len(c2_a) < 2 or len(c2_b) < 2:
        return False
    same_dir = _haversine_m(c1_a[0], c1_a[1], c2_a[0], c2_a[1]) <= tol_m and _haversine_m(c1_b[0], c1_b[1], c2_b[0], c2_b[1]) <= tol_m
    rev_dir = _haversine_m(c1_a[0], c1_a[1], c2_b[0], c2_b[1]) <= tol_m and _haversine_m(c1_b[0], c1_b[1], c2_a[0], c2_a[1]) <= tol_m
    return same_dir or rev_dir


def _repo_stats(repo: dict) -> dict:
    pats = repo.get("patterns") or []
    fbs = repo.get("tripFeedback") or []
    confirmed_p = [p for p in pats if p.get("status") == "confirmed"]
    rejected_p = [p for p in pats if p.get("status") == "rejected"]
    ups = sum(1 for f in fbs if f.get("verdict") == "up")
    downs = sum(1 for f in fbs if f.get("verdict") == "down")
    tot_votes = ups + downs + len(confirmed_p) + len(rejected_p)
    pos_votes = ups + len(confirmed_p)
    acc = round((pos_votes / tot_votes) * 100.0, 1) if tot_votes else None
    return {
        "confirmedPatterns": len(confirmed_p),
        "rejectedPatterns": len(rejected_p),
        "thumbsUpTrips": ups,
        "thumbsDownTrips": downs,
        "totalFeedbackCount": tot_votes,
        "accuracyPct": acc,
    }


def _haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2.0 * r * math.atan2(math.sqrt(a), math.sqrt(max(0.0, 1.0 - a)))


def _bearing_deg(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dl = math.radians(lon2 - lon1)
    y = math.sin(dl) * math.cos(p2)
    x = math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(dl)
    return (math.degrees(math.atan2(y, x)) + 360.0) % 360.0


def _point_in_polygon(lat: float, lon: float, coords: list[list[float]]) -> bool:
    n = len(coords)
    if n < 3:
        return False
    inside = False
    j = n - 1
    for i in range(n):
        yi, xi = coords[i][0], coords[i][1]
        yj, xj = coords[j][0], coords[j][1]
        if ((yi > lat) != (yj > lat)) and (lon < (xj - xi) * (lat - yi) / ((yj - yi) or 1e-12) + xi):
            inside = not inside
        j = i
    return inside


def _polygon_area_m2(coords: list[list[float]]) -> float:
    if len(coords) < 3:
        return 0.0
    lat0 = sum(c[0] for c in coords) / len(coords)
    lon0 = sum(c[1] for c in coords) / len(coords)
    cos_lat = math.cos(math.radians(lat0))
    pts = [((c[1] - lon0) * 111320.0 * cos_lat, (c[0] - lat0) * 110540.0) for c in coords]
    area = 0.0
    for i in range(len(pts)):
        x1, y1 = pts[i]
        x2, y2 = pts[(i + 1) % len(pts)]
        area += x1 * y2 - x2 * y1
    return abs(area) * 0.5


def _point_in_geofence(lat: float, lon: float, gf: dict) -> bool:
    shape = gf.get("shape")
    if shape == "circle":
        c = gf.get("center") or []
        rad = float(gf.get("radiusM") or 0)
        if len(c) == 2 and rad > 0:
            return _haversine_m(lat, lon, c[0], c[1]) <= rad
        return False
    coords = gf.get("coordinates") or []
    return _point_in_polygon(lat, lon, coords)


def _icon_category(asset_class: str, name: str) -> str:
    s = f"{asset_class} {name}".lower()
    if any(k in s for k in ("tipper", "dumper", "dumer", "dump truck", "haul")):
        return "tipper"
    if any(k in s for k in ("excavator", "excavoter", "shovel", "backhoe", "pc-")):
        return "excavator"
    if any(k in s for k in ("drill", "dril")):
        return "drill"
    if any(k in s for k in ("dozer", "bulldozer", "bd-")):
        return "dozer"
    if "grader" in s:
        return "grader"
    if any(k in s for k in ("tanker", "sprinkler", "bowser", "water")):
        return "tanker"
    if any(k in s for k in ("crane", "crain", "hydra", "eot")):
        return "crane"
    if any(k in s for k in ("loader", "tyre handler", "payloader", "forklift")):
        return "loader"
    return "other"


def _is_tipper_asset(asset_class: str, name: str) -> bool:
    s = f"{asset_class} {name}".lower()
    return any(k in s for k in ("tipper", "dumper", "dumer", "dump truck"))


def _load_custom_geofences(tenant: str) -> list[dict]:
    return GF_STORE.list_for(tenant)


def _normalize_beta_geofence(g: dict) -> dict:
    raw_coords = g.get("geofenceCoordinates") or []
    coords = [
        [float(c["latitude"]), float(c["longitude"])]
        for c in raw_coords
        if isinstance(c, dict) and c.get("latitude") is not None and c.get("longitude") is not None
    ]
    rad = g.get("radius")
    is_circle = (rad is not None and float(rad or 0) > 0) or len(coords) == 1
    gtype = (g.get("type") or "MINING").strip().upper()
    name = (g.get("name") or f"Zone {g.get('id')}").strip()
    role = "DUMP_ZONE" if ("DUMP" in gtype or "DUMP" in name.upper() or "STOCK" in name.upper() or "DEST" in name.upper()) else "LOAD_ZONE"
    color = "#F59E0B" if role == "DUMP_ZONE" else "#5B5CF6"
    if is_circle and coords:
        r_m = round(float(rad or 150.0), 1)
        area_ha = round((math.pi * r_m * r_m) / 10000.0, 2)
        return {
            "id": f"beta_{g.get('id')}",
            "betaId": g.get("id"),
            "name": name,
            "siteId": g.get("siteId"),
            "type": gtype,
            "zoneRole": role,
            "shape": "circle",
            "center": coords[0],
            "radiusM": r_m,
            "coordinates": coords,
            "areaHa": area_ha,
            "color": color,
            "source": "beta",
        }
    center = [
        round(sum(c[0] for c in coords) / len(coords), 6),
        round(sum(c[1] for c in coords) / len(coords), 6),
    ] if coords else []
    area_ha = round(_polygon_area_m2(coords) / 10000.0, 2) if len(coords) >= 3 else 0.0
    return {
        "id": f"beta_{g.get('id')}",
        "betaId": g.get("id"),
        "name": name,
        "siteId": g.get("siteId"),
        "type": gtype,
        "zoneRole": role,
        "shape": "polygon",
        "center": center,
        "radiusM": None,
        "coordinates": coords,
        "areaHa": area_ha,
        "color": color,
        "source": "beta",
    }


def _parse_iso_utc(ts_str: str) -> datetime | None:
    if not ts_str:
        return None
    s = str(ts_str).strip()
    try:
        if "T" in s:
            return datetime.fromisoformat(s.replace("Z", "+00:00"))
        return datetime.strptime(s[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
    except Exception:
        return None


def _resolve_shift_window_ist(date_str: str | None, shift_id: str) -> tuple[datetime, datetime, str, str]:
    """Return (start_ist, end_ist, resolved_shift_id, label) for India mining shifts."""
    now_ist = datetime.now(IST_TZ)
    cur_hr = now_ist.hour
    if 6 <= cur_hr < 14:
        cur_sid = "S1"
        op_date = now_ist.date()
    elif 14 <= cur_hr < 22:
        cur_sid = "S2"
        op_date = now_ist.date()
    else:
        cur_sid = "S3"
        op_date = now_ist.date() if cur_hr >= 22 else (now_ist.date() - timedelta(days=1))

    base_date = op_date
    if date_str:
        try:
            base_date = datetime.strptime(date_str[:10], "%Y-%m-%d").date()
        except Exception:
            pass

    sid = (shift_id or "PREVIOUS").upper()
    if sid == "CURRENT":
        sid = cur_sid
        base_date = op_date
    elif sid == "PREVIOUS":
        if cur_sid == "S1":
            sid = "S3"
            base_date = op_date - timedelta(days=1)
        elif cur_sid == "S2":
            sid = "S1"
            base_date = op_date
        else:
            sid = "S2"
            base_date = op_date

    if sid == "S1":
        st = datetime(base_date.year, base_date.month, base_date.day, 6, 0, 0, tzinfo=IST_TZ)
        en = datetime(base_date.year, base_date.month, base_date.day, 14, 0, 0, tzinfo=IST_TZ)
        lbl = f"Shift 1 · 06:00–14:00 IST ({base_date.isoformat()})"
    elif sid == "S2":
        st = datetime(base_date.year, base_date.month, base_date.day, 14, 0, 0, tzinfo=IST_TZ)
        en = datetime(base_date.year, base_date.month, base_date.day, 22, 0, 0, tzinfo=IST_TZ)
        lbl = f"Shift 2 · 14:00–22:00 IST ({base_date.isoformat()})"
    elif sid == "S3":
        st = datetime(base_date.year, base_date.month, base_date.day, 22, 0, 0, tzinfo=IST_TZ)
        en = st + timedelta(hours=8)
        lbl = f"Shift 3 · 22:00–06:00 IST ({base_date.isoformat()})"
    else:
        st = datetime(base_date.year, base_date.month, base_date.day, 6, 0, 0, tzinfo=IST_TZ)
        en = st + timedelta(hours=24)
        sid = "ALL_DAY"
        lbl = f"Full Operational Day · 06:00–06:00 IST ({base_date.isoformat()})"

    return st, en, sid, lbl


async def _get_all_assets_and_sites(authorization: str | None = None) -> tuple[list[dict], list[dict]]:
    scope = _auth_scope(authorization)
    ck = f"map_assets_sites:{scope}"
    cached = _cache_get(ck)
    if cached is not None:
        return cached["assets"], cached["sites"]
    assets_res, sites_res = await asyncio.gather(
        client.request("GET", "/asset", incoming_auth=authorization),
        client.request("GET", "/site/", incoming_auth=authorization),
        return_exceptions=True,
    )
    assets = assets_res if isinstance(assets_res, list) else []
    sites = sites_res if isinstance(sites_res, list) else []
    _cache_set(ck, {"assets": assets, "sites": sites})
    return assets, sites


async def _get_beta_geofences(site_ids_csv: str, authorization: str | None = None) -> list[dict]:
    scope = _auth_scope(authorization)
    ck = f"beta_gf:{scope}:{site_ids_csv}"
    cached = _cache_get(ck)
    if cached is not None:
        return cached["items"]
    if not site_ids_csv:
        return []
    res = await client.request("GET", "/map/geofence", params={"siteIds": site_ids_csv}, incoming_auth=authorization)
    items = [_normalize_beta_geofence(g) for g in res if isinstance(g, dict)] if isinstance(res, list) else []
    _cache_set(ck, {"items": items})
    return items


def _compute_latest_gps_speed_from_playback(
    pb_raw: list[dict],
    *,
    ref_epoch: float | None = None,
    max_physical_kph: float = 55.0,
) -> float | None:
    """
    Compute true live ground speed (km/h) directly from consecutive GPS coordinates (Haversine distance / dt)
    near ref_epoch (or the latest playback packet), smoothing 1s multipath jitter over an 8..300s baseline.
    Returns None if insufficient valid GPS points exist.
    """
    if not isinstance(pb_raw, list) or len(pb_raw) < 2:
        return None
    pts: list[tuple[float, float, float]] = []
    seen: set[float] = set()
    for p in pb_raw:
        if not isinstance(p, dict):
            continue
        lat, lon = p.get("latitude"), p.get("longitude")
        if lat is None or lon is None:
            continue
        try:
            lat_f, lon_f = float(lat), float(lon)
        except Exception:
            continue
        if abs(lat_f) < 0.1 and abs(lon_f) < 0.1:
            continue
        dt_u = _parse_iso_utc(p.get("timestamp") or "")
        if dt_u is None:
            continue
        ep = dt_u.timestamp()
        if ep in seen:
            continue
        seen.add(ep)
        pts.append((ep, lat_f, lon_f))
    if len(pts) < 2:
        return None
    pts.sort(key=lambda x: x[0])

    # Anchor to the packet closest to ref_epoch (within 20 min), else the latest packet
    anchor_idx = len(pts) - 1
    if ref_epoch is not None:
        best_i = min(range(len(pts)), key=lambda idx: abs(pts[idx][0] - ref_epoch))
        if abs(pts[best_i][0] - ref_epoch) <= 1200.0:
            anchor_idx = best_i
        else:
            return None

    if anchor_idx == 0:
        return 0.0

    cur_ep, cur_lat, cur_lon = pts[anchor_idx]
    glitch_cap = max(12.0, float(max_physical_kph) * 1.45)

    # Prefer an 8..300s baseline to eliminate 1-second quarry GPS jitter (fallback to >=2s)
    prev_cand = None
    for j in range(anchor_idx - 1, max(-1, anchor_idx - 40), -1):
        dt_s = cur_ep - pts[j][0]
        if dt_s > 300.0:
            break
        if dt_s >= 8.0:
            dm = _haversine_m(pts[j][1], pts[j][2], cur_lat, cur_lon)
            kph = (dm / dt_s) * 3.6
            if kph <= glitch_cap:
                if dm < 3.5 and kph < 1.8:
                    return 0.0
                return round(min(kph, max_physical_kph), 1)
            # If a single-packet glitch occurred, keep walking back for a cleaner longer baseline
            continue
        if prev_cand is None and dt_s >= 2.0:
            prev_cand = pts[j]

    if prev_cand is not None:
        dt_s = cur_ep - prev_cand[0]
        dm = _haversine_m(prev_cand[1], prev_cand[2], cur_lat, cur_lon)
        kph = (dm / dt_s) * 3.6
        if (dm < 3.5 and kph < 1.8) or kph > glitch_cap:
            return 0.0
        return round(min(kph, max_physical_kph), 1)
    return 0.0


@app.get("/api/cortex/map-fleet")
async def get_map_fleet(
    refresh: bool = Query(default=False),
    auth: AuthContext = Depends(require_auth),
):
    """Live Fleet Map payload: 3-level tree, live GPS, geofences & recent refuels."""
    scope = auth.tenant
    authorization = auth.authorization
    cache_key = f"map_fleet_live:{scope}"

    async def _compute():
        assets, sites = await _get_all_assets_and_sites(authorization)
        site_ids = [str(s["id"]) for s in sites if isinstance(s, dict) and s.get("id")]
        site_ids_csv = ",".join(site_ids)

        now_ist = datetime.now(IST_TZ)
        today_str = now_ist.strftime("%Y-%m-%d")
        yest_str = (now_ist - timedelta(days=1)).strftime("%Y-%m-%d")

        locs_res, beta_gfs_res, ev_res = await asyncio.gather(
            client.request("GET", "/map/asset-locations", params={"siteIds": site_ids_csv}, incoming_auth=authorization) if site_ids_csv else asyncio.sleep(0, result={}),
            _get_beta_geofences(site_ids_csv, authorization),
            client.request("GET", "/omnicomm/fuel-events", params={"startDate": yest_str, "endDate": today_str}, incoming_auth=authorization),
            return_exceptions=True,
        )

        warnings: list[str] = []
        for lbl, r_obj in (("asset-locations", locs_res), ("geofences", beta_gfs_res), ("fuel-events", ev_res)):
            if isinstance(r_obj, HTTPException) and r_obj.status_code == 401:
                raise r_obj
            if isinstance(r_obj, Exception):
                warnings.append(f"{lbl} unavailable")

        locs = locs_res if isinstance(locs_res, dict) else {}
        beta_gfs = beta_gfs_res if isinstance(beta_gfs_res, list) else []
        fuel_events = ev_res if isinstance(ev_res, list) else []
        custom_gfs = _load_custom_geofences(scope)
        all_gfs = beta_gfs + custom_gfs

        # Map recent fuel events by vehicle name
        ev_by_veh: dict[str, list[dict]] = {}
        for ev in fuel_events:
            v = (ev.get("vehicle") or "").strip().upper()
            if v:
                ev_by_veh.setdefault(v, []).append(ev)

        fleet = []
        moving_cnt = 0
        gps_cnt = 0
        tipper_gps_cnt = 0
        now_utc = datetime.now(timezone.utc)

        for a in assets:
            aid = a.get("id")
            if aid is None:
                continue
            nm = (a.get("name") or "").strip()
            site_nm = (a.get("siteName") or "Unassigned").strip()
            cls_nm = (a.get("assetClassName") or "Other").strip()
            loc = locs.get(str(aid)) or {}
            lat = loc.get("latitude")
            lon = loc.get("longitude")
            has_gps = (
                lat is not None
                and lon is not None
                and abs(float(lat)) > 0.1
                and abs(float(lon)) > 0.1
            )
            raw_spd = round(float(loc.get("latestSpeed") or 0.0), 1)
            vstat = (loc.get("vehicleStatus") or a.get("status") or "OFFLINE").strip().upper()
            ts_str = loc.get("timestamp") or a.get("lastDataReceivedTimestamp") or ""
            dt_utc = _parse_iso_utc(ts_str)
            age_min = round((now_utc - dt_utc).total_seconds() / 60.0, 1) if dt_utc else 99999.0
            reported_today = bool(dt_utc and dt_utc.astimezone(IST_TZ).date() >= (now_ist.date() - timedelta(days=1)))

            cls_prof = resolve_asset_class_profile(cls_nm, nm, float(a.get("assetCapacity") or 0.0))
            max_phys_kph = float(cls_prof.get("maxPhysicalSpeedKph") or 55.0)
            stat_spd_kph = float(cls_prof.get("stationarySpeedKph") or 2.0)
            imei_s = str(a.get("imeiNumber") or "").strip()
            is_cogn = imei_s.isdigit() and len(imei_s) == 10

            # Sanitize raw device latestSpeed immediately (blocks COGN 10x single-digit bug & stale offline speeds)
            if age_min > 45.0 or vstat in ("NOT_REPORTING", "OFFLINE"):
                spd, spd_src = 0.0, "stale_zeroed"
            else:
                spd, spd_src = sanitize_device_speed_kph(
                    raw_spd,
                    max_physical_kph=max_phys_kph,
                    is_cogn_terminal=is_cogn,
                )

            is_moving = has_gps and age_min <= 45.0 and ((vstat == "ACTIVE") or (spd >= stat_spd_kph))
            is_tipper = _is_tipper_asset(cls_nm, nm)
            if has_gps:
                gps_cnt += 1
                if is_tipper:
                    tipper_gps_cnt += 1
            if is_moving:
                moving_cnt += 1

            # Check which geofence the asset is currently inside
            inside_gf = None
            if has_gps:
                for g in all_gfs:
                    if _point_in_geofence(float(lat), float(lon), g):
                        inside_gf = g["name"]
                        break

            vevs = ev_by_veh.get(nm.upper(), [])
            refuel_cnt = sum(1 for e in vevs if str(e.get("event") or "").lower().startswith("refuel"))
            refuel_vol = round(sum(float(e.get("volume") or 0) for e in vevs if str(e.get("event") or "").lower().startswith("refuel")), 1)

            fleet.append({
                "id": aid,
                "name": nm,
                "siteId": a.get("siteId"),
                "site": site_nm,
                "assetClass": cls_nm,
                "iconCategory": _icon_category(cls_nm, nm),
                "isTipper": is_tipper,
                "isFuelSensorInstalled": bool(a.get("isFuelSensorInstalled")),
                "capacity": float(a.get("assetCapacity") or 0),
                "hasGps": has_gps,
                "lat": round(float(lat), 6) if has_gps else None,
                "lon": round(float(lon), 6) if has_gps else None,
                "speed": spd,
                "rawDeviceSpeed": raw_spd,
                "speedSource": spd_src,
                "maxPhysicalSpeedKph": max_phys_kph,
                "stationarySpeedKph": stat_spd_kph,
                "status": vstat,
                "isMoving": is_moving,
                "reportedToday": reported_today,
                "ageMin": age_min if age_min < 99990 else None,
                "lastTsIst": dt_utc.astimezone(IST_TZ).strftime("%d %b %H:%M IST") if dt_utc else "No GPS",
                "fuelL": round(float(loc.get("currentFuelVolume") or 0.0), 1),
                "insideGeofence": inside_gf,
                "recentRefuels": refuel_cnt,
                "recentRefuelL": refuel_vol,
                "_refEpoch": dt_utc.timestamp() if dt_utc else None,
                "_pbDate": dt_utc.astimezone(IST_TZ).strftime("%Y-%m-%d") if dt_utc else today_str,
            })

        # Compute TRUE live speed from consecutive GPS coordinates (/map/playback-route, distance / dt)
        # for active assets with non-zero/suspect device speed (or all active assets on small fleets <= 10 GPS units)
        verify_candidates = [
            f for f in fleet
            if f["hasGps"]
            and f["status"] not in ("NOT_REPORTING", "OFFLINE")
            and (f["ageMin"] is not None and f["ageMin"] <= 45.0)
            and (
                f["rawDeviceSpeed"] > 0.0
                or f["speedSource"] != "device"
                or gps_cnt <= 10
            )
        ]
        verify_candidates.sort(key=lambda x: (0 if x["speedSource"] != "device" else 1, -x["rawDeviceSpeed"]))
        verify_candidates = verify_candidates[:15]

        if verify_candidates:
            pb_results = await asyncio.gather(
                *[_get_raw_playback(f["id"], f["_pbDate"], authorization) for f in verify_candidates],
                return_exceptions=True,
            )
            for f, pb_res in zip(verify_candidates, pb_results):
                if isinstance(pb_res, list) and len(pb_res) >= 2:
                    true_kph = _compute_latest_gps_speed_from_playback(
                        pb_res,
                        ref_epoch=f["_refEpoch"],
                        max_physical_kph=f["maxPhysicalSpeedKph"],
                    )
                    if true_kph is not None:
                        f["speed"] = true_kph
                        f["speedSource"] = "gps_haversine"

        # Clean internal helper keys & recalculate moving_cnt cleanly
        moving_cnt = 0
        for f in fleet:
            f.pop("_refEpoch", None)
            f.pop("_pbDate", None)
            if f["isMoving"]:
                moving_cnt += 1

        # Fleet-level recent refuel pins (using live coordinates of each refueled asset as overview;
        # per-asset trip inspector snaps refuels to exact playback timestamp coordinates!)
        fleet_by_name = {f["name"].upper(): f for f in fleet}
        refuel_overview = []
        for ev in fuel_events:
            v = (ev.get("vehicle") or "").strip().upper()
            fa = fleet_by_name.get(v)
            if fa and fa["hasGps"]:
                ev_type = str(ev.get("event") or "")
                refuel_overview.append({
                    "assetId": fa["id"],
                    "vehicle": fa["name"],
                    "site": fa["site"],
                    "assetClass": fa["assetClass"],
                    "event": ev_type,
                    "isDrain": ev_type.lower().startswith("drain"),
                    "volumeL": round(float(ev.get("volume") or 0), 1),
                    "startTime": ev.get("startTime") or "",
                    "address": ev.get("address") or "",
                    "lat": fa["lat"],
                    "lon": fa["lon"],
                })

        # Default current/previous shift metadata for UI controls
        _, _, cur_sid, cur_lbl = _resolve_shift_window_ist(None, "CURRENT")
        _, _, prev_sid, prev_lbl = _resolve_shift_window_ist(None, "PREVIOUS")

        return {
            "generatedAtIst": now_ist.strftime("%d %b %Y · %H:%M:%S IST"),
            "todayDate": today_str,
            "currentShift": {"id": cur_sid, "label": cur_lbl},
            "previousShift": {"id": prev_sid, "label": prev_lbl},
            "summary": {
                "totalAssets": len(fleet),
                "withGps": gps_cnt,
                "movingNow": moving_cnt,
                "tippersWithGps": tipper_gps_cnt,
                "geofenceCount": len(all_gfs),
                "refuelEvents48h": len(refuel_overview),
            },
            "sites": [
                {"id": s.get("id"), "name": (s.get("name") or "").strip(), "location": s.get("location") or ""}
                for s in sites
                if isinstance(s, dict)
            ],
            "assets": fleet,
            "geofences": all_gfs,
            "refuelOverview": refuel_overview,
            "warnings": warnings,
            "fromCache": False,
        }

    try:
        payload, from_cache = await _CACHE.coalesce(
            cache_key,
            _compute,
            ttl=30.0,
            refresh=refresh,
            should_cache=lambda p: not p.get("warnings"),
        )
        return {**payload, "fromCache": from_cache}
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Map fleet feed error: {exc}") from exc


@app.get("/api/cortex/map-geofences")
async def list_map_geofences(auth: AuthContext = Depends(require_auth)):
    _, sites = await _get_all_assets_and_sites(auth.authorization)
    sids = ",".join(str(s["id"]) for s in sites if isinstance(s, dict) and s.get("id"))
    beta_gfs = await _get_beta_geofences(sids, auth.authorization)
    return {"geofences": beta_gfs + _load_custom_geofences(auth.tenant)}


@app.post("/api/cortex/map-geofences")
async def create_custom_geofence(body: GeofenceCreate, auth: AuthContext = Depends(require_auth)):
    """Save a user-drawn custom geofence (circle or polygon) scoped strictly to the signed-in tenant."""
    name = body.name
    shape = body.shape
    zone_role = body.zoneRole.upper()
    color_map = {
        "LOAD_ZONE": "#5B5CF6",
        "DUMP_ZONE": "#F59E0B",
        "REFUEL_BAY": "#10B981",
        "WEIGHBRIDGE": "#06B6D4",
        "PIT_BOUNDARY": "#EF4444",
    }
    color = body.color or color_map.get(zone_role, "#5B5CF6")
    gid = f"custom_{uuid.uuid4().hex[:8]}"

    if shape == "circle":
        center = body.center or []
        rad = float(body.radiusM or 120.0)
        gf = {
            "id": gid,
            "name": name,
            "siteId": body.siteId,
            "type": zone_role.replace("_", " "),
            "zoneRole": zone_role,
            "shape": "circle",
            "center": [round(float(center[0]), 6), round(float(center[1]), 6)],
            "radiusM": round(rad, 1),
            "coordinates": [[round(float(center[0]), 6), round(float(center[1]), 6)]],
            "areaHa": round((math.pi * rad * rad) / 10000.0, 2),
            "color": color,
            "source": "custom",
            "createdAtIst": datetime.now(IST_TZ).strftime("%d %b %H:%M IST"),
        }
    else:
        coords = body.coordinates or []
        clean = [[round(float(c[0]), 6), round(float(c[1]), 6)] for c in coords]
        center = [
            round(sum(c[0] for c in clean) / len(clean), 6),
            round(sum(c[1] for c in clean) / len(clean), 6),
        ]
        gf = {
            "id": gid,
            "name": name,
            "siteId": body.siteId,
            "type": zone_role.replace("_", " "),
            "zoneRole": zone_role,
            "shape": "polygon",
            "center": center,
            "radiusM": None,
            "coordinates": clean,
            "areaHa": round(_polygon_area_m2(clean) / 10000.0, 2),
            "color": color,
            "source": "custom",
            "createdAtIst": datetime.now(IST_TZ).strftime("%d %b %H:%M IST"),
        }

    saved = GF_STORE.add_for(auth.tenant, gf)
    _CACHE.delete(f"map_fleet_live:{auth.tenant}")
    return {"geofence": saved}


@app.delete("/api/cortex/map-geofences/{gid}")
async def delete_custom_geofence(gid: str, auth: AuthContext = Depends(require_auth)):
    if not GF_STORE.delete_for(auth.tenant, gid):
        raise HTTPException(status_code=404, detail="Custom geofence not found (Beta geofences are read-only)")
    _CACHE.delete(f"map_fleet_live:{auth.tenant}")
    return {"deleted": gid}


async def _get_raw_playback(asset_id: int, date_str: str, authorization: str | None = None) -> list[dict]:
    scope = _auth_scope(authorization)
    ck = f"playback:{scope}:{asset_id}:{date_str}"

    async def _load():
        res = await client.request(
            "GET",
            "/map/playback-route",
            params={"assetId": asset_id, "playbackDate": date_str},
            incoming_auth=authorization,
        )
        return {"pts": res if isinstance(res, list) else []}

    out, _ = await _CACHE.coalesce(ck, _load, ttl=600.0)
    return out["pts"]


def _speed_band(kph: float, slow_kph: float) -> str:
    if kph < slow_kph:
        return "slow"
    if kph < 18.0:
        return "moderate"
    if kph < 35.0:
        return "optimal"
    return "fast"


@app.post("/api/cortex/map-trips")
async def analyze_map_trips(body: MapTripsRequest, auth: AuthContext = Depends(require_auth)):
    """Shift GPS track, speed-colored route, stop hotspots, refuel pins, and Tipper Trip Configurator analytics."""
    asset_id = body.assetId
    date_str = body.date
    shift_req = body.shift
    load_zone_ids = set(body.loadZoneIds)
    dump_zone_ids = set(body.dumpZoneIds)
    min_stop_min = body.minStopMin
    slow_speed_kph = body.slowSpeedKph
    min_trip_dist_m = body.minTripDistM
    authorization = auth.authorization
    scope = auth.tenant

    st_ist, en_ist, resolved_sid, shift_label = _resolve_shift_window_ist(date_str, shift_req)
    d1 = st_ist.date().isoformat()
    d2 = en_ist.date().isoformat()
    dates_to_fetch = [d1] if d1 == d2 else [d1, d2]

    assets, sites = await _get_all_assets_and_sites(authorization)
    asset_info = next((a for a in assets if a.get("id") == asset_id), {})
    asset_name = (asset_info.get("name") or f"Asset {asset_id}").strip()
    asset_class = (asset_info.get("assetClassName") or "Other").strip()
    site_name = (asset_info.get("siteName") or "Site").strip()
    is_tipper = _is_tipper_asset(asset_class, asset_name)

    sids_csv = ",".join(str(s["id"]) for s in sites if isinstance(s, dict) and s.get("id"))

    # Cognecto /omnicomm/chartData interprets startDateTime in UTC (+5:30 shift to IST),
    # so subtract 5h30m on the request and strictly clip returned points to [st_ist, en_ist] wall-clock.
    q_chart_start = (st_ist.replace(tzinfo=None) - timedelta(hours=5, minutes=30)).strftime("%Y-%m-%d %H:%M:%S")
    q_chart_end = en_ist.replace(tzinfo=None).strftime("%Y-%m-%d %H:%M:%S")

    # Fetch playback GPS, geofences, fuel events, and fuel chartData in parallel
    pb_tasks = [_get_raw_playback(asset_id, d, authorization) for d in dates_to_fetch]
    pb_results, beta_gfs, ev_res, chart_res = await asyncio.gather(
        asyncio.gather(*pb_tasks, return_exceptions=True),
        _get_beta_geofences(sids_csv, authorization),
        client.request("GET", "/omnicomm/fuel-events", params={"startDate": d1, "endDate": d2}, incoming_auth=authorization),
        client.request(
            "POST",
            "/omnicomm/chartData",
            json_body={
                "parameter": "Fuel Tank (in ltr)",
                "status": "Normal",
                "startDateTime": q_chart_start,
                "endDateTime": q_chart_end,
                "assetIds": [asset_id],
            },
            incoming_auth=authorization,
        ),
        return_exceptions=True,
    )

    for r_obj in (beta_gfs, ev_res, chart_res):
        if isinstance(r_obj, HTTPException) and r_obj.status_code == 401:
            raise r_obj

    all_gfs = (beta_gfs if isinstance(beta_gfs, list) else []) + _load_custom_geofences(scope)
    gf_by_id = {g["id"]: g for g in all_gfs}

    raw_pts = []
    if isinstance(pb_results, list):
        for r in pb_results:
            if isinstance(r, list):
                raw_pts.extend(r)

    # Filter & enrich GPS points inside [st_ist, en_ist]
    st_epoch = st_ist.timestamp()
    en_epoch = en_ist.timestamp()
    seen_ts = set()
    pts = []
    for p in raw_pts:
        lat = p.get("latitude")
        lon = p.get("longitude")
        if lat is None or lon is None or abs(float(lat)) < 0.1 or abs(float(lon)) < 0.1:
            continue
        dt_utc = _parse_iso_utc(p.get("timestamp") or "")
        if not dt_utc:
            continue
        ep = dt_utc.timestamp()
        if ep < st_epoch or ep > en_epoch or ep in seen_ts:
            continue
        seen_ts.add(ep)
        pts.append({
            "ep": ep,
            "ist": dt_utc.astimezone(IST_TZ).strftime("%H:%M:%S"),
            "isoIst": dt_utc.astimezone(IST_TZ).strftime("%Y-%m-%d %H:%M:%S"),
            "lat": float(lat),
            "lon": float(lon),
            "status": str(p.get("vehicleStatus") or ""),
            "speed": 0.0,
            "distM": 0.0,
            "dtS": 0.0,
            "bearing": 0.0,
        })
    pts.sort(key=lambda x: x["ep"])

    # Compute Haversine speed, distance, and bearing (using class-aware glitch ceiling to reject 1s quarry multipath jumps)
    trip_cls_prof = resolve_asset_class_profile(asset_class, asset_name, float(asset_info.get("assetCapacity") or 0.0))
    trip_max_phys_kph = float(trip_cls_prof.get("maxPhysicalSpeedKph") or 55.0)
    trip_glitch_cap = max(12.0, trip_max_phys_kph * 1.45)

    total_dist_m = 0.0
    slow_dist_m = 0.0
    mod_dist_m = 0.0
    opt_dist_m = 0.0
    fast_dist_m = 0.0
    driving_s = 0.0
    idle_stop_s = 0.0
    max_kph = 0.0
    mov_speeds = []

    for i in range(1, len(pts)):
        p0, p1 = pts[i - 1], pts[i]
        dt_s = p1["ep"] - p0["ep"]
        if dt_s <= 0 or dt_s > 600:
            continue
        d_m = _haversine_m(p0["lat"], p0["lon"], p1["lat"], p1["lon"])
        kph = (d_m / dt_s) * 3.6
        if kph > trip_glitch_cap:
            # GPS multipath glitch spike above equipment class physical speed limit
            kph = 0.0
            d_m = 0.0
        if d_m < 3.5 and kph < 1.8:
            kph = 0.0
            d_m = 0.0
        p1["distM"] = d_m
        p1["dtS"] = dt_s
        p1["speed"] = round(kph, 1)
        if d_m >= 3.5:
            p1["bearing"] = round(_bearing_deg(p0["lat"], p0["lon"], p1["lat"], p1["lon"]), 1)
        else:
            p1["bearing"] = p0["bearing"]

        total_dist_m += d_m
        if kph >= 2.0:
            driving_s += dt_s
            mov_speeds.append(kph)
            if kph > max_kph:
                max_kph = kph
            band = _speed_band(kph, slow_speed_kph)
            if band == "slow":
                slow_dist_m += d_m
            elif band == "moderate":
                mod_dist_m += d_m
            elif band == "optimal":
                opt_dist_m += d_m
            else:
                fast_dist_m += d_m
        else:
            idle_stop_s += dt_s

    # Build speed color-coded polyline segments (merge consecutive same-band moving points)
    segments = []
    cur_band = None
    cur_coords: list[list[float]] = []
    cur_speeds: list[float] = []
    for i in range(1, len(pts)):
        p0, p1 = pts[i - 1], pts[i]
        if p1["dtS"] <= 0 or p1["dtS"] > 300 or p1["distM"] < 3.5:
            if len(cur_coords) >= 2:
                segments.append({
                    "band": cur_band,
                    "avgKph": round(sum(cur_speeds) / max(1, len(cur_speeds)), 1),
                    "coords": cur_coords,
                })
            cur_band = None
            cur_coords = []
            cur_speeds = []
            continue
        b = _speed_band(p1["speed"], slow_speed_kph)
        if b == cur_band and len(cur_coords) < 40:
            cur_coords.append([round(p1["lat"], 6), round(p1["lon"], 6)])
            cur_speeds.append(p1["speed"])
        else:
            if len(cur_coords) >= 2:
                segments.append({
                    "band": cur_band,
                    "avgKph": round(sum(cur_speeds) / max(1, len(cur_speeds)), 1),
                    "coords": cur_coords,
                })
            cur_band = b
            cur_coords = [[round(p0["lat"], 6), round(p0["lon"], 6)], [round(p1["lat"], 6), round(p1["lon"], 6)]]
            cur_speeds = [p1["speed"]]
    if len(cur_coords) >= 2:
        segments.append({
            "band": cur_band,
            "avgKph": round(sum(cur_speeds) / max(1, len(cur_speeds)), 1),
            "coords": cur_coords,
        })

    # Detect stationary stop episodes (>= min_stop_min within 28m)
    stops = []
    i = 0
    while i < len(pts):
        anchor = pts[i]
        j = i + 1
        lats = [anchor["lat"]]
        lons = [anchor["lon"]]
        while j < len(pts):
            if (pts[j]["ep"] - pts[j - 1]["ep"]) > 900:
                break
            d_anchor = _haversine_m(anchor["lat"], anchor["lon"], pts[j]["lat"], pts[j]["lon"])
            if d_anchor <= 28.0 and pts[j]["speed"] < 3.0:
                lats.append(pts[j]["lat"])
                lons.append(pts[j]["lon"])
                j += 1
            else:
                break
        dur_min = (pts[j - 1]["ep"] - anchor["ep"]) / 60.0
        if dur_min >= min_stop_min:
            c_lat = sum(lats) / len(lats)
            c_lon = sum(lons) / len(lons)
            z_match = next((g for g in all_gfs if _point_in_geofence(c_lat, c_lon, g)), None)
            z_name = z_match["name"] if z_match else None
            z_role = z_match.get("zoneRole") if z_match else None
            stop_type = (
                "Load Queue" if z_role == "LOAD_ZONE" else
                "Dump Queue" if z_role == "DUMP_ZONE" else
                "Refuel Bay" if z_role == "REFUEL_BAY" else
                "Unplanned Delay" if dur_min >= 12 else "Operational Stop"
            )
            stops.append({
                "startIdx": i,
                "endIdx": j - 1,
                "startEp": anchor["ep"],
                "endEp": pts[j - 1]["ep"],
                "startIst": anchor["ist"],
                "endIst": pts[j - 1]["ist"],
                "durationMin": round(dur_min, 1),
                "lat": round(c_lat, 6),
                "lon": round(c_lon, 6),
                "zoneId": z_match["id"] if z_match else None,
                "zoneName": z_name or "Outside Geofence",
                "stopType": stop_type,
            })
        i = j

    # Cluster stops within 65m into Typical Stop Hotspots ("Where does it repeatedly wait?")
    stop_clusters = []
    for stp in stops:
        placed = False
        for cl in stop_clusters:
            if _haversine_m(stp["lat"], stp["lon"], cl["lat"], cl["lon"]) <= 65.0:
                n = cl["visitCount"] + 1
                cl["lat"] = round((cl["lat"] * cl["visitCount"] + stp["lat"]) / n, 6)
                cl["lon"] = round((cl["lon"] * cl["visitCount"] + stp["lon"]) / n, 6)
                cl["visitCount"] = n
                cl["totalMin"] = round(cl["totalMin"] + stp["durationMin"], 1)
                cl["avgMin"] = round(cl["totalMin"] / n, 1)
                cl["maxMin"] = round(max(cl["maxMin"], stp["durationMin"]), 1)
                placed = True
                break
        if not placed:
            stop_clusters.append({
                "id": f"cl_{len(stop_clusters) + 1}",
                "lat": stp["lat"],
                "lon": stp["lon"],
                "visitCount": 1,
                "totalMin": stp["durationMin"],
                "avgMin": stp["durationMin"],
                "maxMin": stp["durationMin"],
                "zoneName": stp["zoneName"],
                "stopType": stp["stopType"],
            })
    stop_clusters.sort(key=lambda x: x["totalMin"], reverse=True)

    # Estimate fuel burned in shift from chartData + detect exact GPS-snapped Refuel Points
    est_fuel_l = 0.0
    refuel_points = []
    if isinstance(chart_res, dict) and chart_res:
        entry = chart_res if "canData" in chart_res else next(iter(chart_res.values()))
        # chartData timestamps are IST wall-clock stored as UTC epoch; clip strictly to [st_ist, en_ist]
        st_wall_s = st_ist.replace(tzinfo=timezone.utc).timestamp()
        en_wall_s = en_ist.replace(tzinfo=timezone.utc).timestamp()
        can_pts = sorted(
            [
                (int(p[0]) / 1000.0, float(p[1]))
                for p in (entry.get("canData") or [])
                if len(p) >= 2 and st_wall_s <= (int(p[0]) / 1000.0) <= en_wall_s
            ],
            key=lambda x: x[0],
        )
        # 20-min median smoothing for shift fuel burn
        buckets: dict[int, list[float]] = {}
        for ts_s, val in can_pts:
            buckets.setdefault(int(ts_s // 1200), []).append(val)
        sm = [(k * 1200 + 600, sorted(v)[len(v) // 2]) for k, v in sorted(buckets.items())]
        for k in range(1, len(sm)):
            dt_h = (sm[k][0] - sm[k - 1][0]) / 3600.0
            diff = sm[k - 1][1] - sm[k][1]
            if 0 < dt_h <= 3.0 and 0.2 < diff <= 45.0 * dt_h:
                est_fuel_l += diff

    # Match real /omnicomm/fuel-events for this asset to exact GPS point by timestamp
    if isinstance(ev_res, list) and pts:
        for ev in ev_res:
            if (ev.get("vehicle") or "").strip().upper() != asset_name.upper():
                continue
            st_s = ev.get("startTime") or ""
            try:
                ev_dt = datetime.strptime(st_s[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=IST_TZ)
            except Exception:
                continue
            ev_ep = ev_dt.timestamp()
            if ev_ep < st_epoch - 600 or ev_ep > en_epoch + 600:
                continue
            nearest = min(pts, key=lambda p: abs(p["ep"] - ev_ep))
            ev_type = str(ev.get("event") or "Refueling")
            refuel_points.append({
                "event": ev_type,
                "isDrain": ev_type.lower().startswith("drain"),
                "volumeL": round(float(ev.get("volume") or 0), 1),
                "timeIst": ev_dt.strftime("%H:%M IST"),
                "startTime": st_s,
                "address": ev.get("address") or "",
                "lat": round(nearest["lat"], 6),
                "lon": round(nearest["lon"], 6),
            })

    # ------------------------------------------------------------------
    # Self-Learning AI Trip Pattern Discovery + Feedback Repository Engine
    # ------------------------------------------------------------------
    trips = []
    trip_mode = "non-tipper"
    auto_zones = []
    used_load_zones = []
    used_dump_zones = []
    ai_discovery: dict = {
        "status": "no-pattern",
        "source": "none",
        "confidence": 0,
        "patternId": None,
        "headline": "No repeating haul cycle detected in this time window.",
        "reasoning": "",
        "corridorMeters": 0,
        "loadHub": None,
        "dumpHub": None,
        "alternativeCorridors": [],
        "repoStats": {},
    }

    repo = _load_trip_repo(scope)
    ai_discovery["repoStats"] = _repo_stats(repo)
    rejected_pats = [p for p in repo["patterns"] if p.get("status") == "rejected"]
    confirmed_pats = [p for p in repo["patterns"] if p.get("status") == "confirmed"]

    def _extract_trips_from_zones(l_zones: list[dict], d_zones: list[dict]) -> list[dict]:
        if not l_zones or not d_zones:
            return []
        z_state = []
        z_name_arr = []
        for p in pts:
            matched_l = next((g for g in l_zones if _point_in_geofence(p["lat"], p["lon"], g)), None)
            if matched_l:
                z_state.append("L")
                z_name_arr.append(matched_l["name"])
                continue
            matched_d = next((g for g in d_zones if _point_in_geofence(p["lat"], p["lon"], g)), None)
            if matched_d:
                z_state.append("D")
                z_name_arr.append(matched_d["name"])
                continue
            z_state.append(None)
            z_name_arr.append("")

        visits = []
        k = 0
        while k < len(z_state):
            if z_state[k] is None:
                k += 1
                continue
            kind = z_state[k]
            znm = z_name_arr[k]
            k2 = k + 1
            while k2 < len(z_state) and z_state[k2] == kind:
                k2 += 1
            if visits and visits[-1][0] == kind:
                visits[-1] = (kind, visits[-1][1], visits[-1][2], k2 - 1)
            else:
                visits.append((kind, znm, k, k2 - 1))
            k = k2

        def _leg_metrics(i0: int, i1: int) -> tuple[float, float, float, float, float, list]:
            dist_m, drv_s, wait_s, slow_m, mx = 0.0, 0.0, 0.0, 0.0, 0.0
            path = []
            step = max(1, (i1 - i0) // 60)
            for idx in range(i0, i1 + 1):
                if (idx - i0) % step == 0 or idx == i1:
                    path.append([round(pts[idx]["lat"], 6), round(pts[idx]["lon"], 6)])
                if idx > i0:
                    p = pts[idx]
                    dist_m += p["distM"]
                    if p["speed"] >= 2.0:
                        drv_s += p["dtS"]
                        if p["speed"] < slow_speed_kph:
                            slow_m += p["distM"]
                        if p["speed"] > mx:
                            mx = p["speed"]
                    else:
                        wait_s += p["dtS"]
            return dist_m, drv_s, wait_s, slow_m, mx, path

        out_trips = []
        v_idx = 0
        while v_idx < len(visits) - 1:
            v0 = visits[v_idx]
            v1 = visits[v_idx + 1]
            if v0[0] == "L" and v1[0] == "D":
                l_wait_min = (pts[v0[3]]["ep"] - pts[v0[2]]["ep"]) / 60.0
                d_wait_min = (pts[v1[3]]["ep"] - pts[v1[2]]["ep"]) / 60.0
                ob_m, ob_drv_s, ob_wait_s, ob_slow_m, ob_mx, ob_path = _leg_metrics(v0[3], v1[2])

                has_ret = (v_idx + 2 < len(visits) and visits[v_idx + 2][0] == "L")
                if has_ret:
                    v2 = visits[v_idx + 2]
                    rt_m, rt_drv_s, rt_wait_s, rt_slow_m, rt_mx, rt_path = _leg_metrics(v1[3], v2[2])
                    end_ist = pts[v2[2]]["ist"]
                    cycle_min = (pts[v2[2]]["ep"] - pts[v0[2]]["ep"]) / 60.0
                    v_idx += 2
                else:
                    rt_m, rt_drv_s, rt_wait_s, rt_slow_m, rt_mx, rt_path = 0.0, 0.0, 0.0, 0.0, 0.0, []
                    end_ist = pts[v1[3]]["ist"]
                    cycle_min = (pts[v1[3]]["ep"] - pts[v0[2]]["ep"]) / 60.0
                    v_idx += 1

                if ob_m >= min_trip_dist_m:
                    tot_m = ob_m + rt_m
                    tot_drv_min = (ob_drv_s + rt_drv_s) / 60.0
                    tot_wait_min = l_wait_min + d_wait_min + ((ob_wait_s + rt_wait_s) / 60.0)
                    avg_kph = (tot_m / 1000.0) / (tot_drv_min / 60.0) if tot_drv_min > 0.2 else 0.0
                    ob_kph = (ob_m / 1000.0) / (ob_drv_s / 3600.0) if ob_drv_s > 10 else 0.0
                    rt_kph = (rt_m / 1000.0) / (rt_drv_s / 3600.0) if rt_drv_s > 10 else 0.0
                    slow_pct = round(((ob_slow_m + rt_slow_m) / max(tot_m, 1.0)) * 100.0, 1)
                    out_trips.append({
                        "tripNo": len(out_trips) + 1,
                        "startIst": pts[v0[2]]["ist"],
                        "endIst": end_ist,
                        "loadZone": v0[1],
                        "dumpZone": v1[1],
                        "loadWaitMin": round(l_wait_min, 1),
                        "drivingToDumpMin": round(ob_drv_s / 60.0, 1),
                        "dumpWaitMin": round(d_wait_min, 1),
                        "returnDrivingMin": round(rt_drv_s / 60.0, 1),
                        "totalDrivingMin": round(tot_drv_min, 1),
                        "totalWaitMin": round(tot_wait_min, 1),
                        "cycleMin": round(cycle_min, 1),
                        "outboundKm": round(ob_m / 1000.0, 2),
                        "returnKm": round(rt_m / 1000.0, 2),
                        "totalKm": round(tot_m / 1000.0, 2),
                        "outboundKph": round(ob_kph, 1),
                        "returnKph": round(rt_kph, 1),
                        "avgSpeedKph": round(avg_kph, 1),
                        "maxSpeedKph": round(max(ob_mx, rt_mx), 1),
                        "slowPct": slow_pct,
                        "completeReturn": has_ret,
                        "outboundPath": ob_path,
                        "returnPath": rt_path,
                    })
            else:
                v_idx += 1
        return out_trips

    def _ai_discover_terminal_corridors() -> list[dict]:
        """Unsupervised spatiotemporal discovery of repeating Load<->Dump terminal hubs using dwell + heading reversal."""
        if len(pts) < 10:
            return []
        # 1. Detect short & long dwell/turnaround episodes (>= 25s within 40m at speed < 4.8 km/h)
        episodes = []
        ei = 0
        while ei < len(pts):
            anc = pts[ei]
            ej = ei + 1
            lats, lons = [anc["lat"]], [anc["lon"]]
            while ej < len(pts) and (pts[ej]["ep"] - pts[ej - 1]["ep"]) <= 900:
                if _haversine_m(anc["lat"], anc["lon"], pts[ej]["lat"], pts[ej]["lon"]) <= 40.0 and pts[ej]["speed"] < 4.8:
                    lats.append(pts[ej]["lat"])
                    lons.append(pts[ej]["lon"])
                    ej += 1
                else:
                    break
            dur_s = pts[ej - 1]["ep"] - anc["ep"]
            if dur_s >= 25.0:
                # Check entry vs exit heading reversal (dead-end load face / dump edge turnaround!)
                pre_brg = pts[max(0, ei - 2)]["bearing"]
                post_brg = pts[min(len(pts) - 1, ej + 1)]["bearing"]
                rev = _angle_diff_deg(pre_brg, post_brg) >= 110.0
                episodes.append({
                    "lat": sum(lats) / len(lats),
                    "lon": sum(lons) / len(lons),
                    "durMin": dur_s / 60.0,
                    "reversed": rev,
                    "i0": ei,
                    "i1": ej - 1,
                })
            ei = ej

        # 2. Cluster episodes within 125m into Terminal Hubs
        hubs = []
        for ep in episodes:
            placed = False
            for h in hubs:
                if _haversine_m(ep["lat"], ep["lon"], h["lat"], h["lon"]) <= 125.0:
                    n = h["visits"] + 1
                    h["lat"] = (h["lat"] * h["visits"] + ep["lat"]) / n
                    h["lon"] = (h["lon"] * h["visits"] + ep["lon"]) / n
                    h["visits"] = n
                    h["totMin"] += ep["durMin"]
                    h["revCount"] += 1 if ep["reversed"] else 0
                    placed = True
                    break
            if not placed:
                hubs.append({
                    "id": len(hubs),
                    "lat": ep["lat"],
                    "lon": ep["lon"],
                    "visits": 1,
                    "totMin": ep["durMin"],
                    "revCount": 1 if ep["reversed"] else 0,
                })

        if len(hubs) < 2:
            return []

        # 3. Build stop-to-stop sequence across hubs (only dwell episodes count, NOT pass-throughs!)
        ep_seq = []
        for ep in episodes:
            best_h, best_d = None, 1e9
            for h in hubs:
                d = _haversine_m(ep["lat"], ep["lon"], h["lat"], h["lon"])
                if d <= 145.0 and d < best_d:
                    best_d = d
                    best_h = h["id"]
            if best_h is not None and (not ep_seq or ep_seq[-1] != best_h):
                ep_seq.append(best_h)

        # 4. Score every terminal pair (A, B) separated by >= max(min_trip_dist_m, 260m)
        min_sep = max(min_trip_dist_m, 260.0)
        candidates = []
        for a_i in range(len(hubs)):
            for b_i in range(a_i + 1, len(hubs)):
                ha, hb = hubs[a_i], hubs[b_i]
                sep_m = _haversine_m(ha["lat"], ha["lon"], hb["lat"], hb["lon"])
                if sep_m < min_sep:
                    continue
                # Skip corridors explicitly rejected by user feedback in AI Repo
                if any(_corridor_matches([ha["lat"], ha["lon"]], [hb["lat"], hb["lon"]], rp.get("loadCenter", []), rp.get("dumpCenter", []), 200.0) for rp in rejected_pats):
                    continue
                # Count alternating visits between a_i and b_i in ep_seq
                ab_seq = [x for x in ep_seq if x in (a_i, b_i)]
                alt_seq = []
                for x in ab_seq:
                    if not alt_seq or alt_seq[-1] != x:
                        alt_seq.append(x)
                transitions = max(0, len(alt_seq) - 1)
                if transitions < 1:
                    continue
                rev_rate = (ha["revCount"] + hb["revCount"]) / max(1, ha["visits"] + hb["visits"])
                # Favor genuine multi-cycle haul corridors with meaningful separation & turnarounds
                dist_factor = 1.0 + min(sep_m, 2200.0) / 700.0
                score = transitions * dist_factor * (1.0 + 0.6 * rev_rate)
                candidates.append({
                    "ha": ha,
                    "hb": hb,
                    "sepM": round(sep_m),
                    "transitions": transitions,
                    "revRate": round(rev_rate, 2),
                    "score": round(score, 2),
                })
        candidates.sort(key=lambda x: x["score"], reverse=True)
        return candidates[:4]

    if not is_tipper:
        # Strict domain rule: ONLY Tippers / Dumpers make haul trips.
        # Dozers, Excavators, Drills, Graders, Cranes & Tankers never run trip detection.
        trip_mode = "non-tipper"
        ai_discovery.update({
            "status": "non-tipper",
            "source": "disabled-for-class",
            "confidence": 0,
            "headline": f"Trips disabled for {asset_class} — Tipper-only feature.",
            "reasoning": "Only Tippers / Dumpers make haul trips. Showing GPS track, speed profile, stop/dwell hotspots, and refuel/drain pins for this machine.",
        })
    elif len(pts) >= 5:
        manual_l = [gf_by_id[gid] for gid in load_zone_ids if gid in gf_by_id]
        manual_d = [gf_by_id[gid] for gid in dump_zone_ids if gid in gf_by_id]

        if manual_l and manual_d:
            # Priority 1: Explicit user Configurator selection
            trips = _extract_trips_from_zones(manual_l, manual_d)
            trip_mode = "configurator"
            used_load_zones = [g["name"] for g in manual_l]
            used_dump_zones = [g["name"] for g in manual_d]
            ai_discovery.update({
                "status": "detected" if trips else "no-pattern",
                "source": "configurator",
                "confidence": 96 if trips else 0,
                "headline": f"Configurator Mode · {len(trips)} haul trips matched across your selected Load & Dump zones.",
                "reasoning": f"Using {len(manual_l)} Load zone(s) and {len(manual_d)} Dump zone(s).",
            })
        else:
            # Priority 2: Check AI Learned Repository for a confirmed corridor matching this site/track!
            best_repo_match = None
            best_repo_trips = []
            for rp in confirmed_pats:
                z_l = {
                    "id": f"repo_l_{rp['id']}",
                    "name": rp["loadName"],
                    "shape": "circle",
                    "center": rp["loadCenter"],
                    "radiusM": float(rp.get("loadRadiusM") or 150.0),
                    "zoneRole": "LOAD_ZONE",
                    "color": "#5B5CF6",
                }
                z_d = {
                    "id": f"repo_d_{rp['id']}",
                    "name": rp["dumpName"],
                    "shape": "circle",
                    "center": rp["dumpCenter"],
                    "radiusM": float(rp.get("dumpRadiusM") or 150.0),
                    "zoneRole": "DUMP_ZONE",
                    "color": "#F59E0B",
                }
                cand_trips = _extract_trips_from_zones([z_l], [z_d])
                if len(cand_trips) > len(best_repo_trips):
                    best_repo_trips = cand_trips
                    best_repo_match = (rp, z_l, z_d)

            if best_repo_match and best_repo_trips:
                rp, z_l, z_d = best_repo_match
                trips = best_repo_trips
                auto_zones = [z_l, z_d]
                trip_mode = "ai-repo-verified"
                used_load_zones = [z_l["name"]]
                used_dump_zones = [z_d["name"]]
                sep_m = round(_haversine_m(z_l["center"][0], z_l["center"][1], z_d["center"][0], z_d["center"][1]))
                conf = min(99, 92 + min(7, int(rp.get("confirmedCount") or 1) * 2))
                ai_discovery.update({
                    "status": "verified",
                    "source": "ai-repository",
                    "confidence": conf,
                    "patternId": rp["id"],
                    "corridorMeters": sep_m,
                    "loadHub": {"name": z_l["name"], "center": z_l["center"], "radiusM": z_l["radiusM"]},
                    "dumpHub": {"name": z_d["name"], "center": z_d["center"], "radiusM": z_d["radiusM"]},
                    "headline": f"AI Verified Route · {len(trips)} haul trips matched learned corridor ({z_l['name']} → {z_d['name']}).",
                    "reasoning": f"Recognized from your AI Trip Repository (taught by {rp.get('createdBy') or 'operator'}, confirmed {rp.get('confirmedCount', 1)}× · {sep_m}m corridor).",
                })
            else:
                # Priority 3: Pure Unsupervised AI Haul Pattern Discovery (+ Beta Geofence naming enrichment!)
                ai_cands = _ai_discover_terminal_corridors()
                ai_trips = []
                ai_pair_meta = None

                if ai_cands:
                    top = ai_cands[0]
                    ha, hb = top["ha"], top["hb"]

                    # Check if either hub sits inside an existing WCL Beta geofence to inherit real mine names!
                    gf_a = next((g for g in all_gfs if _point_in_geofence(ha["lat"], ha["lon"], g)), None)
                    gf_b = next((g for g in all_gfs if _point_in_geofence(hb["lat"], hb["lon"], g)), None)

                    # Mining Physics Load vs. Dump Classification:
                    # 1. If Beta geofence explicitly says DUMP_ZONE vs LOAD_ZONE, respect it
                    # 2. Otherwise compare average dwell time (shovel loading queue tends to be longer) + outbound vs return speed
                    avg_dwell_a = ha["totMin"] / max(1, ha["visits"])
                    avg_dwell_b = hb["totMin"] / max(1, hb["visits"])
                    a_is_load = True
                    why_parts = []
                    if gf_a and gf_a.get("zoneRole") == "DUMP_ZONE" and (not gf_b or gf_b.get("zoneRole") != "DUMP_ZONE"):
                        a_is_load = False
                        why_parts.append(f"matched mine dump geofence '{gf_a['name']}'")
                    elif gf_b and gf_b.get("zoneRole") == "DUMP_ZONE" and (not gf_a or gf_a.get("zoneRole") != "DUMP_ZONE"):
                        a_is_load = True
                        why_parts.append(f"matched mine dump geofence '{gf_b['name']}'")
                    else:
                        a_is_load = avg_dwell_a >= avg_dwell_b

                    load_h, dump_h = (ha, hb) if a_is_load else (hb, ha)
                    load_gf, dump_gf = (gf_a, gf_b) if a_is_load else (gf_b, gf_a)
                    load_nm = load_gf["name"] if load_gf else f"AI Load Face ({site_name})"
                    dump_nm = dump_gf["name"] if dump_gf else f"AI Dump Yard ({site_name})"

                    z_l = {
                        "id": "ai_load_hub",
                        "name": load_nm,
                        "shape": "circle",
                        "center": [round(load_h["lat"], 6), round(load_h["lon"], 6)],
                        "radiusM": 145.0,
                        "zoneRole": "LOAD_ZONE",
                        "color": "#5B5CF6",
                    }
                    z_d = {
                        "id": "ai_dump_hub",
                        "name": dump_nm,
                        "shape": "circle",
                        "center": [round(dump_h["lat"], 6), round(dump_h["lon"], 6)],
                        "radiusM": 145.0,
                        "zoneRole": "DUMP_ZONE",
                        "color": "#F59E0B",
                    }
                    ai_trips = _extract_trips_from_zones([z_l], [z_d])

                    # Refine physics explanation using actual loaded vs empty haul speeds
                    ob_spds = [t["outboundKph"] for t in ai_trips if t["outboundKph"] > 1]
                    rt_spds = [t["returnKph"] for t in ai_trips if t["returnKph"] > 1]
                    if ob_spds and rt_spds:
                        ob_avg = sum(ob_spds) / len(ob_spds)
                        rt_avg = sum(rt_spds) / len(rt_spds)
                        if ob_avg > rt_avg * 1.18 and not (load_gf or dump_gf):
                            # Outbound was significantly faster than return -> swap so slower loaded leg is outbound!
                            z_l, z_d = z_d, z_l
                            z_l["id"], z_l["zoneRole"], z_l["color"] = "ai_load_hub", "LOAD_ZONE", "#5B5CF6"
                            z_d["id"], z_d["zoneRole"], z_d["color"] = "ai_dump_hub", "DUMP_ZONE", "#F59E0B"
                            z_l["name"] = f"AI Load Face ({site_name})"
                            z_d["name"] = f"AI Dump Yard ({site_name})"
                            ai_trips = _extract_trips_from_zones([z_l], [z_d])
                            why_parts.append(f"slower loaded haul ({rt_avg:.1f} vs {ob_avg:.1f} km/h empty return)")
                        else:
                            why_parts.append(f"haul speed {ob_avg:.1f} km/h vs return {rt_avg:.1f} km/h")
                    if not why_parts:
                        why_parts.append(f"{top['transitions']} repeating corridor transitions · {int(top['revRate']*100)}% dead-end turnarounds")

                    ai_pair_meta = (top, z_l, z_d, "; ".join(why_parts))

                # Also check site Beta geofences to compare
                site_id = asset_info.get("siteId")
                site_l = [g for g in all_gfs if g.get("zoneRole") == "LOAD_ZONE" and (not site_id or g.get("siteId") == site_id or g.get("source") == "custom")]
                site_d = [g for g in all_gfs if g.get("zoneRole") == "DUMP_ZONE" and (not site_id or g.get("siteId") == site_id or g.get("source") == "custom")]
                gf_trips = _extract_trips_from_zones(site_l, site_d)

                if ai_trips and (len(ai_trips) >= len(gf_trips) or not gf_trips):
                    top, z_l, z_d, why_txt = ai_pair_meta
                    trips = ai_trips
                    auto_zones = [z_l, z_d]
                    trip_mode = "ai-discovered"
                    used_load_zones = [z_l["name"]]
                    used_dump_zones = [z_d["name"]]
                    ret_cnt = sum(1 for t in trips if t["completeReturn"])
                    # Confidence based on cycle repeatability, returns, turnaround clarity
                    conf = min(96, int(68 + min(18, len(trips) * 3.5) + (6 if ret_cnt >= 1 else 0) + int(top["revRate"] * 6)))
                    ai_discovery.update({
                        "status": "discovered",
                        "source": "ai-unsupervised",
                        "confidence": conf,
                        "corridorMeters": top["sepM"],
                        "loadHub": {"name": z_l["name"], "center": z_l["center"], "radiusM": z_l["radiusM"]},
                        "dumpHub": {"name": z_d["name"], "center": z_d["center"], "radiusM": z_d["radiusM"]},
                        "headline": f"AI Discovered {len(trips)} Haul Trip{'s' if len(trips) != 1 else ''} ({ret_cnt} full return{'s' if ret_cnt != 1 else ''}) · {top['sepM']/1000:.2f} km corridor",
                        "reasoning": f"Auto-clustered repeating turnaround hubs ({why_txt}) — zero manual geofences needed.",
                        "alternativeCorridors": [
                            {"sepM": c["sepM"], "transitions": c["transitions"], "score": c["score"]}
                            for c in ai_cands[1:3]
                        ],
                    })
                elif gf_trips:
                    trips = gf_trips
                    trip_mode = "geofence"
                    used_load_zones = [g["name"] for g in site_l]
                    used_dump_zones = [g["name"] for g in site_d]
                    l0 = next((g for g in site_l if g["name"] == gf_trips[0]["loadZone"]), site_l[0])
                    d0 = next((g for g in site_d if g["name"] == gf_trips[0]["dumpZone"]), site_d[0])
                    sep_m = round(_haversine_m(l0["center"][0], l0["center"][1], d0["center"][0], d0["center"][1])) if l0.get("center") and d0.get("center") else 0
                    ai_discovery.update({
                        "status": "discovered",
                        "source": "beta-geofence",
                        "confidence": min(95, 82 + len(gf_trips) * 2),
                        "corridorMeters": sep_m,
                        "loadHub": {"name": l0["name"], "center": l0.get("center"), "radiusM": l0.get("radiusM") or 160.0},
                        "dumpHub": {"name": d0["name"], "center": d0.get("center"), "radiusM": d0.get("radiusM") or 160.0},
                        "headline": f"AI Matched {len(gf_trips)} Haul Trip{'s' if len(gf_trips) != 1 else ''} via Site Geofences ({l0['name']} → {d0['name']})",
                        "reasoning": "Matched site mining/dump geofences; confirm to save into your AI Trip Repository.",
                    })
                else:
                    trip_mode = "no-trips"
                    ai_discovery["headline"] = "No repeating Load ↔ Dump haul pattern detected in this window."
                    ai_discovery["reasoning"] = "Try switching to Full Day or another active tipper, or draw Load/Dump geofences."

    # Enrich each trip with per-trip AI confidence, operational insight tag, and saved user feedback verdict!
    if trips:
        med_cycle = sorted(t["cycleMin"] for t in trips)[len(trips) // 2]
        med_km = sorted(t["totalKm"] for t in trips)[len(trips) // 2]
        fb_map = {
            f["tripNo"]: f["verdict"]
            for f in repo.get("tripFeedback", [])
            if f.get("assetId") == asset_id and f.get("date") == d1 and f.get("shift") == resolved_sid
        }
        base_conf = ai_discovery.get("confidence") or 82
        for t in trips:
            # Per-trip confidence adjustment
            km_dev = abs(t["totalKm"] - med_km) / max(med_km, 0.2)
            t_conf = int(max(62, min(99, base_conf + (3 if t["completeReturn"] else -4) - (8 if km_dev > 0.65 else 0))))
            t["aiConfidence"] = t_conf
            # Smart operational anomaly/insight badge
            if t["dumpWaitMin"] >= 15.0:
                t["aiTag"] = f"Dump Queue {t['dumpWaitMin']}m"
                t["aiTagTone"] = "warning"
            elif t["loadWaitMin"] >= 15.0:
                t["aiTag"] = f"Load Queue {t['loadWaitMin']}m"
                t["aiTagTone"] = "warning"
            elif t["slowPct"] >= 25.0:
                t["aiTag"] = f"Slow Ramp {t['slowPct']}%"
                t["aiTagTone"] = "negative"
            elif med_cycle > 3 and t["cycleMin"] <= med_cycle * 0.82 and t["completeReturn"]:
                t["aiTag"] = "Fast Cycle"
                t["aiTagTone"] = "positive"
            elif trip_mode == "ai-repo-verified":
                t["aiTag"] = "Repo Verified"
                t["aiTagTone"] = "indigo"
            else:
                t["aiTag"] = "Clean Cycle"
                t["aiTagTone"] = "positive"
            t["userVerdict"] = fb_map.get(t["tripNo"])  # "up" | "down" | None

    # Build compact playback timeline (downsampled to <= 300 pts for smooth interactive scrubbing)
    pb_step = max(1, len(pts) // 280)
    playback_pts = [
        [round(pts[idx]["lat"], 6), round(pts[idx]["lon"], 6), pts[idx]["speed"], pts[idx]["bearing"], pts[idx]["ist"]]
        for idx in range(0, len(pts), pb_step)
    ]
    if pts and (len(pts) - 1) % pb_step != 0:
        last_p = pts[-1]
        playback_pts.append([round(last_p["lat"], 6), round(last_p["lon"], 6), last_p["speed"], last_p["bearing"], last_p["ist"]])

    comp_ret = sum(1 for t in trips if t["completeReturn"])
    avg_cycle = round(sum(t["cycleMin"] for t in trips) / len(trips), 1) if trips else 0.0
    avg_l_wait = round(sum(t["loadWaitMin"] for t in trips) / len(trips), 1) if trips else 0.0
    avg_d_wait = round(sum(t["dumpWaitMin"] for t in trips) / len(trips), 1) if trips else 0.0
    ret_trips = [t for t in trips if t["completeReturn"]]
    avg_ret = round(sum(t["returnDrivingMin"] for t in ret_trips) / len(ret_trips), 1) if ret_trips else 0.0

    return {
        "asset": {
            "id": asset_id,
            "name": asset_name,
            "site": site_name,
            "siteId": asset_info.get("siteId"),
            "assetClass": asset_class,
            "iconCategory": _icon_category(asset_class, asset_name),
            "isTipper": is_tipper,
        },
        "shift": {
            "id": resolved_sid,
            "label": shift_label,
            "startIst": st_ist.strftime("%d %b %H:%M IST"),
            "endIst": en_ist.strftime("%d %b %H:%M IST"),
            "date": d1,
        },
        "config": {
            "minStopMin": min_stop_min,
            "slowSpeedKph": slow_speed_kph,
            "minTripDistM": min_trip_dist_m,
            "tripMode": trip_mode,
            "usedLoadZones": used_load_zones,
            "usedDumpZones": used_dump_zones,
        },
        "summary": {
            "rawPoints": len(pts),
            "totalDistKm": round(total_dist_m / 1000.0, 2),
            "slowDistKm": round(slow_dist_m / 1000.0, 2),
            "slowDistPct": round((slow_dist_m / max(total_dist_m, 1.0)) * 100.0, 1),
            "speedMixKm": {
                "slow": round(slow_dist_m / 1000.0, 2),
                "moderate": round(mod_dist_m / 1000.0, 2),
                "optimal": round(opt_dist_m / 1000.0, 2),
                "fast": round(fast_dist_m / 1000.0, 2),
            },
            "drivingMin": round(driving_s / 60.0, 1),
            "waitStopMin": round(idle_stop_s / 60.0, 1),
            "avgMovingKph": round(sum(mov_speeds) / len(mov_speeds), 1) if mov_speeds else 0.0,
            "maxSpeedKph": round(max_kph, 1),
            "estFuelL": round(est_fuel_l, 1),
            "stopCount": len(stops),
            "hotspotCount": len(stop_clusters),
            "refuelCount": len(refuel_points),
            "tripCount": len(trips),
            "completedReturnTrips": comp_ret,
            "avgCycleMin": avg_cycle,
            "avgLoadWaitMin": avg_l_wait,
            "avgDumpWaitMin": avg_d_wait,
            "avgReturnMin": avg_ret,
            "litersPerTrip": round(est_fuel_l / len(trips), 1) if trips and est_fuel_l > 0 else None,
        },
        "segments": segments,
        "playback": playback_pts,
        "stops": stops[:80],
        "stopClusters": stop_clusters[:20],
        "refuelPoints": refuel_points,
        "autoZones": auto_zones,
        "aiDiscovery": ai_discovery,
        "trips": trips,
    }


@app.get("/api/cortex/ai-trips/repo")
async def get_ai_trip_repo(auth: AuthContext = Depends(require_auth)):
    """Return the tenant-scoped persistent AI Trip Pattern Repository & accuracy metrics."""
    repo = _load_trip_repo(auth.tenant)
    return {
        "patterns": list(reversed(repo.get("patterns") or [])),
        "tripFeedback": list(reversed(repo.get("tripFeedback") or []))[:60],
        "stats": _repo_stats(repo),
    }


@app.post("/api/cortex/ai-trips/feedback/pattern")
async def save_ai_pattern_feedback(body: PatternFeedbackRequest, auth: AuthContext = Depends(require_auth)):
    """Teach the tenant's AI Trip Repository: confirm, swap Load<->Dump, or reject a discovered haul corridor."""
    action = body.action
    load_center = list(body.loadCenter)
    dump_center = list(body.dumpCenter)
    load_name = (body.loadName or "Verified Load Face").strip()
    dump_name = (body.dumpName or "Verified Dump Yard").strip()
    load_r = float(body.loadRadiusM)
    dump_r = float(body.dumpRadiusM)

    if action == "swap":
        load_center, dump_center = dump_center, load_center
        load_r, dump_r = dump_r, load_r
        if load_name.startswith("AI Load") or dump_name.startswith("AI Dump"):
            load_name, dump_name = dump_name.replace("Dump", "Load"), load_name.replace("Load", "Dump")
        status = "confirmed"
    elif action == "reject":
        status = "rejected"
    else:
        status = "confirmed"

    user_name = auth.tenant
    now_ist_s = datetime.now(IST_TZ).strftime("%d %b %H:%M IST")
    repo = _load_trip_repo(user_name)

    existing = next(
        (p for p in repo["patterns"] if _corridor_matches(p.get("loadCenter", []), p.get("dumpCenter", []), load_center, dump_center, 180.0)),
        None,
    )
    if existing:
        existing["loadName"] = load_name
        existing["dumpName"] = dump_name
        existing["loadCenter"] = [round(float(load_center[0]), 6), round(float(load_center[1]), 6)]
        existing["dumpCenter"] = [round(float(dump_center[0]), 6), round(float(dump_center[1]), 6)]
        existing["loadRadiusM"] = round(load_r, 1)
        existing["dumpRadiusM"] = round(dump_r, 1)
        existing["status"] = status
        if status == "confirmed":
            existing["confirmedCount"] = int(existing.get("confirmedCount") or 0) + 1
        else:
            existing["rejectedCount"] = int(existing.get("rejectedCount") or 0) + 1
        existing["updatedAtIst"] = now_ist_s
        saved = existing
    else:
        saved = {
            "id": f"pat_{uuid.uuid4().hex[:8]}",
            "siteId": body.siteId,
            "siteName": (body.siteName or "Site").strip(),
            "assetName": (body.assetName or "").strip(),
            "loadName": load_name,
            "dumpName": dump_name,
            "loadCenter": [round(float(load_center[0]), 6), round(float(load_center[1]), 6)],
            "loadRadiusM": round(load_r, 1),
            "dumpCenter": [round(float(dump_center[0]), 6), round(float(dump_center[1]), 6)],
            "dumpRadiusM": round(dump_r, 1),
            "corridorMeters": round(_haversine_m(float(load_center[0]), float(load_center[1]), float(dump_center[0]), float(dump_center[1]))),
            "sampleTrips": int(body.sampleTrips),
            "sampleCycleMin": float(body.sampleCycleMin),
            "status": status,
            "confirmedCount": 1 if status == "confirmed" else 0,
            "rejectedCount": 1 if status == "rejected" else 0,
            "createdBy": user_name,
            "createdAtIst": now_ist_s,
            "updatedAtIst": now_ist_s,
        }
        repo["patterns"].append(saved)

    _save_trip_repo(user_name, repo)

    if status == "confirmed" and body.alsoSaveGeofences:
        existing_gfs = _load_custom_geofences(user_name)
        for nm, ctr, rad, role, col in [
            (load_name, saved["loadCenter"], load_r, "LOAD_ZONE", "#5B5CF6"),
            (dump_name, saved["dumpCenter"], dump_r, "DUMP_ZONE", "#F59E0B"),
        ]:
            if not any(g.get("name") == nm for g in existing_gfs):
                GF_STORE.add_for(user_name, {
                    "id": f"custom_{uuid.uuid4().hex[:8]}",
                    "name": nm,
                    "siteId": body.siteId,
                    "type": role.replace("_", " "),
                    "zoneRole": role,
                    "shape": "circle",
                    "center": ctr,
                    "radiusM": round(rad, 1),
                    "coordinates": [ctr],
                    "areaHa": round((math.pi * rad * rad) / 10000.0, 2),
                    "color": col,
                    "source": "custom",
                    "createdAtIst": now_ist_s,
                })
        _CACHE.delete(f"map_fleet_live:{user_name}")

    return {"pattern": saved, "stats": _repo_stats(repo)}


@app.post("/api/cortex/ai-trips/feedback/trip")
async def save_ai_trip_verdict(body: TripFeedbackRequest, auth: AuthContext = Depends(require_auth)):
    """Record thumbs-up / thumbs-down feedback on an individual AI-detected trip."""
    asset_id = body.assetId
    trip_no = body.tripNo
    verdict = body.verdict
    date_s = body.date
    shift_s = body.shift
    pattern_id = body.patternId
    now_ist_s = datetime.now(IST_TZ).strftime("%d %b %H:%M IST")
    repo = _load_trip_repo(auth.tenant)

    prev = next(
        (f for f in repo["tripFeedback"] if f.get("assetId") == asset_id and f.get("date") == date_s and f.get("shift") == shift_s and f.get("tripNo") == trip_no),
        None,
    )
    if prev:
        prev["verdict"] = verdict
        prev["updatedAtIst"] = now_ist_s
        entry = prev
    else:
        entry = {
            "id": f"fb_{uuid.uuid4().hex[:8]}",
            "assetId": asset_id,
            "assetName": body.assetName.strip(),
            "date": date_s,
            "shift": shift_s,
            "tripNo": trip_no,
            "verdict": verdict,
            "patternId": pattern_id,
            "loadZone": body.loadZone,
            "dumpZone": body.dumpZone,
            "totalKm": body.totalKm,
            "cycleMin": body.cycleMin,
            "by": auth.tenant,
            "updatedAtIst": now_ist_s,
        }
        repo["tripFeedback"].append(entry)

    if pattern_id:
        for p in repo["patterns"]:
            if p.get("id") == pattern_id:
                if verdict == "up":
                    p["confirmedCount"] = int(p.get("confirmedCount") or 0) + 1
                else:
                    p["rejectedCount"] = int(p.get("rejectedCount") or 0) + 1
                p["updatedAtIst"] = now_ist_s
                break

    _save_trip_repo(auth.tenant, repo)
    return {"feedback": entry, "stats": _repo_stats(repo)}


@app.delete("/api/cortex/ai-trips/repo/{pattern_id}")
async def delete_ai_repo_pattern(pattern_id: str, auth: AuthContext = Depends(require_auth)):
    repo = _load_trip_repo(auth.tenant)
    before = len(repo["patterns"])
    repo["patterns"] = [p for p in repo["patterns"] if p.get("id") != pattern_id]
    if len(repo["patterns"]) == before:
        raise HTTPException(status_code=404, detail="Pattern not found")
    _save_trip_repo(auth.tenant, repo)
    return {"deleted": pattern_id, "stats": _repo_stats(repo)}


@app.get("/api/cortex/drain-list")
async def get_drain_list(
    startDate: date = Query(..., description="YYYY-MM-DD"),
    endDate: date = Query(..., description="YYYY-MM-DD"),
    refresh: bool = Query(default=False),
    auth: AuthContext = Depends(require_auth),
):
    """All fuel drain incidents in [startDate, endDate] enriched with shift, rate, repeat counts & case review."""
    start_s, end_s = validate_date_window(startDate, endDate)
    scope = auth.tenant
    authorization = auth.authorization
    cache_key = f"drain_list:{scope}:{start_s}:{end_s}"

    async def _compute():
        assets, evs_res = await asyncio.gather(
            _get_omnicomm_assets(authorization, force_refresh=refresh),
            client.request(
                "GET",
                "/omnicomm/fuel-events",
                params={"startDate": start_s, "endDate": end_s},
                incoming_auth=authorization,
            ),
            return_exceptions=True,
        )
        if isinstance(assets, HTTPException):
            raise assets
        if isinstance(evs_res, HTTPException):
            raise evs_res
        asset_list = assets if isinstance(assets, list) else []
        ev_list = list(evs_res) if isinstance(evs_res, list) else []

        # Supplement with persisted + live raw LLS drain detection (up to 14d for small fleets, 3d + DB persistence for large fleets)
        asset_by_key = {(a.get("name") or "").strip().upper(): a for a in asset_list if a.get("name")}
        aids_scan = [a["id"] for a in asset_list if a.get("id")]
        live_cd_dl = await _supplement_and_persist_live_drains(
            scope=scope,
            authorization=authorization,
            asset_ids=aids_scan,
            asset_meta_by_name=asset_by_key,
            fuel_events=ev_list,
            start_s=start_s,
            end_s=end_s,
        )

        # Unified 4-Layer Drain Guardrail (Layers 1 + 2 + 3 + 4A + 4B) — nullifies false quarry-tilt & rebound alerts
        ev_list, guard_suppressed = await _apply_drain_guard_to_events(
            scope=scope,
            authorization=authorization,
            fuel_events=ev_list,
            asset_meta_by_name=asset_by_key,
            live_cd=live_cd_dl,
        )

        raw_drains = []
        counts_by_veh: dict[str, int] = {}
        for ev in ev_list:
            if not isinstance(ev, dict):
                continue
            if not str(ev.get("event") or "").strip().lower().startswith("drain"):
                continue
            st_s = _norm_wall_ts(str(ev.get("startTime") or ev.get("endTime") or ""))
            en_s = _norm_wall_ts(str(ev.get("endTime") or st_s))
            if not st_s or not (start_s <= st_s[:10] <= end_s):
                continue
            vol = round(abs(float(ev.get("volume") or 0.0)), 1)
            if vol <= 0:
                continue
            veh = (ev.get("vehicle") or "").strip()
            vk = veh.upper()
            counts_by_veh[vk] = counts_by_veh.get(vk, 0) + 1
            raw_drains.append((veh, vk, st_s, en_s, vol, (ev.get("address") or "").strip(), ev))

        incidents = []
        for veh, vk, st_s, en_s, vol, addr, ev_meta in raw_drains:
            am = asset_by_key.get(vk, {})
            aid = am.get("id")
            cm = CUTOFF_MAP.get(vk, {}) if auth.is_wcl else {}
            dur_s = 120.0
            try:
                dt0 = datetime.strptime(st_s[:19], "%Y-%m-%d %H:%M:%S")
                dt1 = datetime.strptime(en_s[:19], "%Y-%m-%d %H:%M:%S")
                dur_s = max(1.0, (dt1 - dt0).total_seconds())
            except Exception:
                pass
            sid, s_lbl = shift_from_clock(st_s)
            ckey = make_drain_case_key(aid, veh, st_s, vol)
            incidents.append({
                "caseKey": ckey,
                "caseId": make_case_display_id(aid, st_s),
                "assetId": aid,
                "vehicle": am.get("name") or veh,
                "site": (am.get("siteName") or "Unassigned").strip(),
                "assetClass": (am.get("assetClassName") or "Equipment").strip(),
                "imei": cm.get("IMEI", "") or (am.get("imeiNumber") or ""),
                "startTime": st_s,
                "endTime": en_s,
                "date": st_s[:10],
                "timeClock": st_s[11:19] if len(st_s) >= 19 else st_s[11:16],
                "endClock": en_s[11:19] if len(en_s) >= 19 else en_s[11:16],
                "shift": sid,
                "shiftLabel": s_lbl,
                "durationSec": round(dur_s, 1),
                "volumeL": vol,
                "drainRateLhr": round(vol / (dur_s / 3600.0), 1),
                "address": addr,
                "repeatCount": counts_by_veh.get(vk, 1),
                "guardState": ev_meta.get("guardState") or "CONFIRMED_FINAL",
                "guardScore": ev_meta.get("guardScore"),
                "guardExplanation": ev_meta.get("guardExplanation") or "",
            })

        incidents.sort(key=lambda x: x["startTime"], reverse=True)
        return {
            "dateRange": {"start": start_s, "end": end_s},
            "incidents": incidents,
            "guardSuppressed": guard_suppressed,
        }

    try:
        base, from_cache = await _CACHE.coalesce(cache_key, _compute, ttl=60.0, refresh=refresh)
        reviews = DRAIN_CASE_STORE.list_for(scope)
        enriched = []
        for inc in base["incidents"]:
            rev = reviews.get(inc["caseKey"])
            enriched.append({
                **inc,
                "caseStatus": rev["status"] if rev else "PENDING",
                "caseReview": rev,
            })
        repeat_assets = len({x["vehicle"].upper() for x in enriched if x["repeatCount"] >= 2})
        guard_sup = base.get("guardSuppressed") or []
        return {
            "dateRange": base["dateRange"],
            "summary": {
                "totalDrains": len(enriched),
                "totalVolumeL": round(sum(x["volumeL"] for x in enriched), 1),
                "repeatAssetsCount": repeat_assets,
                "nightShiftCount": sum(1 for x in enriched if x["shift"] == "S3"),
                "unreviewedCount": sum(1 for x in enriched if x["caseStatus"] == "PENDING"),
                "confirmedTheftCount": sum(1 for x in enriched if x["caseStatus"] == "CONFIRMED_THEFT"),
                "guardSuppressedCount": len(guard_sup),
            },
            "incidents": enriched,
            "guardSuppressed": guard_sup[:30],
            "fromCache": from_cache,
        }
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"drain-list error: {exc}") from exc


@app.get("/api/cortex/drain-forensics")
async def get_drain_forensics(
    assetId: int = Query(..., gt=0),
    startTime: str = Query(..., description="YYYY-MM-DD HH:MM:SS (IST)"),
    endTime: str = Query(..., description="YYYY-MM-DD HH:MM:SS (IST)"),
    volume: float = Query(..., gt=0),
    address: str = Query(default=""),
    vehicle: str = Query(default=""),
    windowMin: int = Query(default=30, ge=10, le=60),
    auth: AuthContext = Depends(require_auth),
):
    """Complete single-incident forensic dossier: ±30m un-downsampled packets, GPS pin & trail, geofence, 30d repeat history, and AI Pilferage vs. Slosh verdict."""
    scope = auth.tenant
    authorization = auth.authorization
    try:
        dt_st = datetime.strptime(startTime.strip()[:19], "%Y-%m-%d %H:%M:%S")
        dt_en = datetime.strptime(endTime.strip()[:19], "%Y-%m-%d %H:%M:%S")
        if dt_en < dt_st:
            dt_en = dt_st + timedelta(minutes=2)
    except Exception as exc:
        raise HTTPException(status_code=422, detail="startTime and endTime must be YYYY-MM-DD HH:MM:SS") from exc

    st_norm = dt_st.strftime("%Y-%m-%d %H:%M:%S")
    en_norm = dt_en.strftime("%Y-%m-%d %H:%M:%S")
    cache_key = f"drain_for:{scope}:{assetId}:{st_norm}:{en_norm}:{volume:.1f}:{windowMin}"

    async def _compute():
        pad_m = windowMin + 15
        # Pad start by -5h30m and end by +5h30m so Cognecto /omnicomm/chartData returns the full
        # ±windowMin slice regardless of whether the tenant's timestamps are UTC or IST wall-clock.
        q_st = (dt_st - timedelta(minutes=pad_m) - timedelta(hours=5, minutes=30)).strftime("%Y-%m-%d %H:%M:%S")
        q_en = (dt_en + timedelta(minutes=pad_m) + timedelta(hours=5, minutes=30)).strftime("%Y-%m-%d %H:%M:%S")

        # GPS playback dates (include adjacent day if incident is near midnight)
        gps_dates = {dt_st.date().isoformat(), dt_en.date().isoformat()}
        if dt_st.hour == 0 and dt_st.minute < 50:
            gps_dates.add((dt_st.date() - timedelta(days=1)).isoformat())
        if dt_en.hour == 23 and dt_en.minute > 10:
            gps_dates.add((dt_en.date() + timedelta(days=1)).isoformat())

        now_ist_date = datetime.now(IST_TZ).date()
        rep_start = (dt_st.date() - timedelta(days=29)).isoformat()
        rep_end = min(now_ist_date, dt_st.date() + timedelta(days=7)).isoformat()

        assets_all, sites = await _get_all_assets_and_sites(authorization)
        asset_info = next((a for a in assets_all if a.get("id") == assetId), {})
        asset_name = (asset_info.get("name") or vehicle or f"Asset {assetId}").strip()
        site_name = (asset_info.get("siteName") or "Site").strip()
        asset_class = (asset_info.get("assetClassName") or "Equipment").strip()
        cm = CUTOFF_MAP.get(asset_name.upper(), {}) if auth.is_wcl else {}
        imei = cm.get("IMEI", "") or (asset_info.get("imeiNumber") or "")
        sids_csv = ",".join(str(s["id"]) for s in sites if isinstance(s, dict) and s.get("id"))

        pb_tasks = [_get_raw_playback(assetId, d, authorization) for d in sorted(gps_dates)]
        chart_res, pb_res, beta_gfs, rep_evs = await asyncio.gather(
            client.request(
                "POST",
                "/omnicomm/chartData",
                json_body={
                    "parameter": "Fuel Tank (in ltr)",
                    "status": "Normal",
                    "startDateTime": q_st,
                    "endDateTime": q_en,
                    "assetIds": [assetId],
                },
                incoming_auth=authorization,
            ),
            asyncio.gather(*pb_tasks, return_exceptions=True),
            _get_beta_geofences(sids_csv, authorization),
            client.request(
                "GET",
                "/omnicomm/fuel-events",
                params={"startDate": rep_start, "endDate": rep_end},
                incoming_auth=authorization,
            ),
            return_exceptions=True,
        )
        for r_obj in (chart_res, beta_gfs, rep_evs):
            if isinstance(r_obj, HTTPException) and r_obj.status_code == 401:
                raise r_obj

        all_gfs = (beta_gfs if isinstance(beta_gfs, list) else []) + _load_custom_geofences(scope)

        # IST wall-clock stored as UTC epoch ms (matches chartData basis)
        st_ms = int(dt_st.replace(tzinfo=timezone.utc).timestamp() * 1000)
        en_ms = int(dt_en.replace(tzinfo=timezone.utc).timestamp() * 1000)
        win_lo = st_ms - windowMin * 60_000
        win_hi = en_ms + windowMin * 60_000

        entry = None
        if isinstance(chart_res, dict) and chart_res:
            entry = chart_res if "canData" in chart_res else next(iter(chart_res.values()))
        raw_can_in = (entry.get("canData") or []) if isinstance(entry, dict) else []
        raw_ign_in = (entry.get("ignitionData") or []) if isinstance(entry, dict) else []

        raw_can = sorted(
            [(int(float(p[0])), float(p[1])) for p in raw_can_in if isinstance(p, (list, tuple)) and len(p) >= 2 and win_lo <= float(p[0]) <= win_hi],
            key=lambda x: x[0],
        )
        raw_ign = sorted(
            [(int(float(p[0])), int(float(p[1]) > 0)) for p in raw_ign_in if isinstance(p, (list, tuple)) and len(p) >= 2 and (win_lo - 12 * 3600_000) <= float(p[0]) <= win_hi],
            key=lambda x: x[0],
        )
        ign_ts = [p[0] for p in raw_ign]

        # Normalize GPS packets onto the same IST-wall-clock-as-UTC-ms timeline
        gps_raw = []
        if isinstance(pb_res, list):
            for part in pb_res:
                if isinstance(part, list):
                    gps_raw.extend(part)

        # Match GPS playback timestamps onto the same timeline as chartData (try direct UTC first,
        # which matches Cognecto Beta canData + Z-suffixed playback-route; fall back to +5h30m IST
        # wall-clock basis if the tenant/test emits IST-shifted canData epochs).
        def _extract_gps_pts(offset_sec: float) -> list[dict]:
            pts_out = []
            seen_local = set()
            for g in gps_raw:
                if not isinstance(g, dict):
                    continue
                dt_u = _parse_iso_utc(g.get("timestamp") or "")
                if dt_u is None:
                    continue
                g_ms = int((dt_u.timestamp() + offset_sec) * 1000.0)
                if g_ms < (win_lo - 10 * 60_000) or g_ms > (win_hi + 10 * 60_000) or g_ms in seen_local:
                    continue
                seen_local.add(g_ms)
                try:
                    lat_f = round(float(g["latitude"]), 6) if g.get("latitude") is not None else None
                    lon_f = round(float(g["longitude"]), 6) if g.get("longitude") is not None else None
                except Exception:
                    lat_f, lon_f = None, None
                if lat_f is None or lon_f is None or (abs(lat_f) < 0.1 and abs(lon_f) < 0.1):
                    continue
                try:
                    alt_f = round(float(g["altitude"]), 1) if g.get("altitude") is not None else None
                except Exception:
                    alt_f = None
                try:
                    spd_raw = float(g["latestSpeed"]) if g.get("latestSpeed") is not None else None
                except Exception:
                    spd_raw = None
                pts_out.append({
                    "ms": g_ms,
                    "lat": lat_f,
                    "lon": lon_f,
                    "alt": alt_f,
                    "status": (g.get("vehicleStatus") or "").strip().upper() or None,
                    "speed": spd_raw,
                })
            return pts_out

        gps_pts = _extract_gps_pts(0.0) or _extract_gps_pts(19800.0)
        gps_pts.sort(key=lambda x: x["ms"])
        for i in range(len(gps_pts)):
            if gps_pts[i]["speed"] is not None:
                gps_pts[i]["speed"] = round(gps_pts[i]["speed"], 1)
                continue
            if i == 0:
                gps_pts[i]["speed"] = 0.0
                continue
            prev, cur = gps_pts[i - 1], gps_pts[i]
            dt_s = (cur["ms"] - prev["ms"]) / 1000.0
            if 2.0 <= dt_s <= 600.0:
                kph = (_haversine_m(prev["lat"], prev["lon"], cur["lat"], cur["lon"]) / dt_s) * 3.6
                gps_pts[i]["speed"] = round(kph if kph <= 110.0 else 0.0, 1)
            else:
                gps_pts[i]["speed"] = 0.0
        gps_ts = [g["ms"] for g in gps_pts]

        def _match_ign(ts_ms: int):
            if not ign_ts:
                return None
            idx = bisect_left(ign_ts, ts_ms)
            if idx < len(ign_ts) and ign_ts[idx] == ts_ms:
                return raw_ign[idx][1]
            return raw_ign[idx - 1][1] if idx > 0 else None

        def _match_gps(ts_ms: int, max_ms: int = 180_000):
            if not gps_ts:
                return None, None
            idx = bisect_left(gps_ts, ts_ms)
            best, best_diff = None, max_ms + 1
            for cand in (idx - 1, idx):
                if 0 <= cand < len(gps_ts):
                    diff = abs(gps_ts[cand] - ts_ms)
                    if diff < best_diff:
                        best_diff, best = diff, gps_pts[cand]
            return (best, round(best_diff / 1000.0, 1)) if best else (None, None)

        packets = []
        prev_ms, prev_fuel = None, None
        for seq_i, (ts_ms, fuel_val) in enumerate(raw_can, 1):
            fuel_r = round(fuel_val, 2)
            delta_l = round(fuel_r - prev_fuel, 2) if prev_fuel is not None else 0.0
            dt_sec = round((ts_ms - prev_ms) / 1000.0, 1) if prev_ms is not None else 0.0
            rate_lhr = None
            if dt_sec >= 15.0 and delta_l < -0.1:
                r_calc = (-delta_l / (dt_sec / 3600.0))
                if r_calc <= 1200.0:
                    rate_lhr = round(r_calc, 1)
            if ts_ms < st_ms - 30_000:
                phase = "pre"
            elif ts_ms <= en_ms + 30_000:
                phase = "drain"
            else:
                phase = "post"
            g_pkt, g_lag = _match_gps(ts_ms)
            ts_str = datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
            packets.append({
                "seq": seq_i,
                "tsMs": ts_ms,
                "ts": ts_str,
                "clock": ts_str[11:19],
                "phase": phase,
                "fuelL": fuel_r,
                "deltaL": delta_l,
                "dtSec": dt_sec,
                "rateLhr": rate_lhr,
                "ign": _match_ign(ts_ms),
                "status": g_pkt["status"] if g_pkt else None,
                "speedKph": g_pkt["speed"] if g_pkt else None,
                "lat": g_pkt["lat"] if g_pkt else None,
                "lon": g_pkt["lon"] if g_pkt else None,
                "alt": g_pkt["alt"] if g_pkt else None,
                "gpsLagSec": g_lag,
            })
            prev_ms, prev_fuel = ts_ms, fuel_r

        # Snap exact drain GPS location & ±15 min trail
        pin_g, pin_lag = _match_gps(st_ms, max_ms=900_000)
        inside_gf = None
        gf_name = None
        nearby_gfs = []
        if pin_g:
            for g in all_gfs:
                if _point_in_geofence(pin_g["lat"], pin_g["lon"], g):
                    inside_gf = True
                    gf_name = g["name"]
                    nearby_gfs.append(g)
                elif g.get("center") and len(g["center"]) == 2:
                    if _haversine_m(pin_g["lat"], pin_g["lon"], g["center"][0], g["center"][1]) <= 2500:
                        nearby_gfs.append(g)
            if inside_gf is None and all_gfs:
                inside_gf = False

        trail_coords = [
            [g["lat"], g["lon"]]
            for g in gps_pts
            if (st_ms - 15 * 60_000) <= g["ms"] <= (en_ms + 15 * 60_000)
        ]
        if len(trail_coords) > 120:
            step = max(1, len(trail_coords) // 120)
            trail_coords = trail_coords[::step]

        tank_est_for = max(
            float(asset_info.get("assetCapacity") or 0.0),
            max((p["fuelL"] for p in packets if p.get("fuelL") is not None), default=0.0),
        )
        cls_profile = resolve_asset_class_profile(asset_class, asset_name, tank_est_for)
        sid, s_lbl = shift_from_clock(st_norm)
        forensics = evaluate_drain_forensics(
            packets=packets,
            start_ms=st_ms,
            end_ms=en_ms,
            reported_volume_l=volume,
            shift_id=sid,
            inside_geofence=inside_gf,
            geofence_name=gf_name,
            class_profile=cls_profile,
        )

        # Stationary Dwell Proof at Drain Location (class-specific dwell radius & stationary speed ceiling)
        dwell_info = None
        if pin_g and gps_pts:
            DWELL_RADIUS_M = float(cls_profile.get("dwellRadiusM") or 40.0)
            STAT_SPD_LIMIT = float(cls_profile.get("stationarySpeedKph") or 2.0)
            ACTIVE_MOVE_M = float(cls_profile.get("activeMoveDistM") or 60.0)
            MAX_CLASS_BURN = float(cls_profile.get("maxPhysicalBurnLhr") or 45.0)
            CLS_LABEL = str(cls_profile.get("classLabel") or asset_class or "Equipment")
            p_lat, p_lon = pin_g["lat"], pin_g["lon"]
            pin_idx = min(len(gps_pts) - 1, max(0, bisect_left(gps_ts, st_ms)))
            if pin_idx > 0 and abs(gps_ts[pin_idx - 1] - st_ms) < abs(gps_ts[pin_idx] - st_ms):
                pin_idx -= 1

            lo_i = pin_idx
            while lo_i > 0:
                cand = gps_pts[lo_i - 1]
                if _haversine_m(p_lat, p_lon, cand["lat"], cand["lon"]) <= DWELL_RADIUS_M:
                    lo_i -= 1
                else:
                    break

            hi_i = pin_idx
            while hi_i < len(gps_pts) - 1:
                cand = gps_pts[hi_i + 1]
                if _haversine_m(p_lat, p_lon, cand["lat"], cand["lon"]) <= DWELL_RADIUS_M:
                    hi_i += 1
                else:
                    break

            dwell_start_ms = min(st_ms, gps_pts[lo_i]["ms"])
            dwell_end_ms = max(en_ms, gps_pts[hi_i]["ms"])
            before_min = round(max(0.0, (st_ms - dwell_start_ms) / 60_000.0), 1)
            during_min = round(max(0.0, (en_ms - st_ms) / 60_000.0), 1)
            after_min = round(max(0.0, (dwell_end_ms - en_ms) / 60_000.0), 1)
            total_min = round(max(0.0, (dwell_end_ms - dwell_start_ms) / 60_000.0), 1)

            during_gps = [
                g for g in gps_pts
                if (st_ms - 60_000) <= g["ms"] <= (en_ms + 60_000)
            ]
            max_disp_m = round(
                max((_haversine_m(p_lat, p_lon, g["lat"], g["lon"]) for g in during_gps), default=0.0),
                1,
            )
            avg_spd = forensics.get("avgSpeedKph")
            ign_st = forensics.get("ignStateDuring") or "UNKNOWN"
            veh_st = forensics.get("statusDuring") or "UNKNOWN"
            is_stationary = (avg_spd is None or avg_spd <= STAT_SPD_LIMIT) and max_disp_m <= DWELL_RADIUS_M
            engine_off_like = (ign_st == "OFF") or (ign_st == "UNKNOWN" and veh_st == "N")

            d_start_str = datetime.fromtimestamp(dwell_start_ms / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
            d_end_str = datetime.fromtimestamp(dwell_end_ms / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
            loc_label = gf_name or address or site_name or "this location"

            if is_stationary and engine_off_like:
                narrative = (
                    f"{CLS_LABEL} remained stationary within {max_disp_m:.0f} m (class dwell radius ±{DWELL_RADIUS_M:.0f} m) at {loc_label} for {total_min:.1f} min "
                    f"({before_min:.1f} min before drain, {during_min:.1f} min during, {after_min:.1f} min after) "
                    f"with zero movement ({avg_spd if avg_spd is not None else 0.0:.1f} km/h ≤ {STAT_SPD_LIMIT:.1f} km/h) and engine OFF / parked "
                    f"(IGN {ign_st}, Status {veh_st}) while -{abs(volume):.1f} L dropped at {forensics['drainRateLhr']:.0f} L/hr."
                )
            elif is_stationary:
                narrative = (
                    f"{CLS_LABEL} stayed stationary within {max_disp_m:.0f} m (class dwell radius ±{DWELL_RADIUS_M:.0f} m vs typical work move {ACTIVE_MOVE_M:.0f} m) at {loc_label} for {total_min:.1f} min "
                    f"({before_min:.1f} min before drain, {during_min:.1f} min during, {after_min:.1f} min after) "
                    f"with no travel ({avg_spd if avg_spd is not None else 0.0:.1f} km/h; IGN {ign_st}, Status {veh_st}) "
                    f"while -{abs(volume):.1f} L dropped at {forensics['drainRateLhr']:.0f} L/hr ({CLS_LABEL} max physical burn is ~{MAX_CLASS_BURN:.0f} L/hr)."
                )
            else:
                narrative = (
                    f"{CLS_LABEL} was near {loc_label} for {total_min:.1f} min (max displacement {max_disp_m:.0f} m vs ±{DWELL_RADIUS_M:.0f} m class radius, "
                    f"avg speed {avg_spd if avg_spd is not None else 0.0:.1f} km/h; IGN {ign_st}, Status {veh_st}) "
                    f"during the -{abs(volume):.1f} L drop."
                )

            dwell_info = {
                "radiusM": DWELL_RADIUS_M,
                "activeMoveDistM": ACTIVE_MOVE_M,
                "stationarySpeedLimitKph": STAT_SPD_LIMIT,
                "startTs": d_start_str,
                "endTs": d_end_str,
                "beforeMin": before_min,
                "duringMin": during_min,
                "afterMin": after_min,
                "totalMin": total_min,
                "maxDispDuringM": max_disp_m,
                "isStationary": is_stationary,
                "engineOffLike": engine_off_like,
                "narrative": narrative,
            }

        # Ignition transitions inside window for chart vertical markers
        ign_markers = extract_ign_transitions([[p[0], p[1]] for p in raw_ign if win_lo <= p[0] <= win_hi])

        # Repeat-offender 30-day history on this exact asset (filtered through 4-layer Drain Guard so
        # nullified quarry-tilt/spike alerts never leak back into Repeat History!)
        repeat_history = []
        if isinstance(rep_evs, list):
            asset_rep_drains = [
                ev for ev in rep_evs
                if isinstance(ev, dict)
                and str(ev.get("event") or "").strip().lower().startswith("drain")
                and (ev.get("vehicle") or "").strip().upper() == asset_name.upper()
            ]
            if asset_rep_drains:
                asset_rep_drains, _ = await _apply_drain_guard_to_events(
                    scope=scope,
                    authorization=authorization,
                    fuel_events=asset_rep_drains,
                    asset_meta_by_name={
                        asset_name.upper(): {
                            "id": assetId,
                            "name": asset_name,
                            "assetClass": asset_class,
                        }
                    },
                    live_cd={
                        asset_name: {
                            "assetId": assetId,
                            "assetName": asset_name,
                            "canData": raw_can_in,
                        }
                    },
                )
            for ev in asset_rep_drains:
                r_st = _norm_wall_ts(str(ev.get("startTime") or ev.get("endTime") or ""))
                r_en = _norm_wall_ts(str(ev.get("endTime") or r_st))
                r_vol = round(abs(float(ev.get("volume") or 0.0)), 1)
                if r_vol <= 0 or not r_st:
                    continue
                r_sid, _ = shift_from_clock(r_st)
                repeat_history.append({
                    "caseKey": make_drain_case_key(assetId, asset_name, r_st, r_vol),
                    "startTime": r_st,
                    "endTime": r_en,
                    "date": r_st[:10],
                    "clock": r_st[11:16],
                    "shift": r_sid,
                    "volumeL": r_vol,
                    "address": (ev.get("address") or "").strip(),
                    "isCurrent": r_st[:19] == st_norm,
                })
            repeat_history.sort(key=lambda x: x["startTime"], reverse=True)

        ckey = make_drain_case_key(assetId, asset_name, st_norm, volume)
        return {
            "incident": {
                "caseKey": ckey,
                "caseId": make_case_display_id(assetId, st_norm),
                "assetId": assetId,
                "vehicle": asset_name,
                "site": site_name,
                "assetClass": asset_class,
                "imei": imei,
                "startTime": st_norm,
                "endTime": en_norm,
                "startMs": st_ms,
                "endMs": en_ms,
                "date": st_norm[:10],
                "shift": sid,
                "shiftLabel": s_lbl,
                "volumeL": round(abs(volume), 1),
                "address": address,
            },
            "forensics": forensics,
            "classProfile": cls_profile,
            "geo": {
                "hasGps": bool(pin_g),
                "lat": pin_g["lat"] if pin_g else None,
                "lon": pin_g["lon"] if pin_g else None,
                "alt": pin_g["alt"] if pin_g else None,
                "gpsLagSec": pin_lag,
                "insideGeofence": inside_gf,
                "geofenceName": gf_name,
                "trailCoords": trail_coords,
                "nearbyGeofences": nearby_gfs[:12],
                "dwell": dwell_info,
            },
            "repeatHistory": {
                "count30d": len(repeat_history),
                "totalVolume30dL": round(sum(x["volumeL"] for x in repeat_history), 1),
                "events": repeat_history,
            },
            "ignTransitions": ign_markers,
            "packets": packets,
        }

    try:
        data, from_cache = await _CACHE.coalesce(cache_key, _compute, ttl=300.0)
        ckey = data["incident"]["caseKey"]
        review = DRAIN_CASE_STORE.get_for(scope, ckey)
        return {
            **data,
            "caseStatus": review["status"] if review else "PENDING",
            "caseReview": review,
            "fromCache": from_cache,
        }
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"drain-forensics error: {exc}") from exc


@app.get("/api/cortex/drain-cases")
async def list_drain_cases(auth: AuthContext = Depends(require_auth)):
    return {"cases": DRAIN_CASE_STORE.list_for(auth.tenant)}


@app.post("/api/cortex/drain-cases")
async def save_drain_case_review(body: DrainCaseReviewRequest, auth: AuthContext = Depends(require_auth)):
    """Save supervisor investigation verdict & notes for a specific drain incident (strictly tenant-scoped)."""
    saved = DRAIN_CASE_STORE.upsert_for(
        auth.tenant,
        body.caseKey,
        {
            "assetId": body.assetId,
            "assetName": body.assetName.strip(),
            "startTime": body.startTime.strip(),
            "volumeL": body.volumeL,
            "status": body.status,
            "notes": body.notes.strip(),
            "reviewedBy": auth.full_name or auth.phone or auth.tenant,
            "reviewedAtIst": datetime.now(IST_TZ).strftime("%d %b %Y · %H:%M IST"),
        },
    )
    if body.status == "FALSE_ALARM_SLOSH":
        try:
            IAM_DB.delete_live_drains_matching(auth.tenant, body.assetName.strip(), body.startTime.strip()[:16])
        except Exception:
            pass
    if body.status in ("CONFIRMED_THEFT", "FALSE_ALARM_SLOSH"):
        try:
            _get_drain_guard_engine(auth.tenant).record_feedback(
                str(body.assetId or body.assetName.strip()),
                confirmed_theft=(body.status == "CONFIRMED_THEFT"),
            )
        except Exception:
            pass
    return {"review": saved}


@app.get("/health")
async def health():
    return {
        "status": "ok",
        "product": "Cortex-F | Fuel & Fleet Intelligence",
        "upstream": client.base_url,
        "cache": _CACHE.stats(),
        "iamStorage": IAM_DB.storage_info(),
    }


@app.get("/admin")
async def admin_page():
    return FileResponse(DASH_DIR / "admin.html")


@app.get("/favicon.svg")
@app.get("/favicon.ico")
async def favicon():
    return FileResponse(DASH_DIR / "favicon.svg", media_type="image/svg+xml")


@app.get("/map_module.js")
async def map_module_js():
    return FileResponse(DASH_DIR / "map_module.js", media_type="application/javascript")


@app.get("/drain_forensics.js")
async def drain_forensics_js():
    return FileResponse(DASH_DIR / "drain_forensics.js", media_type="application/javascript")


@app.get("/login")
async def login_page():
    return FileResponse(DASH_DIR / "login.html")


@app.get("/tv")
async def tv_monitor_page():
    return FileResponse(DASH_DIR / "tv.html")


@app.get("/")
async def index():
    return FileResponse(DASH_DIR / "index.html")
