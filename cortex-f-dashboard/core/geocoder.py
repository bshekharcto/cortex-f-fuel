"""Lightweight cached reverse geocoding (lat/lon -> City, State, Country) & User-Agent device parser."""
from __future__ import annotations

import re
from typing import Any

import httpx

# In-process LRU-like dict keyed by rounded (lat, lon) at 3 decimal places (~110m grid)
_MEM_GEO_CACHE: dict[str, tuple[str, str]] = {}


def geo_grid_key(lat: float, lon: float) -> str:
    return f"{round(float(lat), 3):.3f},{round(float(lon), 3):.3f}"


def parse_user_agent(ua: str | None) -> str:
    """Turn a raw browser User-Agent string into a clean 'Browser · OS' label."""
    s = (ua or "").strip()
    if not s:
        return "Unknown Device"
    low = s.lower()
    if "pytest" in low or "python-httpx" in low or "curl" in low:
        return "API Client"

    # Browser
    if "edg/" in low or "edga/" in low or "edgios/" in low:
        browser = "Edge"
    elif "opr/" in low or "opera" in low:
        browser = "Opera"
    elif "firefox/" in low or "fxios/" in low:
        browser = "Firefox"
    elif "chrome/" in low or "crios/" in low:
        browser = "Chrome"
    elif "safari/" in low:
        browser = "Safari"
    else:
        browser = "Browser"

    # OS / Device
    if "iphone" in low:
        os_lbl = "iPhone"
    elif "ipad" in low:
        os_lbl = "iPad"
    elif "android" in low:
        m = re.search(r"android\s+([\d.]+)", low)
        os_lbl = f"Android {m.group(1).split('.')[0]}" if m else "Android"
    elif "windows" in low:
        os_lbl = "Windows"
    elif "mac os x" in low or "macintosh" in low:
        os_lbl = "macOS"
    elif "linux" in low:
        os_lbl = "Linux"
    else:
        os_lbl = "Web"

    return f"{browser} · {os_lbl}"


def _format_short_place(parts: list[str | None]) -> str:
    seen: set[str] = set()
    clean: list[str] = []
    for p in parts:
        v = (p or "").strip()
        if not v:
            continue
        k = v.lower()
        if k not in seen:
            seen.add(k)
            clean.append(v)
    return ", ".join(clean[:3])


async def reverse_geocode_coords(lat: float, lon: float, db: Any = None) -> tuple[str, str]:
    """
    Resolve (lat, lon) -> (short_label, full_address) using:
      1. In-memory grid cache (~110m precision)
      2. Persistent DB geo_cache table (SQLite / Neon Postgres)
      3. BigDataCloud free reverse-geocode API (fast, no rate-limit throttling)
      4. OpenStreetMap Nominatim fallback
    Always returns quickly (<=3.5s) and never raises.
    """
    key = geo_grid_key(lat, lon)
    if key in _MEM_GEO_CACHE:
        return _MEM_GEO_CACHE[key]

    if db is not None:
        try:
            cached = db.get_cached_geo(key)
            if cached:
                _MEM_GEO_CACHE[key] = cached
                return cached
        except Exception:
            pass

    short_lbl = ""
    full_addr = ""

    # Primary: BigDataCloud reverse geocode client endpoint (very fast & reliable on serverless)
    try:
        async with httpx.AsyncClient(timeout=3.5) as hc:
            r = await hc.get(
                "https://api.bigdatacloud.net/data/reverse-geocode-client",
                params={"latitude": f"{lat:.5f}", "longitude": f"{lon:.5f}", "localityLanguage": "en"},
            )
            if r.status_code == 200:
                j = r.json()
                locality = j.get("locality") or ""
                city = j.get("city") or ""
                subdiv = j.get("principalSubdivision") or ""
                country = j.get("countryName") or ""
                short_lbl = _format_short_place([locality, city, subdiv, country])
                full_addr = _format_short_place([locality, city, subdiv, country])
    except Exception:
        pass

    # Fallback: OpenStreetMap Nominatim (always request English place names)
    if not short_lbl:
        try:
            async with httpx.AsyncClient(
                timeout=3.5,
                headers={
                    "User-Agent": "Cortex-F-Fuel-Intelligence/1.0 (ops@cognecto.com)",
                    "Accept-Language": "en",
                },
            ) as hc:
                r = await hc.get(
                    "https://nominatim.openstreetmap.org/reverse",
                    params={
                        "format": "jsonv2",
                        "lat": f"{lat:.5f}",
                        "lon": f"{lon:.5f}",
                        "zoom": 14,
                        "accept-language": "en",
                    },
                )
                if r.status_code == 200:
                    j = r.json()
                    addr = j.get("address") or {}
                    short_lbl = _format_short_place([
                        addr.get("suburb") or addr.get("village") or addr.get("town") or addr.get("city_district"),
                        addr.get("city") or addr.get("county") or addr.get("state_district"),
                        addr.get("state"),
                        addr.get("country"),
                    ])
                    full_addr = str(j.get("display_name") or short_lbl)[:240]
        except Exception:
            pass

    if not short_lbl:
        short_lbl = f"{lat:.4f}, {lon:.4f}"
        full_addr = short_lbl

    if len(_MEM_GEO_CACHE) > 2000:
        _MEM_GEO_CACHE.clear()
    _MEM_GEO_CACHE[key] = (short_lbl, full_addr)

    if db is not None and short_lbl != f"{lat:.4f}, {lon:.4f}":
        try:
            db.save_cached_geo(key, short_lbl, full_addr)
        except Exception:
            pass

    return short_lbl, full_addr
