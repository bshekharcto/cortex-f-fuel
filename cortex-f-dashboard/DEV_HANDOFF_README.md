# Cortex-F | Fuel & Fleet Intelligence — Developer Integration Guide

> **Target:** Integration into `beta.cognecto.com` (Angular frontend + Spring Boot / Python backend) using **Cognecto Cortex Family Branding** (Light + Cortex-W Dark Mode).

---

## 1. Included Modules

| Path | Description |
|---|---|
| `cortex-f-dashboard/favicon.svg` | Cortex Family glowing hexagon favicon (Indigo → Amber fuel-pulse motif, sibling to Cortex-W). |
| `cortex-f-dashboard/login.html` | Exact Cortex-W split-screen **Sign In (`/login`)** wired to live `POST /api/cortex/auth/login` → `api.cognecto.com/api/auth/login`. |
| `cortex-f-dashboard/index.html` | **3-Page Cortex-F Shell**: **Dashboard (Fuel Analytics)**, **Command Center**, and **Fleet Map & Trips** with Cortex-W aligned dark-navy sidebar (auto-collapses on Map) and Light/Dark toggle. |
| `cortex-f-dashboard/map_module.js` | Standalone Leaflet **Fleet Map**, **3-Level Asset Tree** (`Site → Asset Class → Asset`), **Terrain/Satellite/Map** switcher, **Geofence Drawing Studio**, **Speed-Colored Haul Paths**, **Stop Hotspots**, **GPS-Snapped Refuel Pins**, **AI Trip Discovery**, **Human-in-the-Loop Feedback**, **AI Repo Tab**, and **Route Playback**. |
| `cortex-f-dashboard/tv.html` | **Full-Screen 3-Shift Control Room TV (`/tv`)**: 5 walk-by KPIs, India 3-Shift cards (`06–14 / 14–22 / 22–06 IST`), 8-Hour Head-to-Head Shift Pace Race, and auto-sizing 3s progress-bar Refill ETA & Alerts boards. |
| `cortex-f-dashboard/server.py` | Multi-tenant **FastAPI BFF** forwarding caller JWTs to 12 existing `api.cognecto.com` endpoints (zero live SQL or Timestream queries required at runtime) + AI Trip Discovery & Feedback Repository APIs. |
| `app/cognecto_client.py` | Async HTTPX client for `https://api.cognecto.com/api` with JWT login, decoding, and forwarding. |

---

## 2. Live Beta API Contract (Zero New SQL Required)

| Existing Beta Endpoint | Method | Used For |
|---|---|---|
| `/auth/login` | `POST` | Multi-user sign-in (`/login`) returning live Bearer JWT |
| `/site/` | `GET` | Site list for Asset Tree & geofence scoping |
| `/asset` | `GET` | Full equipment roster (`site → class → asset`) |
| `/asset/status-count` | `GET` | TV Monitor "Equipment Running Now" live count |
| `/map/asset-locations` | `GET` | Live GPS markers, speed, fuel level, status |
| `/map/geofence` | `GET` | Existing site mining/dump geofences |
| `/map/playback-route` | `GET` | Full-day GPS tracks (`?assetId=&playbackDate=YYYY-MM-DD`) for Speed Path, Stops & AI Trips |
| `/omnicomm/omnicomm-asset` | `GET` | Fuel-sensor equipment list & capacities |
| `/omnicomm/dashboard-summary` | `POST` | Fuel KPIs, Site Scorecard, Fleet Matrix, Class Benchmarks, 3-day burn rate |
| `/omnicomm/daily-consumption-breakdown` | `POST` | Daily fallback series |
| `/omnicomm/fuel-mileage-chart` | `POST` | Efficiency Variance buckets & Per-Class Scatter |
| `/omnicomm/fuel-events` | `GET` | Refuel/Drain events feed, TV shift refuels, GPS-snapped Map Refuel Pins |
| `/omnicomm/fuel-consumption-report` | `POST` | Daily Consumption vs. Refuel Trend & Command Center SMR/CMR ledger |
| `/omnicomm/chartData` | `POST` | High-res `Fuel Tank (in ltr)` + `Ignition ON/OFF` curves & TV 3-Shift hourly pace |

---

## 3. BFF Endpoints Implemented in `server.py`

- `POST /api/cortex/auth/login` — Live Beta login returning `{ token, userName, roles, sub, exp }`.
- `GET /api/cortex/wcl-fuel?startDate=&endDate=` — Parallel fan-out fuel analytics payload (scoped per JWT user).
- `GET /api/cortex/asset-curve?assetId=&startDate=&endDate=` — Downsampled high-res fuel + ignition transitions.
- `GET /api/cortex/tv-monitor` — 3-shift IST wallboard payload (30-min median anti-slosh burn, 8h pace race, refill ETA queue).
- `GET /api/cortex/map-fleet` — Live fleet tree, GPS markers, geofences, and 48h refuel overview.
- `GET / POST / DELETE /api/cortex/map-geofences` — Combined Beta + custom drawn geofences.
- `POST /api/cortex/map-trips` — Speed-coded path, stop hotspots, GPS-snapped refuels, and zero-config AI haul-cycle discovery.
- `GET /api/cortex/ai-trips/repo`, `POST /api/cortex/ai-trips/feedback/pattern`, `POST /api/cortex/ai-trips/feedback/trip`, `DELETE /api/cortex/ai-trips/repo/{id}` — Self-learning corridor repository with cross-equipment transfer learning.

---

## 4. Cortex Family Design Tokens

- **Fonts:** `Inter` (`tabular-nums`) + `JetBrains Mono` for IDs, timestamps, IMEIs, voltages, and ledgers.
- **Light Mode:** Canvas `#F6F8FC`, Surface `#FFFFFF`, Border `#E4E9F1`, Primary `#5B5CF6`, Sidebar `#111827` (hover/active `#1B2435`).
- **Dark Mode (Matched to Cortex-W):** Canvas/Header `#0B0F19`, Surface `#111827`, Inset `#0E1626`, Border `#1E293B`, Active `#5B5CF6`.
