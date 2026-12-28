"""
Asset-Class-Specific Fuel Drain & Movement Reference Profiles for Cortex-F.

Every mining/earthmoving equipment class has a distinct physical fingerprint:
  - Tipper / Dumper: 550-800 L tank, 16-48 L/hr haul burn, 20% time moving (15-45 km/h),
    heavy ramp slosh -> higher drain volume (>=20 L) & rate (>=450 L/hr), 45 m dwell radius, 250 m haul distance.
  - Dozer: 480-600 L tank, 18-45 L/hr push burn, steep bench tilt (p90 slosh ~26 L),
    short 20-60 m push passes -> >=20 L @ >=450 L/hr with strict flat-shelf guard, 35 m dwell radius.
  - Heavy Excavator (>=850 L tank, e.g., WCL 1,000-1,300 L shovels): 25-58 L/hr dig burn,
    99.8% stationary swing/dig -> >=16 L @ >=240 L/hr, 25 m dwell radius, 1.2 km/h stationary ceiling.
  - Excavator (medium/general <850 L tank, e.g., Zaxis 370GI 600 L): 14-38 L/hr dig burn,
    99.8% stationary swing -> >=15 L @ >=300 L/hr, 25 m dwell radius, 1.5 km/h stationary ceiling.
  - Drill Machine: 450-800 L tank, 10-36 L/hr steady compressor burn, ~100% stationary (0% mov),
    mast-leveling tilt -> >=15 L @ >=300 L/hr, 20 m dwell radius, 1.0 km/h stationary ceiling.
  - Motor Grader: 400-520 L tank, 15-40 L/hr road-grading burn, 17% moving -> >=15 L @ >=350 L/hr, 40 m dwell.
  - Water Tanker: 350-520 L tank, 12-30 L/hr haul burn, 77% moving, calm tank -> >=15 L @ >=300 L/hr, 45 m dwell.
  - Crane / Hydra / EOT: 40-180 L small tank, 2-12 L/hr lift burn, calm tank -> >=10 L @ >=200 L/hr, 35 m dwell.
  - Loader / Payloader: 250-450 L tank, 14-35 L/hr cycle burn -> >=15 L @ >=350 L/hr, 35 m dwell, 80 m cycle move.

Baselines are empirically calibrated from 30-day WCL (76 assets) + Fortune Stones telemetry and
7-day Timestream GPS movement audits, and dynamically refined when the active fleet has live history.
"""
from __future__ import annotations

import math
from collections import defaultdict
from typing import Any


