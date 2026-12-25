# Cognecto Fuel Intelligence Dashboard — Design Brief & Data Specification (For Claude Design)

> **Purpose:** Hand this document directly to **Claude Design** to design the next-generation **Fuel Management & Analytics Dashboard** for **Cognecto** (`beta.cognecto.com`) — built for heavy mining, construction, and industrial fleet operations (e.g., Western Coalfields Limited [WCL] dumpers, dozers, excavators, drills, motor graders, cranes, and water sprinklers, plus bowser-managed fleets).
>
> **Reality Guarantee:** Every KPI, chart, table column, workflow, and alert in this brief has been **verified against Cognecto's live APIs (`api.cognecto.com`), MySQL RDS (`cog`), AWS Timestream (`iot.sensors_raw_data`), existing Angular beta modules, and internal product specs**. Derived metrics (e.g., `CO₂`, `₹ Cost`) and permission-gated modules (e.g., Bowser/Tank Inventory) are explicitly labeled so the design handles every tenant gracefully.

---

## 1. Visual Identity & Design System (Cognecto Cortex Family)

Follow the **Cognecto Cortex** light-first operational design system so Fuel Intelligence feels native across the Cortex suite (`Cortex-W`, `Cortex-Infra`, `Cortex-F`):

- **Product Header:** `Cortex-F | Fuel Intelligence` *(sub-label: `POWERED BY COGNECTO`, 2-letter sidebar monogram `CF` in `#5B5CF6`)*
- **Shell & Canvas:** Fixed dark-navy left sidebar (`#111827`) + light-first workspace canvas (`#F6F8FC`), crisp white cards (`#FFFFFF`), `1px solid #E4E9F1` borders, subtle elevation (`0 1px 2px rgba(23,32,51,0.04)`), generous breathing room (inspired by modern fleet telemetry benchmarks like Samsara's clean tabular hierarchy).
- **Color Tokens:**
  - **Primary Accent:** `#5B5CF6` (Indigo) / soft fill `#EEF0FF`
  - **Text:** Primary `#172033`, Muted `#697386`, Faint `#9AA4B2`
  - **Semantic Status (always pair color + text pill/icon, never color-only):**
    - Healthy / Refuel / Below Benchmark: `#43A566` (soft `#EAF8EF`)
    - Warning / Idle Waste / Variance / Over Benchmark (`+10–20%`): `#E77A2D` (soft `#FFF3E8`)
    - Critical / Pilferage (Drain) / Odd-Man-Out (`>20%`) / Low Battery / Offline: `#D85850` (soft `#FDEDEC`)
    - Fleet Consumption / Primary Metric: `#4F7FF0`
    - AI Insights / Class Benchmark: `#9A62E8`
    - Voltage / CANbus Telemetry Overlay: `#43988E`
- **Typography & Numbers:** `Inter`, **strict `tabular-nums`** (`font-variant-numeric: tabular-nums`) on all KPIs, liters, L/hr, km/L, HH:MM, voltages, CO₂, and currency figures.
- **Guardrails:** NO neon glows, NO dark-mode glassmorphism, NO heavy gradients, NO decorative stock art. Calm, high-density, executive-and-operations-ready clarity.

---

## 2. Why We Are Redesigning (Current Beta vs. Target Experience)

Cognecto's current live beta Fuel Dashboard (`beta.cognecto.com`) already fetches strong telemetry, but splits it across a rigid **3-page paginated layout** (`currentPage 1..3`) with disconnected AG-Grid reports, no cost/CO₂ framing, no inefficiency root-cause breakdown, no idling-duration ranking, and no sensor-health trust gate.

**Redesign Goals:**
1. **Unify** into a clean, role-aware **5-View + Slide-Over Drawer** workspace (replacing clunky 3-page pagination while preserving full **PDF & Excel export**).
2. **Surface Money & Root Causes First:** Answer *"How many ₹ and Liters did we lose — and was it Pilferage, Idling, Unauthorized Off-Shift Work, or Equipment Condition?"* within 5 seconds.
3. **Spot Chronic "Odd-Man-Out" Machines (`>20%` above class average)** across **Daily / Weekly / Monthly** horizons, not just single-day noise.
4. **Support Both Sensor-Only Fleets & Bowser-Managed Fleets:** Gracefully toggle Bowser/Main Tank Inventory & 3-Way Reconciliation based on tenant permissions (`fuel-source` / `fuel-refill` module enabled vs. `403` disabled).
5. **Protect Data Trust:** Expose sensor calibration drift, stuck ignition/cutoff voltage issues, low battery voltage, and offline sensors so bad hardware never silently poisons executive `L/hr` averages.

---

## 3. Verified Backend Data Contract (What Our Platform Actually Supports)

Design every widget around these **8 verified live data sources**:

### 3.1 Fleet & Asset Fuel Summary (`POST /api/omnicomm/dashboard-summary`)
- `initialFuelLevel` (L), `currentFuelLevel` (L), `netChange` (L)
- `totalFuelConsumption` (L), `avgHourlyConsumption` (L/hr), `consumptionPercentage`
- `refuelingCount`, `refuelingTotal` (L)
- `drainingCount`, `drainingTotal` (L) *(pilferage / sudden drops)*
- `dispenseFromBowserCount`, `dispenseFromBowser` (L)
- `engineOnTime`, `engineIdleTime`, `engineOffTime` (seconds)
- `fuelMileage`, `mileagePercentage`, `minimumConsumption`, `maximumConsumption`, `variance`

### 3.2 Daily & Hourly Consumption Breakdown (`POST /api/omnicomm/daily-consumption-breakdown`)
- Supports **both `DAILY` and `HOURLY` granularity** (`view: "DAILY" | "HOURLY"`).
- Verified tuple format `[utc_unix_sec, consumption_L, engineHours_x100, avgHourlyConsumption_x100]`
  - Example: `[1797897600, 5934, 28655, 2071]` → `5,934 L`, `286.55 Engine Hrs`, `20.71 L/hr`.
- Powers both **Consumption Breakdown** (bars + L/hr line) and **Daily vs. Fleet Average** trend charts.

### 3.3 Actual vs. Target Mileage / Efficiency Scatter (`POST /api/omnicomm/fuel-mileage-chart`)
- Verified live JSON per asset/day (up to 50 assets per request):
  ```json
  { "timestamp": 1797552000, "defaultMileage": 40.0, "actualMileage": 23.32, "assetName": "CAT-DUMPER-648", "assetId": 19039 }
  ```
- Directly supports **Efficiency Scatter Plot** (`Ratio = actual / target`) and **"Odd-Man-Out" Bad Actor Buckets** (`Below Avg`, `Avg`, `+10%`, `+20%`, `+30%+`).

### 3.4 Per-Equipment Daily Consumption Report (`POST /api/omnicomm/fuel-consumption-report`)
- Per asset, per day (plus `TOTAL` rollup row): `date`, `assetName`, `engineOperationTime` (`DD:HH:MM:SS`), `engineOperationIdleTime`, `engineOffTime`, `initialVolume` (SMR, L), `finalVolume` (CMR, L), `refuelingVolume` (Added, L), `drainingVolume` (Drained, L), `actualConsumption` (Used, L).

### 3.5 High-Resolution Fuel, Ignition & CANbus Time-Series (`POST /api/omnicomm/chartData`)
- `canData`: `[timestamp_ms, fuel_liters]` (~30-second cadence; supports near-real-time 15-min/live refresh)
- `ignitionData`: `[timestamp_ms, 0 | 1]` (Engine ON / OFF transitions)
- `minValue`, `maxValue`, `averageValue`, `updatedDate`
- Also supports **CANbus parameter inspection** (where CANbus is wired: RPM, coolant temp, odometer/distance, fuel rate).

### 3.6 Refueling, Draining & Vehicle Events (`GET /api/omnicomm/fuel-events`, `GET /api/omnicomm/events`)
- Exact live JSON shape:
  ```json
  {
    "vehicle": "HYDRAULIC EXCAVATOR-10233",
    "startTime": "2026-12-20 03:01:08",
    "endTime": "2026-12-20 03:05:08",
    "event": "Draining",
    "volume": 24.6,
    "address": "SH6, Niljai, Punwat, Wani, Yavatmal, Maharashtra, 442 505, India"
  }
  ```
- Event types: `Refueling`, `Draining`, `Ignition on`, `Ignition off`, `Power on`, `Power off`.

### 3.7 Bowser / Main Tank Inventory & Manual Refills *(Permission-Gated Module)*
- **Endpoints:** `GET /api/fuel-source/`, `GET /api/fuel-refill/report`, `POST /api/fuel-refill/asset`, `POST /api/fuel-refill/tank`, `GET /api/fuel-refill/latest-bowser-hour-reading`, `GET /api/fuel-refill/getAssetDataGroupedByAssetClassName`, `GET /api/fuel-refill/generate-report-excel`.
- **MySQL `fuel_source` (53 live records across 4 source types):** `MAIN_TANK` (27), `BOWSER` (24), `SUPPLIER_TANK` (1), `SERVICE` (1) — stores `balance`, `minimum_balance` (low-stock alert threshold), `meter_reading`, `fuel_by_meter`, `booking_enabled`, `site_id`, `device_id`.
- **MySQL `fuel_refill` (39,576+ live records — active daily via both `System` auto-ingest and field operators):**
  - `tank_start_reading` & `tank_end_reading` (dispensing flow-meter totalizer — populated on 99.9% of records!)
  - `current_tank_balance` (L), `hour_meter_reading` (HMR — populated on 68% of records), `operator_name` (populated on 64% of records), `rate` (actual ₹/L fuel price), `erp_ref` (ERP slip/voucher ID), `comment`, `timestamp`, `asset_id`, `fuel_source_id`, `location_id`.
- **Design Rule (Important):** Some tenants (like WCL today) are **Fuel-Sensor-Only** and receive `403 FORBIDDEN` on `/fuel-source/` and `/fuel-refill/report`. **Gate the Bowser Inventory & 3-Way Reconciliation widgets cleanly by module permission** (hide bowser columns or show a subtle *"Connect Bowser / Tank Dispense Logs to unlock 3-Way Reconciliation"* upsell state rather than broken `0 L` cards).

### 3.8 Operational Context, Alerts Workflow, Availability & Raw Telemetry (MySQL `cog` + Timestream `iot`)
- **Asset Hierarchy (`GET /api/omnicomm/omnicomm-asset`):** Client → Site (e.g., 5 WCL sites: `NLOC WCL`, `PGOC WCL`, `MOC WCL`, `NGOC WCL`, `GOC WCL`) → Asset Class (`Tipper truck`, `Dozer`, `Excavator`, `Drill machine`, `Motor grader`, `Crane`, `Water tanker`) → `assetCapacity`, `isFuelSensorInstalled`, `Fuel Mileage` target (`tag_value`).
- **Alerts & Case Workflow (`POST /api/alert/getPaginated...` / MySQL `alert_base` 138k rows + `alert_attachment` 41k rows + `alert_details` history):**
  - Active fuel/fleet categories: `FUEL_REFILL`, `FINALISED_FUEL_ADDED`, `FUEL_ALLOCATION`, `ASSET_IDLE`, `ASSET_OUTSIDE_GEOFENCE`, `ASSET_INSIDE_GEOFENCE`, `DEVICE_OFFLINE`, `OTHERS`.
  - Full built-in workflow fields: `priority` (`HIGH` / `MEDIUM` / `LOW`), `alert_status` (`OPEN` → `IN_PROGRESS` → `ON_HOLD` → `APPROVED` → `DONE`), `assignee`, `reporter`, `acknowledged_at`/`acknowledged_by`, `escalation_level`, `resolved_at`, `latitude`/`longitude`, `shift_id`, and **photo/slip attachments**!
- **Availability & Breakdowns (`GET /api/asset/status-count`, `/asset/all-asset-status-chart-data`, MySQL `manual_asset_status` & `asset_status_reason`):**
  - Supports exact operational states: `ACTIVE`, `INACTIVE`, `SENSOR_DOWN`, `NOT_REPORTING`, `PARKED`, `IDLE`, `BREAKDOWN` (with root-cause reasons: Mechanical, Electrical, Lubrication & Seals, Drive & Transmission), `SHUTDOWN`.
- **Shifts, Geofences & Trips (MySQL `shift`, `geofence`, `geofence_timing`, `trip_count` [29.6k rows], `automated_trip_count`):**
  - 3-Shift windows (`Shift 1: 06:00–14:00`, `Shift 2: 14:00–22:00`, `Shift 3: 22:00–06:00` IST), authorized `geofence_timing` windows (enabling **Unauthorized / Off-Shift Work** detection), and trip counts (enabling **Liters per Trip** productivity metrics).
- **Raw Telemetry (Timestream `iot.sensors_raw_data`):**
  - **Live `Mains_Voltage` (12V/24V)** is now streaming for **BOTH Teltonika AND Omnicomm equipment** (post-Dec 22 pipeline fix!), alongside `Vehicle_Status` (`A`/`N`), `Speed`, `Latitude`/`Longitude`, and `Geofence_Ids` — making Voltage Overlay and Battery/Alternator health alerts universal across the entire fleet.
- **Derived / Calculated Metrics (computed cleanly client/API-side):**
  - **Est. Fuel Cost (`₹`):** `Liters × Rate` (uses `fuel_refill.rate` when available, otherwise configurable global diesel price pill, e.g., `₹92/L`).
  - **Est. Carbon Emissions (`CO₂`):** `Diesel Liters × 2.68 kg CO₂/L` (displays in `kg CO₂` or `tCO₂e` — directly usable for Coal India / PSU ESG reporting).
  - **Est. Hours Until Empty:** `currentFuelLevel ÷ avgHourlyConsumption`.

---

## 4. Target Personas & Daily Questions

| Persona | Core Questions Every Morning |
|---|---|
| **Operations / Site Head** | How many liters and ₹ did each mine/site burn? What % of fuel was lost to **Pilferage vs. Idling vs. Unauthorized Off-Shift Work vs. Equipment Condition**? Which "Odd-Man-Out" machines (`>20%` over average) are chronically burning hot across Daily, Weekly, and Monthly windows? |
| **Fuel & Security Manager** | Were there any overnight drains/pilferage events (like a 3:01 AM drain)? What is our weekly pilferage trend? Do **Bowser Dispensed** liters match **Tank Sensor Received** liters? Which bowser/main tanks are below minimum stock? |
| **Fleet / Telemetry Engineer** | Which sensors have calibration drift (negative consumption), stuck ignition/cutoff voltage issues, failing batteries (`16 V` on a 24V dumper), or offline probes skewing our averages? |

---

## 5. Information Architecture (5 Views + 1 Hero Slide-Over Drawer)

### Persistent Global Top Bar (Shared Across All Views)
- **View Switcher / Sidebar Nav:** `Overview` · `Fleet & Efficiency` · `Refuels, Bowsers & Theft` · `Idling & Availability` · `Sensor Health`
- **Global Filter Strip:**
  - **Site Selector:** `All Sites (5)` or individual mines (`NLOC WCL`, `PGOC WCL`, `MOC WCL`, `NGOC WCL`, `GOC WCL`)
  - **Equipment Class:** `All Classes`, `Tipper truck`, `Dozer`, `Excavator`, `Drill machine`, `Motor grader`, `Crane`, `Water tanker`
  - **Data / Propulsion Filter Pills:** `All Sources` · `Fuel Sensor (LLS)` · `CANbus / OEM` · `Bowser / Manual` *(future-ready slot for `Electric / Hybrid`)*
  - **Date Range + Shift Toggle:** `Today`, `Yesterday`, `Last 7D`, `Last 30D`, Custom + `All Shifts | S1 | S2 | S3`
  - **Right Utility Controls:** Search (Asset / IMEI) · Editable **Diesel Rate pill (`₹92/L`)** · **Live Sync badge** (`Updated 4m ago`) · **Export (`PDF Report` / `Excel`)**

---

### View 1: Executive Fuel Overview *(Default Landing Page)*

#### Row 1 — 6 Executive KPI Cards *(each with sparkline or % delta vs. previous period)*
1. **Total Fuel Consumed** — `21,648 L` · `₹19.92 L` · `+4.2% vs prev period`
2. **Total Refueled (Sensor)** — `27,629 L` (`110` fills) · sub-text: `Bowser Variance: -312 L (-1.1%)` *(or `Fuel On-Hand: 14,479 L` when Bowser module is disabled)*
3. **Pilferage / Drains Detected** — `2 Events · 42.7 L (₹3,928)` *(Green `0 Events` when clean; Red clickable alert card when `> 0`)*
4. **Fleet Avg Efficiency** — `18.4 L/hr` *(vs. Target `16.0 L/hr` · `+15% over benchmark`)* · toggleable to `km/L` for haulers
5. **Idle Fuel Waste** — `1,420 L` · `₹1.31 L` across `184 idle hrs` (`16.8%` of engine-on time)
6. **Est. CO₂ Emissions & Trust** — `58.0 tCO₂e` *(derived `2.68 kg/L`)* · bottom trust pill: `Sensor Health: 67/75 Active (89%)` → links to View 5

#### Row 2 — Fuel Trend & Root-Cause Attribution (2 Columns, 62% / 38%)
- **Left (62%): Fuel Consumption, Refuels & Burn Rate Trend**
  - Dual-axis chart backed by `/omnicomm/daily-consumption-breakdown`:
    - Stacked bars: **Working Burn (L)** (blue `#4F7FF0`) + **Idle Burn (L)** (amber `#E77A2D`) + **Refueled (L)** (subtle green outline/grouped bar)
    - Overlaid line: **Avg Burn Rate (`L/hr`)** with horizontal dashed **Fleet Target** line.
  - Granularity toggle right in card header: **`Hourly` | `Daily` | `By Site` | `By Shift (S1/S2/S3)`** *(Hourly & Daily natively supported by API!)*.
- **Right (38%): Fuel Inefficiency Drivers *(4-Bucket Donut Chart — Core Product Requirement)***
  - Center callout: **Total Avoidable / Inefficient Fuel (`2,480 L · ₹2.28 L`)**
  - 4 explicit slices with liters, ₹, and % share:
    1. **Idling** (`#E77A2D`) — engine ON with zero movement/load
    2. **Unaccounted / Equipment Condition** (`#9A62E8`) — excess burn above class benchmark not explained by idle/theft (worn injectors, maintenance, short-fills)
    3. **Unauthorized / Off-Shift Work** (`#4F7FF0`) — engine ON outside configured `shift` / `geofence_timing` windows
    4. **Pilferage (Drains)** (`#D85850`) — sudden tank drops (`Draining` events)

#### Row 3 — Fleet Efficiency Distribution & Pilferage Trend (2 Columns, 50% / 50%)
- **Left: Efficiency Distribution — "Odd-Man-Out" Variance Buckets *(Bar Chart — Core Requirement)***
  - Groups all active machines by their variance vs. **Asset Class Average**:
    - `Below Avg` (Green) · `Average (±5%)` (Teal) · `+10% Above` (Blue) · **`+20% Above` (Orange)** · **`+30%+ Above` (Red)**
  - Visually call out the **`>20% Variation — "Odd Man Out"`** zone with a dashed callout bracket (e.g., *"9 machines >20% over class avg — click bar to filter"*).
- **Right: Pilferage Alerts — Weekly Trend *(Bar Chart — Core Requirement)* + Live Exception Feed**
  - Top half: Compact **Weekly Pilferage Alerts (`W1`..`W8`)** bar chart (count + liters drained per week).
  - Bottom half: Latest 4 actionable events with severity pill + `Inspect →` button (opens Equipment 360 Drawer):
    - Red: **Draining (`-24.6 L` in 4 min @ 03:01 AM)** — `HYDRAULIC EXCAVATOR-10233` · `SH6, Niljai`
    - Orange: **Odd-Man-Out (`+29% vs class avg`)** — `CAT-DUMPER-1123` · `24.8 L/hr`
    - Orange: **Low Fuel (<3.5 hrs left)** — `BEML-DOZER-13777` · `68 L (12%)`
    - Green: **Refueling (`+199.8 L`)** — `BEML-DUMER-60448` · `SH6, Niljai`

---

### View 2: Fleet Fuel & Multi-Horizon Efficiency Matrix *(Operational Workhorse)*

Inspired by Samsara's clean Fleet Fuel table + Cognecto's multi-horizon requirement:

- **Top Tab Switcher:** **`By Equipment (75)`** | **`By Operator / Driver`** *(powered by `fuel_refill.operator_name` & `job_card_operator`; shows subtle info note if tenant doesn't log operators)* | **`Efficiency Scatter Plot`** *(embedded toggle for `/omnicomm/fuel-mileage-chart` scatter: Actual vs. Target ratio across fleet)*.
- **Quick Filter Chips:** `All (75)` · `Odd-Man-Out >20% (9)` · `Has Drains (2)` · `High Idle >25% (11)` · `Low Fuel <15% (5)` · `Sensor Issues (6)` · `Needs Refuel <4h (4)`.
- **Table View Switcher:** `Consumption & Cost View` | `Multi-Horizon Benchmark View` *(or unified horizontally scrollable table with pinned Equipment column)*.
- **Columns (100% backed by data):**
  - **Equipment / Site / Class** (pinned left, with live telemetry dot & voltage badge)
  - **Live Tank Level** (visual fuel bar + `416.8 L / 70%` + `Est. Hrs Left`, refreshed every 15 min / live)
  - **SMR → Added → Used → CMR (L)** *(Start Reading, Refueled, Consumed, Closing Reading — classic mining audit reconciliation row!)*
  - **Engine Time (`HR`) & Distance (`KM`)** (stacked mini-bar: Working / Idle / Off + distance when GPS/CAN available)
  - **Multi-Horizon Efficiency (`L/hr` or `km/L`):**
    - `Class Avg` (muted reference, e.g., `19.0`)
    - `Daily` (`24.8` ▲ red badge `+31%`)
    - `Weekly` (`23.6` ▲ orange badge `+24%`)
    - `Monthly` (`22.9` ▲ orange badge `+21%`)
    - *(Instantly distinguishes a 1-day heavy haul from chronic mechanical degradation!)*
  - **Est. Cost (`₹`)** & **Est. CO₂ (`kg`)**
  - **Drains (`L`)** & **Sensor Trust Pill** (`Healthy`, `Drift`, `Low Batt`, `Stuck Ign`, `Offline`)
- **Row Click:** Opens **View 3: Equipment Fuel 360 Slide-Over Drawer**.

---

### View 3: Equipment Fuel 360 Slide-Over Drawer *(Hero Analytical Screen)*

Opens from any table row, scatter point, or alert card (`760px–900px` wide slide-over with `Expand Full Page` option):

1. **Header:** Equipment Name (`CAT-DUMPER-648`), Site (`NLOC WCL`), Asset Class (`Tipper truck`), IMEI, Tank Capacity, Live Status pill (`Running · 27.6 V` or `Parked · 25.2 V`), Date Range picker, `Export Asset PDF`.
2. **5 Micro-KPI Strip:** Current Tank (`416.8 L · 70% · ~21h left`) · Period Burn (`1,110.7 L · ₹1.02 L`) · Avg Efficiency (`19.2 L/hr vs 20.0 target`) · Idle Share (`9.4% · 5.4h`) · Est. CO₂ (`2.98 tCO₂e`).
3. **Interactive Synchronized Fuel Curve *(Signature Visual)*:**
   - **Primary Series:** High-res Fuel Tank Volume (`canData` at 30s cadence, smooth teal/blue line).
   - **Background Shaded Bands:** **Engine Working** (soft indigo), **Engine Idle** (soft amber), **Engine OFF** (neutral gray) from `ignitionData` + `Speed`.
   - **Inline Event Pins:** Green ▲ **Refueling (`+239 L`)**, Red ▼ **Draining (`-24.6 L`)** with hover tooltip showing exact start/end timestamps, duration, volume, and reverse-geocoded address.
   - **Interactive Layer Toggles:** `[✓] Ignition Bands` · `[ ] Speed (km/h)` · `[ ] Mains Voltage (V)` *(works for BOTH Teltonika & Omnicomm post-Dec 22!)* · `[ ] Shift Boundaries (S1/S2/S3)`.
4. **4 Sub-Tabs Inside Drawer:**
   - **Events Log:** Refuels, Drains, Ignition ON/OFF, Geofence crossings with mini-map location pin.
   - **Daily Audit Ledger:** Date, SMR (Start L), Added (L), Drained (L), Consumed (L), CMR (End L), Engine Hrs, Idle Hrs, `L/hr`, Variance vs. Class Avg.
   - **Shift-Wise Burn Heatmap:** `Shift 1 / Shift 2 / Shift 3` × `Last 7 Days` showing `L/hr` and total burn per shift (instantly exposes night-shift siphoning or excessive idling!).
   - **Sensor & Electrical Health:** Live vs. resting `Mains_Voltage` profile, calibration check (negative-burn flag), packet freshness, and CANbus parameters (if available).

---

### View 4: Refuels, Bowser Reconciliation & Theft Investigation Center

Designed to stop diesel leakage across **storage tanks → bowsers → equipment tanks** and manage pilferage cases end-to-end:

1. **Bowser & Main Tank Inventory Strip *(Permission-Gated: shown when `fuel-source` enabled)*:**
   - Cards for each `MAIN_TANK` / `BOWSER` (e.g., `Diesel Tanker 6568`, `Pit Main Tank 1`) showing:
     - Live `balance` (L) vs. `minimum_balance` reorder line (Red **Low Stock** badge when `balance < minimum_balance`)
     - Latest flow-meter totalizer (`meter_reading`) & today's total dispensed (`tank_end_reading - tank_start_reading`)
     - Quick action buttons: `+ Log Asset Refuel` (`/fuel-refill/asset`) & `+ Log Tank Receipt` (`/fuel-refill/tank`).
2. **3-Way Reconciliation Funnel Strip *(Permission-Gated)*:**
   - `Bowser Flow-Meter Dispensed (L)` → `Equipment Tank Sensor Received (L)` → `Short-Fill Variance (L & %)`
   - Surfaces **Short-Fill Discrepancies** (e.g., bowser meter logged `250 L` with `erp_ref`, machine tank rose `218 L` → **`-32 L` unaccounted**).
   - *Graceful fallback for Sensor-Only clients (like WCL):* Replaces strip with **Proactive Low-Fuel Dispatch Queue ("Needs Refuel Soon")** ranked by **Est. Hours Remaining** (`< 4 hrs` Red, `4–8 hrs` Orange) so dispatchers route bowsers before dumpers run dry.
3. **Geofence Map + Pilferage & Refuel Case Queue (50% / 50% Split):**
   - **Left: Interactive Site Map** showing `Fuel Bay` / `Pit` / `Yard` geofence polygons overlaid with Green Refuel pins and Red Drain pins.
   - **Geofence-Aware Risk Auto-Tagging:** Refuel inside Fuel Bay = `Verified`; Drain outside yard at night while Engine OFF (e.g., `03:01 AM, -24.6 L in 4 min`) = `Critical Pilferage`.
   - **Right: Alert Investigation Queue** *(backed directly by `alert_base` + `alert_details` + `alert_attachment`!)*:
     - Filter by Priority (`HIGH` / `MEDIUM` / `LOW`) & Status (`OPEN`, `IN_PROGRESS`, `ON_HOLD`, `APPROVED`, `DONE`).
     - Supports **Acknowledge**, **Assign to Supervisor**, **Escalate**, **Attach Field Photo / Bowser Slip**, and **Resolve** with immutable status audit log.

---

### View 5: Idling Analytics, Availability & Sensor Health

Combines operational utilization losses with telemetry trust diagnostics in two clear tabs:

#### Tab A: Idling & Equipment Availability *(Directly Implements User's Reference Chart & Excel Sheet3)*
1. **Highest Idling Duration — Top 10 Equipment *(Dual-Axis Combo Chart — Exact Reference Pattern)*:**
   - **Vertical Bars (Left Y-Axis):** `Idling Duration (HH:MM)` in vibrant orange/coral (`#E77A2D`)
   - **Overlaid Line with Data Markers (Right Y-Axis):** `Idling %` of total engine-on time (`0%–100%`) in deep indigo (`#5B5CF6`)
   - **Hover Tooltip:** Equipment Name, Idle Duration (`14h 20m`), Idle `%` (`38.2%`), Est. Idle Fuel Burned (`96 L`), Est. Cost Wasted (`₹8,832`), Top Idle Shift (`Shift 3`).
2. **Monthly Asset Availability Split *(Stacked Horizontal Bar + Table — Excel Sheet3)*:**
   - Backed by `/asset/all-asset-status-chart-data`, `manual_asset_status`, and `asset_status_reason`.
   - Shows `Total Calendar Days` per asset/site split into:
     - **Available:** `Active` (Green) + `Inactive` (Slate) + `Sensor Down` (Amber hatch)
     - **Breakdown** (Red — hover/expand shows exact breakdown reason: Mechanical, Electrical, Lubrication & Seals, etc.)
     - **Idle / Parked** (Soft Orange)
   - Helps leadership connect **fuel efficiency degradation** directly to **mechanical breakdowns**!
3. **Shift-Wise Burn & Productivity Heatmap (`Shift 1 / Shift 2 / Shift 3` × `Site / Equipment`):**
   - Highlights night-shift (`Shift 3: 00:00–08:00`) efficiency anomalies and, where `trip_count` / `automated_trip_count` is active, shows **Fuel per Trip (`L/trip`)**!

#### Tab B: Telemetry & Sensor Health *(Field-Proven Data Trust Differentiator)*
Built directly from real-world WCL field diagnostics so operations teams know when to trust — or fix — the hardware:
- **4 Automated Diagnostic Buckets (Summary Cards + Actionable Table):**
  1. **Calibration Drift / Negative Consumption** (e.g., `DRILL MACHINE-201706889` showing `-17.1 L` or `WATER SPRINKLER-28100` showing `-3.4 L` → flag for LLS sensor recalibration and auto-exclude from fleet `L/hr` mean)
  2. **Ignition / Cutoff Voltage Misconfiguration** (e.g., machine logging `23.5 h/day ON` with `< 5 L` burned, or `Vehicle_Status = A` while `Mains_Voltage` sits at resting battery voltage `25.1 V` → recommend exact cutoff threshold)
  3. **Battery / Alternator Health Alert** (e.g., `CAT-DUMPER-1113` at `16.0 V` on a 24V system — failing battery; `BEML-MOTOR GRADER-25199` weak alternator charge)
  4. **Silent / Offline Fuel Sensors** (no packets `> 24h` / `NOT_REPORTING` / `SENSOR_DOWN`)
- **Data Confidence Banner (also surfaced subtly on View 1):**
  - e.g., *"91% of fleet reporting clean fuel + ignition telemetry · 4 machines flagged for calibration drift excluded from fleet L/hr benchmark."*

---

## 6. Realistic Sample Dataset for Claude Design Mockups

Use these **real-scale Cognecto WCL & Bowser production numbers** so every screen feels 100% authentic:

- **Tenant:** `WCL (Western Coalfields Limited)` · **Sites:** `NLOC WCL`, `PGOC WCL`, `MOC WCL`, `NGOC WCL`, `GOC WCL`
- **4-Day Fleet Totals:** `75` Fuel-Monitored Equipment (`67` Active) · `21,648 L` Consumed (`₹19.92 L` @ `₹92/L`) · `58.0 tCO₂e` · `27,629 L` Refueled (`110` events) · `2` Drains (`42.7 L`) · `14,479 L` Fuel On-Hand
- **Real Draining Events (for Alert Feed & Map Pins):**
  - `HYDRAULIC EXCAVATOR-10233` · `2026-12-20 03:01–03:05` (4 min, Shift 3) · **`-24.6 L`** · `SH6, Niljai, Punwat, Wani, Yavatmal` · Status: `OPEN (HIGH)`
  - `DRILL REL-6021811` · `2026-12-11 19:03–19:05` (2 min, Shift 2) · **`-18.1 L`** · `SH6, Niljai, Punwat, Wani, Yavatmal` · Status: `IN_PROGRESS (HIGH)`
- **Sample Equipment Rows (Multi-Horizon Table):**
  - `CAT-DUMPER-648` (`NLOC WCL`, Tipper truck) — Tank: `416.8 L (70%)` · SMR `312 L` · Added `1,215 L` · Used `1,110.7 L` · CMR `416.8 L` · HR `57.8h` · Rate: Class `20.0` | Daily `19.2` | Weekly `19.5` | Monthly `19.8 L/hr` · Voltage: `27.6 V` · `Healthy`
  - `CAT-DUMPER-1123` (`NLOC WCL`, Tipper truck) — Tank: `310.0 L (52%)` · Used `1,484.5 L` · HR `59.8h` · Rate: Class `19.2` | Daily `24.8 (+29%)` | Weekly `23.9 (+24%)` | Monthly `23.1 (+20%)` · `Odd-Man-Out (>20%)`
  - `BEML-DUMPER-60489` (`NLOC WCL`, Tipper truck) — Tank: `245.0 L (41%)` · Used `588.0 L` · HR `38.2h` · Rate: `15.4 L/hr` · Voltage: `25.5 V (Parked)` · `Healthy`
  - `HYDRAULIC EXCAVATOR-10233` (`NGOC WCL`, Excavator) — Tank: `190.4 L (38%)` · Used `662.4 L` · Drained **`24.6 L`** · Rate: `17.1 L/hr` · `Pilferage Alert`
  - `CAT-DUMPER-1113` (`NLOC WCL`, Tipper truck) — Tank: `280.0 L (47%)` · Used `0.4 L` · Voltage: **`16.0 V`** · `Low Battery Alert`
  - `DRILL MACHINE-201706889` (`NGOC WCL`, Drill) — Tank: `112.0 L (22%)` · Used **`-17.1 L`** · `Calibration Drift`
- **Sample Bowser / Main Tank Card (for Permission-Gated Bowser View):**
  - `Diesel Tanker 6568` (`BOWSER`) — Flow Meter: `30,18,256.5 → 30,18,357.1` (`100.6 L` last dispense) · Remaining Balance: `1,578 L` · Min Threshold: `2,000 L` (`LOW STOCK`)

---

## 7. Deliverables Checklist for Claude Design

Ask Claude Design to generate high-fidelity **Desktop (`1440px`)** screens using the **Cortex Light Design System** (`#111827` sidebar, `#F6F8FC` canvas, `#FFFFFF` cards, `#5B5CF6` indigo accent, strict `tabular-nums`):

1. **Screen 1 — Executive Fuel Overview:**
   - Persistent top filter bar (Sites, Class, Source Pills, Date+Shift, `₹92/L` rate pill, PDF/Excel export)
   - 6 KPI Cards (Consumption + ₹, Refueled + Variance, Pilferage Alerts, Fleet Burn Rate vs Target, Idle Waste ₹, Est. CO₂ + Sensor Trust pill)
   - Dual-Axis Consumption & Refuel Trend (`Hourly | Daily | Site | Shift` toggle) + **4-Bucket Fuel Inefficiency Drivers Donut** (`Pilferage`, `Idling`, `Unauthorized Work`, `Equipment Condition`)
   - **Efficiency Distribution "Odd-Man-Out" Bar Chart** (`Below Avg` → `+30%+`, spotlighting `>20%`) + **Weekly Pilferage Trend & Live Exception Feed**
2. **Screen 2 — Fleet Efficiency Matrix + Equipment Fuel 360 Slide-Over Drawer (Open):**
   - `By Equipment | By Operator | Efficiency Scatter` tabs + Quick Filter Chips + Multi-Horizon Table (`SMR/Added/Used/CMR`, `Class Avg vs Daily/Weekly/Monthly`, `CO₂`, `Cost`, `Sensor Trust`)
   - Open right-hand **Equipment Fuel 360 Drawer** showing the **Synchronized 30s Fuel Curve** with Engine Working/Idle/OFF shaded bands, Green ▲ Refuel & Red ▼ Drain (`-24.6 L @ 03:01 AM`) pins, and `[Ignition | Speed | Voltage (V) | Shifts]` layer toggles
3. **Screen 3 — Refuels, Bowser Reconciliation & Theft Investigation Center:**
   - Permission-gated **Bowser/Tank Stock Cards + 3-Way Variance Strip** (with graceful Low-Fuel Dispatch Queue fallback for sensor-only clients)
   - Split **Geofence Map** + **Alert Investigation Queue** (`HIGH/MEDIUM/LOW`, `OPEN → IN_PROGRESS → DONE`, Assign, Escalate, Slip/Photo Attachments)
4. **Screen 4 — Idling, Availability & Sensor Health:**
   - **Highest Idling Duration Top-10 Dual-Axis Chart** (Bars = `HH:MM`, Line = `Idling %`) + **Monthly Asset Availability Split** (`Active / Inactive / Sensor Down / Breakdown / Idle`)
   - **Sensor Health 4-Bucket Diagnostic View** (`Calibration Drift`, `Ignition/Cutoff`, `Battery Voltage`, `Offline`) with Data Confidence Banner
