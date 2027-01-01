"""Unified DrainGuardEngine orchestrating Layers 1 + 2 + 3 + 4A + 4B with pluggable persistence."""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Callable, Iterable, Optional, Sequence

from .layer1_physics import PhysicsConfig
from .layer2_gate import UnifiedDrainGate
from .layer3_scheduler import DEFAULT_CHECKPOINTS_MIN, DrainAlertScheduler
from .layer4_adaptive import AdaptiveNoiseCalibrator
from .models import (
    DrainCandidate,
    FuelPacket,
    HardwareCapability,
    MachineNoiseProfile,
    TrackedAlert,
)
from .storage import InMemoryStore, StateStore


class DrainGuardEngine:
    """High-level plug-and-play engine combining Layers 1 + 2 + 3 + 4A + 4B.

    Works in ANY environment:
    - Embedded Python (FastAPI, Django, Celery, Airflow, AWS Lambda) with InMemoryStore or SQLiteStore
    - Custom DB store (implement `StateStore` for Postgres / MySQL / Redis)
    - Standalone HTTP sidecar (`fuel-drain-guard-server`) or Docker container for Java / Node / Go backends
    """

    def __init__(
        self,
        *,
        physics_cfg: Optional[PhysicsConfig] = None,
        checkpoints_min: Sequence[int] = DEFAULT_CHECKPOINTS_MIN,
        promote_held_at_min: int = 30,
        immediate_confirm_score: int = 75,
        on_notify_customer: Optional[Callable[[TrackedAlert], None]] = None,
        on_retract_alert: Optional[Callable[[TrackedAlert, object], None]] = None,
        store: Optional[StateStore] = None,
    ) -> None:
        self.store: StateStore = store or InMemoryStore()
        self.calibrator = AdaptiveNoiseCalibrator()
        self.gate = UnifiedDrainGate(
            physics_cfg=physics_cfg or PhysicsConfig(),
            calibrator=self.calibrator,
            immediate_confirm_score=immediate_confirm_score,
        )
        self.scheduler = DrainAlertScheduler(
            self.gate,
            checkpoints_min=checkpoints_min,
            promote_held_at_min=promote_held_at_min,
            on_notify_customer=on_notify_customer,
            on_retract_alert=on_retract_alert,
            store=self.store,
        )

    def _sync_profile_from_store(self, asset_id: str, asset_class: str) -> None:
        stored = self.store.get_profile(asset_id)
        if stored is not None:
            self.calibrator._profiles[asset_id] = stored
        else:
            self.calibrator.get_profile(asset_id, asset_class)

    def register_hardware(self, asset_id: str, hw: HardwareCapability) -> None:
        """Layer 4B: Register dual-LLS and/or 3-axis IMU tilt capability for a specific asset."""
        self.store.save_hardware(asset_id, hw)

    def get_hardware(self, asset_id: str) -> Optional[HardwareCapability]:
        return self.store.get_hardware(asset_id)

    def calibrate_machine(
        self,
        asset_id: str,
        asset_class: str,
        history_packets: Iterable[FuelPacket],
        *,
        now: Optional[datetime] = None,
    ) -> MachineNoiseProfile:
        """Layer 4A: Auto-calibrate rolling 14-day working slosh floor and persist to store."""
        self._sync_profile_from_store(asset_id, asset_class)
        prof = self.calibrator.calibrate_from_history(asset_id, asset_class, history_packets, now=now)
        self.store.save_profile(prof)
        return prof

    def record_feedback(self, asset_id: str, confirmed_theft: bool) -> MachineNoiseProfile:
        """Layer 4A: Feed operator case verdict back into the persisted asset profile."""
        self._sync_profile_from_store(asset_id, "excavator")
        prof = self.calibrator.record_operator_verdict(asset_id, confirmed_theft=confirmed_theft)
        self.store.save_profile(prof)
        return prof

    def on_alert_popped(
        self,
        candidate: DrainCandidate,
        packets: Iterable[FuelPacket],
        *,
        now: Optional[datetime] = None,
    ) -> TrackedAlert:
        """Intercept an alert the instant it pops (T+0) and either nullify in-route, hold, or notify."""
        self._sync_profile_from_store(candidate.asset_id, candidate.asset_class)
        return self.scheduler.intercept(
            candidate,
            packets,
            now=now,
            hw=self.store.get_hardware(candidate.asset_id),
        )

    def recheck_alert(
        self,
        alert_id: str,
        packets: Iterable[FuelPacket],
        *,
        now: Optional[datetime] = None,
    ) -> TrackedAlert:
        """Manually advance a single tracked alert to its next 15/30/45/90m checkpoint."""
        existing = self.store.get_alert(alert_id)
        if existing is None:
            raise KeyError(f"Unknown alert_id: {alert_id}")
        self._sync_profile_from_store(existing.candidate.asset_id, existing.candidate.asset_class)
        return self.scheduler.recheck_alert(
            alert_id,
            packets,
            now=now,
            hw=self.store.get_hardware(existing.candidate.asset_id),
        )

    def recheck_due(
        self,
        packets_fetcher: Callable[[str], Sequence[FuelPacket]],
        *,
        now: datetime,
    ) -> list[TrackedAlert]:
        """Run all due 15/30/45/90-minute bounce-back checks."""
        updated: list[TrackedAlert] = []
        for alert in self.scheduler.get_due_alerts(now):
            pts = packets_fetcher(alert.candidate.asset_id)
            updated.append(self.recheck_alert(alert.candidate.alert_id, pts, now=now))
        return updated

    def run_eod_reconciliation(
        self,
        packets_by_asset: dict[str, Sequence[FuelPacket]],
        *,
        eod_ts: datetime,
    ) -> list[TrackedAlert]:
        """End-of-Day sweep: nullify any late bounce-backs and lock true drains as CONFIRMED_FINAL."""
        hw_map: dict[str, HardwareCapability] = {}
        for a in self.store.list_alerts():
            self._sync_profile_from_store(a.candidate.asset_id, a.candidate.asset_class)
            hw = self.store.get_hardware(a.candidate.asset_id)
            if hw is not None:
                hw_map[a.candidate.asset_id] = hw
        return self.scheduler.run_eod_sweep(
            packets_by_asset,
            eod_ts=eod_ts,
            hw_by_asset=hw_map,
        )

    def evaluate_full_lifecycle(
        self,
        candidate: DrainCandidate,
        full_day_packets: Sequence[FuelPacket],
        *,
        eod_ts: Optional[datetime] = None,
    ) -> TrackedAlert:
        """Simulate T+0 -> T+15m -> T+30m -> T+45m -> T+90m -> EOD sequentially on historical data."""
        pts = sorted(full_day_packets, key=lambda p: p.ts)
        t0_pts = [p for p in pts if p.ts <= candidate.end_ts + timedelta(minutes=2)]
        tracked = self.on_alert_popped(candidate, t0_pts, now=candidate.end_ts)

        for m in self.scheduler.checkpoints_min:
            if tracked.is_nullified:
                break
            ckpt_ts = candidate.end_ts + timedelta(minutes=m)
            ckpt_pts = [p for p in pts if p.ts <= ckpt_ts]
            tracked = self.recheck_alert(candidate.alert_id, ckpt_pts, now=ckpt_ts)

        if not tracked.is_nullified:
            final_ts = eod_ts or (pts[-1].ts if pts else candidate.end_ts + timedelta(hours=6))
            self.run_eod_reconciliation({candidate.asset_id: pts}, eod_ts=final_ts)
            refreshed = self.store.get_alert(candidate.alert_id)
            if refreshed is not None:
                tracked = refreshed

        return tracked

    def list_alerts(self) -> list[TrackedAlert]:
        return self.store.list_alerts()

    def active_customer_alerts(self) -> list[TrackedAlert]:
        return [a for a in self.store.list_alerts() if a.is_active_for_customer]

    def nullified_alerts(self) -> list[TrackedAlert]:
        return [a for a in self.store.list_alerts() if a.is_nullified]