BASE_CLASS_PROFILES: dict[str, dict[str, Any]] = {
    "tipper": {
        "classKey": "tipper",
        "classLabel": "Tipper / Dumper Truck",
        "mobilityType": "High-Mobility Hauler",
        "typicalTankRangeL": [500, 800],
        "normalBurnRangeLhr": [14.0, 48.0],
        "maxPhysicalBurnLhr": 55.0,
        "drainMinVolumeL": 20.0,
        "drainMinRateLhr": 450.0,
        "forensicRapidRateLhr": 165.0,
        "preShelfMaxSpanL": 3.5,
        "postShelfMaxSpanL": 4.5,
        "sloshRecoveryPct": 65.0,
        "stationarySpeedKph": 2.5,
        "movingSloshSpeedKph": 4.0,
        "dwellRadiusM": 45.0,
        "activeMoveDistM": 250.0,
        "maxPhysicalSpeedKph": 55.0,
        "packetSpikeThresholdL": 12.0,
        "rationale": "Hauls on steep mine ramps (15-45 km/h) with ramp slosh; requires >=20 L drop at >=450 L/hr on flat shelf and 45 m dwell radius.",
    },
    "dozer": {
        "classKey": "dozer",
        "classLabel": "Crawler Dozer",
        "mobilityType": "Bench-Tilt Earthmover",
        "typicalTankRangeL": [450, 600],
        "normalBurnRangeLhr": [16.0, 44.0],
        "maxPhysicalBurnLhr": 52.0,
        "drainMinVolumeL": 20.0,
        "drainMinRateLhr": 450.0,
        "forensicRapidRateLhr": 160.0,
        "preShelfMaxSpanL": 3.5,
        "postShelfMaxSpanL": 4.5,
        "sloshRecoveryPct": 60.0,
        "stationarySpeedKph": 2.0,
        "movingSloshSpeedKph": 3.0,
        "dwellRadiusM": 35.0,
        "activeMoveDistM": 60.0,
        "maxPhysicalSpeedKph": 15.0,
        "packetSpikeThresholdL": 12.0,
        "rationale": "Pushes short 20-60 m bench passes at steep pitch (high 10m slosh ~26 L); enforces flat pre/post shelf and >=20 L @ >=450 L/hr trigger.",
    },
    "excavator_heavy": {
        "classKey": "excavator_heavy",
        "classLabel": "Heavy Hydraulic Excavator",
        "mobilityType": "Stationary Swing / Dig",
        "typicalTankRangeL": [850, 1350],
        "normalBurnRangeLhr": [22.0, 54.0],
        "maxPhysicalBurnLhr": 60.0,
        "drainMinVolumeL": 16.0,
        "drainMinRateLhr": 240.0,
        "forensicRapidRateLhr": 180.0,
        "preShelfMaxSpanL": 3.5,
        "postShelfMaxSpanL": 4.5,
        "sloshRecoveryPct": 60.0,
        "stationarySpeedKph": 1.2,
        "movingSloshSpeedKph": 2.0,
        "dwellRadiusM": 25.0,
        "activeMoveDistM": 25.0,
        "maxPhysicalSpeedKph": 8.0,
        "packetSpikeThresholdL": 10.0,
        "rationale": "Large 900-1,320 L tank digging 99.8% stationary; tolerates up to 60 L/hr peak dig burn while catching >=16 L siphons at >=240 L/hr within 25 m.",
    },
    "excavator": {
        "classKey": "excavator",
        "classLabel": "Hydraulic Excavator",
        "mobilityType": "Stationary Swing / Dig",
        "typicalTankRangeL": [400, 800],
        "normalBurnRangeLhr": [12.0, 34.0],
        "maxPhysicalBurnLhr": 40.0,
        "drainMinVolumeL": 15.0,
        "drainMinRateLhr": 300.0,
        "forensicRapidRateLhr": 125.0,
        "preShelfMaxSpanL": 3.5,
        "postShelfMaxSpanL": 4.5,
        "sloshRecoveryPct": 60.0,
        "stationarySpeedKph": 1.5,
        "movingSloshSpeedKph": 2.2,
        "dwellRadiusM": 25.0,
        "activeMoveDistM": 30.0,
        "maxPhysicalSpeedKph": 8.0,
        "packetSpikeThresholdL": 10.0,
        "rationale": "Works 99.8% stationary within 25 m; filters transient boom/slope tilt dips (>=60% rebound) while triggering on >=15 L sustained drops at >=300 L/hr.",
    },
    "drill": {
        "classKey": "drill",
        "classLabel": "Blast-Hole Drill Machine",
        "mobilityType": "Stationary Bench Drill",
        "typicalTankRangeL": [450, 800],
        "normalBurnRangeLhr": [10.0, 34.0],
        "maxPhysicalBurnLhr": 40.0,
        "drainMinVolumeL": 15.0,
        "drainMinRateLhr": 300.0,
        "forensicRapidRateLhr": 125.0,
        "preShelfMaxSpanL": 3.0,
        "postShelfMaxSpanL": 4.0,
        "sloshRecoveryPct": 58.0,
        "stationarySpeedKph": 1.0,
        "movingSloshSpeedKph": 2.0,
        "dwellRadiusM": 20.0,
        "activeMoveDistM": 15.0,
        "maxPhysicalSpeedKph": 6.0,
        "packetSpikeThresholdL": 10.0,
        "rationale": "Virtually 100% stationary on blast pattern (0% mov); tight 20 m dwell radius and >=15 L @ >=300 L/hr drain detection.",
    },
    "grader": {
        "classKey": "grader",
        "classLabel": "Motor Grader",
        "mobilityType": "Mobile Road Maintenance",
        "typicalTankRangeL": [380, 520],
        "normalBurnRangeLhr": [14.0, 38.0],
        "maxPhysicalBurnLhr": 44.0,
        "drainMinVolumeL": 15.0,
        "drainMinRateLhr": 350.0,
        "forensicRapidRateLhr": 135.0,
        "preShelfMaxSpanL": 3.5,
        "postShelfMaxSpanL": 4.5,
        "sloshRecoveryPct": 65.0,
        "stationarySpeedKph": 2.0,
        "movingSloshSpeedKph": 3.5,
        "dwellRadiusM": 40.0,
        "activeMoveDistM": 150.0,
        "maxPhysicalSpeedKph": 40.0,
        "packetSpikeThresholdL": 10.0,
        "rationale": "Maintains haul roads at 4-20 km/h (17% moving); 40 m dwell radius and >=15 L @ >=350 L/hr flat-shelf trigger.",
    },
    "tanker": {
        "classKey": "tanker",
        "classLabel": "Water Tanker / Sprinkler",
        "mobilityType": "High-Mobility Service",
        "typicalTankRangeL": [300, 520],
        "normalBurnRangeLhr": [10.0, 28.0],
        "maxPhysicalBurnLhr": 35.0,
        "drainMinVolumeL": 15.0,
        "drainMinRateLhr": 300.0,
        "forensicRapidRateLhr": 115.0,
        "preShelfMaxSpanL": 3.0,
        "postShelfMaxSpanL": 4.0,
        "sloshRecoveryPct": 65.0,
        "stationarySpeedKph": 2.5,
        "movingSloshSpeedKph": 4.0,
        "dwellRadiusM": 45.0,
        "activeMoveDistM": 200.0,
        "maxPhysicalSpeedKph": 55.0,
        "packetSpikeThresholdL": 10.0,
        "rationale": "Continuously traverses haul roads (77% moving) with calm fuel tank; >=15 L @ >=300 L/hr trigger and 45 m dwell radius.",
    },
    "crane": {
        "classKey": "crane",
        "classLabel": "Crane / Hydra / EOT",
        "mobilityType": "Low-Burn Static Lift",
        "typicalTankRangeL": [40, 180],
        "normalBurnRangeLhr": [1.5, 10.0],
        "maxPhysicalBurnLhr": 15.0,
        "drainMinVolumeL": 10.0,
        "drainMinRateLhr": 200.0,
        "forensicRapidRateLhr": 60.0,
        "preShelfMaxSpanL": 2.0,
        "postShelfMaxSpanL": 3.0,
        "sloshRecoveryPct": 55.0,
        "stationarySpeedKph": 1.5,
        "movingSloshSpeedKph": 3.0,
        "dwellRadiusM": 30.0,
        "activeMoveDistM": 50.0,
        "maxPhysicalSpeedKph": 35.0,
        "packetSpikeThresholdL": 8.0,
        "rationale": "Compact 40-180 L fuel tank with low burn (<10 L/hr) and calm LLS signal; catches smaller >=10 L thefts at >=200 L/hr.",
    },
    "loader": {
        "classKey": "loader",
        "classLabel": "Wheel Loader / Payloader",
        "mobilityType": "Cyclic Yard Loader",
        "typicalTankRangeL": [250, 480],
        "normalBurnRangeLhr": [12.0, 32.0],
        "maxPhysicalBurnLhr": 40.0,
        "drainMinVolumeL": 15.0,
        "drainMinRateLhr": 350.0,
        "forensicRapidRateLhr": 125.0,
        "preShelfMaxSpanL": 3.5,
        "postShelfMaxSpanL": 4.5,
        "sloshRecoveryPct": 62.0,
        "stationarySpeedKph": 2.0,
        "movingSloshSpeedKph": 3.5,
        "dwellRadiusM": 35.0,
        "activeMoveDistM": 80.0,
        "maxPhysicalSpeedKph": 32.0,
        "packetSpikeThresholdL": 10.0,
        "rationale": "Short 40-80 m loading cycles with braking slosh; requires flat shelf with >=15 L drop at >=350 L/hr.",
    },
    "default": {
        "classKey": "default",
        "classLabel": "Heavy Mining Equipment",
        "mobilityType": "General Fleet Asset",
        "typicalTankRangeL": [300, 700],
        "normalBurnRangeLhr": [10.0, 38.0],
        "maxPhysicalBurnLhr": 45.0,
        "drainMinVolumeL": 15.0,
        "drainMinRateLhr": 350.0,
        "forensicRapidRateLhr": 140.0,
        "preShelfMaxSpanL": 3.5,
        "postShelfMaxSpanL": 4.5,
        "sloshRecoveryPct": 65.0,
        "stationarySpeedKph": 2.0,
        "movingSloshSpeedKph": 3.0,
        "dwellRadiusM": 40.0,
        "activeMoveDistM": 100.0,
        "maxPhysicalSpeedKph": 55.0,
        "packetSpikeThresholdL": 10.0,
        "rationale": "Balanced default thresholds for general off-highway equipment (>=15 L @ >=350 L/hr, 40 m dwell radius).",
    },
}


