# `fuel-drain-guard`

**4-Layer Physics-First, Self-Calibrating & Multi-Checkpoint Fuel Drain Alert Interceptor (Layers 1 + 2 + 3 + 4A + 4B)**

A zero-dependency, pip-installable Python package designed to sit directly in front of **Omnicomm Online / Cognecto Beta** drain alerts — intercepting every alert the instant it pops (`T+0`), nullifying physically impossible alerts in-route, scheduling automatic bounce-back verification at **`T+15m → T+30m → T+45m → T+90m`**, and running an **End-of-Day (EOD) reconciliation sweep** so zero false bounce-back alerts survive into customer reports.

---

## Why Omnicomm's Built-in Settings Alone Do Not Eliminate Quarry False Drains

| Capability | Omnicomm LLS / Online Built-In | `fuel-drain-guard` (This Package) |
|---|---|---|
| **Short-window digital smoothing** | Yes — `Filtration Rating` (`Weak/Medium/Strong/Maximum`) in Omnicomm Configurator | Respects filtered telemetry & enforces shelf-stability physics |
| **Minimum drain volume & duration** | Yes — configurable, but easily bypassed if misconfigured or raw-packet triggered (e.g., `7s` `-20.8 L` spikes) | **Layer 1 Hard Hydraulics Gate:** enforces `≥ 45s` duration and `≤ 2,500 L/hr` physical pump ceiling |
| **Drain while moving** | Relies on tracker `speed` & `ignition` — **breaks when `latestSpeed: null` or cutoff voltage is wrong!** | **Layer 1 True GPS Physics:** computes Haversine displacement (`m`) + quarry ramp **`Δaltitude`** directly from lat/lon/alt |
| **15 / 30 / 45 / 90 min & EOD Bounce-Back Retraction** | **No** — Omnicomm only evaluates a narrow ~3–5 min window; if an excavator stays tilted on a quarry bench for 25–60 min and then returns to level ground (`+23 L` recovery), Omnicomm **never retracts** the false alert | **Layer 3 Stateful Scheduler:** intercepts at `T+0`, rechecks at `T+15m, T+30m, T+45m, T+90m`, and runs an **EOD sweep** — auto-nullifying & retracting any `≥ 60%` recovery |
| **Self-Calibrating Per-Machine Noise Floor** | **No** — static per-vehicle thresholds require manual field tuning | **Layer 4A:** auto-computes 14-day rolling `p95` working slosh per machine (`Engine ON`), while keeping **`Engine OFF` parked threshold strict (`12–15 L`)** |
| **Dual-LLS & 3-Axis IMU Tilt Hardware Fusion** | Optional paid setup in Omnicomm / terminal | **Layer 4B:** natively fuses Dual-LLS opposite-corner divergence and IMU `pitch/roll > 8°` veto when hardware channels are present |

---

## Installation & Deployment (Every Environment)

### 1. Python Backend (FastAPI, Django, Celery, Airflow, AWS Lambda)
Install directly from the built wheel (zero external dependencies):
```bash
pip install dist/fuel_drain_guard-1.0.0-py3-none-any.whl
```
Use `SQLiteStore("drain_guard.db")` (included) or implement the 7-method `StateStore` protocol for Postgres/MySQL/Redis so `T+15/30/45/90m` & EOD checkpoints survive restarts.

### 2. Non-Python Backend (Java / Spring Boot / Node.js / Go / PHP) — HTTP Sidecar
Run the zero-dependency built-in HTTP microservice:
```bash
fuel-drain-guard-server --host 0.0.0.0 --port 8787 --db drain_guard.db
```
Or via Docker:
```bash
docker build -t fuel-drain-guard ./fuel_drain_guard
docker run -d -p 8787:8787 -v drain_guard_data:/data fuel-drain-guard
```
**REST Endpoints:**
- `POST /v1/alerts/intercept` — Instant `T+0` interception (`NULLIFIED_IN_ROUTE` / `HELD_FOR_RECHECK` / `CONFIRMED_PROVISIONAL`)
- `POST /v1/alerts/recheck` — Run `T+15m / T+30m / T+45m / T+90m` bounce-back check
- `POST /v1/eod/reconcile` — End-of-Day sweep across all open alerts
- `POST /v1/machines/calibrate` — Layer 4A 14-day working slosh auto-calibration
- `POST /v1/machines/hardware` — Layer 4B Dual-LLS / IMU tilt registration
- `POST /v1/machines/feedback` — Operator verdict closed-loop feedback
- `GET /v1/alerts` & `GET /health`

### 3. Batch / CLI Replay
```bash
fuel-drain-guard alerts_bundle.json
```

---

## Quick Integration (Real-Time Webhook + 15/30/45/90m Cron + EOD Sweep)

```python
from datetime import datetime, timezone
from fuel_drain_guard import (
    DrainGuardEngine,
    DrainCandidate,
    FuelPacket,
    HardwareCapability,
)

def send_whatsapp_alert(alert):
    print(f"[SEND TO CUSTOMER] {alert.candidate.asset_name}: -{alert.candidate.volume_l} L")

def retract_false_alert(alert, check):
    print(f"[AUTO-RETRACTED at {check.checkpoint_label}] {alert.candidate.alert_id}: {check.explanation}")

engine = DrainGuardEngine(
    checkpoints_min=(15, 30, 45, 90),
    on_notify_customer=send_whatsapp_alert,
    on_retract_alert=retract_false_alert,
)

# Layer 4A: Calibrate rolling 14-day working slosh floor once per day
engine.calibrate_machine("70906", "excavator", history_14d_packets)

# Layer 4B (optional): Register Dual-LLS or IMU tilt hardware if fitted
engine.register_hardware("70906", HardwareCapability(has_dual_lls=False, has_imu_tilt=False))

# 1. Intercept alert the instant it pops (T+0)
tracked = engine.on_alert_popped(candidate, live_packets)
# -> NULLIFIED_IN_ROUTE | HELD_FOR_RECHECK | CONFIRMED_PROVISIONAL

# 2. Run every 5 min via Celery/Cron to evaluate due 15/30/45/90m checkpoints
engine.recheck_due(fetch_packets_for_asset, now=datetime.now(timezone.utc))

# 3. Run at End of Day (e.g., 23:55 IST) to nullify any slow bounce-backs
engine.run_eod_reconciliation(full_day_packets_by_asset, eod_ts=eod_dt)
```

---

## Alert State Machine

```text
Alert Pops (T+0)
  ├── Fails Layer 1 Physics / GPS Ramp / Layer 4A Slosh / Layer 4B IMU-DualLLS
  │     └──▶ NULLIFIED_IN_ROUTE  (Blocked before customer ever sees it)
  ├── High Confidence (Score ≥ 75: Parked + Engine OFF + Clean Shelf)
  │     └──▶ CONFIRMED_PROVISIONAL (Customer notified; STILL monitored at 15/30/45/90m + EOD)
  └── Borderline (Engine ON / Active Quarry)
        └──▶ HELD_FOR_RECHECK (Held silently; promoted at T+30m only if zero rebound)

Scheduled Rechecks (T+15m → T+30m → T+45m → T+90m) & End-of-Day Sweep
  ├── Fuel bounces back ≥ 60% (no refuel) ──▶ NULLIFIED_BOUNCE_BACK (Auto-retracted!)
  └── Survives all checkpoints + EOD       ──▶ CONFIRMED_FINAL (Locked in daily loss report)
```
