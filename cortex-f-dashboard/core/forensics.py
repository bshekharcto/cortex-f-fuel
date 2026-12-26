"""Automated Forensic Verdict Engine for fuel drain traceability (Pilferage vs. Tilt/Slosh)."""
from __future__ import annotations

from datetime import datetime
from typing import Any


def make_drain_case_key(asset_id: int | None, vehicle: str, start_time: str, volume_l: float) -> str:
    aid = str(asset_id or 0)
    st = (start_time or "").strip()[:19].replace(" ", "T")
    vol = f"{abs(float(volume_l or 0.0)):.1f}"
    veh = (vehicle or "").strip().upper()[:24]
    return f"{aid}|{st}|{vol}" if asset_id else f"{veh}|{st}|{vol}"


def make_case_display_id(asset_id: int | None, start_time: str) -> str:
    clean = (start_time or "").replace("-", "").replace(":", "").replace(" ", "-")
    stamp = clean[:13] if len(clean) >= 13 else clean or "LIVE"
    return f"DRN-{asset_id or '0'}-{stamp}"


def shift_from_clock(ts_str: str) -> tuple[str, str]:
    try:
        hr = int((ts_str or "")[11:13])
    except Exception:
        return "S1", "Shift 1 · Day (06:00–14:00)"
    if 6 <= hr < 14:
        return "S1", "Shift 1 · Day (06:00–14:00)"
    if 14 <= hr < 22:
        return "S2", "Shift 2 · Evening (14:00–22:00)"
    return "S3", "Shift 3 · Night (22:00–06:00)"


def _median(vals: list[float]) -> float | None:
    if not vals:
        return None
    s = sorted(vals)
    mid = len(s) // 2
    return s[mid] if len(s) % 2 else (s[mid - 1] + s[mid]) / 2.0


