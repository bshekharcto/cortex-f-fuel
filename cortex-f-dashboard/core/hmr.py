"""Live-Fuel Machine HMR (Hour Meter Reading) computation and baseline roll-forward."""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any


def compute_live_fuel_hmr(
    all_can_pts: list[tuple[int, float]],
    *,
    ign_pts: list[tuple[int, int]] | None = None,
    max_physical_burn_lhr: float = 45.0,
    min_active_burn_lhr: float = 3.0,
    engine_on_sec: float = 0.0,
    total_consumed_l: float = 0.0,
    probe_ceiling: dict[str, Any] | None = None,
    win_start_date: str = "",
    win_end_date: str = "",
) -> dict[str, Any]:
    """
    Derive true Machine Running Hours directly from live LLS fuel consumption intervals
    (5-minute smoothed buckets), excluding refuel rises and sudden drain spikes.

    `all_can_pts` are chronologically sorted `(ist_wall_clock_utc_ms, fuel_l)` tuples with `fuel_l > 0`.
    """
    ign_hrs = round(max(0.0, float(engine_on_sec or 0.0)) / 3600.0, 2)
    consumed_pos = max(0.0, float(total_consumed_l or 0.0))

    if not all_can_pts:
        return {
            "dailyFuelHmr": {},
            "periodFuelHmrHrs": 0.0,
            "fuelActiveBucketBurnL": 0.0,
            "ignitionHrs": ign_hrs,
            "hmrVarianceHrs": round(ign_hrs, 2),
            "fuelBurnRateLhr": 0.0,
            "alignmentStatus": "NO_LLS_DATA",
            "alignmentLabel": "No LLS Data",
            "source": "live_fuel_curve",
        }

    # Group into 5-minute buckets (300,000 ms) using average fuel per bucket to suppress 30s slosh jitter
    buckets: dict[int, list[float]] = {}
    for ts_ms, val in all_can_pts:
        if val <= 0:
            continue
        b_key = (ts_ms // 300_000) * 300_000
        buckets.setdefault(b_key, []).append(val)

    b_keys = sorted(buckets.keys())
    daily_minutes: dict[str, float] = {}
    active_flags: list[tuple[int, bool, float, str]] = []
    max_burn_cap = max(25.0, float(max_physical_burn_lhr or 45.0) * 1.25)
    min_burn_floor = max(1.0, float(min_active_burn_lhr or 3.0))

    # Build quick ignition state lookup (nearest prior state)
    ign_sorted = sorted(ign_pts or [], key=lambda x: x[0])

    def _ign_at(ts_ms: int) -> int | None:
        if not ign_sorted:
            return None
        lo, hi = 0, len(ign_sorted) - 1
        res = None
        while lo <= hi:
            mid = (lo + hi) // 2
            if ign_sorted[mid][0] <= ts_ms:
                res = ign_sorted[mid][1]
                lo = mid + 1
            else:
                hi = mid - 1
        return res

    period_bucket_burn = 0.0
    for i in range(1, len(b_keys)):
        t0, t1 = b_keys[i - 1], b_keys[i]
        dt_ms = t1 - t0
        # Ignore telemetry gaps > 15 min so offline gaps never fabricate engine hours
        if dt_ms <= 0 or dt_ms > 900_000:
            active_flags.append((t1, False, 0.0, datetime.fromtimestamp(t1 / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d")))
            continue
        dt_hr = dt_ms / 3_600_000.0
        v0 = sum(buckets[t0]) / len(buckets[t0])
        v1 = sum(buckets[t1]) / len(buckets[t1])
        drop = v0 - v1
        d_str = datetime.fromtimestamp(t1 / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d")

        # Exclude refuels/rebounds (drop <= 0) and drain spikes (> class physical burn ceiling)
        if drop <= 0.0 or drop > (max_burn_cap * dt_hr):
            active_flags.append((t1, False, 0.0, d_str))
            continue

        rate_lhr = drop / dt_hr
        is_act = rate_lhr >= min_burn_floor and drop >= 0.2
        active_flags.append((t1, is_act, drop if is_act else 0.0, d_str))
        if is_act:
            dt_min = min(15.0, dt_ms / 60_000.0)
            daily_minutes[d_str] = daily_minutes.get(d_str, 0.0) + dt_min
            if (not win_start_date or d_str >= win_start_date) and (not win_end_date or d_str <= win_end_date):
                period_bucket_burn += drop

    # Brief pause continuity: a single 5-min flat bucket sandwiched between two active working buckets
    # while ignition is ON (or unknown) counts as working cycle continuity (operator swinging/waiting for truck)
    for idx in range(1, len(active_flags) - 1):
        ts_c, is_act_c, _, d_c = active_flags[idx]
        if is_act_c:
            continue
        ts_p, act_p, _, _ = active_flags[idx - 1]
        ts_n, act_n, _, _ = active_flags[idx + 1]
        if act_p and act_n and (ts_c - ts_p) <= 360_000 and (ts_n - ts_c) <= 360_000:
            ig = _ign_at(ts_c)
            if ig is None or ig == 1:
                daily_minutes[d_c] = daily_minutes.get(d_c, 0.0) + 5.0

    daily_hmr = {d: round(mins / 60.0, 2) for d, mins in sorted(daily_minutes.items())}
    period_hrs = round(
        sum(
            hrs
            for d, hrs in daily_hmr.items()
            if (not win_start_date or d >= win_start_date) and (not win_end_date or d <= win_end_date)
        ),
        2,
    )

    fuel_burn_rate = round(consumed_pos / period_hrs, 2) if (period_hrs >= 0.25 and consumed_pos > 0) else 0.0
    variance = round(ign_hrs - period_hrs, 2)

    is_capped = bool(probe_ceiling and probe_ceiling.get("isPinnedNow"))
    if is_capped and period_hrs < 0.5 and consumed_pos <= 1.0:
        align_status = "CEILING_CAPPED"
        align_label = "Ceiling Cap Active"
    elif ign_hrs > max(period_hrs * 1.35 + 1.0, 1.5) and (period_hrs > 0 or consumed_pos > 0):
        align_status = "IGN_OVERCOUNT"
        align_label = "Ign Over-Count"
    elif period_hrs > max(ign_hrs * 1.35 + 1.0, 1.5):
        align_status = "IGN_UNDERCOUNT"
        align_label = "Ign Under-Count"
    elif period_hrs == 0.0 and ign_hrs >= 2.0:
        align_status = "IGN_OVERCOUNT"
        align_label = "Ign Stuck ON"
    else:
        align_status = "ALIGNED"
        align_label = "Aligned"

    return {
        "dailyFuelHmr": daily_hmr,
        "periodFuelHmrHrs": period_hrs,
        "fuelActiveBucketBurnL": round(period_bucket_burn, 1),
        "ignitionHrs": ign_hrs,
        "hmrVarianceHrs": variance,
        "fuelBurnRateLhr": fuel_burn_rate,
        "alignmentStatus": align_status,
        "alignmentLabel": align_label,
        "source": "live_fuel_curve",
    }


def roll_forward_machine_hmr(
    baseline: dict[str, Any] | None,
    daily_fuel_map_all: dict[str, float],
    *,
    start_s: str,
    end_s: str,
    period_fuel_hrs: float,
) -> dict[str, Any]:
    """
    Roll forward a machine's physical Base HMR reading (at 00:00 IST of `baseDate`)
    into Opening HMR (at `start_s`) and Closing / Current HMR (at `end_s`).
    """
    if not baseline or baseline.get("baseHmr") is None or not baseline.get("baseDate"):
        return {
            "hasBaseline": False,
            "baseHmr": None,
            "baseDate": None,
            "openingHmr": None,
            "closingHmr": None,
            "notes": "",
            "updatedBy": "",
        }

    base_hmr = float(baseline["baseHmr"])
    base_date = str(baseline["baseDate"])[:10]

    # Sum accrued live-fuel hours strictly from base_date up to the day BEFORE start_s
    accrued_before_start = sum(
        float(hrs or 0.0)
        for d_str, hrs in daily_fuel_map_all.items()
        if base_date <= d_str < start_s
    )
    # Sum live-fuel hours inside [max(base_date, start_s) .. end_s]
    eff_start = max(base_date, start_s)
    if eff_start > end_s:
        # Selected historical window ended before the baseline was recorded
        return {
            "hasBaseline": True,
            "baseHmr": round(base_hmr, 1),
            "baseDate": base_date,
            "openingHmr": None,
            "closingHmr": None,
            "notes": str(baseline.get("notes") or ""),
            "updatedBy": str(baseline.get("updatedBy") or ""),
        }

    if base_date <= start_s:
        opening_hmr = round(base_hmr + accrued_before_start, 2)
        in_win_hrs = sum(
            float(hrs or 0.0)
            for d_str, hrs in daily_fuel_map_all.items()
            if start_s <= d_str <= end_s
        )
        # Prefer exact period_fuel_hrs if daily_fuel_map_all covers the same window
        add_hrs = max(in_win_hrs, float(period_fuel_hrs or 0.0)) if not in_win_hrs else in_win_hrs
        closing_hmr = round(opening_hmr + add_hrs, 2)
    else:
        # Baseline starts mid-window (start_s < base_date <= end_s)
        opening_hmr = round(base_hmr, 2)
        in_win_hrs = sum(
            float(hrs or 0.0)
            for d_str, hrs in daily_fuel_map_all.items()
            if base_date <= d_str <= end_s
        )
        closing_hmr = round(base_hmr + in_win_hrs, 2)

    return {
        "hasBaseline": True,
        "baseHmr": round(base_hmr, 1),
        "baseDate": base_date,
        "openingHmr": opening_hmr,
        "closingHmr": closing_hmr,
        "notes": str(baseline.get("notes") or ""),
        "updatedBy": str(baseline.get("updatedBy") or ""),
    }
