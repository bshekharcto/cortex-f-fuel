# Cortex-F — Fuel & Fleet Intelligence

> **A Cognecto Cortex Family Product** — Companion to **Cortex-W (Water Intelligence)**, built with unified Cortex Family light & dark design tokens and powered 100% by live `api.cognecto.com` telemetry APIs.

---

## Key Modules

1. **Multi-Tenant Cortex Sign-In (`/login`)**
   - Cortex-W matched split-screen login page (`login.html`) authenticating directly against `POST https://api.cognecto.com/api/auth/login`.
   - Every API call forwards the signed-in user's live Bearer JWT with strict per-user cache isolation — works with any Cognecto Beta account.

2. **Fuel Analytics Dashboard (`/`)**
   - Dual **Liters + ₹ INR** KPIs with editable Indian diesel price benchmark (Nagpur, Chhindwara, Mumbai, Bhubaneswar, Delhi, or custom).
   - Interactive Mine Site Scorecard, Daily/Site/Class Consumption & Refuel Trend, Equipment Class Benchmarks, Top-6 Consumers, Efficiency Variance & Low-Fuel Watch, Live Fuel Events & Sensor Watch, unified Fleet Matrix, Per-Class Efficiency Scatter, Top-10 Spend Leaderboard, and Unified Single-Control Date Range Picker (`1D / 3D / 7D / 14D / 30D / Custom`).
   - Cortex-W aligned collapsible dark-navy sidebar + Light/Dark theme switcher.

3. **Equipment Sensor Command Center (`/`)**
   - Data-rich NOC console with searchable Equipment Directory, 8 live telemetry tiles, 24-field raw sensor spec matrix, tabbed daily SMR/CMR audit ledgers, and high-resolution `Fuel Tank (in ltr)` + `Ignition ON/OFF` curve with **Graph ⇄ Data** flip and CSV export.

4. **Live Fleet Map, Geofence Studio & Self-Learning AI Tipper Trips (`/`)**
   - **3-Level Asset Tree** (`Site → Asset Class → Asset`, collapsed cleanly at Asset Class level by default) with visibility checkboxes, search, and zoom-to-site.
   - **Terrain (default) / Satellite / Map** switcher with custom recognizable SVG equipment icons (Tipper, Excavator, Drill, Dozer, Grader, Water Tanker, Crane, Loader) and pulsing live speed badges.
   - **Geofence Drawing Studio** with 1-click mine presets (`50m Fuel`, `100m Crusher`, `150m Load`, `250m Dump`, `400m Bench`) + custom Polygon drawing alongside existing Beta geofences.
   - **Zero-Config AI Trip Discovery & Human-in-the-Loop Repository:** Clicking any equipment pulls full-day GPS tracks, auto-discovers repeating Load ↔ Dump haul corridors using dwell + turnaround heading reversal + loaded/empty speed physics, highlights speed color-coded haul roads (`< 8 km/h` slow/congestion, moderate, optimal, fast), stop hotspots, and exact GPS-snapped refuel pins, and learns from operator feedback (`✓ Confirm & Teach AI`, `⇄ Swap L↔D`, `✕ Not a Trip`, per-trip `👍`/`👎`) with fleet-wide transfer learning.

5. **Full-Screen 3-Shift Control Room TV Wallboard (`/tv`)**
   - 5 walk-by executive tiles (Running Now, Diesel Given, Hours Clicked, INR Spend, Next Refill ETA), **India 3-Shift Breakdown** (`S1: 06–14`, `S2: 14–22`, `S3: 22–06 IST`), **8-Hour Head-to-Head Shift Pace Race**, and auto-sizing 3-second progress-bar auto-flip Refill ETA & Live Alerts boards.

---

## Project Structure

```text
cortex-f-fuel/
├── app/
│   ├── cognecto_client.py      # Async HTTPX client with JWT login & forwarding
│   └── main.py                 # Standalone Cognecto REST gateway (/api/v1/*)
├── cortex-f-dashboard/
│   ├── favicon.svg             # Cortex-F hexagon fuel-pulse favicon
│   ├── login.html              # Cortex-W matched multi-user sign-in page (/login)
│   ├── index.html              # Fuel Analytics, Command Center & Fleet Map shell (/)
│   ├── map_module.js           # Leaflet Map, Asset Tree, Geofence Studio & AI Trips
│   ├── tv.html                 # 3-Shift Control Room TV wallboard (/tv)
│   ├── server.py               # FastAPI BFF wrapping live api.cognecto.com endpoints
│   ├── data/                   # Optional telemetry-enrichment snapshots
│   ├── wcl_live_data.js        # Initial snapshot for instant first paint
│   └── DEV_HANDOFF_README.md   # Engineering & Angular/Spring Boot porting guide
├── FUEL_DASHBOARD_CLAUDE_DESIGN_BRIEF.md
├── .env.example
└── requirements.txt
```

---

## Quick Local Setup

```bash
# 1. Install dependencies (Python 3.10+)
pip install -r requirements.txt

# 2. (Optional) Configure default .env from template
cp .env.example .env

# 3. Start Cortex-F
python -m uvicorn server:app --app-dir cortex-f-dashboard --host 127.0.0.1 --port 8099
```

Open **`http://127.0.0.1:8099/login`** and sign in with any valid Cognecto Beta username & password.

- **Main App (Analytics · Command Center · Fleet Map & AI Trips):** `http://127.0.0.1:8099`
- **3-Shift Control Room TV:** `http://127.0.0.1:8099/tv`
- **Sign-In Page:** `http://127.0.0.1:8099/login`
