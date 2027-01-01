"""Core typed data models for fuel-drain-guard (Layers 1, 2, 3, 4A & 4B)."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Any, Optional


class AlertState(str, Enum):
    """Lifecycle state of an intercepted fuel drain alert."""

    NULLIFIED_IN_ROUTE = "NULLIFIED_IN_ROUTE"         # Rejected immediately at T+0 (physics / motion / hardware veto)
    HELD_FOR_RECHECK = "HELD_FOR_RECHECK"             # Deferred silently pending 15/30/45/90m bounce-back check
    CONFIRMED_PROVISIONAL = "CONFIRMED_PROVISIONAL"   # High-confidence alert sent, still monitored through 90m/EOD
    NULLIFIED_BOUNCE_BACK = "NULLIFIED_BOUNCE_BACK"   # Auto-retracted at 15/30/45/90m or EOD after fuel recovered
    CONFIRMED_FINAL = "CONFIRMED_FINAL"               # Survived all checkpoints + EOD sweep (true fuel loss)


class RejectionReason(str, Enum):
    NONE = "NONE"
    IMPOSSIBLE_DURATION = "IMPOSSIBLE_DURATION"
    IMPOSSIBLE_HYDRAULIC_RATE = "IMPOSSIBLE_HYDRAULIC_RATE"
    ACTIVE_MOVEMENT_DISPLACEMENT = "ACTIVE_MOVEMENT_DISPLACEMENT"
    RAMP_ALTITUDE_TILT = "RAMP_ALTITUDE_TILT"
    BOUNCE_BACK_RECOVERY = "BOUNCE_BACK_RECOVERY"
    UNSTABLE_SLOSH_WAVE = "UNSTABLE_SLOSH_WAVE"
    BELOW_ADAPTIVE_SLOSH_FLOOR = "BELOW_ADAPTIVE_SLOSH_FLOOR"
    HARDWARE_IMU_TILT_VETO = "HARDWARE_IMU_TILT_VETO"
    HARDWARE_DUAL_LLS_DIVERGENCE = "HARDWARE_DUAL_LLS_DIVERGENCE"
    EOD_RECONCILIATION_RECOVERY = "EOD_RECONCILIATION_RECOVERY"
    BELOW_MIN_VOLUME = "BELOW_MIN_VOLUME"


@dataclass(frozen=True)
class FuelPacket:
    """Single time-ordered fuel telemetry reading (with optional dual-LLS & IMU channels)."""

    ts: datetime
    fuel_l: float
    ignition: Optional[int] = None           # 1 = ON, 0 = OFF, None = unknown/unreliable
    lat: Optional[float] = None
    lon: Optional[float] = None
    alt_m: Optional[float] = None
    speed_kph: Optional[float] = None
    # Layer 4B optional hardware channels
    probe1_l: Optional[float] = None         # Primary LLS channel (if dual-LLS installed)
    probe2_l: Optional[float] = None         # Opposite-corner LLS channel (if dual-LLS installed)
    pitch_deg: Optional[float] = None        # 3-axis IMU pitch angle (degrees)
    roll_deg: Optional[float] = None         # 3-axis IMU roll angle (degrees)


@dataclass(frozen=True)
class DrainCandidate:
    """Raw drain alert popped by Omnicomm Online, Cognecto Beta, or a live chart detector."""

    alert_id: str
    asset_id: str
    asset_name: str
    asset_class: str                         # e.g. "excavator", "dozer", "tipper", "loader", "dg"
    start_ts: datetime
    end_ts: datetime
    volume_l: float
    source: str = "upstream_omnicomm"        # "upstream_omnicomm" | "live_chart" | "webhook"
    address: str = ""
    raw_meta: dict[str, Any] = field(default_factory=dict)

    @property
    def duration_sec(self) -> float:
        return max(0.0, (self.end_ts - self.start_ts).total_seconds())


@dataclass
class MachineNoiseProfile:
    """Layer 4A: Self-calibrating per-machine rolling slosh floor & feedback stats."""

    asset_id: str
    asset_class: str = "excavator"
    sample_days: int = 0
    working_p95_slosh_l: float = 0.0         # Rolling 14-day p95 5-min dip amplitude while Engine ON
    working_p99_slosh_l: float = 0.0
    adaptive_engine_on_min_l: float = 20.0   # Dynamic Engine-ON floor: max(class_min, 1.35 * p95)
    parked_engine_off_min_l: float = 12.0    # Always kept strict when parked & Engine OFF!
    false_positive_count: int = 0
    confirmed_theft_count: int = 0
    updated_at: Optional[datetime] = None


@dataclass
class HardwareCapability:
    """Layer 4B: Hardware configuration for an asset (single-LLS vs dual-LLS / IMU tilt)."""

    has_dual_lls: bool = False
    has_imu_tilt: bool = False
    max_safe_tilt_deg: float = 8.0           # Suppress drain if pitch/roll > 8 deg
    max_dual_probe_divergence_l: float = 15.0  # Opposite-corner divergence indicates tank tilt


@dataclass
class PhysicsMetrics:
    """Quantified Layer 1 + 4B forensic measurements for full audit explainability."""

    duration_sec: float = 0.0
    implied_rate_lhr: float = 0.0
    pre_median_l: Optional[float] = None
    post_median_l: Optional[float] = None
    post_min_l: Optional[float] = None
    net_drop_l: float = 0.0
    pre_jitter_l: float = 0.0
    post_jitter_l: float = 0.0
    gps_displacement_m: float = 0.0
    altitude_delta_m: float = 0.0
    max_gps_speed_kph: float = 0.0
    ignition_on_ratio: Optional[float] = None
    rebound_l: float = 0.0
    rebound_pct: float = 0.0
    rebound_window_min: int = 0
    refuel_detected_after: bool = False
    max_imu_tilt_deg: Optional[float] = None
    dual_probe_divergence_l: Optional[float] = None
    dual_probe_fused_drop_l: Optional[float] = None


@dataclass
class CheckResult:
    """Single checkpoint evaluation record (T+0, T+15m, T+30m, T+45m, T+90m, or EOD)."""

    checkpoint_label: str                    # "T+0", "T+15m", "T+30m", "T+45m", "T+90m", "EOD"
    checked_at: datetime
    state: AlertState
    confidence_score: int                    # 0..100
    reasons: list[RejectionReason] = field(default_factory=list)
    explanation: str = ""
    metrics: PhysicsMetrics = field(default_factory=PhysicsMetrics)


@dataclass
class TrackedAlert:
    """Stateful alert managed across T+0 interception -> 15/30/45/90m rechecks -> EOD sweep."""

    candidate: DrainCandidate
    state: AlertState
    confidence_score: int
    created_at: datetime
    next_checkpoint_idx: int = 0             # Index into (15, 30, 45, 90)
    next_recheck_at: Optional[datetime] = None
    eod_verified: bool = False
    customer_notified: bool = False
    retraction_sent: bool = False
    reasons: list[RejectionReason] = field(default_factory=list)
    latest_explanation: str = ""
    latest_metrics: PhysicsMetrics = field(default_factory=PhysicsMetrics)
    history: list[CheckResult] = field(default_factory=list)

    @property
    def is_nullified(self) -> bool:
        return self.state in (AlertState.NULLIFIED_IN_ROUTE, AlertState.NULLIFIED_BOUNCE_BACK)

    @property
    def is_active_for_customer(self) -> bool:
        return self.state in (AlertState.CONFIRMED_PROVISIONAL, AlertState.CONFIRMED_FINAL)