def evaluate_drain_forensics(
    *,
    packets: list[dict[str, Any]],
    start_ms: int,
    end_ms: int,
    reported_volume_l: float,
    shift_id: str,
    inside_geofence: bool | None = None,
    geofence_name: str | None = None,
) -> dict[str, Any]:
    """Compute objective Pilferage vs. Tilt/Slosh forensic verdict from ±30m raw LLS + Ignition + GPS packets."""
    dur_sec = max(30.0, (end_ms - start_ms) / 1000.0)
    drain_rate_lhr = round((abs(reported_volume_l) / (dur_sec / 3600.0)), 1)

    pre_pkts = [p for p in packets if p.get("fuelL") is not None and (start_ms - 15 * 60_000) <= p["tsMs"] <= start_ms + 30_000]
    drain_pkts = [p for p in packets if p.get("fuelL") is not None and (start_ms - 60_000) <= p["tsMs"] <= (end_ms + 60_000)]
    post_late_pkts = [p for p in packets if p.get("fuelL") is not None and (end_ms + 5 * 60_000) <= p["tsMs"] <= (end_ms + 30 * 60_000)]
    post_any_pkts = [p for p in packets if p.get("fuelL") is not None and p["tsMs"] > end_ms]

    pre_baseline_l = _median([float(p["fuelL"]) for p in pre_pkts])
    if pre_baseline_l is None and drain_pkts:
        pre_baseline_l = max(float(p["fuelL"]) for p in drain_pkts)

    post_immediate_l = min((float(p["fuelL"]) for p in drain_pkts), default=None)
    if post_immediate_l is None and post_any_pkts:
        post_immediate_l = float(post_any_pkts[0]["fuelL"])

    post_settled_l = _median([float(p["fuelL"]) for p in post_late_pkts])
    if post_settled_l is None and post_any_pkts:
        post_settled_l = _median([float(p["fuelL"]) for p in post_any_pkts[-5:]])

    observed_drop_l = None
    if pre_baseline_l is not None and post_immediate_l is not None:
        observed_drop_l = round(max(0.0, pre_baseline_l - post_immediate_l), 1)

    recovery_l = None
    recovery_pct = None
    net_sustained_loss_l = None
    ref_drop = max(abs(reported_volume_l), observed_drop_l or 0.0, 1.0)
    if post_immediate_l is not None and post_settled_l is not None:
        recovery_l = round(post_settled_l - post_immediate_l, 1)
        recovery_pct = round(max(0.0, min(150.0, (recovery_l / ref_drop) * 100.0)), 1)
    if pre_baseline_l is not None and post_settled_l is not None:
        net_sustained_loss_l = round(pre_baseline_l - post_settled_l, 1)

    # Engine & motion state inside drain window
    ign_vals = [p["ign"] for p in drain_pkts if p.get("ign") is not None]
    if ign_vals:
        on_frac = sum(1 for v in ign_vals if v == 1) / len(ign_vals)
        ign_state = "ON" if on_frac >= 0.7 else ("OFF" if on_frac <= 0.3 else "MIXED")
    else:
        ign_state = "UNKNOWN"

    status_vals = [p["status"] for p in drain_pkts if p.get("status")]
    status_during = "A" if status_vals and status_vals.count("A") >= len(status_vals) / 2 else ("N" if status_vals else "UNKNOWN")

    spd_vals = [float(p["speedKph"]) for p in drain_pkts if p.get("speedKph") is not None]
    avg_speed_kph = round(sum(spd_vals) / len(spd_vals), 1) if spd_vals else None
    max_speed_kph = round(max(spd_vals), 1) if spd_vals else None

    # Scoring model: positive score => Pilferage, negative => Tilt/Slosh
    score = 50
    reasons: list[str] = []

    if recovery_pct is not None:
        if recovery_pct >= 65.0:
            score -= 42
            reasons.append(f"Tank recovered +{recovery_l:.1f} L ({recovery_pct:.0f}%) within 30 min — strong signature of machine tilt / slosh.")
        elif recovery_pct <= 25.0 and (net_sustained_loss_l is None or net_sustained_loss_l >= abs(reported_volume_l) * 0.55):
            score += 24
            reasons.append(f"Fuel stayed down over next 30 min (settled at {post_settled_l:.1f} L, net loss {net_sustained_loss_l:.1f} L — did NOT recover).")
        else:
            reasons.append(f"Partial post-drain rebound of {recovery_l:+.1f} L ({recovery_pct:.0f}%) observed over 30 min.")
    else:
        reasons.append("Limited post-drain packets available to confirm 30-min tank recovery.")

    if drain_rate_lhr >= 150.0:
        score += 14
        reasons.append(f"Rapid drain velocity of {drain_rate_lhr:.0f} L/hr ({dur_sec/60:.1f} min) exceeds physical engine burn (~45 L/hr max).")
    elif drain_rate_lhr >= 80.0:
        score += 8
        reasons.append(f"Elevated drop rate of {drain_rate_lhr:.0f} L/hr over {dur_sec/60:.1f} min.")

    if ign_state == "OFF" or status_during == "N":
        score += 14
        reasons.append("Machine was parked with Engine OFF / Inactive during the fuel drop.")
    elif ign_state == "ON" and avg_speed_kph is not None and avg_speed_kph >= 3.0:
        score -= 14
        reasons.append(f"Machine was actively moving ({avg_speed_kph:.1f} km/h, Ignition ON) during drop — increases slosh likelihood.")
    elif avg_speed_kph is not None and avg_speed_kph < 1.5:
        score += 6
        reasons.append(f"Machine remained stationary ({avg_speed_kph:.1f} km/h) throughout the drain window.")

    if shift_id == "S3":
        score += 6
        reasons.append("Occurred during Shift 3 (Night 22:00–06:00 IST) — elevated pilferage risk window.")

    if inside_geofence is False:
        score += 6
        reasons.append("GPS pin is outside mapped authorized mine geofences.")
    elif inside_geofence is True and geofence_name:
        reasons.append(f"Located inside geofence: {geofence_name}.")

    # Classify verdict
    if recovery_pct is not None and recovery_pct >= 65.0 and ign_state != "OFF":
        verdict = "LIKELY_SLOSH_OR_TILT"
        verdict_label = "Likely Tank Tilt / Slosh"
        confidence = min(94, max(62, int(60 + (recovery_pct - 55) * 0.6)))
    elif score >= 74:
        verdict = "HIGH_CONFIDENCE_PILFERAGE"
        verdict_label = "High-Confidence Pilferage"
        confidence = min(98, max(75, score))
    elif score <= 38:
        verdict = "LIKELY_SLOSH_OR_TILT"
        verdict_label = "Likely Tank Tilt / Slosh"
        confidence = min(90, max(58, 100 - score))
    else:
        verdict = "NEEDS_VERIFICATION"
        verdict_label = "Needs Supervisor Review"
        confidence = max(45, min(74, score))

    return {
        "verdict": verdict,
        "verdictLabel": verdict_label,
        "confidencePct": confidence,
        "durationSec": round(dur_sec, 1),
        "drainRateLhr": drain_rate_lhr,
        "preBaselineL": round(pre_baseline_l, 1) if pre_baseline_l is not None else None,
        "postImmediateL": round(post_immediate_l, 1) if post_immediate_l is not None else None,
        "postSettledL": round(post_settled_l, 1) if post_settled_l is not None else None,
        "observedDropL": observed_drop_l,
        "recoveryL": recovery_l,
        "recoveryPct": recovery_pct,
        "netSustainedLossL": net_sustained_loss_l,
        "ignStateDuring": ign_state,
        "statusDuring": status_during,
        "avgSpeedKph": avg_speed_kph,
        "maxSpeedKph": max_speed_kph,
        "reasons": reasons,
    }


