"""Layer 2: Unified Single Source of Truth Gate (normalizes ALL upstream & live drain alerts)."""
from __future__ import annotations

from datetime import datetime
from typing import Iterable, Optional

from .layer1_physics import PhysicsConfig, evaluate_layer1_physics, measure_physics
from .layer4_adaptive import AdaptiveNoiseCalibrator, evaluate_layer4b_hardware
from .models import (
    AlertState,
    CheckResult,
    DrainCandidate,
    FuelPacket,
    HardwareCapability,
    RejectionReason,
)


class UnifiedDrainGate:
    """Layer 2: Routes every candidate alert (upstream Omnicomm/Beta OR live chart) through ONE gate.

    Scoring model (0..100):
    - Starts at 60 base points for a plausible fuel drop.
    - +20 if Engine OFF / parked (`ignition_on_ratio <= 0.15`).
    - +10 if completely stationary (`gps_displacement_m <= 10 m`).
    - +10 if clean pre & post shelves (`pre_jitter <= 5 L` and `post_jitter <= 5 L`).
    - +10 if survived >= 30 min with < 20% rebound.
    - -25 if Engine ON / unknown ignition while jittery (`pre_jitter > 8 L`).
    - Hard veto (score -> 0..20, state -> NULLIFIED_*) if ANY Layer 1 / 4A / 4B invariant fails.
    """

    def __init__(
        self,
        *,
        physics_cfg: Optional[PhysicsConfig] = None,
        calibrator: Optional[AdaptiveNoiseCalibrator] = None,
        immediate_confirm_score: int = 75,
    ) -> None:
        self.physics_cfg = physics_cfg or PhysicsConfig()
        self.calibrator = calibrator or AdaptiveNoiseCalibrator()
        self.immediate_confirm_score = immediate_confirm_score

    def evaluate(
        self,
        candidate: DrainCandidate,
        packets: Iterable[FuelPacket],
        *,
        checkpoint_label: str = "T+0",
        rebound_window_min: int = 0,
        checked_at: Optional[datetime] = None,
        hw: Optional[HardwareCapability] = None,
    ) -> CheckResult:
        pts = list(packets)
        now = checked_at or candidate.end_ts
        hw = hw or HardwareCapability()

        metrics = measure_physics(
            candidate,
            pts,
            rebound_window_min=rebound_window_min,
            cfg=self.physics_cfg,
        )

        # Layer 1 — Universal Laws of Physics
        reasons, notes = evaluate_layer1_physics(candidate, metrics, cfg=self.physics_cfg)

        # Layer 4B — Dual-LLS & IMU Tilt Hardware Fusion (if equipped)
        r4b, n4b = evaluate_layer4b_hardware(candidate, pts, hw, metrics)
        reasons.extend(r4b)
        notes.extend(n4b)

        # Layer 4A — Self-Calibrating Per-Machine Working Slosh Floor
        r4a, n4a = self.calibrator.evaluate_layer4a(candidate, metrics)
        reasons.extend(r4a)
        notes.extend(n4a)

        # Deduplicate preserving order
        reasons = list(dict.fromkeys(reasons))

        if reasons:
            is_bounce = (
                RejectionReason.BOUNCE_BACK_RECOVERY in reasons
                or RejectionReason.EOD_RECONCILIATION_RECOVERY in reasons
            )
            state = (
                AlertState.NULLIFIED_BOUNCE_BACK
                if (checkpoint_label != "T+0" and is_bounce)
                else AlertState.NULLIFIED_IN_ROUTE
            )
            score = max(0, 20 - 5 * (len(reasons) - 1))
            return CheckResult(
                checkpoint_label=checkpoint_label,
                checked_at=now,
                state=state,
                confidence_score=score,
                reasons=reasons,
                explanation=" | ".join(notes),
                metrics=metrics,
            )

        # Compute clean confidence score (0..100)
        score = 60
        is_parked_off = metrics.ignition_on_ratio is not None and metrics.ignition_on_ratio <= 0.15
        if is_parked_off:
            score += 20
        elif metrics.ignition_on_ratio is None or metrics.ignition_on_ratio >= 0.5:
            if metrics.pre_jitter_l > 8.0:
                score -= 20
            else:
                score -= 5

        if metrics.gps_displacement_m <= 10.0:
            score += 10
        if metrics.pre_jitter_l <= 5.0 and metrics.post_jitter_l <= 5.0:
            score += 10
        if rebound_window_min >= 30 and metrics.rebound_pct < 20.0:
            score += 10
        if rebound_window_min >= 90 and metrics.rebound_pct < 25.0:
            score += 5

        score = max(0, min(100, score))

        if checkpoint_label == "EOD":
            state = AlertState.CONFIRMED_FINAL
            exp = (
                f"Survived full EOD reconciliation ({metrics.net_drop_l:.1f} L net drop, "
                f"rebound only {metrics.rebound_pct:.0f}%, disp {metrics.gps_displacement_m:.1f} m)."
            )
        elif score >= self.immediate_confirm_score:
            state = AlertState.CONFIRMED_PROVISIONAL
            exp = (
                f"High-confidence drain ({score}/100): {candidate.volume_l:.1f} L over "
                f"{metrics.duration_sec:.0f}s ({metrics.implied_rate_lhr:.0f} L/hr), "
                f"stationary ({metrics.gps_displacement_m:.1f} m). Still monitored through 90m & EOD."
            )
        else:
            state = AlertState.HELD_FOR_RECHECK
            exp = (
                f"Borderline drop ({score}/100) held silently for bounce-back verification "
                f"(15/30/45/90 min): {candidate.volume_l:.1f} L, jitter ±{metrics.pre_jitter_l:.1f} L."
            )

        return CheckResult(
            checkpoint_label=checkpoint_label,
            checked_at=now,
            state=state,
            confidence_score=score,
            reasons=[],
            explanation=exp,
            metrics=metrics,
        )
