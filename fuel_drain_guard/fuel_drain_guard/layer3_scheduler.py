"""Layer 3: Real-Time Interceptor + Multi-Stage Bounce-Back Scheduler (T+15m, T+30m, T+45m, T+90m, EOD)."""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Callable, Iterable, Optional, Sequence

from .layer2_gate import UnifiedDrainGate
from .models import (
    AlertState,
    CheckResult,
    DrainCandidate,
    FuelPacket,
    HardwareCapability,
    RejectionReason,
    TrackedAlert,
)
from .storage import InMemoryStore, StateStore

DEFAULT_CHECKPOINTS_MIN: tuple[int, ...] = (15, 30, 45, 90)


class DrainAlertScheduler:
    """Layer 3 stateful interceptor managing alerts from T+0 through 15/30/45/90m & End-of-Day sweep.

    Lifecycle:
    1. `intercept(candidate, packets)` runs the instant an alert pops (T+0):
       - Fails physics/motion/hardware? -> `NULLIFIED_IN_ROUTE` immediately (never reaches customer!).
       - High-confidence parked drain? -> `CONFIRMED_PROVISIONAL` (customer notified, still scheduled for 15/30/45/90m + EOD).
       - Borderline (Engine ON / quarry)? -> `HELD_FOR_RECHECK` silently (customer NOT spammed while waiting!).
    2. `recheck_alert(alert_id, packets, now)` runs at `T+15m`, `T+30m`, `T+45m`, `T+90m`:
       - If fuel bounces back (>= 60% recovery without a refuel) -> `NULLIFIED_BOUNCE_BACK`!
         (If customer had received a provisional alert, triggers `on_retract` callback automatically.)
       - If a `HELD_FOR_RECHECK` alert survives `T+30m` with clean shelf and low rebound -> promotes to `CONFIRMED_PROVISIONAL`.
    3. `run_eod_sweep(day_packets_by_asset, now)` runs at End of Day:
       - Checks the entire remaining day after each alert (catching even slow 2–6 hr quarry bench recoveries!).
       - Nullifies any late bounce-back (`NULLIFIED_BOUNCE_BACK`) and seals true losses as `CONFIRMED_FINAL`.
    """

    def __init__(
        self,
        gate: UnifiedDrainGate,
        *,
        checkpoints_min: Sequence[int] = DEFAULT_CHECKPOINTS_MIN,
        promote_held_at_min: int = 30,
        on_notify_customer: Optional[Callable[[TrackedAlert], None]] = None,
        on_retract_alert: Optional[Callable[[TrackedAlert, CheckResult], None]] = None,
        store: Optional[StateStore] = None,
    ) -> None:
        self.gate = gate
        self.checkpoints_min = tuple(sorted(set(int(m) for m in checkpoints_min)))
        self.promote_held_at_min = promote_held_at_min
        self.on_notify_customer = on_notify_customer
        self.on_retract_alert = on_retract_alert
        self.store: StateStore = store or InMemoryStore()

    @property
    def alerts(self) -> dict[str, TrackedAlert]:
        return {a.candidate.alert_id: a for a in self.store.list_alerts()}

    def intercept(
        self,
        candidate: DrainCandidate,
        packets: Iterable[FuelPacket],
        *,
        now: Optional[datetime] = None,
        hw: Optional[HardwareCapability] = None,
    ) -> TrackedAlert:
        """T+0 Real-time interception the moment an alert pops."""
        t_now = now or candidate.end_ts
        res = self.gate.evaluate(
            candidate,
            packets,
            checkpoint_label="T+0",
            rebound_window_min=0,
            checked_at=t_now,
            hw=hw,
        )

        next_at = (
            candidate.end_ts + timedelta(minutes=self.checkpoints_min[0])
            if (res.state not in (AlertState.NULLIFIED_IN_ROUTE, AlertState.NULLIFIED_BOUNCE_BACK) and self.checkpoints_min)
            else None
        )

        tracked = TrackedAlert(
            candidate=candidate,
            state=res.state,
            confidence_score=res.confidence_score,
            created_at=t_now,
            next_checkpoint_idx=0,
            next_recheck_at=next_at,
            reasons=list(res.reasons),
            latest_explanation=res.explanation,
            latest_metrics=res.metrics,
            history=[res],
        )

        if tracked.state == AlertState.CONFIRMED_PROVISIONAL:
            tracked.customer_notified = True
            if self.on_notify_customer:
                self.on_notify_customer(tracked)

        self.store.save_alert(tracked)
        return tracked

    def get_due_alerts(self, now: datetime) -> list[TrackedAlert]:
        """Return all non-nullified alerts whose next 15/30/45/90m checkpoint is due."""
        due: list[TrackedAlert] = []
        for a in self.store.list_alerts():
            if not a.is_nullified and a.next_recheck_at is not None and now >= a.next_recheck_at:
                due.append(a)
        return due

    def recheck_alert(
        self,
        alert_id: str,
        packets: Iterable[FuelPacket],
        *,
        now: Optional[datetime] = None,
        hw: Optional[HardwareCapability] = None,
    ) -> TrackedAlert:
        """Advance an alert through its next scheduled checkpoint (T+15m / T+30m / T+45m / T+90m)."""
        tracked = self.store.get_alert(alert_id)
        if tracked is None:
            raise KeyError(f"Unknown alert_id: {alert_id}")
        if tracked.is_nullified or tracked.next_checkpoint_idx >= len(self.checkpoints_min):
            return tracked

        win_min = self.checkpoints_min[tracked.next_checkpoint_idx]
        t_now = now or (tracked.candidate.end_ts + timedelta(minutes=win_min))
        res = self.gate.evaluate(
            tracked.candidate,
            packets,
            checkpoint_label=f"T+{win_min}m",
            rebound_window_min=win_min,
            checked_at=t_now,
            hw=hw,
        )

        tracked.history.append(res)
        tracked.confidence_score = res.confidence_score
        tracked.latest_metrics = res.metrics
        tracked.latest_explanation = res.explanation

        if res.state in (AlertState.NULLIFIED_IN_ROUTE, AlertState.NULLIFIED_BOUNCE_BACK):
            was_notified = tracked.customer_notified
            tracked.state = AlertState.NULLIFIED_BOUNCE_BACK
            tracked.reasons = list(res.reasons)
            tracked.next_recheck_at = None
            if was_notified and not tracked.retraction_sent:
                tracked.retraction_sent = True
                if self.on_retract_alert:
                    self.on_retract_alert(tracked, res)
            self.store.save_alert(tracked)
            return tracked

        # Promote HELD alert once it passes confirmation horizon without bouncing back
        if tracked.state == AlertState.HELD_FOR_RECHECK and win_min >= self.promote_held_at_min:
            if res.metrics.rebound_pct < 25.0:
                tracked.state = AlertState.CONFIRMED_PROVISIONAL
                if not tracked.customer_notified:
                    tracked.customer_notified = True
                    if self.on_notify_customer:
                        self.on_notify_customer(tracked)

        tracked.next_checkpoint_idx += 1
        if tracked.next_checkpoint_idx < len(self.checkpoints_min):
            next_m = self.checkpoints_min[tracked.next_checkpoint_idx]
            tracked.next_recheck_at = tracked.candidate.end_ts + timedelta(minutes=next_m)
        else:
            tracked.next_recheck_at = None

        self.store.save_alert(tracked)
        return tracked

    def run_eod_sweep(
        self,
        packets_by_asset: dict[str, Sequence[FuelPacket]],
        *,
        eod_ts: datetime,
        hw_by_asset: Optional[dict[str, HardwareCapability]] = None,
    ) -> list[TrackedAlert]:
        """End-of-Day sweep: inspects full remainder of day (up to 12h) to remove any late bounce-backs."""
        hw_by_asset = hw_by_asset or {}
        processed: list[TrackedAlert] = []
        for tracked in self.store.list_alerts():
            if tracked.is_nullified or tracked.eod_verified:
                continue
            pts = packets_by_asset.get(tracked.candidate.asset_id) or []
            elapsed_min = max(90, int((eod_ts - tracked.candidate.end_ts).total_seconds() // 60))
            res = self.gate.evaluate(
                tracked.candidate,
                pts,
                checkpoint_label="EOD",
                rebound_window_min=min(elapsed_min, 720),
                checked_at=eod_ts,
                hw=hw_by_asset.get(tracked.candidate.asset_id),
            )
            tracked.history.append(res)
            tracked.eod_verified = True
            tracked.next_recheck_at = None
            tracked.confidence_score = res.confidence_score
            tracked.latest_metrics = res.metrics
            tracked.latest_explanation = res.explanation

            if res.state in (AlertState.NULLIFIED_IN_ROUTE, AlertState.NULLIFIED_BOUNCE_BACK):
                was_notified = tracked.customer_notified
                tracked.state = AlertState.NULLIFIED_BOUNCE_BACK
                tracked.reasons = list(dict.fromkeys(list(res.reasons) + [RejectionReason.EOD_RECONCILIATION_RECOVERY]))
                if was_notified and not tracked.retraction_sent:
                    tracked.retraction_sent = True
                    if self.on_retract_alert:
                        self.on_retract_alert(tracked, res)
            else:
                tracked.state = AlertState.CONFIRMED_FINAL
                if not tracked.customer_notified:
                    tracked.customer_notified = True
                    if self.on_notify_customer:
                        self.on_notify_customer(tracked)
            self.store.save_alert(tracked)
            processed.append(tracked)
        return processed
