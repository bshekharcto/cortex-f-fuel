"""Plug-and-play payload adapters for Omnicomm / Cognecto Beta and generic webhook telemetry JSON."""
from __future__ import annotations

import bisect
from datetime import datetime, timezone
from typing import Any, Iterable, Sequence

from .models import DrainCandidate, FuelPacket, HardwareCapability


def parse_timestamp(val: Any) -> datetime:
    """Parse ISO strings (with or without 'Z') or epoch sec/ms into timezone-aware UTC datetime."""
    if isinstance(val, datetime):
        return val if val.tzinfo is not None else val.replace(tzinfo=timezone.utc)
    if isinstance(val, (int, float)):
        sec = val / 1000.0 if val > 1e12 else float(val)
        return datetime.fromtimestamp(sec, tz=timezone.utc)
    s = str(val).strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    dt = datetime.fromisoformat(s)
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def parse_packets(raw_packets: Iterable[dict[str, Any]]) -> list[FuelPacket]:
    """Parse generic JSON packet dictionaries into time-ordered FuelPacket objects."""
    out: list[FuelPacket] = []
    for p in raw_packets:
        ts_raw = p.get("ts") or p.get("timestamp") or p.get("date")
        fuel_raw = p.get("fuel_l") if p.get("fuel_l") is not None else p.get("value")
        if ts_raw is None or fuel_raw is None:
            continue
        out.append(
            FuelPacket(
                ts=parse_timestamp(ts_raw),
                fuel_l=float(fuel_raw),
                ignition=int(p["ignition"]) if p.get("ignition") is not None else None,
                lat=float(p["lat"]) if p.get("lat") is not None else (float(p["latitude"]) if p.get("latitude") is not None else None),
                lon=float(p["lon"]) if p.get("lon") is not None else (float(p["longitude"]) if p.get("longitude") is not None else None),
                alt_m=float(p["alt_m"]) if p.get("alt_m") is not None else (float(p["altitude"]) if p.get("altitude") is not None else None),
                speed_kph=float(p["speed_kph"]) if p.get("speed_kph") is not None else None,
                probe1_l=float(p["probe1_l"]) if p.get("probe1_l") is not None else None,
                probe2_l=float(p["probe2_l"]) if p.get("probe2_l") is not None else None,
                pitch_deg=float(p["pitch_deg"]) if p.get("pitch_deg") is not None else None,
                roll_deg=float(p["roll_deg"]) if p.get("roll_deg") is not None else None,
            )
        )
    out.sort(key=lambda x: x.ts)
    return out


def from_omnicomm_chart_and_gps(
    can_data: Sequence[Any],
    playback_points: Sequence[dict[str, Any]] = (),
    *,
    max_gps_snap_sec: float = 90.0,
) -> list[FuelPacket]:
    """Merge Omnicomm `/omnicomm/chartData` canData pairs with `/map/playback-route` GPS records."""
    gps_rows: list[tuple[float, float | None, float | None, float | None, int | None]] = []
    for g in playback_points:
        ts_raw = g.get("timestamp") or g.get("dateTime") or g.get("date")
        if not ts_raw:
            continue
        dt = parse_timestamp(ts_raw)
        lat = float(g["latitude"]) if g.get("latitude") is not None else (float(g["lat"]) if g.get("lat") is not None else None)
        lon = float(g["longitude"]) if g.get("longitude") is not None else (float(g["lon"]) if g.get("lon") is not None else None)
        alt = float(g["altitude"]) if g.get("altitude") is not None else None
        ign_raw = g.get("ignition") if g.get("ignition") is not None else g.get("ignitionStatus")
        ign = int(ign_raw) if isinstance(ign_raw, (int, bool)) else None
        gps_rows.append((dt.timestamp(), lat, lon, alt, ign))

    gps_rows.sort(key=lambda x: x[0])
    gps_ts = [r[0] for r in gps_rows]

    out: list[FuelPacket] = []
    for pt in can_data:
        if isinstance(pt, (list, tuple)) and len(pt) >= 2:
            dt = parse_timestamp(pt[0])
            fuel_l = float(pt[1])
        elif isinstance(pt, dict):
            dt = parse_timestamp(pt.get("ts") or pt.get("date") or pt.get("timestamp"))
            fuel_l = float(pt.get("value") if pt.get("value") is not None else pt.get("fuel_l", 0.0))
        else:
            continue

        t_sec = dt.timestamp()
        lat = lon = alt = ign = None
        if gps_ts:
            pos = bisect.bisect_left(gps_ts, t_sec)
            best = None
            for idx in (pos - 1, pos):
                if 0 <= idx < len(gps_rows):
                    diff = abs(gps_rows[idx][0] - t_sec)
                    if diff <= max_gps_snap_sec and (best is None or diff < best[0]):
                        best = (diff, gps_rows[idx])
            if best:
                _, lat, lon, alt, ign = best[1]

        out.append(FuelPacket(ts=dt, fuel_l=fuel_l, ignition=ign, lat=lat, lon=lon, alt_m=alt))

    out.sort(key=lambda x: x.ts)
    return out


def from_cognecto_event(
    event: dict[str, Any],
    *,
    asset_id: str,
    asset_class: str = "excavator",
    alert_id: str | None = None,
) -> DrainCandidate:
    """Convert an upstream Cognecto `/omnicomm/fuel-events` item into a DrainCandidate."""
    st = parse_timestamp(event.get("startTime") or event.get("start_ts"))
    en = parse_timestamp(event.get("endTime") or event.get("end_ts") or st)
    vol = abs(float(event.get("volume") if event.get("volume") is not None else event.get("volume_l", 0.0)))
    veh = str(event.get("vehicle") or event.get("asset_name") or asset_id).strip()
    aid = alert_id or f"{asset_id}:{st.strftime('%Y%m%dT%H%M%S')}"
    return DrainCandidate(
        alert_id=aid,
        asset_id=str(asset_id),
        asset_name=veh,
        asset_class=asset_class,
        start_ts=st,
        end_ts=en,
        volume_l=vol,
        source=str(event.get("source") or "upstream_omnicomm"),
        address=str(event.get("address") or ""),
        raw_meta=dict(event),
    )


def parse_hardware_capability(d: dict[str, Any]) -> HardwareCapability:
    return HardwareCapability(
        has_dual_lls=bool(d.get("has_dual_lls", False)),
        has_imu_tilt=bool(d.get("has_imu_tilt", False)),
        max_safe_tilt_deg=float(d.get("max_safe_tilt_deg", 8.0)),
        max_dual_probe_divergence_l=float(d.get("max_dual_probe_divergence_l", 15.0)),
    )