def classify_raw_packet_spikes(packets: list[dict[str, Any]], window_ms: int = 15 * 60_000) -> tuple[int, int, int]:
    """
    Upgrade single-step +/-10L raw packet tags using a 15-minute lookahead/lookback recovery check.
    Prevents excavator slope-tilt dips and rebounds from masquerading as real drains or refuels.
    Returns (refuel_spikes, sustained_drop_spikes, slosh_spikes).
    """
    n = len(packets)
    refuel_spikes = 0
    drop_spikes = 0
    slosh_spikes = 0

    for i, p in enumerate(packets):
        fuel = p.get("fuelL")
        delta = p.get("deltaL")
        if fuel is None or delta is None:
            continue
        ts_i = int(p["tsMs"])

        if delta <= -10.0:
            pre_vals: list[float] = []
            j = i - 1
            while j >= 0 and (ts_i - int(packets[j]["tsMs"])) <= 5 * 60_000:
                fv = packets[j].get("fuelL")
                if fv is not None:
                    pre_vals.append(float(fv))
                j -= 1
            pre_base = _median(pre_vals) if pre_vals else (float(fuel) - float(delta))

            fut_vals: list[float] = []
            k = i + 1
            while k < n and (int(packets[k]["tsMs"]) - ts_i) <= window_ms:
                fv = packets[k].get("fuelL")
                if fv is not None:
                    fut_vals.append(float(fv))
                k += 1

            if fut_vals:
                fut_max = max(fut_vals)
                drop_mag = max(abs(float(delta)), pre_base - float(fuel), 1.0)
                rec_pct = round(((fut_max - float(fuel)) / drop_mag) * 100.0, 1)
                p["recoveryPct"] = max(0.0, rec_pct)
                if rec_pct >= 60.0:
                    p["tag"] = "Slosh Dip (Recovered)"
                    slosh_spikes += 1
                else:
                    p["tag"] = "Sustained Drop"
                    drop_spikes += 1
            else:
                p["tag"] = "Drop (Pending)"
                drop_spikes += 1

        elif delta >= 10.0:
            prior_vals: list[float] = []
            j = i - 1
            while j >= 0 and (ts_i - int(packets[j]["tsMs"])) <= window_ms:
                fv = packets[j].get("fuelL")
                if fv is not None:
                    prior_vals.append(float(fv))
                j -= 1
            if prior_vals and (float(fuel) - max(prior_vals)) < 8.0:
                p["tag"] = "Slosh Rebound"
                slosh_spikes += 1
            else:
                p["tag"] = "Refuel"
                refuel_spikes += 1

    return refuel_spikes, drop_spikes, slosh_spikes
