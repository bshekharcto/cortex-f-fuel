"""Pydantic v2 request & validation schemas for Cortex-F API endpoints."""
from __future__ import annotations

from datetime import date
from typing import Literal, Optional

from fastapi import HTTPException
from pydantic import BaseModel, Field, field_validator, model_validator

MAX_QUERY_DAYS = 90


def validate_date_window(start_date: date, end_date: date, max_days: int = MAX_QUERY_DAYS) -> tuple[str, str]:
    if start_date > end_date:
        raise HTTPException(status_code=422, detail="startDate must be on or before endDate")
    span = (end_date - start_date).days + 1
    if span > max_days:
        raise HTTPException(
            status_code=422,
            detail=f"Date range ({span} days) exceeds maximum allowed window of {max_days} days",
        )
    return start_date.isoformat(), end_date.isoformat()


class GeoPayload(BaseModel):
    lat: float = Field(..., ge=-90.0, le=90.0)
    lon: float = Field(..., ge=-180.0, le=180.0)
    accuracyM: Optional[float] = Field(default=None, ge=0.0, le=50000.0)


class LoginRequest(BaseModel):
    username: str = Field(..., min_length=1, max_length=120)
    password: str = Field(..., min_length=1, max_length=256)
    geo: Optional[GeoPayload] = None

    @field_validator("username")
    @classmethod
    def strip_user(cls, v: str) -> str:
        s = v.strip()
        if not s:
            raise ValueError("username cannot be blank")
        return s


class SelectCustomerRequest(BaseModel):
    preAuthToken: str = Field(..., min_length=10, max_length=2048)
    customerId: int = Field(..., gt=0)
    geo: Optional[GeoPayload] = None


class CustomerCreateRequest(BaseModel):
    name: str = Field(..., min_length=2, max_length=120)
    code: str = Field(..., min_length=2, max_length=16)
    betaUsername: str = Field(..., min_length=2, max_length=120)
    betaPassword: str = Field(..., min_length=2, max_length=256)
    dieselRateInr: float = Field(default=98.38, gt=10.0, le=500.0)


class CustomerUpdateRequest(BaseModel):
    name: Optional[str] = Field(default=None, min_length=2, max_length=120)
    code: Optional[str] = Field(default=None, min_length=2, max_length=16)
    betaUsername: Optional[str] = Field(default=None, min_length=2, max_length=120)
    betaPassword: Optional[str] = Field(default=None, max_length=256)
    dieselRateInr: Optional[float] = Field(default=None, gt=10.0, le=500.0)
    isActive: Optional[bool] = None


class UserCreateRequest(BaseModel):
    fullName: str = Field(..., min_length=2, max_length=120)
    phone: str = Field(..., min_length=10, max_length=24)
    customerIds: list[int] = Field(..., min_length=1)
    passcode: Optional[str] = Field(default=None, max_length=32)
    role: Optional[Literal["STANDARD", "QA_MULTI"]] = None


class UserUpdateRequest(BaseModel):
    fullName: Optional[str] = Field(default=None, min_length=2, max_length=120)
    phone: Optional[str] = Field(default=None, min_length=10, max_length=24)
    customerIds: Optional[list[int]] = None
    passcode: Optional[str] = Field(default=None, max_length=32)
    role: Optional[Literal["STANDARD", "QA_MULTI"]] = None
    isActive: Optional[bool] = None


class PageEventRequest(BaseModel):
    page: str = Field(..., min_length=1, max_length=48)
    context: str = Field(default="", max_length=180)
    activeDeltaSec: float = Field(default=0.0, ge=0.0, le=120.0)
    token: Optional[str] = None


class GeoDeniedRequest(BaseModel):
    phone: str = Field(default="", max_length=40)
    reason: str = Field(default="permission_denied", max_length=160)


class GeofenceCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=120)
    shape: Literal["circle", "polygon"] = "circle"
    zoneRole: str = "LOAD_ZONE"
    siteId: Optional[int] = None
    color: Optional[str] = None
    center: Optional[list[float]] = None
    radiusM: Optional[float] = Field(default=120.0, gt=5.0, le=25000.0)
    coordinates: Optional[list[list[float]]] = None

    @field_validator("name")
    @classmethod
    def strip_name(cls, v: str) -> str:
        s = v.strip()
        if not s:
            raise ValueError("Geofence name is required")
        return s

    @model_validator(mode="after")
    def validate_geometry(self) -> "GeofenceCreate":
        if self.shape == "circle":
            if not self.center or len(self.center) != 2:
                raise ValueError("Circle geofence requires center [lat, lon]")
            lat, lon = self.center
            if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
                raise ValueError("Center coordinates out of bounds")
        else:
            if not self.coordinates or len(self.coordinates) < 3:
                raise ValueError("Polygon geofence requires at least 3 coordinates")
            for pt in self.coordinates:
                if len(pt) != 2 or not (-90.0 <= pt[0] <= 90.0 and -180.0 <= pt[1] <= 180.0):
                    raise ValueError("Polygon coordinate out of bounds")
        return self


class MapTripsRequest(BaseModel):
    assetId: int = Field(..., gt=0)
    date: Optional[str] = None
    shift: str = "PREVIOUS"
    loadZoneIds: list[str] = Field(default_factory=list)
    dumpZoneIds: list[str] = Field(default_factory=list)
    minStopMin: float = Field(default=2.0, ge=0.5, le=120.0)
    slowSpeedKph: float = Field(default=8.0, ge=2.0, le=25.0)
    minTripDistM: float = Field(default=250.0, ge=80.0, le=50000.0)


class PatternFeedbackRequest(BaseModel):
    action: Literal["confirm", "swap", "reject"] = "confirm"
    loadCenter: list[float] = Field(..., min_length=2, max_length=2)
    dumpCenter: list[float] = Field(..., min_length=2, max_length=2)
    loadName: str = "Verified Load Face"
    dumpName: str = "Verified Dump Yard"
    loadRadiusM: float = Field(default=150.0, gt=10.0, le=5000.0)
    dumpRadiusM: float = Field(default=150.0, gt=10.0, le=5000.0)
    siteId: Optional[int] = None
    siteName: str = "Site"
    assetName: str = ""
    sampleTrips: int = Field(default=0, ge=0)
    sampleCycleMin: float = Field(default=0.0, ge=0.0)
    alsoSaveGeofences: bool = False


class TripFeedbackRequest(BaseModel):
    assetId: int = Field(..., gt=0)
    tripNo: int = Field(..., gt=0)
    verdict: Literal["up", "down"] = "up"
    date: str = ""
    shift: str = ""
    patternId: Optional[str] = None
    assetName: str = ""
    loadZone: str = ""
    dumpZone: str = ""
    totalKm: float = 0.0
    cycleMin: float = 0.0


class DrainCaseReviewRequest(BaseModel):
    caseKey: str = Field(..., min_length=3, max_length=200)
    assetId: int = Field(..., gt=0)
    assetName: str = Field(default="", max_length=160)
    startTime: str = Field(default="", max_length=40)
    volumeL: float = Field(default=0.0, ge=0.0)
    status: Literal[
        "PENDING",
        "CONFIRMED_THEFT",
        "AUTHORIZED_TRANSFER",
        "FALSE_ALARM_SLOSH",
        "UNDER_INVESTIGATION",
    ] = "UNDER_INVESTIGATION"
    notes: str = Field(default="", max_length=1000)


class HmrBaselineUpsertRequest(BaseModel):
    assetId: int = Field(..., gt=0)
    assetName: str = Field(..., min_length=1, max_length=160)
    baseHmr: float = Field(..., ge=0.0, le=500000.0)
    baseDate: date = Field(..., description="YYYY-MM-DD when physical HMR was read (opening of day)")
    notes: str = Field(default="", max_length=240)

    @field_validator("assetName")
    @classmethod
    def strip_asset_name(cls, v: str) -> str:
        s = v.strip()
        if not s:
            raise ValueError("assetName cannot be blank")
        return s