def canonical_class_key(asset_class: str = "", asset_name: str = "", tank_capacity_l: float = 0.0) -> str:
    """Map any customer's raw assetClassName + assetName + tank size to a canonical profile key."""
    s = f"{asset_class or ''} {asset_name or ''}".lower()
    if any(k in s for k in ("tipper", "dumper", "dumer", "dump truck", "hyva", "hauler")):
        return "tipper"
    if any(k in s for k in ("dozer", "bulldozer", "bd-")):
        return "dozer"
    if any(k in s for k in ("excavator", "excavoter", "shovel", "backhoe", "poclain", "zaxis", "hitachi")):
        if tank_capacity_l >= 850.0 or any(k in s for k in ("10199", "10233", "shovel", "pc1250", "pc800", "ex1200")):
            return "excavator_heavy"
        return "excavator"
    if any(k in s for k in ("drill", "dril")):
        return "drill"
    if "grader" in s:
        return "grader"
    if any(k in s for k in ("tanker", "sprinkler", "bowser", "water")):
        return "tanker"
    if any(k in s for k in ("crane", "crain", "hydra", "eot", "pick and carry")):
        return "crane"
    if any(k in s for k in ("loader", "payloader", "tyre handler", "forklift")):
        return "loader"
    return "default"


def _percentile(vals: list[float], p: float) -> float | None:
    if not vals:
        return None
    s = sorted(vals)
    idx = min(len(s) - 1, max(0, int(round((p / 100.0) * (len(s) - 1)))))
    return round(s[idx], 1)


