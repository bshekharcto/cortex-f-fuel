from typing import Any, Optional

from fastapi import FastAPI, Header, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field

from app.cognecto_client import cognecto

app = FastAPI(
    title="Cortex-F — Fuel & Fleet Intelligence Gateway",
    version="1.0.0",
    description=(
        "FastAPI gateway for accessing fuel, equipment/asset, site, and telemetry data "
        "from the Cognecto platform REST API (https://api.cognecto.com/api)."
    ),
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


# ---------------------------------------------------------------------------
# Request Models
# ---------------------------------------------------------------------------

class LoginRequest(BaseModel):
    username: str
    password: str
    cache_token: bool = Field(
        default=True,
        description="Store JWT in server memory so subsequent requests don't need an Authorization header.",
    )


class FuelConsumptionRequest(BaseModel):
    startDate: str = Field(..., examples=["2026-12-01"], description="Start date (YYYY-MM-DD or ISO-8601)")
    endDate: str = Field(..., examples=["2026-12-19"], description="End date (YYYY-MM-DD or ISO-8601)")
    assetIds: Optional[list[int]] = Field(default=None, description="Optional list of numeric asset IDs")


# ---------------------------------------------------------------------------
# Health & Auth
# ---------------------------------------------------------------------------

@app.get("/health", tags=["Health"])
async def health() -> dict[str, Any]:
    return {
        "status": "ok",
        "upstream_base_url": cognecto.base_url,
        "auth_mode": cognecto.auth_configured,
    }


@app.post("/api/v1/auth/login", tags=["Auth"])
async def login(body: LoginRequest) -> dict[str, Any]:
    """Authenticate against beta.cognecto.com (/api/auth/login) and return a Bearer JWT."""
    return await cognecto.login(body.username, body.password, cache=body.cache_token)


# ---------------------------------------------------------------------------
# Sites
# ---------------------------------------------------------------------------

@app.get("/api/v1/sites", tags=["Sites"])
async def list_sites(
    all_sites: bool = Query(default=False, description="Include all sites accessible to the user"),
    authorization: Optional[str] = Header(default=None),
) -> Any:
    return await cognecto.request(
        "GET",
        "/site/",
        params={"allSites": str(all_sites).lower()},
        incoming_auth=authorization,
    )


@app.get("/api/v1/sites/hierarchy", tags=["Sites"])
async def site_hierarchy(authorization: Optional[str] = Header(default=None)) -> Any:
    return await cognecto.request("GET", "/site/hierarchy", incoming_auth=authorization)


# ---------------------------------------------------------------------------
# Equipment / Assets
# ---------------------------------------------------------------------------

@app.get("/api/v1/equipment", tags=["Equipment"])
async def list_all_equipment(authorization: Optional[str] = Header(default=None)) -> Any:
    """List all equipment/assets accessible to the authenticated account."""
    return await cognecto.request("GET", "/asset", incoming_auth=authorization)


@app.post("/api/v1/equipment/query", tags=["Equipment"])
async def query_equipment(
    payload: dict[str, Any],
    site_ids: Optional[str] = Query(default=None, description="Comma-separated site IDs"),
    authorization: Optional[str] = Header(default=None),
) -> Any:
    """Paginated/filtered equipment query (proxies POST /api/asset/query)."""
    return await cognecto.request(
        "POST",
        "/asset/query",
        params={"siteIds": site_ids},
        json_body=payload,
        incoming_auth=authorization,
    )


@app.get("/api/v1/equipment/status-count", tags=["Equipment"])
async def equipment_status_count(
    site_ids: str = Query(default="", description="Comma-separated site IDs (empty = all)"),
    authorization: Optional[str] = Header(default=None),
) -> Any:
    return await cognecto.request(
        "GET",
        "/asset/status-count",
        params={"siteIds": site_ids},
        incoming_auth=authorization,
    )


@app.get("/api/v1/equipment/edge-devices", tags=["Equipment"])
async def list_edge_devices(authorization: Optional[str] = Header(default=None)) -> Any:
    return await cognecto.request("GET", "/asset/edge-devices", incoming_auth=authorization)


@app.post("/api/v1/equipment/fleet-summary", tags=["Equipment"])
async def fleet_summary(
    payload: dict[str, Any],
    authorization: Optional[str] = Header(default=None),
) -> Any:
    """Live fleet summary (proxies POST /api/live-feed/fleet-summary)."""
    return await cognecto.request(
        "POST",
        "/live-feed/fleet-summary",
        json_body=payload,
        incoming_auth=authorization,
    )


@app.get("/api/v1/equipment/{asset_id}", tags=["Equipment"])
async def get_equipment_by_id(
    asset_id: int,
    authorization: Optional[str] = Header(default=None),
) -> Any:
    return await cognecto.request("GET", f"/asset/{asset_id}", incoming_auth=authorization)


# ---------------------------------------------------------------------------
# Fuel (Omnicomm Telemetry + Fuel Refill + Fuel Sources)
# ---------------------------------------------------------------------------

@app.post("/api/v1/fuel/dashboard-summary", tags=["Fuel"])
async def fuel_dashboard_summary(
    payload: dict[str, Any],
    authorization: Optional[str] = Header(default=None),
) -> Any:
    """Omnicomm fuel dashboard summary (proxies POST /api/omnicomm/dashboard-summary)."""
    return await cognecto.request(
        "POST",
        "/omnicomm/dashboard-summary",
        json_body=payload,
        incoming_auth=authorization,
    )


@app.post("/api/v1/fuel/chart-data", tags=["Fuel"])
async def fuel_chart_data(
    payload: dict[str, Any],
    authorization: Optional[str] = Header(default=None),
) -> Any:
    """Omnicomm fuel level / telemetry chart series (proxies POST /api/omnicomm/chartData)."""
    return await cognecto.request(
        "POST",
        "/omnicomm/chartData",
        json_body=payload,
        incoming_auth=authorization,
    )


@app.post("/api/v1/fuel/consumption-report", tags=["Fuel"])
async def fuel_consumption_report(
    body: FuelConsumptionRequest,
    authorization: Optional[str] = Header(default=None),
) -> Any:
    """Fuel consumption report by date range and optional assetIds."""
    payload: dict[str, Any] = {"startDate": body.startDate, "endDate": body.endDate}
    if body.assetIds:
        payload["assetIds"] = body.assetIds
    return await cognecto.request(
        "POST",
        "/omnicomm/fuel-consumption-report",
        json_body=payload,
        incoming_auth=authorization,
    )


@app.get("/api/v1/fuel/events", tags=["Fuel"])
async def fuel_events(
    start_date: str = Query(..., description="Start date (e.g. 2026-12-01)"),
    end_date: str = Query(..., description="End date (e.g. 2026-12-19)"),
    authorization: Optional[str] = Header(default=None),
) -> Any:
    """Refueling and fuel drain/theft events (proxies GET /api/omnicomm/fuel-events)."""
    return await cognecto.request(
        "GET",
        "/omnicomm/fuel-events",
        params={"startDate": start_date, "endDate": end_date},
        incoming_auth=authorization,
    )


@app.get("/api/v1/fuel/vehicle-events", tags=["Fuel"])
async def vehicle_events(
    start_date: str = Query(..., description="Start date (e.g. 2026-12-01)"),
    end_date: str = Query(..., description="End date (e.g. 2026-12-19)"),
    authorization: Optional[str] = Header(default=None),
) -> Any:
    """Vehicle events (proxies GET /api/omnicomm/events)."""
    return await cognecto.request(
        "GET",
        "/omnicomm/events",
        params={"startDate": start_date, "endDate": end_date},
        incoming_auth=authorization,
    )


@app.post("/api/v1/fuel/mileage-chart", tags=["Fuel"])
async def fuel_mileage_chart(
    payload: dict[str, Any],
    authorization: Optional[str] = Header(default=None),
) -> Any:
    """Fuel mileage scatter/chart data (proxies POST /api/omnicomm/fuel-mileage-chart)."""
    return await cognecto.request(
        "POST",
        "/omnicomm/fuel-mileage-chart",
        json_body=payload,
        incoming_auth=authorization,
    )


@app.get("/api/v1/fuel/refills", tags=["Fuel"])
async def fuel_refill_report(
    start_date: str = Query(..., description="Start date"),
    end_date: str = Query(..., description="End date"),
    page: int = Query(default=0, ge=0),
    size: int = Query(default=50, ge=1, le=500),
    site_ids: Optional[str] = Query(default=None, description="Comma-separated site IDs"),
    authorization: Optional[str] = Header(default=None),
) -> Any:
    """Manual/bowser fuel refill report (proxies GET /api/fuel-refill/report)."""
    return await cognecto.request(
        "GET",
        "/fuel-refill/report",
        params={
            "startDate": start_date,
            "endDate": end_date,
            "page": page,
            "size": size,
            "siteIds": site_ids,
        },
        incoming_auth=authorization,
    )


@app.get("/api/v1/fuel/sources", tags=["Fuel"])
async def fuel_sources(
    site_ids: Optional[str] = Query(default=None, description="Comma-separated site IDs"),
    authorization: Optional[str] = Header(default=None),
) -> Any:
    """Fuel tanks / bowsers / sources (proxies GET /api/fuel-source/)."""
    return await cognecto.request(
        "GET",
        "/fuel-source/",
        params={"siteIds": site_ids},
        incoming_auth=authorization,
    )


# ---------------------------------------------------------------------------
# Generic Authenticated Passthrough (any beta.cognecto.com /api/* route)
# ---------------------------------------------------------------------------

@app.api_route("/api/v1/proxy/{upstream_path:path}", methods=["GET", "POST", "PUT", "PATCH"], tags=["Proxy"])
async def proxy_any(
    upstream_path: str,
    request: Request,
    authorization: Optional[str] = Header(default=None),
) -> Any:
    """Forward any authenticated request directly to https://api.cognecto.com/api/{upstream_path}."""
    body = None
    if request.method in ("POST", "PUT", "PATCH"):
        raw = await request.body()
        if raw:
            body = await request.json()
    return await cognecto.request(
        request.method,
        upstream_path,
        params=dict(request.query_params),
        json_body=body,
        incoming_auth=authorization,
    )
