"""Pluggable state persistence (InMemoryStore + SQLiteStore) so 15/30/45/90m & EOD checkpoints survive restarts."""
from __future__ import annotations

import json
import sqlite3
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from typing import Any, Optional, Protocol

from .models import (
    AlertState,
    CheckResult,
    DrainCandidate,
    HardwareCapability,
    MachineNoiseProfile,
    PhysicsMetrics,
    RejectionReason,
    TrackedAlert,
)


def _dt_to_iso(dt: Optional[datetime]) -> Optional[str]:
    return dt.isoformat() if dt is not None else None


def _iso_to_dt(s: Optional[str]) -> Optional[datetime]:
    if not s:
        return None
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def serialize_tracked_alert(alert: TrackedAlert) -> dict[str, Any]:
    return {
        "candidate": {
            "alert_id": alert.candidate.alert_id,
            "asset_id": alert.candidate.asset_id,
            "asset_name": alert.candidate.asset_name,
            "asset_class": alert.candidate.asset_class,
            "start_ts": _dt_to_iso(alert.candidate.start_ts),
            "end_ts": _dt_to_iso(alert.candidate.end_ts),
            "volume_l": alert.candidate.volume_l,
            "source": alert.candidate.source,
            "address": alert.candidate.address,
            "raw_meta": alert.candidate.raw_meta,
        },
        "state": alert.state.value,
        "confidence_score": alert.confidence_score,
        "created_at": _dt_to_iso(alert.created_at),
        "next_checkpoint_idx": alert.next_checkpoint_idx,
        "next_recheck_at": _dt_to_iso(alert.next_recheck_at),
        "eod_verified": alert.eod_verified,
        "customer_notified": alert.customer_notified,
        "retraction_sent": alert.retraction_sent,
        "reasons": [r.value for r in alert.reasons],
        "latest_explanation": alert.latest_explanation,
        "latest_metrics": asdict(alert.latest_metrics),
        "history": [
            {
                "checkpoint_label": h.checkpoint_label,
                "checked_at": _dt_to_iso(h.checked_at),
                "state": h.state.value,
                "confidence_score": h.confidence_score,
                "reasons": [r.value for r in h.reasons],
                "explanation": h.explanation,
                "metrics": asdict(h.metrics),
            }
            for h in alert.history
        ],
    }


def deserialize_tracked_alert(d: dict[str, Any]) -> TrackedAlert:
    cd = d["candidate"]
    cand = DrainCandidate(
        alert_id=cd["alert_id"],
        asset_id=cd["asset_id"],
        asset_name=cd["asset_name"],
        asset_class=cd["asset_class"],
        start_ts=_iso_to_dt(cd["start_ts"]),  # type: ignore[arg-type]
        end_ts=_iso_to_dt(cd["end_ts"]),      # type: ignore[arg-type]
        volume_l=float(cd["volume_l"]),
        source=cd.get("source", "upstream_omnicomm"),
        address=cd.get("address", ""),
        raw_meta=cd.get("raw_meta") or {},
    )
    hist = [
        CheckResult(
            checkpoint_label=h["checkpoint_label"],
            checked_at=_iso_to_dt(h["checked_at"]),  # type: ignore[arg-type]
            state=AlertState(h["state"]),
            confidence_score=int(h["confidence_score"]),
            reasons=[RejectionReason(r) for r in h.get("reasons", [])],
            explanation=h.get("explanation", ""),
            metrics=PhysicsMetrics(**(h.get("metrics") or {})),
        )
        for h in d.get("history", [])
    ]
    return TrackedAlert(
        candidate=cand,
        state=AlertState(d["state"]),
        confidence_score=int(d["confidence_score"]),
        created_at=_iso_to_dt(d["created_at"]),  # type: ignore[arg-type]
        next_checkpoint_idx=int(d.get("next_checkpoint_idx", 0)),
        next_recheck_at=_iso_to_dt(d.get("next_recheck_at")),
        eod_verified=bool(d.get("eod_verified", False)),
        customer_notified=bool(d.get("customer_notified", False)),
        retraction_sent=bool(d.get("retraction_sent", False)),
        reasons=[RejectionReason(r) for r in d.get("reasons", [])],
        latest_explanation=d.get("latest_explanation", ""),
        latest_metrics=PhysicsMetrics(**(d.get("latest_metrics") or {})),
        history=hist,
    )


class StateStore(Protocol):
    """Pluggable storage protocol (implement for Postgres, MySQL, Redis, DynamoDB, etc.)."""

    def save_alert(self, alert: TrackedAlert) -> None: ...
    def get_alert(self, alert_id: str) -> Optional[TrackedAlert]: ...
    def list_alerts(self) -> list[TrackedAlert]: ...
    def save_profile(self, profile: MachineNoiseProfile) -> None: ...
    def get_profile(self, asset_id: str) -> Optional[MachineNoiseProfile]: ...
    def save_hardware(self, asset_id: str, hw: HardwareCapability) -> None: ...
    def get_hardware(self, asset_id: str) -> Optional[HardwareCapability]: ...


