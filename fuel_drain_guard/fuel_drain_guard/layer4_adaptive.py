"""Layer 4A (Self-Calibrating Per-Machine Slosh Floor + Verdict Feedback) & Layer 4B (Dual-LLS + IMU Tilt Fusion)."""
from __future__ import annotations

import math
from datetime import datetime, timedelta
from statistics import median
from typing import Iterable, Optional, Sequence

from .models import (
    DrainCandidate,
    FuelPacket,
    HardwareCapability,
    MachineNoiseProfile,
    PhysicsMetrics,
    RejectionReason,
)


def _percentile(vals: Sequence[float], q: float) -> float:
    if not vals:
        return 0.0
    s = sorted(vals)
    if len(s) == 1:
        return s[0]
    idx = max(0.0, min(float(len(s) - 1), q * (len(s) - 1)))
    lo = int(math.floor(idx))
    hi = min(len(s) - 1, lo + 1)
    return s[lo] * (1.0 - (idx - lo)) + s[hi] * (idx - lo)


class AdaptiveNoiseCalibrator:
    """Layer 4A: Self-calibrates each machine's rolling 14-day working slosh floor without manual rules.

    Crucial safety invariant:
    - Engine-ON threshold adapts upward automatically to `max(class_min, 1.35 * p95_working_slosh)`
      so quarry excavators on steep benches stop generating digging-slosh false alerts.
    - Engine-OFF (parked) threshold ALWAYS stays strict (`12-15 L`) so real overnight thefts
      are NEVER masked by daytime digging noise!
    """

    CLASS_ENGINE_ON_BASE_L: dict[str, float] = {
        "excavator": 18.0,
        "dozer": 18.0,
        "loader": 16.0,
        "tipper": 20.0,
        "dumper": 20.0,
        "drill": 15.0,
        "dg": 12.0,
    }
    CLASS_PARKED_MIN_L: dict[str, float] = {
        "excavator": 12.0,
        "dozer": 12.0,
        "loader": 12.0,
        "tipper": 15.0,
        "dumper": 15.0,
        "drill": 12.0,
        "dg": 10.0,
    }

    def __init__(self, slosh_multiplier: float = 1.35, max_adaptive_cap_l: float = 45.0) -> None:
        self.slosh_multiplier = slosh_multiplier
        self.max_adaptive_cap_l = max_adaptive_cap_l
        self._profiles: dict[str, MachineNoiseProfile] = {}

    def get_profile(self, asset_id: str, asset_class: str = "excavator") -> MachineNoiseProfile:
        if asset_id not in self._profiles:
            cls_key = self._norm_class(asset_class)
            self._profiles[asset_id] = MachineNoiseProfile(
                asset_id=asset_id,
                asset_class=cls_key,
                adaptive_engine_on_min_l=self.CLASS_ENGINE_ON_BASE_L.get(cls_key, 18.0),
                parked_engine_off_min_l=self.CLASS_PARKED_MIN_L.get(cls_key, 12.0),
            )
        return self._profiles[asset_id]

    @staticmethod
    def _norm_class(asset_class: str) -> str:
        c = (asset_class or "").lower()
        for k in ("excavator", "dozer", "loader", "tipper", "dumper", "drill", "dg"):
            if k in c:
                return k
        return "excavator"

    def calibrate_from_history(
        self,
        asset_id: str,
        asset_class: str,
        history_packets: Iterable[FuelPacket],
        *,
        now: Optional[datetime] = None,
    ) -> MachineNoiseProfile:
        """Compute rolling 14-day p95 & p99 reversible working slosh swings for this specific machine."""
        pts = sorted(history_packets, key=lambda p: p.ts)
        prof = self.get_profile(asset_id, asset_class)
        if len(pts) < 10:
            return prof

        ref_now = now or pts[-1].ts
        cutoff = ref_now - timedelta(days=14)
        recent = [p for p in pts if p.ts >= cutoff]
        if len(recent) < 10:
            recent = pts

        # Measure 5-minute reversible dip amplitudes while Engine ON (or unknown ignition during active oscillation)
        dip_amplitudes: list[float] = []
        distinct_days = {p.ts.date() for p in recent}
        i = 0
        n = len(recent)
        while i < n - 3:
            p0 = recent[i]
            # Skip strictly parked Engine-OFF periods so overnight stillness doesn't dilute daytime digging slosh
            if p0.ignition == 0:
                i += 1
                continue
            win = [p.fuel_l for p in recent[i : min(n, i + 12)] if (p.ts - p0.ts).total_seconds() <= 300]
            if len(win) >= 3:
                swing = max(win) - min(win)
                net_change = abs(win[-1] - win[0])
                # Confirm it's reversible oscillation/slosh (returns at least halfway toward start, not a real one-way theft/refuel)
                if 1.0 <= swing <= 45.0 and net_change <= 0.65 * swing:
                    dip_amplitudes.append(swing)
            i += 3

        if len(dip_amplitudes) < 5:
            prof.sample_days = len(distinct_days)
            prof.updated_at = ref_now
            return prof

        p95 = round(_percentile(dip_amplitudes, 0.95), 2)
        p99 = round(_percentile(dip_amplitudes, 0.99), 2)
        base_on = self.CLASS_ENGINE_ON_BASE_L.get(prof.asset_class, 18.0)
        adaptive_on = min(self.max_adaptive_cap_l, max(base_on, round(p95 * self.slosh_multiplier, 1)))

        prof.sample_days = len(distinct_days)
        prof.working_p95_slosh_l = p95
        prof.working_p99_slosh_l = p99
        prof.adaptive_engine_on_min_l = adaptive_on
        prof.updated_at = ref_now
        return prof

    def record_operator_verdict(self, asset_id: str, confirmed_theft: bool) -> MachineNoiseProfile:
        """Closed-loop feedback: track false positives vs real thefts per machine."""
        prof = self.get_profile(asset_id)
        if confirmed_theft:
            prof.confirmed_theft_count += 1
        else:
            prof.false_positive_count += 1
            # Gentle auto-tightening on repeated confirmed false positives (+2L step, capped)
            if prof.false_positive_count >= 3 and prof.confirmed_theft_count == 0:
                prof.adaptive_engine_on_min_l = min(
                    self.max_adaptive_cap_l, round(prof.adaptive_engine_on_min_l + 2.0, 1)
                )
        return prof

    def evaluate_layer4a(
        self,
        candidate: DrainCandidate,
        metrics: PhysicsMetrics,
    ) -> tuple[list[RejectionReason], list[str]]:
        """Apply adaptive Engine-ON slosh floor while preserving strict parked Engine-OFF detection."""
        prof = self.get_profile(candidate.asset_id, candidate.asset_class)
        is_parked_off = (metrics.ignition_on_ratio is not None and metrics.ignition_on_ratio <= 0.15)
        if is_parked_off:
            if candidate.volume_l < prof.parked_engine_off_min_l:
                return (
                    [RejectionReason.BELOW_MIN_VOLUME],
                    [f"Parked drop {candidate.volume_l:.1f} L < strict Engine-OFF floor {prof.parked_engine_off_min_l:.1f} L."],
                )
            return [], []

        # Engine ON (or unknown ignition with active jitter >= 4 L): enforce self-calibrated working slosh floor.
        # If ignition is unknown AND pre-shelf is flat/calm (pre_jitter < 4 L), keep parked-safe sensitivity!
        is_active_work = (
            (metrics.ignition_on_ratio is not None and metrics.ignition_on_ratio > 0.15)
            or metrics.pre_jitter_l >= 4.0
        )
        if is_active_work and prof.working_p95_slosh_l > 0 and candidate.volume_l < prof.adaptive_engine_on_min_l:
            return (
                [RejectionReason.BELOW_ADAPTIVE_SLOSH_FLOOR],
                [
                    f"Active-work drop {candidate.volume_l:.1f} L is inside this machine's auto-calibrated "
                    f"slosh floor ({prof.adaptive_engine_on_min_l:.1f} L; 14d p95 slosh = ±{prof.working_p95_slosh_l:.1f} L)."
                ],
            )
        return [], []