def build_fleet_class_stats(
    assets: list[dict[str, Any]],
    mileage_rows: list[dict[str, Any]] | None = None,
    fuel_events: list[dict[str, Any]] | None = None,
) -> dict[str, dict[str, Any]]:
    """
    Compute live empirical fleet statistics grouped by canonical asset class
    from the tenant's active summary/mileage/events data so thresholds auto-adapt per customer.
    """
    buckets: dict[str, dict[str, Any]] = defaultdict(lambda: {
        "assetCount": 0,
        "rawClasses": set(),
        "burns": [],
        "targets": [],
        "tanks": [],
        "drainVols": [],
    })

    name_to_key: dict[str, str] = {}
    for a in (assets or []):
        if not isinstance(a, dict):
            continue
        nm = (a.get("name") or "").strip()
        cls = (a.get("assetClass") or a.get("assetClassName") or "").strip()
        tank_est = max(
            float(a.get("capacity") or a.get("assetCapacity") or 0.0),
            float(a.get("initialFuelLevel") or 0.0),
            float(a.get("currentFuelLevel") or 0.0),
        )
        ck = canonical_class_key(cls, nm, tank_est)
        if nm:
            name_to_key[nm.upper()] = ck
        b = buckets[ck]
        b["assetCount"] += 1
        if cls:
            b["rawClasses"].add(cls)
        if tank_est >= 25.0:
            b["tanks"].append(tank_est)

        burn = float(a.get("avgHourlyConsumption") or 0.0)
        on_sec = float(a.get("engineOnSec") or a.get("engineOnTime") or 0.0)
        # Exclude corrupted ignition-hour spikes (>95 L/hr) or unstarted machines
        if 1.0 <= burn <= 95.0 and (on_sec >= 1800.0 or float(a.get("totalFuelConsumption") or 0.0) >= 20.0):
            b["burns"].append(burn)

    for m in (mileage_rows or []):
        if not isinstance(m, dict):
            continue
        nm_k = (m.get("assetName") or "").strip().upper()
        ck = name_to_key.get(nm_k)
        if not ck:
            continue
        am = float(m.get("actualMileage") or 0.0)
        dm = float(m.get("defaultMileage") or 0.0)
        if 1.0 <= am <= 95.0:
            buckets[ck]["burns"].append(am)
        if 1.0 <= dm <= 100.0:
            buckets[ck]["targets"].append(dm)

    for ev in (fuel_events or []):
        if not isinstance(ev, dict):
            continue
        if not str(ev.get("event") or "").strip().lower().startswith("drain"):
            continue
        nm_k = (ev.get("vehicle") or "").strip().upper()
        ck = name_to_key.get(nm_k)
        vol = abs(float(ev.get("volume") or 0.0))
        if ck and vol > 0:
            buckets[ck]["drainVols"].append(vol)

    out: dict[str, dict[str, Any]] = {}
    for ck, b in buckets.items():
        out[ck] = {
            "classKey": ck,
            "assetCount": b["assetCount"],
            "rawClasses": sorted(b["rawClasses"]),
            "burnSampleCount": len(b["burns"]),
            "burnP50Lhr": _percentile(b["burns"], 50),
            "burnP90Lhr": _percentile(b["burns"], 90),
            "targetP50Lhr": _percentile(b["targets"], 50),
            "tankP50L": _percentile(b["tanks"], 50),
            "tankMaxL": _percentile(b["tanks"], 100),
            "drainEventsCount": len(b["drainVols"]),
            "minDrainVolL": _percentile(b["drainVols"], 0),
        }
    return out


