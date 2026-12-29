"""Automated Forensic Verdict Engine for fuel drain traceability (Pilferage vs. Tilt/Slosh)."""
from __future__ import annotations

from datetime import datetime
from typing import Any

from core.class_profiles import resolve_asset_class_profile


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
    class_profile: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Compute objective Pilferage vs. Tilt/Slosh forensic verdict from ±30m raw LLS + Ignition + GPS packets using class-specific thresholds."""
    prof = class_profile or resolve_asset_class_profile()
    max_burn_lhr = float(prof.get("maxPhysicalBurnLhr") or 45.0)
    rapid_rate_lhr = float(prof.get("forensicRapidRateLhr") or max(120.0, max_burn_lhr * 3.0))
    elevated_rate_lhr = max(50.0, round(max_burn_lhr * 1.6, 1))
    slosh_rec_pct = float(prof.get("sloshRecoveryPct") or 65.0)
    stat_spd_kph = float(prof.get("stationarySpeedKph") or 1.5)
    mov_slosh_spd_kph = float(prof.get("movingSloshSpeedKph") or 3.0)
    cls_lbl = str(prof.get("classLabel") or "Equipment")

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
        if recovery_pct >= slosh_rec_pct:
            score -= 42
            reasons.append(f"Tank recovered +{recovery_l:.1f} L ({recovery_pct:.0f}% ≥ {slosh_rec_pct:.0f}% {cls_lbl} slosh cutoff) within 30 min — strong signature of tilt / slosh.")
        elif recovery_pct <= 25.0 and (net_sustained_loss_l is None or net_sustained_loss_l >= abs(reported_volume_l) * 0.55):
            score += 24
            reasons.append(f"Fuel stayed down over next 30 min (settled at {post_settled_l:.1f} L, net loss {net_sustained_loss_l:.1f} L — did NOT recover).")
        else:
            reasons.append(f"Partial post-drain rebound of {recovery_l:+.1f} L ({recovery_pct:.0f}%) observed over 30 min.")
    else:
        reasons.append("Limited post-drain packets available to confirm 30-min tank recovery.")

    if drain_rate_lhr >= rapid_rate_lhr:
        score += 14
        reasons.append(f"Rapid drain velocity of {drain_rate_lhr:.0f} L/hr ({dur_sec/60:.1f} min) exceeds {cls_lbl} max physical burn (~{max_burn_lhr:.0f} L/hr).")
    elif drain_rate_lhr >= elevated_rate_lhr:
        score += 8
        reasons.append(f"Elevated drop rate of {drain_rate_lhr:.0f} L/hr over {dur_sec/60:.1f} min (above {cls_lbl} max burn ~{max_burn_lhr:.0f} L/hr).")

    if ign_state == "OFF" or status_during == "N":
        score += 14
        reasons.append("Machine was parked with Engine OFF / Inactive during the fuel drop.")
    elif ign_state == "ON" and avg_speed_kph is not None and avg_speed_kph >= mov_slosh_spd_kph:
        score -= 14
        reasons.append(f"Machine was actively moving ({avg_speed_kph:.1f} km/h ≥ {mov_slosh_spd_kph:.1f} km/h {cls_lbl} motion limit, IGN ON) — increases slosh likelihood.")
    elif avg_speed_kph is not None and avg_speed_kph <= stat_spd_kph:
        score += 6
        reasons.append(f"Machine remained stationary ({avg_speed_kph:.1f} km/h ≤ {stat_spd_kph:.1f} km/h {cls_lbl} stationary limit) throughout drain window.")

    if shift_id == "S3":
        score += 6
        reasons.append("Occurred during Shift 3 (Night 22:00–06:00 IST) — elevated pilferage risk window.")

    if inside_geofence is False:
        score += 6
        reasons.append("GPS pin is outside mapped authorized mine geofences.")
    elif inside_geofence is True and geofence_name:
        reasons.append(f"Located inside geofence: {geofence_name}.")

    # Classify verdict
    if recovery_pct is not None and recovery_pct >= slosh_rec_pct and ign_state != "OFF":
        verdict = "LIKELY_SLOSH_OR_TILT"
        verdict_label = "Likely Tank Tilt / Slosh"
        confidence = min(94, max(62, int(60 + (recovery_pct - (slosh_rec_pct - 10.0)) * 0.6)))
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
        "maxClassBurnLhr": max_burn_lhr,
        "classProfile": prof,
        "reasons": reasons,
    }


def classify_raw_packet_spikes(
    packets: list[dict[str, Any]],
    window_ms: int = 15 * 60_000,
    spike_threshold_l: float = 10.0,
    recovery_slosh_pct: float = 60.0,
) -> tuple[int, int, int]:
    """
    Upgrade single-step +/-spike raw packet tags using a 15-minute lookahead/lookback recovery check.
    Prevents excavator/dozer slope-tilt dips and rebounds from masquerading as real drains or refuels.
    Returns (refuel_spikes, sustained_drop_spikes, slosh_spikes).
    """
    n = len(packets)
    refuel_spikes = 0
    drop_spikes = 0
    slosh_spikes = 0
    thr = max(5.0, float(spike_threshold_l or 10.0))
    rec_thr = max(40.0, float(recovery_slosh_pct or 60.0))

    for i, p in enumerate(packets):
        fuel = p.get("fuelL")
        delta = p.get("deltaL")
        if fuel is None or delta is None:
            continue
        ts_i = int(p["tsMs"])

        if delta <= -thr:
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
                if rec_pct >= rec_thr:
                    p["tag"] = "Slosh Dip (Recovered)"
                    slosh_spikes += 1
                else:
                    p["tag"] = "Sustained Drop"
                    drop_spikes += 1
            else:
                p["tag"] = "Drop (Pending)"
                drop_spikes += 1

        elif delta >= thr:
            prior_vals: list[float] = []
            j = i - 1
            while j >= 0 and (ts_i - int(packets[j]["tsMs"])) <= window_ms:
                fv = packets[j].get("fuelL")
                if fv is not None:
                    prior_vals.append(float(fv))
                j -= 1
            if prior_vals and (float(fuel) - max(prior_vals)) < (thr * 0.8):
                p["tag"] = "Slosh Rebound"
                slosh_spikes += 1
            else:
                p["tag"] = "Refuel"
                refuel_spikes += 1

    return refuel_spikes, drop_spikes, slosh_spikes


def detect_raw_chart_drains(
    chart_map: dict[str, Any],
    existing_events: list[dict[str, Any]] | None = None,
    *,
    start_date: str | None = None,
    end_date: str | None = None,
    min_loss_l: float | None = None,
    min_rate_lhr: float | None = None,
    asset_meta_by_name: dict[str, dict[str, Any]] | None = None,
    fleet_class_stats: dict[str, dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """
    Asset-class-calibrated real-time raw-LLS step-function drain detector on /omnicomm/chartData.
    Applies each equipment's own asset-class thresholds (Tipper vs Dozer vs Excavator vs Drill vs Crane):
      1. Calm/flat pre-drop shelf over prior 10 min (pre_span <= class preShelfMaxSpanL)
      2. Sharp plunge >= class drainMinVolumeL within <= 120s at >= class drainMinRateLhr
      3. Calm/flat post-drop shelf over next 3..20 min (post_span <= class postShelfMaxSpanL)
      4. Sustained net loss >= class drainMinVolumeL with < 25% median recovery & < 30% peak recovery
    Deduplicates against any existing Beta drain within +/-20 min on the same vehicle.
    """
    from datetime import timezone

    if not isinstance(chart_map, dict):
        return []

    meta_idx: dict[str, dict[str, Any]] = {}
    for k, v in (asset_meta_by_name or {}).items():
        if isinstance(v, dict):
            meta_idx[str(k).strip().upper()] = v

    existing_drains: list[tuple[str, int]] = []
    for ev in (existing_events or []):
        if not isinstance(ev, dict):
            continue
        if not str(ev.get("event") or "").strip().lower().startswith("drain"):
            continue
        veh_k = str(ev.get("vehicle") or "").strip().upper()
        st_s = str(ev.get("startTime") or ev.get("endTime") or "").strip()[:19]
        try:
            ts_ms = int(datetime.strptime(st_s, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc).timestamp() * 1000)
            existing_drains.append((veh_k, ts_ms))
        except Exception:
            pass

    detected: list[dict[str, Any]] = []
    for raw_name, entry in chart_map.items():
        if not isinstance(entry, dict):
            continue
        can_pts = entry.get("canData") or []
        if len(can_pts) < 8:
            continue
        veh = str(raw_name).strip()
        veh_k = veh.upper()
        pts = sorted(
            [(int(p[0]), float(p[1])) for p in can_pts if isinstance(p, (list, tuple)) and len(p) >= 2],
            key=lambda x: x[0],
        )
        if not pts:
            continue

        # Resolve per-asset-class drain thresholds
        am = meta_idx.get(veh_k, {})
        raw_cls = str(am.get("assetClass") or am.get("assetClassName") or "").strip()
        tank_est = max(
            float(am.get("capacity") or am.get("assetCapacity") or 0.0),
            float(entry.get("maxValue") or 0.0),
            max(p[1] for p in pts),
        )
        prof = resolve_asset_class_profile(raw_cls, veh, tank_est, fleet_class_stats)
        eff_min_loss = float(min_loss_l) if min_loss_l is not None else float(prof["drainMinVolumeL"])
        eff_min_rate = float(min_rate_lhr) if min_rate_lhr is not None else float(prof["drainMinRateLhr"])
        pre_span_max = float(prof["preShelfMaxSpanL"])
        post_span_max = float(prof["postShelfMaxSpanL"])

        n = len(pts)
        i = 0
        while i < n:
            t0, v0 = pts[i]
            best_j = None
            min_v = v0
            for j in range(i + 1, n):
                dt_s = (pts[j][0] - t0) / 1000.0
                if dt_s > 120.0:
                    break
                if pts[j][1] < min_v:
                    min_v = pts[j][1]
                    best_j = j

            if best_j is not None and (v0 - min_v) >= eff_min_loss:
                # 1. Check pre-drop shelf:
                #    Mode A (primary): flat pre-drop shelf over previous 10 min (pre_span <= pre_span_max)
                #    Mode B (pre-tilt high-velocity siphon): e.g. tank tilted/rose briefly right before siphoning
                #      -> require a dead-flat earlier baseline shelf inside [-18..-3 min] (span <= 2.5 L),
                #         a rapid plunge >= max(eff_min_rate, 750 L/hr) & >= max(eff_min_loss, 20 L),
                #         and a dead-flat post-drop shelf (post_span <= 2.5 L) with sustained loss below the earlier shelf!
                pre_vals = [pts[k][1] for k in range(max(0, i - 30), i + 1) if 0 <= (t0 - pts[k][0]) <= 600_000]
                if len(pre_vals) < 3:
                    i += 1
                    continue
                pre_span = max(pre_vals) - min(pre_vals)
                pre_base = _median(pre_vals)
                is_pretilt_mode = False
                ref_base = pre_base

                if pre_span > pre_span_max:
                    # Look for a calm earlier shelf of >=4 consecutive packets (>=90s) inside [-18..-2.5 min]
                    early_pts = [pts[k] for k in range(max(0, i - 45), i) if 150_000 <= (t0 - pts[k][0]) <= 1_080_000]
                    calm_early_base = None
                    if len(early_pts) >= 4:
                        for e_idx in range(len(early_pts) - 3):
                            sub_pts = early_pts[e_idx : e_idx + 4]
                            if (sub_pts[-1][0] - sub_pts[0][0]) <= 240_000:
                                sub_vals = [p[1] for p in sub_pts]
                                if (max(sub_vals) - min(sub_vals)) <= 2.5:
                                    calm_early_base = _median(sub_vals)
                    if calm_early_base is None:
                        i += 1
                        continue
                    is_pretilt_mode = True
                    # Use conservative reference baseline (min of immediate peak & earlier flat shelf) for true net loss
                    ref_base = min(float(v0), float(calm_early_base))

                # Tighten exact start & tail of plunge
                st_i = i
                plunge_top = float(v0) if is_pretilt_mode else float(pre_base)
                while st_i + 1 < best_j and pts[st_i + 1][1] >= plunge_top - 1.5:
                    st_i += 1
                t_st = pts[st_i][0]
                t_en = pts[best_j][0]
                while best_j + 1 < n and (pts[best_j + 1][0] - t_en) <= 90_000 and pts[best_j + 1][1] < min_v:
                    best_j += 1
                    min_v = pts[best_j][1]
                    t_en = pts[best_j][0]

                dur_s = max(30.0, (t_en - t_st) / 1000.0)
                obs_drop = plunge_top - min_v
                rate_lhr = obs_drop / (dur_s / 3600.0)
                req_drop = max(eff_min_loss, 20.0) if is_pretilt_mode else eff_min_loss
                req_rate = max(eff_min_rate, 750.0) if is_pretilt_mode else eff_min_rate
                req_post_span = min(post_span_max, 2.5) if is_pretilt_mode else post_span_max

                if obs_drop >= req_drop and rate_lhr >= req_rate:
                    # 2. Require flat post-drop shelf over next 3..20 min (zero slosh rebound, zero heavy active burn!)
                    post_all = [pts[k][1] for k in range(best_j + 1, n) if 60_000 <= (pts[k][0] - t_en) <= 1_200_000]
                    post_late = [pts[k][1] for k in range(best_j + 1, n) if 180_000 <= (pts[k][0] - t_en) <= 1_200_000]
                    if len(post_late) >= 3:
                        post_span = max(post_late) - min(post_late)
                        settled = _median(post_late)
                        post_peak = max(post_all) if post_all else settled
                        net_loss = ref_base - settled
                        med_rec_pct = ((settled - min_v) / max(obs_drop, 1.0)) * 100.0
                        peak_rec_pct = ((post_peak - min_v) / max(obs_drop, 1.0)) * 100.0

                        if post_span <= req_post_span and net_loss >= eff_min_loss and med_rec_pct < 25.0 and peak_rec_pct < 30.0:
                            s0 = datetime.fromtimestamp(t_st / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
                            s1 = datetime.fromtimestamp(max(t_en, t_st + 30_000) / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
                            d_iso = s0[:10]
                            in_range = (not start_date or d_iso >= start_date) and (not end_date or d_iso <= end_date)
                            is_dup = any(
                                ev_vk == veh_k and abs(ev_ms - t_st) <= 20 * 60_000
                                for ev_vk, ev_ms in existing_drains
                            )
                            if in_range and not is_dup:
                                existing_drains.append((veh_k, t_st))
                                detected.append({
                                    "vehicle": veh,
                                    "event": "Draining (Live Sensor)",
                                    "startTime": s0,
                                    "endTime": s1,
                                    "volume": round(net_loss, 1),
                                    "address": "Live LLS Sensor Detection",
                                    "source": "cortex_live_lls",
                                    "classProfileKey": prof["classKey"],
                                    "classLabel": prof["classLabel"],
                                })
                            while i < n and pts[i][0] <= t_en + 900_000:
                                i += 1
                            continue
            i += 1
    return detected