def evaluate_layer4b_hardware(
    candidate: DrainCandidate,
    packets: Iterable[FuelPacket],
    hw: HardwareCapability,
    metrics: PhysicsMetrics,
) -> tuple[list[RejectionReason], list[str]]:
    """Layer 4B: Dual-LLS opposite-corner averaging & 3-axis IMU pitch/roll tilt gate."""
    reasons: list[RejectionReason] = []
    notes: list[str] = []
    pts = sorted(packets, key=lambda p: p.ts)
    win = [p for p in pts if candidate.start_ts - timedelta(minutes=3) <= p.ts <= candidate.end_ts + timedelta(minutes=3)]

    # 1. 3-Axis IMU / Inclinometer Pitch-Roll Gate
    if hw.has_imu_tilt:
        tilts = [
            max(abs(p.pitch_deg or 0.0), abs(p.roll_deg or 0.0))
            for p in win
            if p.pitch_deg is not None or p.roll_deg is not None
        ]
        if tilts:
            max_tilt = round(max(tilts), 1)
            metrics.max_imu_tilt_deg = max_tilt
            if max_tilt > hw.max_safe_tilt_deg:
                reasons.append(RejectionReason.HARDWARE_IMU_TILT_VETO)
                notes.append(
                    f"IMU chassis tilt {max_tilt:.1f}° exceeds safe threshold ({hw.max_safe_tilt_deg:.1f}°) — "
                    f"slope displacement vetoed at hardware layer."
                )

    # 2. Dual-LLS Opposite-Corner Virtual Averaging & Divergence Check
    if hw.has_dual_lls:
        pre_dual = [
            p for p in pts
            if candidate.start_ts - timedelta(minutes=15) <= p.ts < candidate.start_ts
            and p.probe1_l is not None and p.probe2_l is not None
        ]
        post_dual = [
            p for p in pts
            if candidate.end_ts <= p.ts <= candidate.end_ts + timedelta(minutes=15)
            and p.probe1_l is not None and p.probe2_l is not None
        ]
        if pre_dual and post_dual:
            p1_pre = float(median([p.probe1_l for p in pre_dual if p.probe1_l is not None]))
            p2_pre = float(median([p.probe2_l for p in pre_dual if p.probe2_l is not None]))
            p1_post = float(median([p.probe1_l for p in post_dual if p.probe1_l is not None]))
            p2_post = float(median([p.probe2_l for p in post_dual if p.probe2_l is not None]))

            d1 = p1_pre - p1_post
            d2 = p2_pre - p2_post
            fused_drop = round((d1 + d2) / 2.0, 2)
            divergence = round(abs(d1 - d2), 2)
            metrics.dual_probe_fused_drop_l = fused_drop
            metrics.dual_probe_divergence_l = divergence

            # Classic tilt signature: one probe drops while opposite probe rises (high divergence, low fused mean drop)
            if divergence >= hw.max_dual_probe_divergence_l and fused_drop < 10.0:
                reasons.append(RejectionReason.HARDWARE_DUAL_LLS_DIVERGENCE)
                notes.append(
                    f"Dual-LLS opposite-corner tilt detected (Probe1 Δ={-d1:+.1f} L, Probe2 Δ={-d2:+.1f} L, "
                    f"fused net drop only {fused_drop:.1f} L)."
                )

    return reasons, notes