def resolve_asset_class_profile(
    asset_class: str = "",
    asset_name: str = "",
    tank_capacity_l: float = 0.0,
    fleet_class_stats: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """
    Return the active Drain & Movement Reference Profile for a specific equipment item.
    Combines empirical class baseline with live tenant fleet history when available.
    """
    ck = canonical_class_key(asset_class, asset_name, float(tank_capacity_l or 0.0))
    base = dict(BASE_CLASS_PROFILES.get(ck, BASE_CLASS_PROFILES["default"]))
    base["rawAssetClass"] = (asset_class or "").strip() or base["classLabel"]
    base["normalBurnRangeLhr"] = list(base["normalBurnRangeLhr"])
    base["typicalTankRangeL"] = list(base["typicalTankRangeL"])

    st = (fleet_class_stats or {}).get(ck)
    if st and st.get("burnSampleCount", 0) >= 2 and st.get("burnP90Lhr"):
        p50 = float(st["burnP50Lhr"] or base["normalBurnRangeLhr"][0])
        p90 = float(st["burnP90Lhr"])
        # Safely refine max physical burn ceiling using fleet p90 * 1.25 within [0.85x, 1.35x] of baseline
        refined_max = round(min(base["maxPhysicalBurnLhr"] * 1.35, max(base["maxPhysicalBurnLhr"] * 0.85, math.ceil(p90 * 1.25))), 1)
        base["maxPhysicalBurnLhr"] = refined_max
        base["forensicRapidRateLhr"] = round(max(60.0, refined_max * 3.0), 1)
        base["calibrationMode"] = "Fleet-Calibrated"
        base["fleetStats"] = {
            "assetCount": st["assetCount"],
            "burnSampleCount": st["burnSampleCount"],
            "burnP50Lhr": p50,
            "burnP90Lhr": p90,
            "tankP50L": st.get("tankP50L"),
            "drainEventsCount": st.get("drainEventsCount", 0),
        }
        base["calibrationBasis"] = (
            f"Fleet-calibrated from {st['assetCount']} {base['classLabel']} unit(s) "
            f"(p50 burn {p50:.1f} L/hr, p90 {p90:.1f} L/hr)"
        )
    else:
        base["calibrationMode"] = "Reference Baseline"
        base["fleetStats"] = {
            "assetCount": st["assetCount"] if st else 1,
            "burnSampleCount": st.get("burnSampleCount", 0) if st else 0,
            "burnP50Lhr": st.get("burnP50Lhr") if st else None,
            "burnP90Lhr": st.get("burnP90Lhr") if st else None,
            "tankP50L": st.get("tankP50L") if st else None,
            "drainEventsCount": st.get("drainEventsCount", 0) if st else 0,
        }
        base["calibrationBasis"] = (
            f"Empirical {base['classLabel']} baseline "
            f"(normal burn {base['normalBurnRangeLhr'][0]:.0f}–{base['normalBurnRangeLhr'][1]:.0f} L/hr, "
            f"dwell ±{base['dwellRadiusM']:.0f} m)"
        )

    # Small-tank safeguard: if a specific truck/machine has an unusually small tank (<200 L, e.g., mini dumper),
    # scale drainMinVolumeL down so a 15-20% tank theft is never missed.
    if 30.0 <= float(tank_capacity_l or 0.0) <= 180.0 and base["drainMinVolumeL"] > 12.0:
        base["drainMinVolumeL"] = 12.0
        base["drainMinRateLhr"] = min(base["drainMinRateLhr"], 250.0)

    return base


def build_class_profile_catalog(
    fleet_class_stats: dict[str, dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Return the full catalog of asset-class profiles (for reference drawers & fleet summary)."""
    order = ["tipper", "dozer", "excavator_heavy", "excavator", "drill", "grader", "tanker", "crane", "loader"]
    return [
        resolve_asset_class_profile(
            asset_class=BASE_CLASS_PROFILES[k]["classLabel"],
            tank_capacity_l=1000.0 if k == "excavator_heavy" else 500.0,
            fleet_class_stats=fleet_class_stats,
        )
        for k in order
    ]


def sanitize_device_speed_kph(
    raw_speed_kph: float | None,
    *,
    max_physical_kph: float = 55.0,
    is_cogn_terminal: bool = False,
) -> tuple[float, str]:
    """
    Sanitize upstream /map/asset-locations latestSpeed against the COGN 10x single-digit bug
    (where 1..9 km/h is stored as 10..90 km/h) and enforce physical equipment class limits.
    Returns (clean_speed_kph, source_tag).
    """
    if raw_speed_kph is None:
        return 0.0, "device"
    val = max(0.0, float(raw_speed_kph))
    if val <= 0.0:
        return 0.0, "device"

    is_exact_ten_10_90 = (10.0 <= val <= 90.0) and abs(val - round(val / 10.0) * 10.0) < 1e-6
    # Detect COGN 10x single-digit speed bug:
    # 1. Exact multiple of 10 in [10..90] that exceeds equipment's physical max speed (e.g. 70 on Excavator, 90 on Tipper)
    # 2. Exact multiple of 10 >= 20 on a COGN terminal for low-speed tracked classes (Excavator/Drill/Dozer)
    if is_exact_ten_10_90 and (val > max_physical_kph or (is_cogn_terminal and val >= 20.0 and max_physical_kph <= 15.0)):
        corrected = round(val / 10.0, 1)
        return min(corrected, max_physical_kph), "cogn_normalized"

    if val > max_physical_kph * 1.25:
        return round(min(val, max_physical_kph), 1), "clamped"

    return round(val, 1), "device"

