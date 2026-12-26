"""Tenant-partitioned atomic JSON state store (local disk / Vercel /tmp; swappable to Redis/Blob)."""
from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any


def _tenant_key(tenant: str) -> str:
    clean = (tenant or "default").strip().lower()
    return clean or "default"


def _atomic_write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


class TenantGeofenceStore:
    """Strictly isolates custom geofences per authenticated tenant with atomic persistence."""

    def __init__(self, file_path: Path, legacy_owner: str = "WCLAdmin") -> None:
        self.file_path = file_path
        self.legacy_owner = _tenant_key(legacy_owner)

    def _read_all(self) -> dict[str, list[dict]]:
        if not self.file_path.exists():
            return {}
        try:
            raw = json.loads(self.file_path.read_text(encoding="utf-8"))
        except Exception:
            return {}
        if isinstance(raw, list):
            # Migrate legacy flat list cleanly under original WCL tenant so no data leaks to other tenants
            migrated: dict[str, list[dict]] = {}
            for g in raw:
                if not isinstance(g, dict):
                    continue
                owner = _tenant_key(str(g.get("tenant") or self.legacy_owner))
                g.setdefault("tenant", owner)
                migrated.setdefault(owner, []).append(g)
            return migrated
        if isinstance(raw, dict):
            return {k: v for k, v in raw.items() if isinstance(v, list)}
        return {}

    def list_for(self, tenant: str) -> list[dict]:
        return list(self._read_all().get(_tenant_key(tenant), []))

    def add_for(self, tenant: str, geofence: dict) -> dict:
        tk = _tenant_key(tenant)
        all_data = self._read_all()
        entry = {**geofence, "tenant": tk}
        all_data.setdefault(tk, []).append(entry)
        _atomic_write_json(self.file_path, all_data)
        return entry

    def delete_for(self, tenant: str, gid: str) -> bool:
        tk = _tenant_key(tenant)
        all_data = self._read_all()
        items = all_data.get(tk, [])
        kept = [g for g in items if g.get("id") != gid]
        if len(kept) == len(items):
            return False
        all_data[tk] = kept
        _atomic_write_json(self.file_path, all_data)
        return True


class TenantTripRepoStore:
    """Strictly isolates self-learning AI trip corridors & feedback per authenticated tenant."""

    def __init__(self, file_path: Path, legacy_owner: str = "WCLAdmin") -> None:
        self.file_path = file_path
        self.legacy_owner = _tenant_key(legacy_owner)

    def _read_all(self) -> dict[str, dict]:
        if not self.file_path.exists():
            return {}
        try:
            raw = json.loads(self.file_path.read_text(encoding="utf-8"))
        except Exception:
            return {}
        if isinstance(raw, dict) and ("patterns" in raw or "tripFeedback" in raw):
            # Migrate legacy single-tenant repo cleanly under WCL tenant
            return {
                self.legacy_owner: {
                    "patterns": raw.get("patterns") or [],
                    "tripFeedback": raw.get("tripFeedback") or [],
                }
            }
        if isinstance(raw, dict):
            return {k: v for k, v in raw.items() if isinstance(v, dict)}
        return {}

    def load_for(self, tenant: str) -> dict:
        tk = _tenant_key(tenant)
        rec = self._read_all().get(tk) or {}
        return {
            "patterns": list(rec.get("patterns") or []),
            "tripFeedback": list(rec.get("tripFeedback") or []),
        }

    def save_for(self, tenant: str, repo: dict) -> None:
        tk = _tenant_key(tenant)
        all_data = self._read_all()
        all_data[tk] = {
            "patterns": repo.get("patterns") or [],
            "tripFeedback": repo.get("tripFeedback") or [],
        }
        _atomic_write_json(self.file_path, all_data)


class TenantDrainCaseStore:
    """Strictly isolates drain investigation verdicts & supervisor notes per authenticated tenant."""

    def __init__(self, file_path: Path) -> None:
        self.file_path = file_path

    def _read_all(self) -> dict[str, dict[str, dict]]:
        if not self.file_path.exists():
            return {}
        try:
            raw = json.loads(self.file_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                return {k: v for k, v in raw.items() if isinstance(v, dict)}
        except Exception:
            pass
        return {}

    def list_for(self, tenant: str) -> dict[str, dict]:
        return dict(self._read_all().get(_tenant_key(tenant), {}))

    def get_for(self, tenant: str, case_key: str) -> dict | None:
        return self.list_for(tenant).get(case_key)

    def upsert_for(self, tenant: str, case_key: str, review: dict) -> dict:
        tk = _tenant_key(tenant)
        all_data = self._read_all()
        bucket = all_data.setdefault(tk, {})
        saved = {**review, "caseKey": case_key, "tenant": tk}
        bucket[case_key] = saved
        _atomic_write_json(self.file_path, all_data)
        return saved
