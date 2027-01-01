"""Layer 1: Universal Laws of Physics — hard physical invariants independent of customer/machine."""
from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime, timedelta
from statistics import median
from typing import Iterable, Sequence

from .models import DrainCandidate, FuelPacket, PhysicsMetrics, RejectionReason


@dataclass(frozen=True)
class PhysicsConfig:
    """First-principles physical bounds for diesel tank siphoning vs. mechanical slosh/tilt."""

    min_volume_l: float = 12.0
    # Law 3 — Hydraulics: 1" gravity hose = 300-900 L/hr; 12V pump = 1,800-2,400 L/hr.
    # Anything faster than 2,500 L/hr or lasting < 45 sec is an electrical/tilt spike.
    min_duration_sec: float = 45.0
    max_hydraulic_rate_lhr: float = 2500.0
    min_siphon_rate_lhr: float = 90.0

    # Law 2 — Stationary Constraint: cannot siphon while tracking 30-45m across a quarry bench.
    max_displacement_excavator_m: float = 30.0
    max_displacement_tipper_m: float = 45.0
    max_altitude_ramp_delta_m: float = 5.0
    max_moving_speed_kph: float = 4.0

    # Law 1 — Conservation of Mass: stolen diesel cannot reappear in the tank.
    rebound_nullify_pct: float = 60.0
    refuel_jump_l: float = 25.0              # Ignore rebound if an explicit refuel jump occurred

    # Law 4 — Pre/Post Shelf Stability: high-frequency ±15L swings indicate digging slosh.
    max_pre_jitter_l: float = 14.0
    max_post_jitter_l: float = 14.0


def haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance in meters between two WGS-84 coordinates."""
    r = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2.0) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2.0) ** 2
    return 2.0 * r * math.asin(min(1.0, math.sqrt(a)))


def _max_displacement_for_class(asset_class: str, cfg: PhysicsConfig) -> float:
    c = (asset_class or "").lower()
    if any(k in c for k in ("tipper", "dumper", "truck", "hyva", "hauler")):
        return cfg.max_displacement_tipper_m
    return cfg.max_displacement_excavator_m


def _percentile(vals: Sequence[float], q: float) -> float:
    if not vals:
        return 0.0
    s = sorted(vals)
    if len(s) == 1:
        return s[0]
    idx = max(0.0, min(float(len(s) - 1), q * (len(s) - 1)))
    lo = int(math.floor(idx))
    hi = min(len(s) - 1, lo + 1)
    frac = idx - lo
    return s[lo] * (1.0 - frac) + s[hi] * frac


def _detect_subsequent_refuel(
    post_packets: Sequence[FuelPacket],
    refuel_jump_l: float,
    pre_median_l: float | None = None,
) -> int | None:
    """Return index of first genuine refuel jump (+25L+ sustained or rising well above pre-drain tank) in post_packets."""
    if len(post_packets) < 2:
        return None
    for i in range(len(post_packets) - 1):
        t0, v0 = post_packets[i].ts, post_packets[i].fuel_l
        for j in range(i + 1, min(len(post_packets), i + 15)):
            dt = (post_packets[j].ts - t0).total_seconds()
            if j > i + 1 and dt > 1800:
                break
            dv = post_packets[j].fuel_l - v0
            exceeded_pre = pre_median_l is not None and post_packets[j].fuel_l >= pre_median_l + 15.0
            if dv >= refuel_jump_l or exceeded_pre:
                tail = [p.fuel_l for p in post_packets[j : min(len(post_packets), j + 4)]]
                if tail and (median(tail) >= v0 + refuel_jump_l * 0.75 or (pre_median_l is not None and median(tail) >= pre_median_l + 12.0)):
                    return j
    return None


def measure_physics(
    candidate: DrainCandidate,
    packets: Iterable[FuelPacket],
    *,
    rebound_window_min: int = 0,
    cfg: PhysicsConfig | None = None,
) -> PhysicsMetrics:
    """Compute all Layer-1 physical metrics from raw time-ordered packets around a candidate drain."""
    cfg = cfg or PhysicsConfig()
    pts = sorted(packets, key=lambda p: p.ts)

    dur_sec = candidate.duration_sec
    implied_rate = (candidate.volume_l / (dur_sec / 3600.0)) if dur_sec > 0 else 999_999.0

    pre_pts = [p for p in pts if candidate.start_ts - timedelta(minutes=25) <= p.ts < candidate.start_ts]
    win_pts = [p for p in pts if candidate.start_ts - timedelta(minutes=5) <= p.ts <= candidate.end_ts + timedelta(minutes=5)]
    post_short = [p for p in pts if candidate.end_ts <= p.ts <= candidate.end_ts + timedelta(minutes=15)]

    m = PhysicsMetrics(
        duration_sec=round(dur_sec, 1),
        implied_rate_lhr=round(implied_rate, 1),
        rebound_window_min=rebound_window_min,
    )

    if pre_pts:
        pre_vals = [p.fuel_l for p in pre_pts]
        m.pre_median_l = round(float(median(pre_vals)), 2)
        m.pre_jitter_l = round(_percentile(pre_vals, 0.90) - _percentile(pre_vals, 0.10), 2)

    if post_short:
        post_vals = [p.fuel_l for p in post_short]
        m.post_median_l = round(float(median(post_vals)), 2)
        m.post_min_l = round(float(min(post_vals)), 2)
        m.post_jitter_l = round(_percentile(post_vals, 0.90) - _percentile(post_vals, 0.10), 2)

    if m.pre_median_l is not None and m.post_median_l is not None:
        m.net_drop_l = round(m.pre_median_l - m.post_median_l, 2)
    else:
        m.net_drop_l = round(candidate.volume_l, 2)

    # GPS displacement, altitude slope Δalt, and true Haversine speed around the drop window
    gps_pts = [p for p in win_pts if p.lat is not None and p.lon is not None and (p.lat != 0 or p.lon != 0)]
    if len(gps_pts) >= 2:
        lat0, lon0 = gps_pts[0].lat, gps_pts[0].lon
        assert lat0 is not None and lon0 is not None
        m.gps_displacement_m = round(
            max(haversine_m(lat0, lon0, p.lat, p.lon) for p in gps_pts if p.lat is not None and p.lon is not None),
            1,
        )
        max_spd = 0.0
        for a, b in zip(gps_pts, gps_pts[1:]):
            dt = (b.ts - a.ts).total_seconds()
            if dt >= 5 and a.lat is not None and a.lon is not None and b.lat is not None and b.lon is not None:
                d_m = haversine_m(a.lat, a.lon, b.lat, b.lon)
                spd = (d_m / dt) * 3.6
                if spd < 120.0:  # Ignore GPS teleport spikes
                    max_spd = max(max_spd, spd)
        m.max_gps_speed_kph = round(max_spd, 1)

    alts = [p.alt_m for p in win_pts if p.alt_m is not None]
    if len(alts) >= 2:
        m.altitude_delta_m = round(max(alts) - min(alts), 1)

    # Ignition state ratio (if telemetry provides ignition)
    igns = [p.ignition for p in win_pts if p.ignition is not None]
    if igns:
        m.ignition_on_ratio = round(sum(1 for x in igns if x == 1) / len(igns), 2)

    # Conservation of Mass — Rebound / Bounce-Back Check over [end_ts .. end_ts + rebound_window_min]
    if rebound_window_min > 0:
        post_long = [
            p for p in pts if candidate.end_ts < p.ts <= candidate.end_ts + timedelta(minutes=rebound_window_min)
        ]
        if post_long:
            refuel_idx = _detect_subsequent_refuel(post_long, cfg.refuel_jump_l, pre_median_l=m.pre_median_l)
            if refuel_idx is not None:
                m.refuel_detected_after = True
                post_eval = post_long[:refuel_idx]
            else:
                post_eval = post_long

            if post_eval:
                # Baseline drop anchor: prefer actual drop trough or post-short median
                base_drop = max(candidate.volume_l, m.net_drop_l)
                trough_l = m.post_min_l if m.post_min_l is not None else min(p.fuel_l for p in post_eval)
                # Use p95 of post-eval (or max if short) so a single 1-packet noise spike doesn't falsely nullify
                rec_peak = _percentile([p.fuel_l for p in post_eval], 0.95) if len(post_eval) >= 5 else max(
                    p.fuel_l for p in post_eval
                )
                rebound_l = max(0.0, rec_peak - trough_l)
                m.rebound_l = round(rebound_l, 2)
                m.rebound_pct = round((rebound_l / base_drop) * 100.0, 1) if base_drop > 0.5 else 0.0

    return m


def evaluate_layer1_physics(
    candidate: DrainCandidate,
    metrics: PhysicsMetrics,
    *,
    cfg: PhysicsConfig | None = None,
) -> tuple[list[RejectionReason], list[str]]:
    """Apply hard Layer-1 physics invariants. Returns (rejection_reasons, human_notes)."""
    cfg = cfg or PhysicsConfig()
    reasons: list[RejectionReason] = []
    notes: list[str] = []

    if candidate.volume_l < cfg.min_volume_l:
        reasons.append(RejectionReason.BELOW_MIN_VOLUME)
        notes.append(f"Volume {candidate.volume_l:.1f} L < physical minimum {cfg.min_volume_l:.1f} L.")

    # Law 3: Hydraulic Flow-Rate & Minimum Duration
    if metrics.duration_sec < cfg.min_duration_sec:
        reasons.append(RejectionReason.IMPOSSIBLE_DURATION)
        notes.append(
            f"Duration {metrics.duration_sec:.0f}s < {cfg.min_duration_sec:.0f}s minimum "
            f"(implied {metrics.implied_rate_lhr:,.0f} L/hr — tilt/electrical spike, not siphoning)."
        )
    elif metrics.implied_rate_lhr > cfg.max_hydraulic_rate_lhr:
        reasons.append(RejectionReason.IMPOSSIBLE_HYDRAULIC_RATE)
        notes.append(
            f"Implied flow {metrics.implied_rate_lhr:,.0f} L/hr exceeds hydraulic ceiling "
            f"({cfg.max_hydraulic_rate_lhr:,.0f} L/hr max transfer pump)."
        )

    # Law 2: Stationary Constraint (GPS displacement + quarry ramp altitude change)
    max_disp = _max_displacement_for_class(candidate.asset_class, cfg)
    if metrics.gps_displacement_m > max_disp:
        reasons.append(RejectionReason.ACTIVE_MOVEMENT_DISPLACEMENT)
        notes.append(
            f"Machine moved {metrics.gps_displacement_m:.1f} m during drop window "
            f"(limit {max_disp:.0f} m for {candidate.asset_class})."
        )
    if metrics.altitude_delta_m >= cfg.max_altitude_ramp_delta_m and metrics.gps_displacement_m >= 12.0:
        reasons.append(RejectionReason.RAMP_ALTITUDE_TILT)
        notes.append(
            f"Quarry ramp / slope descent detected (Δalt = {metrics.altitude_delta_m:.1f} m "
            f"over {metrics.gps_displacement_m:.1f} m travel)."
        )

    # Law 1: Conservation of Mass — Rebound / Bounce-Back Recovery
    if metrics.rebound_window_min > 0 and metrics.rebound_pct >= cfg.rebound_nullify_pct:
        reasons.append(RejectionReason.BOUNCE_BACK_RECOVERY)
        notes.append(
            f"Fuel bounced back +{metrics.rebound_l:.1f} L ({metrics.rebound_pct:.0f}% recovery "
            f"within {metrics.rebound_window_min} min) — diesel never left the tank."
        )

    # Law 4: Severe active slosh jitter on BOTH pre and post shelves with small net step
    if (
        metrics.pre_jitter_l > cfg.max_pre_jitter_l
        and metrics.post_jitter_l > cfg.max_post_jitter_l
        and metrics.net_drop_l < candidate.volume_l * 0.55
    ):
        reasons.append(RejectionReason.UNSTABLE_SLOSH_WAVE)
        notes.append(
            f"High tank oscillation (pre ±{metrics.pre_jitter_l:.1f} L, post ±{metrics.post_jitter_l:.1f} L) "
            f"with net median step only {metrics.net_drop_l:.1f} L."
        )

    return reasons, notes