class InMemoryStore:
    """Zero-setup default store for tests, lambdas, and stateless batch runs."""

    def __init__(self) -> None:
        self._alerts: dict[str, TrackedAlert] = {}
        self._profiles: dict[str, MachineNoiseProfile] = {}
        self._hw: dict[str, HardwareCapability] = {}

    def save_alert(self, alert: TrackedAlert) -> None:
        self._alerts[alert.candidate.alert_id] = alert

    def get_alert(self, alert_id: str) -> Optional[TrackedAlert]:
        return self._alerts.get(alert_id)

    def list_alerts(self) -> list[TrackedAlert]:
        return list(self._alerts.values())

    def save_profile(self, profile: MachineNoiseProfile) -> None:
        self._profiles[profile.asset_id] = profile

    def get_profile(self, asset_id: str) -> Optional[MachineNoiseProfile]:
        return self._profiles.get(asset_id)

    def save_hardware(self, asset_id: str, hw: HardwareCapability) -> None:
        self._hw[asset_id] = hw

    def get_hardware(self, asset_id: str) -> Optional[HardwareCapability]:
        return self._hw.get(asset_id)


class SQLiteStore:
    """Drop-in zero-dependency persistent SQLite store for cron jobs, workers & HTTP sidecars."""

    def __init__(self, db_path: str | Path = "fuel_drain_guard.db") -> None:
        self.db_path = str(db_path)
        self._init_schema()

    def _conn(self) -> sqlite3.Connection:
        return sqlite3.connect(self.db_path)

    def _init_schema(self) -> None:
        with self._conn() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS dg_alerts (
                    alert_id TEXT PRIMARY KEY,
                    asset_id TEXT NOT NULL,
                    state TEXT NOT NULL,
                    next_recheck_at TEXT,
                    payload_json TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS dg_profiles (
                    asset_id TEXT PRIMARY KEY,
                    payload_json TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS dg_hardware (
                    asset_id TEXT PRIMARY KEY,
                    payload_json TEXT NOT NULL
                )
                """
            )

    def save_alert(self, alert: TrackedAlert) -> None:
        blob = json.dumps(serialize_tracked_alert(alert))
        with self._conn() as conn:
            conn.execute(
                """
                INSERT INTO dg_alerts (alert_id, asset_id, state, next_recheck_at, payload_json)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(alert_id) DO UPDATE SET
                    state=excluded.state,
                    next_recheck_at=excluded.next_recheck_at,
                    payload_json=excluded.payload_json
                """,
                (
                    alert.candidate.alert_id,
                    alert.candidate.asset_id,
                    alert.state.value,
                    _dt_to_iso(alert.next_recheck_at),
                    blob,
                ),
            )

    def get_alert(self, alert_id: str) -> Optional[TrackedAlert]:
        with self._conn() as conn:
            row = conn.execute("SELECT payload_json FROM dg_alerts WHERE alert_id = ?", (alert_id,)).fetchone()
        return deserialize_tracked_alert(json.loads(row[0])) if row else None

    def list_alerts(self) -> list[TrackedAlert]:
        with self._conn() as conn:
            rows = conn.execute("SELECT payload_json FROM dg_alerts").fetchall()
        return [deserialize_tracked_alert(json.loads(r[0])) for r in rows]

    def save_profile(self, profile: MachineNoiseProfile) -> None:
        d = asdict(profile)
        d["updated_at"] = _dt_to_iso(profile.updated_at)
        with self._conn() as conn:
            conn.execute(
                """
                INSERT INTO dg_profiles (asset_id, payload_json) VALUES (?, ?)
                ON CONFLICT(asset_id) DO UPDATE SET payload_json=excluded.payload_json
                """,
                (profile.asset_id, json.dumps(d)),
            )

    def get_profile(self, asset_id: str) -> Optional[MachineNoiseProfile]:
        with self._conn() as conn:
            row = conn.execute("SELECT payload_json FROM dg_profiles WHERE asset_id = ?", (asset_id,)).fetchone()
        if not row:
            return None
        d = json.loads(row[0])
        d["updated_at"] = _iso_to_dt(d.get("updated_at"))
        return MachineNoiseProfile(**d)

    def save_hardware(self, asset_id: str, hw: HardwareCapability) -> None:
        with self._conn() as conn:
            conn.execute(
                """
                INSERT INTO dg_hardware (asset_id, payload_json) VALUES (?, ?)
                ON CONFLICT(asset_id) DO UPDATE SET payload_json=excluded.payload_json
                """,
                (asset_id, json.dumps(asdict(hw))),
            )

    def get_hardware(self, asset_id: str) -> Optional[HardwareCapability]:
        with self._conn() as conn:
            row = conn.execute("SELECT payload_json FROM dg_hardware WHERE asset_id = ?", (asset_id,)).fetchone()
        return HardwareCapability(**json.loads(row[0])) if row else None
